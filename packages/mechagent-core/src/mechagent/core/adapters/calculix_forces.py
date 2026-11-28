"""从 CalculiX 静力 INP 与原生结果恢复节点外力和支撑反力。"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mechagent.core.adapters.static_inp import InpCard, fixed_translation_axes, iter_inp_cards
from mechagent.core.cad_mesh import native_node_matches

Vec3 = tuple[float, float, float]
ElementBlock = tuple[str, list[tuple[int, tuple[int, ...]]]]

# 仅接收平台生成的直梁、平面壳和实体。外部输入可能含分布载荷、变换或方程。
_HEADINGS = {"MechAgent static beam", "MechAgent static plate", "MechAgent static solid"}
_CARDS = {
    "*HEADING",
    "*NODE",
    "*ELEMENT",
    "*NSET",
    "*ELSET",
    "*MATERIAL",
    "*ELASTIC",
    "*BEAM SECTION",
    "*SHELL SECTION",
    "*SOLID SECTION",
    "*BOUNDARY",
    "*STEP",
    "*STATIC",
    "*CLOAD",
    "*NODE FILE",
    "*EL FILE",
    "*EL PRINT",
    "*END STEP",
}
_EXPANSION_RECORD = re.compile(
    r'^\s*ELEMENT\s+(\d+) with label "(\w+)[^"\n]*" and with nodes:\s*\n'
    r'([^\n]+)\n\s*is expanded into a "(\w+)[^"\n]*" element with topology:\s*\n([^\n]+)',
    re.M,
)
# .12d 按原单元局部编号列出展开后的节点；两列表示壳中面两侧的节点。
_EXPANSION_SLOTS = {
    "B31": ("C3D8I", ((0, 3, 4, 7), (1, 2, 5, 6))),
    "S3": ("C3D6", ((0, 3), (1, 4), (2, 5))),
    "S4": ("C3D8I", ((0, 4), (1, 5), (2, 6), (3, 7))),
}


@dataclass(frozen=True)
class _LoadStep:
    """输入文件中一个静力步的累计结束时间和目标节点力。"""

    end_time: float
    loads: dict[int, Vec3]


def _load_steps(cards: list[InpCard]) -> list[_LoadStep]:
    """每个分析步须定义静力时长和一组完全替换的平动节点载荷。"""

    result: list[_LoadStep] = []
    running = False
    end_time = 0.0
    duration: float | None = None
    loads: dict[int, Vec3] | None = None
    for name, options, rows in cards:
        if name == "*STEP" and not options and not running:
            running, duration, loads = True, None, None
        elif name == "*STATIC" and running and not options and duration is None:
            if len(rows) > 1:
                raise ValueError("CalculiX 静力步含有不支持的时间定义。")
            values = rows[0].split(",") if rows else []
            duration = float(values[1]) if len(values) >= 2 and values[1].strip() else 1.0
            if not math.isfinite(duration) or duration <= 0.0:
                raise ValueError("CalculiX 静力步时长必须是正有限数。")
        elif name == "*CLOAD" and running and options == ("OP=NEW",) and loads is None:
            components: dict[int, list[float]] = {}
            seen: set[tuple[int, int]] = set()
            for row in rows:
                label, dof, magnitude = row.split(",")
                node, axis, value = int(label), int(dof), float(magnitude)
                if (
                    not (node > 0 and 1 <= axis <= 3 and math.isfinite(value))
                    or (node, axis) in seen
                ):
                    raise ValueError("CalculiX 节点载荷标签、方向或数值无效。")
                seen.add((node, axis))
                components.setdefault(node, [0.0, 0.0, 0.0])[axis - 1] = value
            loads = {node: (values[0], values[1], values[2]) for node, values in components.items()}
        elif name == "*END STEP" and running and duration is not None and loads is not None:
            # 空的 OP=NEW 卡片表示清除前一步载荷，与省略载荷卡片不同。
            end_time += duration
            result.append(_LoadStep(end_time, loads))
            running = False
        elif name in {"*STEP", "*STATIC", "*CLOAD", "*END STEP"}:
            raise ValueError("CalculiX 输入缺少可恢复的静力分析步或 OP=NEW 节点载荷。")
    if not result or running:
        raise ValueError("CalculiX 静力分析步未完整定义。")
    return result


def read_cload_steps(path: Path) -> list[dict[int, Vec3]]:
    """读取平台静力 INP 中各分析步的节点集中力，供独立原生证据核对。"""

    cards = list(iter_inp_cards(path.read_text(encoding="utf-8").splitlines()))
    return parse_cload_steps(cards)


def parse_cload_steps(cards: list[InpCard]) -> list[dict[int, Vec3]]:
    """从已读取的静力卡片提取各步实际写入的集中力。"""

    return [step.loads for step in _load_steps(cards)]


def _expansion_nodes(path: Path, element_blocks: list[ElementBlock]) -> dict[int, tuple[int, ...]]:
    """依据 .12d 恢复原节点和展开节点的一对多关系。"""

    elements = {label: (kind, nodes) for kind, rows in element_blocks for label, nodes in rows}
    by_node: dict[int, set[int]] = {}
    found: set[int] = set()
    for match in _EXPANSION_RECORD.finditer(path.read_text(encoding="utf-8")):
        label_text, kind, original, native_kind, expanded = match.groups()
        label = int(label_text)
        expected = elements.get(label)
        nodes = tuple(map(int, original.split()))
        native = tuple(map(int, expanded.split()))
        shape = _EXPANSION_SLOTS.get(kind)
        if label in found or expected != (kind, nodes) or shape is None or native_kind != shape[0]:
            raise ValueError("CalculiX .12d 展开记录与 INP 单元连接不一致。")
        found.add(label)
        slots = shape[1]
        if len(nodes) != len(slots) or len(native) <= max(
            index for slot in slots for index in slot
        ):
            raise ValueError("CalculiX .12d 展开节点缺失。")
        for node, indices in zip(nodes, slots, strict=True):
            by_node.setdefault(node, set()).update(native[index] for index in indices)
    if found != elements.keys():
        raise ValueError("CalculiX .12d 没有覆盖全部输入单元。")
    return {label: tuple(sorted(values)) for label, values in by_node.items()}


def _node_binding(
    mesh_nodes: dict[int, Vec3],
    native_nodes: dict[int, Vec3],
    element_blocks: list[ElementBlock],
    expansion_path: Path | None,
) -> dict[int, tuple[str, ...]]:
    """核对 FRD 节点覆盖和位置；梁、壳使用真实展开编号。"""

    kinds = {kind for kind, _ in element_blocks}
    expanded = bool(kinds & _EXPANSION_SLOTS.keys())
    if expanded:
        if not kinds <= _EXPANSION_SLOTS.keys() or expansion_path is None:
            raise ValueError("CalculiX 梁或壳的反力缺少可用的 .12d 展开拓扑。")
        binding = _expansion_nodes(expansion_path, element_blocks)
    else:
        binding = {node: (node,) for node in mesh_nodes}
    expected_group_size = 4 if kinds == {"B31"} else 2 if expanded else 1
    targets = [target for group in binding.values() for target in group]
    if (
        not mesh_nodes
        or binding.keys() != mesh_nodes.keys()
        or set(targets) != native_nodes.keys()
        or len(set(targets)) != len(targets)
        or any(len(group) != expected_group_size for group in binding.values())
    ):
        raise ValueError("CalculiX FRD 节点不能完整对应求解 INP 网格。")
    for node, group in binding.items():
        centroid = tuple(
            math.fsum(native_nodes[label][axis] for label in group) / len(group)
            for axis in range(3)
        )
        if not native_node_matches(mesh_nodes[node], (centroid[0], centroid[1], centroid[2])):
            raise ValueError(f"CalculiX 节点 {node} 的展开中心与 INP 坐标不一致。")
    return {label: tuple(map(str, group)) for label, group in binding.items()}


def _reaction_field(
    raw: dict[str, Any],
    binding: dict[int, tuple[str, ...]],
    supports: dict[int, set[int]],
    applied: dict[int, Vec3],
) -> dict[str, Any]:
    """分离外力和反力，并且只在输入约束方向上求支撑合力。"""

    values = raw["values"]
    if values.keys() != {label for group in binding.values() for label in group}:
        raise ValueError("CalculiX FORC 未覆盖全部 FRD 节点。")
    if not (applied.keys() | supports.keys()) <= binding.keys():
        raise ValueError("CalculiX 节点载荷或支承标签不在输入网格中。")
    zero = (0.0, 0.0, 0.0)
    reactions = {}
    for node, group in binding.items():
        force = applied.get(node, zero)
        for label in group:
            reactions[label] = [values[label][axis] - force[axis] / len(group) for axis in range(3)]
    return {
        "location": "node",
        "unit": "N",
        "components": ["rf1", "rf2", "rf3"],
        "source": "FORC - generated CLOAD",
        "values": reactions,
        "balance_basis": {
            "applied_resultant": [
                math.fsum(force[axis] for force in applied.values()) for axis in range(3)
            ],
            "reaction_resultant": [
                math.fsum(
                    reactions[label][axis]
                    for node, axes in supports.items()
                    if axis in axes
                    for label in binding[node]
                )
                for axis in range(3)
            ],
            "reference_force_n": max(
                math.fsum(abs(force[axis]) for force in applied.values()) for axis in range(3)
            ),
        },
    }


def attach_static_reactions(
    history: list[dict[str, Any]],
    input_lines: list[str],
    mesh_nodes: dict[int, Vec3],
    native_nodes: dict[int, Vec3],
    element_blocks: list[ElementBlock],
    expansion_path: Path | None,
) -> None:
    """仅在原生拓扑、节点外力和结束步载荷都匹配时派生反力。"""

    frames = [frame for frame in history if "external_force" in frame]
    if not frames:
        return
    try:
        cards = list(iter_inp_cards(input_lines))
        if not (
            cards
            and cards[0][0] == "*HEADING"
            and len(cards[0][2]) == 1
            and cards[0][2][0] in _HEADINGS
            and all(name in _CARDS for name, _, _ in cards)
        ):
            raise ValueError("CalculiX 输入不符合平台的静力节点载荷契约。")
        steps = _load_steps(cards)
        supports = fixed_translation_axes(cards)
        binding = _node_binding(mesh_nodes, native_nodes, element_blocks, expansion_path)
    except (OSError, ValueError) as exc:
        for frame in frames:
            frame["external_force"]["reaction_unavailable"] = str(exc)
        return
    for frame in frames:
        raw = frame["external_force"]
        try:
            index = frame["step_index"] - 1
            time = frame.get("total_time")
            if (
                not 0 <= index < len(steps)
                or time is None
                or not math.isclose(time, steps[index].end_time, rel_tol=5.1e-6)
            ):
                raise ValueError("CalculiX 帧缺少对应的分析步结束载荷。")
            frame["reaction_force"] = _reaction_field(raw, binding, supports, steps[index].loads)
        except ValueError as exc:
            raw["reaction_unavailable"] = str(exc)
