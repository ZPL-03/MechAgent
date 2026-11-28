"""基于 Gmsh OpenCASCADE 的 CAD 实体直接网格适配器。

该适配器只处理带有可核验 CAD 来源的三维实体。网格由导入的 CAD 形体直接生成，
并将区域绑定到外部三角形或边节点。网格文件保存 CAD 面片映射和兼容节点集合。
多实体网格同时记录各实体的单元编号和共享面片。
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

import gmsh

from mechagent.core.cad import CADTopologyEntity
from mechagent.core.cad_mesh import (
    CADAssemblyMesh,
    CADSurfaceMesh,
    Facet,
    FacetUse,
    Tetrahedron,
    Vec3,
    cad_boundary_region_names,
    cad_mesh_exterior,
    cad_region_topology,
    cad_shared_faces,
    canonical_facet,
    encode_boundary_map,
    mesh_facet_area,
    region_set_name,
    topology_face_owners,
    validate_cad_partition,
)
from mechagent.core.mesher import AbstractMesher, MeshResult
from mechagent.core.models import ElementType, GeometryType, ModelParams
from mechagent.core.paths import file_sha256
from mechagent.core.regions import (
    canonical_region_name,
    normalize_region_name,
    region_family,
)

from .gmsh_cad import (
    _import_occ_shape,
    _solids_are_watertight,
    _topology_digest,
    _topology_entities,
)
from .gmsh_cad_curves import apply_translated_curve_pairs, verify_translated_curve_pairs

_NETGEN_ITERATIONS = 3


class GmshCADInpMesher(AbstractMesher):
    """将带有 CAD 拓扑摘要的实体直接网格为 CalculiX INP。"""

    def generate(self, model_params: ModelParams) -> MeshResult:
        """生成四面体实体网格及其 CAD 区域映射。"""

        if model_params.geometry.type is not GeometryType.SOLID:
            return MeshResult(
                success=False,
                error_message=(
                    "CAD 直接网格当前只支持三维实体；梁和薄板必须使用对应参数化网格路径。"
                ),
            )
        cad_geometry = model_params.metadata.get("cad_geometry")
        if not isinstance(cad_geometry, dict):
            return MeshResult(success=False, error_message="CAD 直接网格缺少 cad_geometry 元数据。")
        source_value = cad_geometry.get("source_path")
        if not isinstance(source_value, str) or not source_value.strip():
            return MeshResult(success=False, error_message="CAD 直接网格缺少受控 source_path。")
        source = Path(source_value).resolve()
        if not source.is_file():
            return MeshResult(success=False, error_message=f"CAD 源文件不存在: {source}")
        artifact = cad_geometry.get("artifact")
        if isinstance(artifact, dict):
            artifact_path = artifact.get("source_path")
            artifact_hash = artifact.get("source_sha256")
            artifact_size = artifact.get("source_size")
            artifact_topology_digest = artifact.get("topology_digest")
            if not isinstance(artifact_path, str) or not artifact_path.strip():
                return MeshResult(
                    success=False,
                    error_message="CADArtifact 缺少源文件路径。",
                )
            if Path(artifact_path).resolve() != source:
                return MeshResult(
                    success=False,
                    error_message="CADArtifact 的 source_path 与案例 CAD 源文件不一致。",
                )
            if not isinstance(artifact_hash, str) or not re.fullmatch(
                r"[0-9a-f]{64}", artifact_hash
            ):
                return MeshResult(
                    success=False,
                    error_message="CADArtifact 缺少有效的源文件 SHA-256。",
                )
            if not isinstance(artifact_size, int) or artifact_size < 0:
                return MeshResult(
                    success=False,
                    error_message="CADArtifact 缺少有效的源文件大小。",
                )
            try:
                source_size = source.stat().st_size
            except OSError as exc:
                return MeshResult(success=False, error_message=f"CAD 源文件无法读取: {exc}")
            if artifact_size != source_size:
                return MeshResult(
                    success=False,
                    error_message="CADArtifact 的源文件大小与实际文件不一致。",
                )
            expected_hash = cad_geometry.get("source_sha256")
            if isinstance(expected_hash, str) and artifact_hash != expected_hash:
                return MeshResult(
                    success=False,
                    error_message="CADArtifact 的源文件 SHA-256 与几何摘要不一致。",
                )
            expected_topology_digest = cad_geometry.get("topology_digest")
            if (
                isinstance(expected_topology_digest, str)
                and artifact_topology_digest != expected_topology_digest
            ):
                return MeshResult(
                    success=False,
                    error_message="CADArtifact 的拓扑摘要与几何摘要不一致。",
                )
            validation = cad_geometry.get("geometry_validation")
            if not isinstance(validation, dict):
                return MeshResult(
                    success=False,
                    error_message="CADArtifact 缺少几何校验结果。",
                )
            if (
                validation.get("status") != "passed"
                or validation.get("execution_ready") is not True
            ):
                blockers = validation.get("blockers")
                detail = (
                    "；".join(str(item) for item in blockers) if isinstance(blockers, list) else ""
                )
                return MeshResult(
                    success=False,
                    error_message=(
                        "CAD 几何校验未达到可执行状态。" + (f" {detail}" if detail else "")
                    ),
                )
        expected_hash = cad_geometry.get("source_sha256")
        try:
            actual_hash = file_sha256(source)
        except OSError as exc:
            return MeshResult(success=False, error_message=f"CAD 源文件无法读取: {exc}")
        if expected_hash and actual_hash != expected_hash:
            return MeshResult(
                success=False,
                error_message="CAD 源文件 SHA-256 与候选摘要不一致，拒绝直接网格。",
            )

        quadratic = model_params.mesh.element_type is ElementType.C3D10
        element_type = ElementType.C3D10 if quadratic else ElementType.C3D4
        case_id = _safe_stem(model_params.case_id or "cad_solid")
        mesh_file = self.config.work_dir / f"{case_id}_cad_mesh.inp"
        quality: dict[str, float] = {}
        mesh_metadata: dict[str, Any] = {
            "quality_metric": "min_sicn",
            "quality_source": "gmsh_minSICN",
        }
        gmsh.initialize(interruptible=False)
        try:
            gmsh.option.setNumber("General.Terminal", 0)
            gmsh.option.setNumber("Mesh.MeshSizeMax", self.config.seed_size)
            gmsh.option.setNumber("Mesh.MeshSizeMin", max(self.config.seed_size / 5.0, 1.0e-6))
            gmsh.option.setNumber("Mesh.ElementOrder", 1)
            gmsh.model.add(case_id)
            _import_occ_shape(source)
            imported_volumes = gmsh.model.getEntities(3)
            if not imported_volumes:
                return MeshResult(success=False, error_message="CAD 源文件没有可网格化的三维实体。")
            if self.config.healing and len(imported_volumes) == 1:
                gmsh.model.occ.healShapes()
            gmsh.model.occ.synchronize()
            volumes = gmsh.model.getEntities(3)
            faces = gmsh.model.getEntities(2)
            if not volumes:
                return MeshResult(success=False, error_message="CAD 直接网格需要至少一个封闭实体。")
            topology = _topology_entities(volumes, faces, gmsh.model.getEntities(1))
            expected_topology_digest = cad_geometry.get("topology_digest")
            actual_topology_digest = _topology_digest(topology)
            if (
                isinstance(expected_topology_digest, str)
                and expected_topology_digest
                and expected_topology_digest != actual_topology_digest
            ):
                return MeshResult(
                    success=False,
                    error_message=(
                        "CAD 拓扑摘要与网格导入结果不一致，拒绝使用可能错位的区域映射。"
                    ),
                    metadata={
                        "expected_topology_digest": expected_topology_digest,
                        "actual_topology_digest": actual_topology_digest,
                    },
                )
            topology_by_id = {item.stable_id: item for item in topology}
            parts = [item for item in topology if item.dimension == 3]
            shared_faces = cad_shared_faces(topology_by_id)
            if model_params.cad_partition is not None:
                if source.suffix.lower() != ".brep" or not _solids_are_watertight(volumes, faces):
                    raise ValueError("CAD 共节点材料分区需要 BREP 封闭实体。")
                validate_cad_partition(model_params, topology_by_id, shared_faces)
            case_regions = model_params.metadata.get("case_regions")
            region_topology = cad_region_topology(cad_geometry, case_regions, topology_by_id)
            required = cad_boundary_region_names(model_params)
            missing = sorted(required - region_topology.keys())
            if missing:
                return MeshResult(
                    success=False,
                    error_message="CAD 区域没有映射到网格: " + ", ".join(missing),
                )
            try:
                local_size_fields = _apply_local_size_fields(
                    model_params,
                    region_topology,
                    topology_by_id=topology_by_id,
                    global_size=self.config.seed_size,
                )
            except ValueError as exc:
                return MeshResult(
                    success=False,
                    metadata={"local_size_fields_error": str(exc)},
                    error_message=f"CAD 局部网格尺寸场无效: {exc}",
                )
            mesh_metadata["local_size_fields"] = local_size_fields
            curve_pairs = apply_translated_curve_pairs(
                model_params.mesh.translated_curve_pairs, topology_by_id
            )
            gmsh.model.mesh.generate(3)
            quality = _quality_metrics(3)
            if self.config.cad_volume_optimization == "netgen":
                optimization = {
                    "method": "netgen",
                    "iterations": _NETGEN_ITERATIONS,
                    "initial_quality": quality,
                    "boundary_preserved": None,
                }
                mesh_metadata["volume_optimization"] = optimization
                quality = {}
                boundary = _boundary_signature(topology)
                try:
                    gmsh.model.mesh.optimize("Netgen", niter=_NETGEN_ITERATIONS, dimTags=volumes)
                except Exception as exc:
                    raise ValueError(f"CAD 体网格 Netgen 优化失败: {exc}") from exc
                optimization["boundary_preserved"] = _boundary_signature(topology) == boundary
                if not optimization["boundary_preserved"]:
                    raise ValueError("CAD 体网格优化改变了边界或共享面片，拒绝导出。")
                quality = _quality_metrics(3)
            if quadratic:
                # Netgen 处理一阶体网格。二阶节点沿 CAD 投影后再核对实际单元。
                gmsh.option.setNumber("Mesh.SecondOrderLinear", 0)
                gmsh.model.mesh.setOrder(2)
                quality = _quality_metrics(3, quadratic=True)
            minimum = quality["min_sicn"]
            invalid = minimum <= 0.0 or quality.get("min_det_jac_mm3", 1.0) <= 0.0
            if invalid or minimum < self.config.min_quality:
                message = (
                    "CAD 直接网格含反转或退化四面体。"
                    if invalid
                    else (
                        f"CAD 直接网格最小质量 {minimum:.6g} "
                        f"低于阈值 {self.config.min_quality:.6g}。"
                    )
                )
                return MeshResult(
                    success=False, quality=quality, metadata=mesh_metadata, error_message=message
                )
            nodes = _gmsh_nodes()
            curve_mappings = verify_translated_curve_pairs(curve_pairs, nodes, quadratic=quadratic)
            if curve_mappings:
                mesh_metadata["translated_curve_pairs"] = [
                    record.model_dump(mode="json") for record in curve_mappings
                ]
            tetrahedra, element_ids_by_part = _gmsh_tetrahedra(parts, quadratic=quadratic)
            if not nodes or not tetrahedra:
                return MeshResult(
                    success=False,
                    error_message=f"Gmsh 未生成可用的 {element_type.value} 四面体网格。",
                )
            assembly = None
            if len(parts) > 1:
                assembly = CADAssemblyMesh(
                    element_ids_by_part=element_ids_by_part,
                    interfaces={
                        face_id: _gmsh_face_triangles(topology_by_id[face_id], quadratic=quadratic)
                        for face_id in sorted(shared_faces)
                    },
                )
            exterior, part_by_element = cad_mesh_exterior(
                nodes, tetrahedra, topology_by_id, assembly, shared_faces
            )
            face_map, region_sets, area_summary = _map_regions(
                region_topology,
                topology_by_id,
                nodes,
                exterior,
                part_by_element,
                quadratic=quadratic,
            )
            lines = encode_boundary_map(
                _inp_lines(nodes, tetrahedra, region_sets, element_type),
                source_sha256=actual_hash,
                topology_digest=actual_topology_digest,
                regions=region_topology,
                faces=face_map,
                assembly=assembly,
                translated_curve_pairs=curve_mappings,
                element_type=element_type,
            )
            mesh_file.write_text("\n".join([*lines, ""]), encoding="utf-8")
            return MeshResult(
                success=True,
                mesh_file=mesh_file,
                quality=quality,
                metadata={
                    **mesh_metadata,
                    "format": "calculix_mesh_inp",
                    "source": "gmsh_occ_cad",
                    "element_type": element_type.value,
                    "direct_cad": True,
                    "healing": self.config.healing,
                    "source_path": str(source),
                    "source_sha256": actual_hash,
                    "topology_digest": actual_topology_digest,
                    "solid_count": len(volumes),
                    "part_ids": sorted(element_ids_by_part),
                    "assembly_mesh": assembly is not None,
                    "connection_semantics": _connection_semantics(model_params, assembly),
                    "shared_face_ids": sorted(shared_faces),
                    "part_element_counts": {
                        part: len(labels) for part, labels in element_ids_by_part.items()
                    },
                    "region_candidates": [
                        item
                        for item in cad_geometry.get("region_candidates", [])
                        if isinstance(item, dict)
                    ],
                    "region_node_sets": {
                        name: sorted(set(values)) for name, values in region_sets.items()
                    },
                    "face_map_schema_version": 3 if quadratic else 2 if assembly is not None else 1,
                    "face_areas": area_summary,
                    "case_regions": case_regions if isinstance(case_regions, dict) else {},
                    "node_count": len(nodes),
                    "element_count": len(tetrahedra),
                },
            )
        except Exception as exc:
            return MeshResult(
                success=False,
                quality=quality,
                metadata=mesh_metadata,
                error_message=f"CAD 直接网格失败: {exc}",
            )
        finally:
            gmsh.finalize()


def _gmsh_nodes() -> dict[int, tuple[float, float, float]]:
    tags, coordinates, _ = gmsh.model.mesh.getNodes()
    return {
        int(tag): (
            float(coordinates[index * 3]),
            float(coordinates[index * 3 + 1]),
            float(coordinates[index * 3 + 2]),
        )
        for index, tag in enumerate(tags)
    }


def _gmsh_tetrahedra(
    parts: list[CADTopologyEntity], *, quadratic: bool
) -> tuple[dict[int, Tetrahedron], dict[str, list[int]]]:
    # 使用 INP 单元标签记录归属，Gmsh 的体标签不随求解输入传递。
    tetrahedra: dict[int, Tetrahedron] = {}
    by_part: dict[str, list[int]] = {}
    for part in sorted(parts, key=lambda entity: entity.stable_id):
        gmsh_type, arity = (11, 10) if quadratic else (4, 4)
        labels: list[int] = []
        for connectivity in _gmsh_cells(3, part.native_tag, gmsh_type, arity):
            if quadratic:
                # Gmsh 的最后两条边依次为 34、24；INP 顺序为 24、34。
                connectivity = (*connectivity[:8], connectivity[9], connectivity[8])
            label = len(tetrahedra) + 1
            tetrahedra[label] = connectivity
            labels.append(label)
        by_part[part.stable_id] = labels
    return tetrahedra, by_part


def _gmsh_cells(dimension: int, tag: int, kind: int, arity: int) -> list[tuple[int, ...]]:
    types, labels, groups = gmsh.model.mesh.getElements(dimension, tag)
    if len(types) != 1 or int(types[0]) != kind or len(groups[0]) != arity * len(labels[0]):
        raise ValueError(f"CAD 拓扑 ({dimension}, {tag}) 缺少有效 Gmsh 类型 {kind} 单元。")
    tags = groups[0]
    return [tuple(map(int, tags[i : i + arity])) for i in range(0, len(tags), arity)]


def _gmsh_face_triangles(entity: CADTopologyEntity, *, quadratic: bool = False) -> list[Facet]:
    kind, arity = (9, 6) if quadratic else (2, 3)
    triangles = []
    for connectivity in _gmsh_cells(2, entity.native_tag, kind, arity):
        a, b, c = connectivity[:3]
        midpoints = {}
        if quadratic:
            midpoints = {
                (min(i, j), max(i, j)): middle
                for (i, j), middle in zip(((a, b), (b, c), (c, a)), connectivity[3:], strict=True)
            }
        triangles.append(canonical_facet((a, b, c), midpoints))
    return sorted(triangles)


def _boundary_signature(
    topology: list[CADTopologyEntity],
) -> tuple[dict[str, list[Facet]], dict[str, tuple[int, ...]], dict[int, Vec3]]:
    """仅允许体内部改变，CAD 面片、边节点和边界坐标保持一致。"""

    faces = {
        entity.stable_id: _gmsh_face_triangles(entity)
        for entity in topology
        if entity.dimension == 2
    }
    edges: dict[str, tuple[int, ...]] = {}
    labels = {node for triangles in faces.values() for triangle in triangles for node in triangle}
    for entity in topology:
        if entity.dimension != 1:
            continue
        tags, _, _ = gmsh.model.mesh.getNodes(1, entity.native_tag, includeBoundary=True)
        nodes = tuple(sorted(int(tag) for tag in tags))
        edges[entity.stable_id] = nodes
        labels.update(nodes)
    coords: dict[int, Vec3] = {}
    for label in labels:
        xyz, _, _, _ = gmsh.model.mesh.getNode(label)
        x, y, z = map(float, xyz)
        coords[label] = (x, y, z)
    return faces, edges, coords


def _connection_semantics(model: ModelParams, assembly: CADAssemblyMesh | None) -> str:
    if assembly is None:
        return "single_part"
    if model.cad_partition is not None:
        return "shared_nodes"
    return "shared_faces_unbound" if assembly.interfaces else "unconnected_parts"


def _map_regions(
    regions: dict[str, list[str]],
    topology: dict[str, CADTopologyEntity],
    nodes: dict[int, Vec3],
    exterior: dict[Facet, FacetUse],
    part_by_element: dict[int, str],
    *,
    quadratic: bool,
) -> tuple[
    dict[str, CADSurfaceMesh], dict[str, list[int]], dict[str, dict[str, float | int | str]]
]:
    part_owners = topology_face_owners(topology)
    faces: dict[str, CADSurfaceMesh] = {}
    by_entity_nodes: dict[str, set[int]] = {}
    areas: dict[str, dict[str, float | int | str]] = {}
    claimed: set[Facet] = set()
    # 面片是拓扑证据，覆盖所有外表面；区域集合只引用案例声明的面或边。
    for entity_id, owners in sorted(part_owners.items()):
        if len(owners) != 1:
            continue
        entity = topology[entity_id]
        triangles = _gmsh_face_triangles(entity, quadratic=quadratic)
        part_id = owners[0]
        for triangle in triangles:
            use = exterior.get(triangle)
            if triangle in claimed or use is None or part_by_element[use[0]] != part_id:
                raise ValueError(f"CAD 面 {entity_id} 包含重复或非所属实体的外部面片: {triangle}")
            claimed.add(triangle)
        face = CADSurfaceMesh(part_id=part_id, cad_area_mm2=entity.measure, triangles=triangles)
        faces[entity_id] = face
        mesh_area = math.fsum(mesh_facet_area(nodes, triangle) for triangle in triangles)
        areas[entity_id] = {
            "part_id": face.part_id,
            "triangle_count": len(triangles),
            "cad_area_mm2": face.cad_area_mm2,
            "mesh_area_mm2": mesh_area,
        }
        by_entity_nodes[entity_id] = {node for triangle in triangles for node in triangle}
    if claimed != exterior.keys():
        raise ValueError("CAD 面片映射未覆盖全部外部网格面。")
    for entity_id in sorted({entity for ids in regions.values() for entity in ids}):
        entity = topology[entity_id]
        if entity.dimension == 1:
            tags, _, _ = gmsh.model.mesh.getNodes(1, entity.native_tag, True)
            by_entity_nodes[entity_id] = {int(tag) for tag in tags}
            if not by_entity_nodes[entity_id] or not by_entity_nodes[entity_id].issubset(nodes):
                raise ValueError(f"CAD 边 {entity_id} 缺少有效网格节点。")
    region_sets = {
        alias: sorted({node for item in ids for node in by_entity_nodes[item]})
        for name, ids in regions.items()
        for alias in region_family(name)
    }
    if not all(map(region_set_name, region_sets)) or len(
        {region_set_name(name) for name in region_sets}
    ) != len(region_sets):
        raise ValueError("CAD 区域名称生成的 INP 节点集合为空或重名。")
    return faces, region_sets, areas


def _apply_local_size_fields(
    model_params: ModelParams,
    regions: dict[str, list[str]],
    *,
    topology_by_id: dict[str, CADTopologyEntity],
    global_size: float,
) -> list[dict[str, Any]]:
    """把局部尺寸契约绑定到当前导入会话中的 CAD 拓扑实体。"""

    fields = model_params.mesh.local_size_fields
    if not fields:
        return []
    applied: list[dict[str, Any]] = []
    threshold_fields: list[int] = []
    seen_regions: set[str] = set()
    for spec in fields:
        canonical_region = canonical_region_name(spec.region)
        if canonical_region in seen_regions:
            raise ValueError(f"区域 {spec.region} 与已有局部尺寸场区域重复。")
        seen_regions.add(canonical_region)
        if spec.size > global_size:
            raise ValueError(
                f"区域 {spec.region} 的局部尺寸 {spec.size:.6g} mm "
                f"大于全局尺寸 {global_size:.6g} mm。"
            )
        topology_ids = regions.get(canonical_region)
        if not topology_ids:
            raise ValueError(f"区域 {spec.region} 没有唯一的 CAD 拓扑绑定。")
        entities = [topology_by_id[item] for item in topology_ids]
        dimensions = sorted({entity.dimension for entity in entities})
        distance_field = gmsh.model.mesh.field.add("Distance")
        for dimension, option in ((1, "CurvesList"), (2, "SurfacesList")):
            tags = [
                int(entity.native_tag) for entity in entities if int(entity.dimension) == dimension
            ]
            if tags:
                gmsh.model.mesh.field.setNumbers(distance_field, option, tags)
        threshold_field = gmsh.model.mesh.field.add("Threshold")
        gmsh.model.mesh.field.setNumber(threshold_field, "InField", distance_field)
        gmsh.model.mesh.field.setNumber(threshold_field, "SizeMin", float(spec.size))
        gmsh.model.mesh.field.setNumber(threshold_field, "SizeMax", float(global_size))
        gmsh.model.mesh.field.setNumber(threshold_field, "DistMin", 0.0)
        gmsh.model.mesh.field.setNumber(threshold_field, "DistMax", float(spec.distance))
        threshold_fields.append(threshold_field)
        applied.append(
            {
                "region": normalize_region_name(spec.region),
                "topology_ids": topology_ids,
                "topology_dimensions": dimensions,
                "size_mm": float(spec.size),
                "distance_mm": float(spec.distance),
            }
        )
    if len(threshold_fields) == 1:
        gmsh.model.mesh.field.setAsBackgroundMesh(threshold_fields[0])
    else:
        minimum_field = gmsh.model.mesh.field.add("Min")
        gmsh.model.mesh.field.setNumbers(minimum_field, "FieldsList", threshold_fields)
        gmsh.model.mesh.field.setAsBackgroundMesh(minimum_field)
    return applied


def _quality_metrics(dimension: int, *, quadratic: bool = False) -> dict[str, float]:
    _, groups, _ = gmsh.model.mesh.getElements(dimension)
    element_tags = [int(tag) for group in groups for tag in group]
    if not element_tags:
        raise ValueError("Gmsh 没有可校验的体单元。")
    values = [
        float(value) for value in gmsh.model.mesh.getElementQualities(element_tags, "minSICN")
    ]
    if len(values) != len(element_tags) or not all(map(math.isfinite, values)):
        raise ValueError("Gmsh 的单元质量记录不完整或含非有限数值。")
    quality = {"min_sicn": min(values), "mean_sicn": math.fsum(values) / len(values)}
    if quadratic:
        jacobians = gmsh.model.mesh.getElementQualities(element_tags, "minDetJac")
        if len(jacobians) != len(element_tags) or not all(map(math.isfinite, jacobians)):
            raise ValueError("Gmsh 的二次单元雅可比记录不完整或含非有限数值。")
        quality["min_det_jac_mm3"] = float(min(jacobians))
    return quality


def _inp_lines(
    nodes: dict[int, Vec3],
    tetrahedra: dict[int, Tetrahedron],
    region_sets: dict[str, list[int]],
    element_type: ElementType,
) -> list[str]:
    lines = ["*NODE"]
    for node_id, point in sorted(nodes.items()):
        x, y, z = (_inp_coordinate(value) for value in point)
        lines.append(f"{node_id}, {x}, {y}, {z}")
    lines.append(f"*ELEMENT, TYPE={element_type.value}, ELSET=EALL")
    for element_id, element_nodes in sorted(tetrahedra.items()):
        lines.append(f"{element_id}, {', '.join(str(node) for node in element_nodes)}")
    for name, node_ids in sorted(region_sets.items()):
        safe_name = region_set_name(name)
        lines.append(f"*NSET, NSET={safe_name}")
        for index in range(0, len(node_ids), 16):
            lines.append(", ".join(str(node) for node in node_ids[index : index + 16]))
    return lines


def _safe_stem(value: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9_.-]", "_", value).strip("._")
    return stem or "cad_solid"


def _inp_coordinate(value: float) -> str:
    # CalculiX 的 *NODE 使用 F20.0；先压缩指数，再按字段宽度保留有效位。
    if not math.isfinite(value):
        raise ValueError("INP 节点坐标必须为有限值。")
    for digits in range(17, 0, -1):
        mantissa, _, exponent = format(value, f".{digits}g").partition("e")
        token = f"{mantissa}e{int(exponent)}" if exponent else mantissa
        if len(token) <= 20:
            return token
    raise ValueError("INP 节点坐标超出输入字段宽度。")
