"""CAD 实体网格的区域映射和线弹性静力边界契约。"""

from __future__ import annotations

import hashlib
import math
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from mechagent.core.cad import CADTopologyEntity, is_multi_solid_cad_metadata
from mechagent.core.mesher import CAD_CURVE_PAIR_TOLERANCE_MM, MeshCurvePairMapping
from mechagent.core.models import (
    AnalysisType,
    BCType,
    CADCurvePairSpec,
    CADPartitionSpec,
    ElementType,
    GeometryType,
    LoadType,
    MaterialSpec,
    MaterialType,
    ModelParams,
)
from mechagent.core.models.case import MIN_EXECUTION_CONFIDENCE, CoordinateSystem
from mechagent.core.models.geometry import CAD_TETRAHEDRA
from mechagent.core.regions import canonical_region_name, normalize_region_name
from mechagent.core.tetrahedral import (
    TETRAHEDRON_EDGES,
    FaceIntegral,
    integrate_quadratic_face,
    quadratic_tetrahedron_volume,
)
from mechagent.core.tetrahedral import (
    Vec3 as Vec3,
)

Facet = tuple[int, ...]
Tetrahedron = tuple[int, ...]
DofKey = tuple[int, int]
FacetUse = tuple[int, int]  # 单元标签、对顶点节点标签
FacetPair = tuple[FacetUse, FacetUse]

CAD_INPUT_MESH_SHA256 = "** MECHAGENT_CAD_MESH_SHA256 "
_RECORD = "** MECHAGENT_CAD_BOUNDARIES "
_DOF = {"ux": 1, "uy": 2, "uz": 3}


class CADSurfaceMesh(BaseModel):
    """一个 CAD 面在体网格外表面的离散表示，面积使用 mm²。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    part_id: str = Field(min_length=1)
    cad_area_mm2: float = Field(gt=0)
    triangles: list[Facet] = Field(min_length=1)


class CADAssemblyMesh(BaseModel):
    """记录各实体的 INP 单元编号及共享 CAD 面的三角片。"""

    model_config = ConfigDict(extra="forbid")

    element_ids_by_part: dict[str, list[int]] = Field(min_length=2)
    interfaces: dict[str, list[Facet]]


class CADMeshBoundaryMap(BaseModel):
    """同一 INP 内绑定源几何、网格内容及区域引用的记录。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1, 2, 3] = 1
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    topology_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    mesh_payload_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    regions: dict[str, list[str]]
    faces: dict[str, CADSurfaceMesh]
    assembly: CADAssemblyMesh | None = None
    translated_curve_pairs: list[MeshCurvePairMapping] | None = None

    @model_validator(mode="after")
    def _assembly_matches_version(self) -> "CADMeshBoundaryMap":
        if self.schema_version < 3 and (self.assembly is not None) != (self.schema_version == 2):
            raise ValueError("CAD 网格映射版本与多实体分区记录不一致。")
        arity = 6 if self.schema_version == 3 else 3
        groups = [face.triangles for face in self.faces.values()]
        if self.assembly is not None:
            groups.extend(self.assembly.interfaces.values())
        if any(len(facet) != arity for triangles in groups for facet in triangles):
            raise ValueError("CAD 网格映射的面片节点数与版本不一致。")
        return self


@dataclass(frozen=True)
class CADStaticBoundaries:
    """求解输入和反力评价共用的离散边界条件。"""

    mesh_lines: list[str]
    mesh_sha256: str
    nodes: dict[int, Vec3]
    constrained: set[DofKey]
    nodal_loads: dict[DofKey, float]
    applied_resultant: Vec3
    reference_force_n: float
    elements: dict[int, Tetrahedron]
    element_type: ElementType
    assembly: CADAssemblyMesh | None
    materials_by_part: dict[str, MaterialSpec]
    element_parts: dict[int, str]
    surface_faces: dict[str, CADSurfaceMesh]
    unmapped_exterior_nodes: frozenset[int]


def is_cad_solid_model(model: ModelParams) -> bool:
    """检查模型是否请求使用 CAD 源几何。"""

    return model.geometry.type is GeometryType.SOLID and (
        model.metadata.get("geometry_source") == "cad" or "cad_geometry" in model.metadata
    )


def cad_boundary_region_names(model: ModelParams) -> set[str]:
    """返回载荷及约束所需的区域名。"""

    return {canonical_region_name(load.region) for load in model.loads} | {
        canonical_region_name(boundary.region) for boundary in model.bcs
    }


def topology_face_owners(topology: dict[str, CADTopologyEntity]) -> dict[str, list[str]]:
    """按实体的子拓扑确定 CAD 面的零件归属。"""

    owners: defaultdict[str, list[str]] = defaultdict(list)
    for entity in topology.values():
        if entity.dimension == 3:
            for face_id in entity.children:
                owners[face_id].append(entity.stable_id)
    return dict(owners)


