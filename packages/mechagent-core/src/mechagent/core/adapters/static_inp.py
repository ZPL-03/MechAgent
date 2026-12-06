"""解析平台生成的求解 INP 卡片与固定平动约束。"""

from __future__ import annotations

import math
from collections.abc import Iterable, Iterator

from mechagent.core.models import LoadStepSpec

InpCard = tuple[str, tuple[str, ...], list[str]]


def iter_inp_cards(lines: Iterable[str]) -> Iterator[InpCard]:
    """按关键字分组；注释和空行不改变卡片归属。"""

    name = ""
    options: tuple[str, ...] = ()
    rows: list[str] = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("**"):
            continue
        if line.startswith("*"):
            if name:
                yield name, options, rows
            name, *parameters = (value.strip().upper() for value in line.split(","))
            options = tuple(value.replace(" ", "") for value in parameters)
            rows = []
        else:
            rows.append(line)
    if name:
        yield name, options, rows


def fixed_translation_axes(cards: Iterable[InpCard]) -> dict[int, set[int]]:
    """读取零位移约束，返回各支承节点的平动分量下标（0、1、2）。"""

    sets: dict[str, set[int]] = {}
    supports: dict[int, set[int]] = {}
    inside_steps = False
    for name, options, rows in cards:
        if name == "*STEP":
            inside_steps = True
        elif name == "*NSET":
            if len(options) != 1 or not options[0].startswith("NSET="):
                raise ValueError("节点反力提取需要显式的节点集编号。")
            nodes = sets.setdefault(options[0].partition("=")[2], set())
            nodes.update(int(label) for row in rows for label in row.split(",") if label.strip())
        elif name == "*BOUNDARY":
            if inside_steps or options:
                raise ValueError("节点反力提取需要分析步之间保持相同的约束。")
            for row in rows:
                parts = [part.strip() for part in row.upper().split(",")]
                if len(parts) != 4 or float(parts[3]) != 0.0:
                    raise ValueError("节点反力提取只支持显式零位移约束。")
                region, start, end, _ = parts
                first, last = int(start), int(end)
                if not 1 <= first <= last <= 6:
                    raise ValueError("INP 约束自由度超出 1 至 6。")
                labels = (
                    {int(region)} if region.isascii() and region.isdecimal() else sets.get(region)
                )
                if not labels:
                    raise ValueError(f"INP 约束区域 {region} 缺少节点。")
                for label in labels:
                    supports.setdefault(label, set()).update(range(first - 1, min(last, 3)))
    supports = {label: axes for label, axes in supports.items() if axes}
    if not supports:
        raise ValueError("INP 输入缺少平动支承约束。")
    return supports


_OUTPUT_CARDS = frozenset(
    {
        "*NODE FILE",
        "*EL FILE",
        "*EL PRINT",
        "*OUTPUT",
        "*NODE OUTPUT",
        "*ELEMENT OUTPUT",
        "*ENERGY OUTPUT",
    }
)


def case_step_cload_rows(section: list[InpCard], step: LoadStepSpec, backend: str) -> list[str]:
    # 每步只接受一个重置载荷卡；拒绝跨步、步外和额外载荷定义。
    if backend not in ("calculix", "abaqus"):
        raise ValueError(f"不支持的静力输入后端：{backend}")
    abaqus = backend == "abaqus"
    if not abaqus and step.increments != 1:
        raise ValueError(f"CalculiX 的单增量输入与分析步 {step.step_id} 声明的增量数不一致。")
    options = (
        (f"NAME={step.step_id.upper()}", f"INC={step.increments}", "AMPLITUDE=RAMP")
        if abaqus
        else ()
    )
    timing = ("DIRECT",) if abaqus else ()
    if (
        len(section) < 4
        or section[0] != ("*STEP", options, [])
        or section[1][:2] != ("*STATIC", timing)
        or section[2][:2] != ("*CLOAD", ("OP=NEW",))
        or section[-1] != ("*END STEP", (), [])
        or any(card[0] not in _OUTPUT_CARDS for card in section[3:-1])
    ):
        raise ValueError(f"分析步 {step.step_id} 的静力或载荷卡片不符合参考契约。")
    rows = section[1][2]
    times = tuple(map(float, rows[0].split(","))) if len(rows) == 1 else ()
    expected = (step.duration / step.increments, step.duration) if abaqus else (step.duration,) * 4
    if len(times) != len(expected) or not all(
        math.isclose(value, target, rel_tol=1e-11)
        for value, target in zip(times, expected, strict=True)
    ):
        raise ValueError(f"分析步 {step.step_id} 的输入时长或增量与案例不一致。")
    return section[2][2]


def nodal_cload_components(rows: list[str]) -> dict[int, tuple[float, float, float]]:
    """按节点和自由度读取平动集中力，拒绝重复或非有限分量。"""
    components: dict[int, list[float]] = {}
    seen: set[tuple[int, int]] = set()
    for row in rows:
        label, dof, magnitude = row.split(",")
        node, axis, value = int(label), int(dof), float(magnitude)
        if not (node > 0 and 1 <= axis <= 3 and math.isfinite(value)) or (node, axis) in seen:
            raise ValueError("节点载荷标签、方向或数值无效。")
        seen.add((node, axis))
        components.setdefault(node, [0.0, 0.0, 0.0])[axis - 1] = value
    return {node: (values[0], values[1], values[2]) for node, values in components.items()}


def case_cload_steps(
    cards: list[InpCard], steps: list[LoadStepSpec], backend: str
) -> list[dict[int, tuple[float, float, float]]]:
    """按案例的顺序核对实际编译的静力步，并返回各步结束时的节点载荷。"""
    starts = [index for index, card in enumerate(cards) if card[0] == "*STEP"]
    if not starts or len(starts) != len(steps):
        raise ValueError("求解输入的载荷步数与案例不一致。")
    if any(
        name in {"*CLOAD", "*DLOAD", "*DSLOAD", "*STATIC", "*END STEP"}
        for name, _, _ in cards[: starts[0]]
    ):
        raise ValueError("首个分析步之前存在载荷或分析卡片。")
    return [
        nodal_cload_components(case_step_cload_rows(cards[start:end], step, backend))
        for step, start, end in zip(
            sorted(steps, key=lambda item: item.sequence),
            starts,
            [*starts[1:], len(cards)],
            strict=True,
        )
    ]
