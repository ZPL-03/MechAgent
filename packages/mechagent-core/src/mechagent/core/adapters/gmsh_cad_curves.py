"""Gmsh 中平移全等 CAD 边的几何检查和一维网格映射。"""

from __future__ import annotations

import math
from dataclasses import dataclass

import gmsh

from mechagent.core.cad import CADTopologyEntity
from mechagent.core.cad_mesh import Vec3, curve_pair_offset_error
from mechagent.core.mesher import CAD_CURVE_PAIR_TOLERANCE_MM, MeshCurvePairMapping
from mechagent.core.models import CADCurvePairSpec


@dataclass(frozen=True)
class GmshCurvePair:
    """把案例使用的稳定拓扑 ID 解析到同一次 OCC 导入会话。"""

    spec: CADCurvePairSpec
    reference_tag: int
    target_tag: int


def apply_translated_curve_pairs(
    specs: list[CADCurvePairSpec], topology: dict[str, CADTopologyEntity]
) -> list[GmshCurvePair]:
    """在生成一维网格前检查 CAD 边，并将基准边的分段复制到目标边。"""

    pairs = []
    for spec in specs:
        reference = topology.get(spec.reference_topology_id)
        target = topology.get(spec.target_topology_id)
        if reference is None or target is None or reference.dimension != 1 or target.dimension != 1:
            raise ValueError(
                "平移配对需要当前 CAD 拓扑中的两条边："
                f"{spec.reference_topology_id}、{spec.target_topology_id}。"
            )
        pair = GmshCurvePair(spec, reference.native_tag, target.native_tag)
        _verify_translated_geometry(pair)
        pairs.append(pair)
    for pair in pairs:
        dx, dy, dz = pair.spec.translation
        gmsh.model.mesh.setPeriodic(
            1,
            [pair.target_tag],
            [pair.reference_tag],
            [1.0, 0.0, 0.0, dx, 0.0, 1.0, 0.0, dy, 0.0, 0.0, 1.0, dz, 0.0, 0.0, 0.0, 1.0],
        )
    return pairs


def _verify_translated_geometry(pair: GmshCurvePair) -> None:
    """只对可通过线性参数或圆弧角参数复核的开曲线接受平移约束。"""

    tags = (pair.reference_tag, pair.target_tag)
    curves = tuple(gmsh.model.getType(1, tag) for tag in tags)
    if curves[0] != curves[1] or curves[0] not in {"Line", "Circle"}:
        raise ValueError("平移配对仅支持同类型的直线段或开圆弧。")
    end_points = [set(gmsh.model.getBoundary([(1, tag)], oriented=False)) for tag in tags]
    if any(len(points) != 2 for points in end_points) or not end_points[0].isdisjoint(
        end_points[1]
    ):
        raise ValueError("平移配对的边必须开放且端点互不相交。")
    reference, target = (_samples(tag) for tag in tags)
    expected = [
        tuple(value + offset for value, offset in zip(point, pair.spec.translation, strict=True))
        for point in reference
    ]
    if not any(
        all(
            math.dist(a, b) <= CAD_CURVE_PAIR_TOLERANCE_MM
            for a, b in zip(expected, ordered, strict=True)
        )
        for ordered in (target, target[::-1])
    ):
        raise ValueError(
            "CAD 边在声明的平移下不全等："
            f"{pair.spec.reference_topology_id}、{pair.spec.target_topology_id}。"
        )


def _samples(tag: int) -> list[Vec3]:
    """在端点与内点核对线段或圆弧的参数方向和坐标。"""

    lower, upper = gmsh.model.getParametrizationBounds(1, tag)
    a, b = float(lower[0]), float(upper[0])
    if not math.isfinite(a) or not math.isfinite(b) or a >= b:
        raise ValueError("CAD 边缺少有效的参数范围。")
    values = gmsh.model.getValue(1, tag, [a + t * (b - a) for t in (0.0, 0.25, 0.5, 0.75, 1.0)])
    if len(values) != 15 or not all(map(math.isfinite, values)):
        raise ValueError("CAD 边缺少有限的几何采样坐标。")
    return [(float(values[i]), float(values[i + 1]), float(values[i + 2])) for i in range(0, 15, 3)]


def verify_translated_curve_pairs(
    pairs: list[GmshCurvePair], nodes: dict[int, Vec3], *, quadratic: bool = False
) -> list[MeshCurvePairMapping]:
    """核对两条边上的完整线段连接和节点映射。"""

    result = []
    for pair in pairs:
        reference_tag, target_labels, reference_labels, _ = gmsh.model.mesh.getPeriodicNodes(
            1, pair.target_tag, quadratic
        )
        if reference_tag != pair.reference_tag or len(reference_labels) != len(target_labels):
            raise ValueError("Gmsh 未返回与声明一致的 CAD 边配对。")
        node_pairs = sorted(
            (int(a), int(b)) for a, b in zip(reference_labels, target_labels, strict=True)
        )
        offset = curve_pair_offset_error(pair.spec, node_pairs, nodes)
        mapping = MeshCurvePairMapping(
            spec=pair.spec, node_pairs=node_pairs, max_offset_error_mm=offset
        )
        correspondence = dict(node_pairs)
        source_segments = _segments(pair.reference_tag, set(correspondence), quadratic)
        target_segments = _segments(pair.target_tag, set(correspondence.values()), quadratic)
        if {
            _canonical_segment(tuple(correspondence[node] for node in segment))
            for segment in source_segments
        } != target_segments:
            raise ValueError("CAD 边的线段连接与节点配对不一致。")
        result.append(mapping)
    return result


def _canonical_segment(nodes: tuple[int, ...]) -> tuple[int, ...]:
    a, b = sorted(nodes[:2])
    return (a, b, *nodes[2:])


def _segments(tag: int, nodes: set[int], quadratic: bool) -> set[tuple[int, ...]]:
    """端点可交换，二阶节点必须对应同一条线段。"""

    kind, arity = (8, 3) if quadratic else (1, 2)
    types, labels, connectivity = gmsh.model.mesh.getElements(1, tag)
    if len(types) != 1 or int(types[0]) != kind or len(connectivity[0]) != arity * len(labels[0]):
        raise ValueError("配对的 CAD 边缺少与体单元阶次一致的线段。")
    conn = list(map(int, connectivity[0]))
    segments = {_canonical_segment(tuple(conn[i : i + arity])) for i in range(0, len(conn), arity)}
    if (
        len(segments) != len(labels[0])
        or len(segments) * (arity - 1) != len(nodes) - 1
        or set(conn) != nodes
    ):
        raise ValueError("CAD 边配对未覆盖完整的节点和线段。")
    return segments