def cad_shared_faces(topology: dict[str, CADTopologyEntity]) -> dict[str, tuple[str, str]]:
    """查找同时属于两个实体的 CAD 面；坐标重合的独立面没有共享 ID。"""

    shared: dict[str, tuple[str, str]] = {}
    for face_id, owners in topology_face_owners(topology).items():
        entity = topology.get(face_id)
        if entity is None or entity.dimension != 2 or len(owners) != len(set(owners)):
            raise ValueError(f"CAD 实体的面归属无效: {face_id}")
        if len(owners) > 2:
            raise ValueError(f"CAD 面 {face_id} 归属于两个以上实体。")
        if len(owners) == 2:
            first, second = sorted(owners)
            shared[face_id] = (first, second)
    return shared


def validate_shared_cad_domain(
    source_format: str, parts: set[str], shared_faces: dict[str, tuple[str, str]]
) -> None:
    """共节点域必须由 BREP 中同一拓扑面的两侧邻接构成。"""

    if source_format != "brep":
        raise ValueError("CAD 共节点材料分区需要保留共享拓扑的 BREP 源文件。")
    if len(parts) < 2 or not _connected_parts(parts, shared_faces.values()):
        raise ValueError("CAD 三维实体必须经声明的共享面连成同一求解域。")


def resolve_cad_partition_materials(
    partition: CADPartitionSpec,
    default: MaterialSpec,
    parts: set[str],
    shared_faces: dict[str, tuple[str, str]],
) -> dict[str, MaterialSpec]:
    """在确认与编译两处校验材料覆盖和共享面声明。"""

    materials = partition.materials_by_part(default)
    if set(materials) != parts:
        raise ValueError("CAD 材料分区必须为每个三维实体分配材料，且不得引用其他拓扑。")
    if any(
        material.type is not MaterialType.ISOTROPIC or material.composite is not None
        for material in materials.values()
    ):
        raise ValueError("CAD 材料分区只支持各向同性线弹性材料。")
    if set(partition.shared_face_ids) != shared_faces.keys():
        raise ValueError("CAD 连接声明必须与源几何的全部共享面一致。")
    return materials


def validate_cad_partition(
    model: ModelParams,
    topology: dict[str, CADTopologyEntity],
    shared_faces: dict[str, tuple[str, str]],
) -> dict[str, MaterialSpec]:
    """核对显式材料分区和连接声明，返回每个实体使用的材料。"""

    partition = model.cad_partition
    if partition is None:
        return {}
    cad = model.metadata.get("cad_geometry", {})
    parts = {part_id for part_id, entity in topology.items() if entity.dimension == 3}
    validate_shared_cad_domain(cad.get("source_format", ""), parts, shared_faces)
    validation = cad.get("geometry_validation")
    if (
        not isinstance(validation, dict)
        or validation.get("status") != "passed"
        or validation.get("execution_ready") is not True
    ):
        raise ValueError("CAD 共节点材料分区需要通过几何校验的封闭实体。")
    return resolve_cad_partition_materials(partition, model.material, parts, shared_faces)


def cad_region_topology(
    cad: dict[str, Any],
    case_regions: object,
    topology: dict[str, CADTopologyEntity],
) -> dict[str, list[str]]:
    """解析规范区域名；显式案例绑定覆盖同名候选。"""

    if case_regions is not None and not isinstance(case_regions, dict):
        raise ValueError("CAD 案例区域契约不是对象。")
    result: dict[str, list[str]] = {}
    explicit: set[str] = set()
    owners = topology_face_owners(topology)
    for raw_name, binding in case_regions.items() if isinstance(case_regions, dict) else ():
        if not isinstance(raw_name, str) or not isinstance(binding, dict):
            raise ValueError("CAD 案例区域必须包含名称与绑定对象。")
        name = canonical_region_name(raw_name)
        if not name or name in explicit:
            raise ValueError(f"CAD 案例区域名称为空或别名重复: {raw_name}")
        explicit.add(name)
        if binding.get("kind") != "topology":
            continue
        provenance = binding.get("provenance")
        confidence = provenance.get("confidence") if isinstance(provenance, dict) else None
        if _adequate_confidence(confidence):
            result[name] = _check_topology_ids(name, binding, topology, owners)
    candidates = cad.get("region_candidates", [])
    if not isinstance(candidates, list):
        raise ValueError("CAD 区域候选必须为列表。")
    for binding in candidates:
        if not isinstance(binding, dict) or binding.get("status") != "mapped":
            continue
        if not _adequate_confidence(binding.get("confidence")):
            continue
        raw_name = binding.get("name")
        name = canonical_region_name(raw_name) if isinstance(raw_name, str) else ""
        if name in explicit:
            continue
        if not name or name in result:
            raise ValueError(f"CAD 区域候选名称为空或别名重复: {raw_name}")
        result[name] = _check_topology_ids(name, binding, topology, owners)
    return result


