"""矩形实体的结构化六面体网格。"""

from __future__ import annotations

import math
from bisect import bisect_left
from dataclasses import dataclass, replace
from itertools import pairwise

from mechagent.core.models.geometry import STRUCTURED_HEXAHEDRA, ElementType
from mechagent.core.models.params import STRUCTURED_LAYOUT_FIELDS as STRUCTURED_LAYOUT_FIELDS
from mechagent.core.models.params import (
    ModelParams,
    StructuredRootRefinement,
    StructuredSectionDivisions,
    StructuredSectionEdgeRefinement,
)
from mechagent.core.regions import axial_end_tolerance

Nodes = dict[int, tuple[float, float, float]]
Hex = tuple[int, int, int, int, int, int, int, int]
MAX_STRUCTURED_HEX_NODES = 100_000
StructuredLayout = dict[str, dict[str, float | int]]


class StructuredHexNodeLimit(ValueError):
    """划分超过可分配节点数。"""


@dataclass(frozen=True)
class StructuredHexPlan:
    """在分配坐标和连接之前确定划分数及固定端过渡。"""

    dimensions: tuple[float, float, float]
    base_divisions: tuple[int, int, int]
    refinement: StructuredRootRefinement | None = None
    root_cells: int = 0
    levels: int = 0
    section_divisions: StructuredSectionDivisions | None = None
    section_edge_refinement: StructuredSectionEdgeRefinement | None = None

    @property
    def section_layers(self) -> tuple[int, int]:
        edge = self.section_edge_refinement
        return (edge.y_layers, edge.z_layers) if edge is not None else (0, 0)

    @property
    def section_offsets(self) -> tuple[int, int]:
        edge = self.section_edge_refinement
        return (edge.y_offset, edge.z_offset) if edge is not None else (0, 0)

    @property
    def divisions(self) -> tuple[int, int, int]:
        nx, ny, nz = self.base_divisions
        if self.refinement is not None:
            # 固定端的完整基准层等分，紧邻的一层容纳过渡，其余断点保留。
            nx += self.root_cells * ((1 << self.levels) - 1) + self.levels - 1
        ey, ez = self.section_layers
        return nx, ny + 2 * ey, nz + 2 * ez

    @property
    def node_count(self) -> int:
        return math.prod(n + 1 for n in self.divisions)

    @property
    def element_count(self) -> int:
        return math.prod(self.divisions)

    def refinement_metadata(self) -> dict[str, float | int] | None:
        if self.refinement is None:
            return None
        length = self.dimensions[0]
        base_nx = self.base_divisions[0]
        splits = 1 << self.levels
        return {
            "requested_size_mm": self.refinement.size,
            "requested_depth_mm": self.refinement.depth,
            "refined_depth_mm": _coordinate(length, self.root_cells, base_nx),
            "refined_layer_size_mm": length / base_nx / splits,
            "refined_layer_count": self.root_cells * splits,
            "transition_end_mm": _coordinate(length, self.root_cells + 1, base_nx),
            "transition_layer_count": self.levels,
            "base_axial_layers": base_nx,
            "axial_layers": self.divisions[0],
        }

    def layout_metadata(self) -> StructuredLayout:
        """返回案例显式设置的划分及实际采用的布局。"""

        layout: StructuredLayout = {}
        if self.section_divisions is not None or self.section_edge_refinement is not None:
            _, ny, nz = self.divisions
            layout["section_divisions"] = {"y": ny, "z": nz}
        if self.section_edge_refinement is not None:
            ey, ez = self.section_layers
            _, width, height = self.dimensions
            _, ny_base, nz_base = self.base_divisions
            layout["section_edge_refinement"] = {
                **self.section_edge_refinement.model_dump(),
                "min_y_layer_size_mm": width / ny_base / (2 if ey else 1),
                "min_z_layer_size_mm": height / nz_base / (2 if ez else 1),
            }
        refinement = self.refinement_metadata()
        if refinement is not None:
            layout["root_refinement"] = refinement
        return layout

    def axis_breakpoints(self) -> tuple[list[float], list[float], list[float]]:
        """同一组断点用于编号、边界绑定和单元连接。"""

        length, width, height = self.dimensions
        nx, ny, nz = self.base_divisions
        ey, ez = self.section_layers
        oy, oz = self.section_offsets
        y = _section_breakpoints(width, ny, ey, oy)
        z = _section_breakpoints(height, nz, ez, oz)
        if self.refinement is None:
            return [_coordinate(length, i, nx) for i in range(nx + 1)], y, z
        splits = 1 << self.levels
        x = [_coordinate(length, i / splits, nx) for i in range(self.root_cells * splits + 1)]
        # 过渡层的细分倍数依次为 2、2、4、8…，总宽度恰为一个完整基准层。
        offset = 0
        for level in range(self.levels):
            offset += 1 << max(1, level)
            x.append(_coordinate(length, self.root_cells + offset / splits, nx))
        x.extend(_coordinate(length, i, nx) for i in range(self.root_cells + 2, nx + 1))
        return x, y, z

    def min_edge_ratio(self) -> float:
        """按正交断点求所有单元的最小短边与长边之比。"""

        widths = [tuple(b - a for a, b in pairwise(axis)) for axis in self.axis_breakpoints()]
        shortest, longest = [min(row) for row in widths], [max(row) for row in widths]
        # 任意两轴层厚可在同一单元相交；同轴不同层不能组成一对边。
        return min(a / b for i, a in enumerate(shortest) for j, b in enumerate(longest) if i != j)

    def build(self) -> tuple[Nodes, list[Hex]]:
        """按 X、Y、Z 方向依次编号节点与八节点六面体单元。"""

        x, y, z = self.axis_breakpoints()
        nx, ny, nz = self.divisions

        def node_id(i: int, j: int, k: int) -> int:
            return k * (ny + 1) * (nx + 1) + j * (nx + 1) + i + 1

        nodes = {
            node_id(i, j, k): (x_value, y_value, z_value)
            for k, z_value in enumerate(z)
            for j, y_value in enumerate(y)
            for i, x_value in enumerate(x)
        }
        hexes = [
            (
                node_id(i, j, k),
                node_id(i + 1, j, k),
                node_id(i + 1, j + 1, k),
                node_id(i, j + 1, k),
                node_id(i, j, k + 1),
                node_id(i + 1, j, k + 1),
                node_id(i + 1, j + 1, k + 1),
                node_id(i, j + 1, k + 1),
            )
            for k in range(nz)
            for j in range(ny)
            for i in range(nx)
        ]
        return nodes, hexes


