"""解析平台生成的求解 INP 卡片与固定平动约束。"""

from __future__ import annotations

from collections.abc import Iterable, Iterator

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