def _adequate_confidence(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and MIN_EXECUTION_CONFIDENCE <= value <= 1.0
    )


def _check_topology_ids(
    name: str,
    binding: dict[str, Any],
    topology: dict[str, CADTopologyEntity],
    owners: dict[str, list[str]],
) -> list[str]:
    ids = binding.get("topology_ids")
    if not isinstance(ids, list) or not ids or any(not isinstance(item, str) for item in ids):
        raise ValueError(f"CAD 区域 {name} 缺少有效拓扑 ID。")
    if len(set(ids)) != len(ids):
        raise ValueError(f"CAD 区域 {name} 的拓扑 ID 重复。")
    missing = sorted(set(ids) - topology.keys())
    if missing:
        raise ValueError(f"CAD 区域 {name} 引用了未知拓扑 ID: {', '.join(missing)}")
    # all_edges 是默认边集合；其余命名区域可绑定一组同维度的面或边。
    dimensions = {topology[item].dimension for item in ids}
    if dimensions not in ({1}, {2}) or (name == "all_edges" and dimensions != {1}):
        raise ValueError(f"CAD 区域 {name} 必须绑定同维度的面或边。")
    parts = binding.get("part_ids", [])
    if not isinstance(parts, list) or any(not isinstance(part, str) for part in parts):
        raise ValueError(f"CAD 区域 {name} 的零件 ID 无效。")
    if dimensions == {2}:
        actual = {part for face_id in ids for part in owners.get(face_id, [])}
        if any(len(owners.get(face_id, ())) != 1 for face_id in ids):
            raise ValueError(f"CAD 区域 {name} 的面没有唯一外部零件归属。")
        if parts and (len(parts) != len(set(parts)) or set(parts) != actual):
            raise ValueError(f"CAD 区域 {name} 的零件归属与拓扑摘要不一致。")
    return sorted(ids)


def region_set_name(name: str) -> str:
    """生成 INP 节点集合名。"""

    value = re.sub(r"[^A-Za-z0-9_]", "_", normalize_region_name(name)).upper()
    if re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", value):
        return value
    return "CAD_" + hashlib.sha256(name.encode("utf-8")).hexdigest().upper()


def _connected_parts(parts: set[str], edges: Iterable[tuple[str, str]]) -> bool:
    adjacent: dict[str, list[str]] = {part: [] for part in parts}
    for first, second in edges:
        adjacent[first].append(second)
        adjacent[second].append(first)
    visited = {min(parts)}
    queue = list(visited)
    while queue:
        new = set(adjacent[queue.pop()]) - visited
        visited.update(new)
        queue.extend(new)
    return visited == parts


def canonical_facet(labels: Facet, midpoints: dict[tuple[int, int], int]) -> Facet:
    """顶点按标签排序，边中节点依次对应 ab、bc、ca。"""

    a, b, c = sorted(labels)
    return (a, b, c, midpoints[a, b], midpoints[b, c], midpoints[a, c]) if midpoints else (a, b, c)


def _tetrahedral_facets(
    nodes: dict[int, Vec3],
    tetrahedra: dict[int, Tetrahedron],
    part_by_element: dict[int, str],
    cross_part: dict[Facet, FacetPair],
) -> dict[Facet, FacetUse]:
    """收集外部面及分区间面片，并检查各实体内的单元连通性。"""

    exterior: dict[Facet, FacetUse] = {}
    interior: set[Facet] = set()
    parents = {label: label for label in tetrahedra}

    def root(label: int) -> int:
        while parents[label] != label:
            parents[label] = parents[parents[label]]
            label = parents[label]
        return label

    midpoints: dict[tuple[int, int], int] = {}
    midpoint_edges: dict[int, tuple[int, int]] = {}
    corner_labels = {node for element in tetrahedra.values() for node in element[:4]}
    for element_id, element in tetrahedra.items():
        if len(element) not in {4, 10} or len(set(element)) != len(element):
            raise ValueError(f"CAD 四面体 {element_id} 的节点数无效或节点重复。")
        labels = tuple(sorted(element[:4]))
        cell_midpoints: dict[tuple[int, int], int] = {}
        if len(element) == 10:
            for (i, j), middle in zip(TETRAHEDRON_EDGES, element[4:], strict=True):
                edge = (min(element[i], element[j]), max(element[i], element[j]))
                if (
                    middle in corner_labels
                    or midpoints.setdefault(edge, middle) != middle
                    or midpoint_edges.setdefault(middle, edge) != edge
                ):
                    raise ValueError(f"CAD 四面体 {element_id} 的边中节点不共形: {edge}")
                cell_midpoints[edge] = middle
            try:
                quadratic_tetrahedron_volume([nodes[label] for label in element])
            except ValueError as exc:
                raise ValueError(f"CAD 四面体 {element_id} 的二次几何无效: {exc}") from exc
        for corners, opposite in zip(combinations(labels, 3), reversed(labels), strict=True):
            triangle = canonical_facet(corners, cell_midpoints)
            if triangle in interior:
                raise ValueError("CAD 网格存在归属于两个以上体单元的面。")
            other = exterior.pop(triangle, None)
            if other is None:
                exterior[triangle] = (element_id, opposite)
                continue
            interior.add(triangle)
            if part_by_element[other[0]] != part_by_element[element_id]:
                cross_part[triangle] = (other, (element_id, opposite))
            else:
                parents[root(element_id)] = root(other[0])
    if len({root(label) for label in tetrahedra}) != len(set(part_by_element.values())):
        raise ValueError("CAD 体网格的同一实体内存在不经面连接的单元组。")
    return exterior