def _coordinate(dimension: float, index: float, divisions: int) -> float:
    product = dimension * index
    return product / divisions if math.isfinite(product) else dimension * (index / divisions)


def _section_breakpoints(span: float, divisions: int, layers: int, offset: int) -> list[float]:
    # 仅在两侧选定的基准层插入中点，保留所有原断点。
    edges = [0.0]
    end = offset + layers
    for i in range(divisions):
        if offset <= i < end or divisions - end <= i < divisions - offset:
            edges.append(_coordinate(span, i + 0.5, divisions))
        edges.append(_coordinate(span, i + 1, divisions))
    return edges


def _base_divisions(
    length: float,
    width: float,
    height: float,
    seed_size: float,
    section: StructuredSectionDivisions | None = None,
) -> tuple[int, int, int]:
    if not math.isfinite(seed_size) or seed_size <= 0:
        raise ValueError("实体网格种子尺寸必须是有限正数。")
    if any(not math.isfinite(value) or value <= 0 for value in (length, width, height)):
        raise ValueError("实体尺寸必须是有限正数。")

    def count(dimension: float) -> int:
        ratio = dimension / seed_size
        if not math.isfinite(ratio) or ratio <= 0:
            raise ValueError("实体尺寸与网格种子尺寸之比必须是有限正数。")
        return max(1, round(ratio))

    nx = count(length)
    return (nx, section.y, section.z) if section is not None else (nx, count(width), count(height))