def cad_mesh_exterior(
    nodes: dict[int, Vec3],
    tetrahedra: dict[int, Tetrahedron],
    topology: dict[str, CADTopologyEntity],
    assembly: CADAssemblyMesh | None,
    shared_faces: dict[str, tuple[str, str]],
) -> tuple[dict[Facet, FacetUse], dict[int, str]]:
    """核对网格分区和共享面，返回外部面片与单元的实体归属。"""

    parts = {part_id: entity for part_id, entity in topology.items() if entity.dimension == 3}
    if assembly is None:
        single_part_labels = dict.fromkeys(tetrahedra, next(iter(parts)))
        return _tetrahedral_facets(nodes, tetrahedra, single_part_labels, {}), single_part_labels
    if assembly.element_ids_by_part.keys() != parts.keys():
        raise ValueError("CAD 网格实体分区与拓扑摘要不一致。")
    part_by_element: dict[int, str] = {}
    parts_by_node: defaultdict[int, set[str]] = defaultdict(set)
    for part, labels in assembly.element_ids_by_part.items():
        if not labels:
            raise ValueError(f"CAD 实体 {part} 的单元分区为空。")
        for label in labels:
            if label not in tetrahedra or label in part_by_element:
                raise ValueError(f"CAD 网格单元 {label} 缺失或重复分配至材料分区。")
            part_by_element[label] = part
            for node in tetrahedra[label]:
                if not _inside_bbox(nodes[node], parts[part]):
                    raise ValueError(f"CAD 实体 {part} 的网格节点 {node} 超出实体包围盒。")
                parts_by_node[node].add(part)
    if part_by_element.keys() != tetrahedra.keys():
        raise ValueError("CAD 网格存在未分配至材料分区的单元。")
    if assembly.interfaces.keys() != shared_faces.keys():
        raise ValueError("CAD 网格界面记录与源几何的共享面不一致。")

    cross_part: dict[Facet, FacetPair] = {}
    exterior = _tetrahedral_facets(nodes, tetrahedra, part_by_element, cross_part)
    edges_by_node: defaultdict[int, set[tuple[str, str]]] = defaultdict(set)
    for face_id, triangles in assembly.interfaces.items():
        if not triangles:
            raise ValueError(f"CAD 共享面 {face_id} 缺少网格面片。")
        owners = shared_faces[face_id]
        for triangle in triangles:
            adjacent = cross_part.pop(triangle, None)
            if adjacent is None or {part_by_element[item[0]] for item in adjacent} != set(owners):
                raise ValueError(f"CAD 共享面 {face_id} 的面片归属或两侧邻接无效: {triangle}")
            first, second = (_outward_area(nodes, triangle, item[1]) for item in adjacent)
            if first != tuple(-component for component in second):
                raise ValueError(f"CAD 共享面 {face_id} 的相邻四面体位于同侧: {triangle}")
            for node in triangle:
                if not _inside_bbox(nodes[node], topology[face_id]):
                    raise ValueError(f"CAD 共享面 {face_id} 的网格节点 {node} 超出面包围盒。")
                edges_by_node[node].add(owners)
    if cross_part:
        raise ValueError("CAD 网格存在未归属于共享 CAD 面的跨实体面片。")
    # 只在边或顶点相交的实体不能借同一个节点形成未声明的约束。
    for node, owners_at_node in parts_by_node.items():
        if len(owners_at_node) > 1 and not _connected_parts(owners_at_node, edges_by_node[node]):
            raise ValueError(f"CAD 网格节点 {node} 存在未声明的跨实体连接。")
    return exterior, part_by_element


def _inside_bbox(point: Vec3, entity: CADTopologyEntity) -> bool:
    return all(
        low - 1.0e-7 - abs(low) * 1.0e-11 <= coord <= high + 1.0e-7 + abs(high) * 1.0e-11
        for low, coord, high in zip(entity.bbox_min, point, entity.bbox_max, strict=True)
    )


def _triangle_area_vector(nodes: dict[int, Vec3], triangle: Facet) -> Vec3:
    a, b, c = (nodes[node] for node in triangle[:3])
    u, v, w = (b[i] - a[i] for i in range(3))
    x, y, z = (c[i] - a[i] for i in range(3))
    area = (0.5 * (v * z - w * y), 0.5 * (w * x - u * z), 0.5 * (u * y - v * x))
    if not math.isfinite(math.hypot(*area)) or not any(area):
        raise ValueError(f"CAD 网格面片面积无效: {triangle}")
    return area


def mesh_facet_area(nodes: dict[int, Vec3], triangle: Facet) -> float:
    """用实际求解面片的几何计算面积。"""

    if len(triangle) == 6:
        return integrate_quadratic_face([nodes[node] for node in triangle], 1.0).area
    return math.hypot(*_triangle_area_vector(nodes, triangle))


def _outward_area(nodes: dict[int, Vec3], triangle: Facet, opposite: int) -> Vec3:
    # 面片节点按 ID 排序，无固定绕向；对顶点位于材料内部。
    x, y, z = _triangle_area_vector(nodes, triangle)
    sign = _outward_sign(nodes, triangle, opposite, (x, y, z))
    return (sign * x, sign * y, sign * z)


def _outward_sign(nodes: dict[int, Vec3], triangle: Facet, opposite: int, area: Vec3) -> float:
    direction = (
        inside - face for inside, face in zip(nodes[opposite], nodes[triangle[0]], strict=True)
    )
    orientation = math.fsum(a * b for a, b in zip(area, direction, strict=True))
    if not math.isfinite(orientation) or orientation == 0.0:
        raise ValueError(f"CAD 网格面片的所属四面体无有效体积: {triangle}")
    return -1.0 if orientation > 0.0 else 1.0


def _facet_integral(nodes: dict[int, Vec3], triangle: Facet, opposite: int) -> FaceIntegral:
    if len(triangle) == 6:
        sign = _outward_sign(nodes, triangle, opposite, _triangle_area_vector(nodes, triangle))
        return integrate_quadratic_face([nodes[node] for node in triangle], sign)
    x, y, z = _outward_area(nodes, triangle, opposite)
    area = math.hypot(x, y, z)
    return FaceIntegral(area, (area / 3.0,) * 3, ((x / 3.0, y / 3.0, z / 3.0),) * 3)


def curve_pair_offset_error(
    spec: CADCurvePairSpec, node_pairs: list[tuple[int, int]], nodes: dict[int, Vec3]
) -> float:
    """用节点坐标复核目标边与基准边的平移距离。"""

    if not node_pairs or any(ref not in nodes or dst not in nodes for ref, dst in node_pairs):
        raise ValueError("CAD 边配对缺少有效网格节点。")
    offset = max(
        math.dist(
            tuple(value + shift for value, shift in zip(nodes[ref], spec.translation, strict=True)),
            nodes[dst],
        )
        for ref, dst in node_pairs
    )
    if not math.isfinite(offset) or offset > CAD_CURVE_PAIR_TOLERANCE_MM:
        raise ValueError(f"CAD 边配对的节点平移偏差 {offset:.6g} mm 超出容差。")
    return offset


def _check_curve_pair_binding(
    declared: list[CADCurvePairSpec],
    mapped: list[MeshCurvePairMapping],
    nodes: dict[int, Vec3],
    topology: dict[str, CADTopologyEntity],
) -> None:
    # 求解器以文件中的节点坐标复核边配对误差。
    if [item.spec for item in mapped] != declared:
        raise ValueError("CAD 网格的边配对与案例声明不一致。")
    for item in mapped:
        curve_pair_offset_error(item.spec, item.node_pairs, nodes)
        for side, curve_id in enumerate(
            (item.spec.reference_topology_id, item.spec.target_topology_id)
        ):
            entity = topology.get(curve_id)
            if entity is None or entity.dimension != 1:
                raise ValueError(f"CAD 网格缺少配对边 {curve_id}。")
            if any(not _inside_bbox(nodes[pair[side]], entity) for pair in item.node_pairs):
                raise ValueError(f"CAD 边 {curve_id} 的配对节点超出拓扑边界。")