def plan_structured_hex(
    length: float,
    width: float,
    height: float,
    seed_size: float,
    *,
    root_refinement: StructuredRootRefinement | None = None,
    section_divisions: StructuredSectionDivisions | None = None,
    section_edge_refinement: StructuredSectionEdgeRefinement | None = None,
    max_nodes: int = MAX_STRUCTURED_HEX_NODES,
) -> StructuredHexPlan:
    """统一预检、网格器和编译器的断点及数量约束。"""

    dimensions = (length, width, height)
    base = _base_divisions(*dimensions, seed_size, section_divisions)
    plan = StructuredHexPlan(
        dimensions,
        base,
        section_divisions=section_divisions,
        section_edge_refinement=section_edge_refinement,
    )
    for axis, span, count, layers, offset in zip(
        ("Y", "Z"), dimensions[1:], base[1:], plan.section_layers, plan.section_offsets, strict=True
    ):
        if 2 * (offset + layers) > count:
            raise ValueError(f"{axis} 向截面两侧的加密层不得重叠。")
        if layers and span / count / 2 <= axial_end_tolerance(span):
            raise ValueError(f"{axis} 向截面加密层厚必须大于坐标分辨公差。")
    _check_node_limit(plan, max_nodes)
    if root_refinement is None:
        return plan

    nx = base[0]
    base_size = length / nx
    if root_refinement.size >= base_size:
        raise ValueError("mesh.root_refinement.size 必须小于基准 X 向层厚。")
    # 深度落在层内时覆盖整层，避免截断产生窄单元；至少留一层容纳过渡。
    root_cells = (
        bisect_left(range(1, nx), root_refinement.depth, key=lambda i: _coordinate(length, i, nx))
        + 1
    )
    if root_cells >= nx:
        raise ValueError("mesh.root_refinement.depth 必须留出至少一层基准网格用于过渡。")
    levels = 0
    layer_size = base_size
    while layer_size > root_refinement.size:
        layer_size /= 2.0
        levels += 1
    plan = replace(plan, refinement=root_refinement, root_cells=root_cells, levels=levels)
    _check_node_limit(plan, max_nodes)
    # 反力与位移共用端面识别公差，固定端的相邻层不得落入端面。
    if layer_size <= axial_end_tolerance(length):
        raise ValueError("固定端加密层厚必须大于轴向端面识别公差。")
    return plan


def plan_structured_model(
    model: ModelParams, *, seed_size: float | None = None, max_nodes: int = MAX_STRUCTURED_HEX_NODES
) -> StructuredHexPlan:
    """从已换算到 mm 的矩形实体模型读取全部划分参数。"""

    dimensions = model.geometry.dimensions
    return plan_structured_hex(
        dimensions["length"],
        dimensions["width"],
        dimensions["height"],
        model.mesh.seed_size if seed_size is None else seed_size,
        root_refinement=model.mesh.root_refinement,
        section_divisions=model.mesh.section_divisions,
        section_edge_refinement=model.mesh.section_edge_refinement,
        max_nodes=max_nodes,
    )


def _check_node_limit(plan: StructuredHexPlan, limit: int) -> None:
    if plan.node_count > limit:
        raise StructuredHexNodeLimit(f"六面体网格需要 {plan.node_count} 个节点，上限为 {limit}。")


def build_structured_hex(
    length: float, width: float, height: float, seed_size: float
) -> tuple[Nodes, list[Hex]]:
    """生成均匀划分的矩形实体网格。"""

    return plan_structured_hex(length, width, height, seed_size).build()


def structured_hex_inp_lines(
    nodes: Nodes, hexes: list[Hex], *, element_type: ElementType = ElementType.C3D8R
) -> list[str]:
    """按所选单元类型生成两个求解器共用的节点、连接与 EALL 单元集。"""

    if element_type not in STRUCTURED_HEXAHEDRA:
        raise ValueError("规则六面体网格使用 C3D8 或 C3D8R 单元。")
    lines = ["*NODE"]
    for node_id, point in sorted(nodes.items()):
        x, y, z = point
        lines.append(f"{node_id}, {x:.12g}, {y:.12g}, {z:.12g}")
    lines.append(f"*ELEMENT, TYPE={element_type.value}, ELSET=EALL")
    for element_id, element_nodes in enumerate(hexes, start=1):
        lines.append(f"{element_id}, {', '.join(str(node) for node in element_nodes)}")
    return lines