def encode_boundary_map(
    lines: list[str],
    *,
    source_sha256: str,
    topology_digest: str,
    regions: dict[str, list[str]],
    faces: dict[str, CADSurfaceMesh],
    assembly: CADAssemblyMesh | None = None,
    translated_curve_pairs: list[MeshCurvePairMapping] | None = None,
    element_type: ElementType = ElementType.C3D4,
) -> list[str]:
    """在 INP 注释中保存映射，随网格文件一起归档和校验。"""

    record = CADMeshBoundaryMap(
        schema_version=3 if element_type is ElementType.C3D10 else 2 if assembly is not None else 1,
        assembly=assembly,
        translated_curve_pairs=translated_curve_pairs or None,
        source_sha256=source_sha256,
        topology_digest=topology_digest,
        mesh_payload_sha256=_mesh_payload_hash(lines),
        regions=regions,
        faces=faces,
    ).model_dump_json(exclude_none=True)
    return [*(_RECORD + record[i : i + 180] for i in range(0, len(record), 180)), *lines]


def cad_input_mesh_digest(path: Path | None) -> str | None:
    """读取求解输入引用的 CAD 网格摘要。"""

    if path is None or not path.is_file():
        return None
    with path.open("rb") as stream:
        if stream.readline(128).strip() != b"*HEADING":
            return None
        stream.readline(128)  # 标题行
        marker = stream.readline(128).strip().decode("ascii", errors="replace")
    if marker.startswith(CAD_INPUT_MESH_SHA256):
        digest = marker[len(CAD_INPUT_MESH_SHA256) :]
        if re.fullmatch(r"[0-9a-f]{64}", digest):
            return digest
    return None


def native_node_matches(mesh_point: Vec3, output_point: Vec3) -> bool:
    """比较未展开的节点坐标，容许 FRD 六位有效数字的舍入。"""

    return all(
        math.isclose(origin, output, rel_tol=5.1e-6, abs_tol=1.0e-8)
        for origin, output in zip(mesh_point, output_point, strict=True)
    )


def _mesh_payload_hash(lines: list[str]) -> str:
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def prepare_cad_static(model: ModelParams) -> CADStaticBoundaries:
    """核对案例与网格，编译外部面约束、定向载荷和面法向压力。"""

    if is_multi_solid_cad_metadata(model.metadata) and model.cad_partition is None:
        raise ValueError("CAD 多实体模型缺少材料分区与共节点连接或接触契约。")
    if (
        model.geometry.type is not GeometryType.SOLID
        or model.mesh.element_type not in CAD_TETRAHEDRA
        or model.analysis.type is not AnalysisType.STATIC
        or model.analysis.nlgeom
    ):
        raise ValueError("CAD 实体求解需要 C3D4 或 C3D10 线弹性静力直接网格。")
    if model.mesh_file is None or not model.mesh_file.is_file():
        raise ValueError("CAD 实体求解缺少直接网格文件。")
    cad = model.metadata.get("cad_geometry")
    if not isinstance(cad, dict) or not isinstance(cad.get("topology_entities"), list):
        raise ValueError("CAD 实体求解缺少源几何与拓扑摘要。")
    artifact = cad.get("artifact")
    if isinstance(artifact, dict) and artifact.get("units") != "mm":
        raise ValueError("CAD 网格坐标必须以 mm 表示。")
    coordinate = model.metadata.get(
        "canonical_coordinate_system", model.metadata.get("coordinate_system")
    )
    if coordinate is not None:
        frame = CoordinateSystem.model_validate(coordinate)
        if frame.origin != (0.0, 0.0, 0.0) or frame.axes != ("x", "y", "z"):
            raise ValueError("CAD 求解使用导入网格的全局 XYZ 坐标，不支持案例坐标变换。")
    entities = [CADTopologyEntity.model_validate(item) for item in cad["topology_entities"]]
    topology = {entity.stable_id: entity for entity in entities}
    part_count = sum(item.dimension == 3 for item in entities)
    if len(topology) != len(entities) or not part_count:
        raise ValueError("CAD 实体求解需要唯一的拓扑实体 ID 和至少一个三维实体。")
    if part_count > 1 and model.cad_partition is None:
        raise ValueError("CAD 多实体求解需要显式材料分区与共节点连接声明。")
    shared_faces = cad_shared_faces(topology)
    materials = validate_cad_partition(model, topology, shared_faces)

    mesh_bytes = model.mesh_file.read_bytes()
    raw_lines = mesh_bytes.decode("utf-8").splitlines()
    data = "".join(line[len(_RECORD) :] for line in raw_lines if line.startswith(_RECORD))
    if not data:
        raise ValueError("CAD 网格缺少面片映射；请用 CAD 网格适配器生成网格。")
    record = CADMeshBoundaryMap.model_validate_json(data)
    lines = [line for line in raw_lines if not line.startswith(_RECORD)]
    if _mesh_payload_hash(lines) != record.mesh_payload_sha256:
        raise ValueError("CAD 网格内容与面片映射的 SHA-256 不一致。")
    if record.source_sha256 != cad.get("source_sha256") or record.topology_digest != cad.get(
        "topology_digest"
    ):
        raise ValueError("CAD 网格与案例的源几何或拓扑摘要不一致。")
    region_ids = cad_region_topology(cad, model.metadata.get("case_regions"), topology)
    required = cad_boundary_region_names(model)
    for name in sorted(required):
        if name not in region_ids or record.regions.get(name) != region_ids[name]:
            raise ValueError(f"CAD 求解区域 {name} 缺少与案例一致的面网格绑定。")

    element_type = model.mesh.element_type
    if (record.schema_version == 3) != (element_type is ElementType.C3D10):
        raise ValueError("CAD 网格映射版本与案例单元类型不一致。")
    nodes, tetrahedra = _read_tetrahedral_mesh(lines, element_type)
    _check_curve_pair_binding(
        model.mesh.translated_curve_pairs, record.translated_curve_pairs or [], nodes, topology
    )
    if (record.assembly is not None) != (part_count > 1):
        raise ValueError("CAD 网格缺少与实体数量一致的分区记录。")
    exterior, part_by_element = cad_mesh_exterior(
        nodes, tetrahedra, topology, record.assembly, shared_faces
    )
    part_owners = topology_face_owners(topology)
    face_facets: dict[str, list[tuple[Facet, FaceIntegral]]] = {}
    claimed: set[Facet] = set()
    for face_id, face in record.faces.items():
        entity = topology.get(face_id)
        if (
            entity is None
            or entity.dimension != 2
            or part_owners.get(face_id) != [face.part_id]
            or not math.isclose(entity.measure, face.cad_area_mm2, rel_tol=1.0e-8, abs_tol=1.0e-10)
        ):
            raise ValueError(f"CAD 面 {face_id} 的面积或零件归属与摘要不一致。")
        facets: list[tuple[Facet, FaceIntegral]] = []
        for triangle in face.triangles:
            if triangle in claimed or triangle not in exterior:
                raise ValueError(f"CAD 面 {face_id} 包含重复或非外部面片: {triangle}")
            element_id, opposite = exterior[triangle]
            if part_by_element[element_id] != face.part_id:
                raise ValueError(f"CAD 面 {face_id} 的外部面片与材料分区归属不一致: {triangle}")
            for node in triangle:
                if not _inside_bbox(nodes[node], entity):
                    raise ValueError(f"CAD 面 {face_id} 的网格节点 {node} 超出面包围盒。")
            claimed.add(triangle)
            facets.append((triangle, _facet_integral(nodes, triangle, opposite)))
        face_facets[face_id] = facets

    def region_facets(region: str) -> list[tuple[Facet, FaceIntegral]]:
        facets = []
        for face_id in region_ids[canonical_region_name(region)]:
            if face_id not in face_facets:
                raise ValueError(f"CAD 求解区域 {region} 必须由外部 CAD 面组成: {face_id}")
            facets.extend(face_facets[face_id])
        return facets

    constrained: set[DofKey] = set()
    for bc in model.bcs:
        dofs = [dof.strip().lower() for dof in bc.dofs]
        if (
            bc.type not in {BCType.FIXED, BCType.ENCASTRE, BCType.SYMMETRY}
            or any(dof not in _DOF for dof in dofs)
            or len(dofs) != len(set(dofs))
            or any(value != 0.0 for value in bc.values)
        ):
            raise ValueError(f"CAD 区域 {bc.region} 只支持零平移约束 ux/uy/uz。")
        labels = {node for triangle, _ in region_facets(bc.region) for node in triangle}
        constrained.update((node, _DOF[dof]) for node in labels for dof in dofs)
    _require_rigid_body_restraint(nodes, constrained)

    nodal_loads: defaultdict[DofKey, float] = defaultdict(float)
    for load in model.loads:
        facets = region_facets(load.region)
        direction = load.direction
        magnitude = load.magnitude
        if not math.isfinite(magnitude):
            raise ValueError(f"CAD 区域 {load.region} 的载荷强度无效。")
        if load.type is LoadType.NORMAL_PRESSURE:
            if any(direction):
                raise ValueError(f"CAD 区域 {load.region} 的面法向压力不能指定方向。")
            # 正压力指向材料；积分使用初始网格，不随位移改变方向。
            for triangle, integral in facets:
                for node, vector in zip(triangle, integral.nodal_area_vectors, strict=True):
                    for dof, component in enumerate(vector, start=1):
                        if component:
                            nodal_loads[node, dof] -= magnitude * component
        elif load.type in {LoadType.FORCE, LoadType.PRESSURE}:
            density = abs(magnitude)
            if load.type is LoadType.FORCE:
                density /= math.fsum(integral.area for _, integral in facets)
            norm = math.hypot(*direction)
            if not math.isfinite(norm) or norm <= 0.0 or not math.isfinite(density):
                raise ValueError(f"CAD 区域 {load.region} 的载荷方向或强度无效。")
            for triangle, integral in facets:
                for node, area in zip(triangle, integral.nodal_areas, strict=True):
                    for dof, component in enumerate(direction, start=1):
                        if component:
                            nodal_loads[node, dof] += density * (component / norm) * area
        else:
            raise ValueError(f"CAD 区域 {load.region} 只支持面法向压力、定向面牵引或合力。")
    if not model.loads:
        raise ValueError("CAD 静力模型至少需要一个面载荷。")
    if not all(math.isfinite(value) for value in nodal_loads.values()):
        raise ValueError("CAD 离散载荷包含非有限值。")
    # 合力与写入求解输入的有效数字一致。
    emitted = {key: float(f"{value:.12g}") for key, value in nodal_loads.items() if value}
    components: tuple[list[float], list[float], list[float]] = ([], [], [])
    for (_, dof), value in emitted.items():
        components[dof - 1].append(value)
    fx, fy, fz = map(math.fsum, components)
    # 相反方向的载荷可能使合力为零；相对误差仍按实际载荷量级计算。
    force_scale = max(math.fsum(map(abs, axis)) for axis in components)
    return CADStaticBoundaries(
        lines,
        hashlib.sha256(mesh_bytes).hexdigest(),
        nodes,
        constrained,
        emitted,
        (fx, fy, fz),
        force_scale,
        tetrahedra,
        element_type,
        record.assembly,
        materials,
        part_by_element,
        record.faces,
        frozenset(node for facet in exterior.keys() - claimed for node in facet),
    )


def _read_tetrahedral_mesh(
    lines: list[str], element_type: ElementType
) -> tuple[dict[int, Vec3], dict[int, Tetrahedron]]:
    """读取 CAD 适配器的网格片段，不允许夹带模型或分析指令。"""

    node_count = 10 if element_type is ElementType.C3D10 else 4
    nodes: dict[int, Vec3] = {}
    elements: dict[int, Tetrahedron] = {}
    section = ""
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("**"):
            continue
        if line.startswith("*"):
            header = line.upper()
            if header == "*NODE":
                section = "node"
            elif header == f"*ELEMENT, TYPE={element_type.value}, ELSET=EALL":
                section = "element"
            elif re.fullmatch(r"\*NSET, NSET=[A-Z0-9_]+", header):
                section = "nset"
            else:
                raise ValueError(f"CAD 网格片段包含不受支持的指令: {line}")
            continue
        label, *data = (item.strip() for item in line.split(","))
        if section == "node" and len(data) == 3:
            node = int(label)
            x, y, z = map(float, data)
            if node <= 0 or node in nodes or not all(map(math.isfinite, (x, y, z))):
                raise ValueError(f"CAD 网格的节点无效或重复: {node}")
            nodes[node] = (x, y, z)
        elif section == "element" and len(data) == node_count:
            element_id = int(label)
            if element_id <= 0 or element_id in elements:
                raise ValueError(f"CAD 网格的单元编号无效或重复: {element_id}")
            elements[element_id] = tuple(map(int, data))
        elif section != "nset":
            raise ValueError(f"CAD 网格片段的坐标或单元行无效: {line}")
    if (
        not nodes
        or not elements
        or any(node not in nodes for element in elements.values() for node in element)
    ):
        raise ValueError(f"CAD 网格缺少完整的节点与 {element_type.value} 连接数据。")
    return nodes, elements


def _require_rigid_body_restraint(nodes: dict[int, Vec3], constrained: set[DofKey]) -> None:
    """检查约束对三平移和三转动刚体模式的秩。"""

    origin = tuple(min(point[i] for point in nodes.values()) for i in range(3))
    extent = max(max(point[i] for point in nodes.values()) - origin[i] for i in range(3))
    if extent <= 0:
        raise ValueError("CAD 实体网格没有有效空间跨度。")
    pivots: dict[int, list[float]] = {}
    for node, dof in sorted(constrained):
        x, y, z = ((coord - base) / extent for coord, base in zip(nodes[node], origin, strict=True))
        row = (
            [1.0, 0.0, 0.0, 0.0, z, -y],
            [0.0, 1.0, 0.0, -z, 0.0, x],
            [0.0, 0.0, 1.0, y, -x, 0.0],
        )[dof - 1]
        for index, value in enumerate(row):
            if abs(value) < 1.0e-10:
                continue
            if index not in pivots:
                pivots[index] = [value_i / value for value_i in row]
                break
            row[index:] = [row[j] - value * pivots[index][j] for j in range(index, 6)]
        if len(pivots) == 6:
            return
    raise ValueError("CAD 位移约束未消除六个刚体自由度。")
