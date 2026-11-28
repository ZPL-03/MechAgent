"""CAD 几何到求解链路（CAD 文件 → 几何候选 → 自然语言补全 → 求解）测试。"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import gmsh
import pytest

from mechagent.app import MechAgent
from mechagent.cad_archive import read_cad_result_archive
from mechagent.config import MechAgentConfig
from mechagent.core.adapters import AbaqusAdapter, CalculiXAdapter
from mechagent.core.cad import (
    CADGeometrySummary,
    GeometryCandidate,
    geometry_candidate_from_summary,
)
from mechagent.core.cad_mesh import CADSurfaceMesh, encode_boundary_map, prepare_cad_static
from mechagent.core.compare import ComparisonTolerance, evaluate_reaction_balance
from mechagent.core.exceptions import SolverError
from mechagent.core.models import (
    BCSpec,
    BCType,
    ElementType,
    GeometryType,
    LoadSpec,
    LoadType,
    MeshSizeFieldSpec,
    ModelParams,
    Provenance,
    RegionSpec,
)
from mechagent.core.results import (
    compute_cad_continuum_digest,
    compute_cad_physics_digest,
    compute_physical_case_digest,
)
from mechagent.core.solver import SolverConfig
from mechagent.evidence import (
    artifact_records,
    atomic_json,
    runtime_provenance,
    sha256,
    verify_manifest,
)
from mechagent.orchestrator.agents import GeometryAgent
from mechagent.orchestrator.agents.mesh import MeshAgent
from mechagent.orchestrator.static_parser import (
    build_static_request_from_geometry,
    parse_static_model_params_from_geometry,
)


def _write_box_step(path: Path, dx: float, dy: float, dz: float) -> None:
    gmsh.initialize(interruptible=False)
    try:
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.model.add("box")
        gmsh.model.occ.addBox(0, 0, 0, dx, dy, dz)
        gmsh.model.occ.synchronize()
        gmsh.write(str(path))
    finally:
        gmsh.finalize()


def _write_assembly_step(path: Path) -> None:
    gmsh.initialize(interruptible=False)
    try:
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.model.add("assembly")
        gmsh.model.occ.addBox(0.0, 0.0, 0.0, 40.0, 40.0, 40.0)
        gmsh.model.occ.addBox(60.0, 0.0, 0.0, 40.0, 40.0, 40.0)
        gmsh.model.occ.synchronize()
        gmsh.write(str(path))
    finally:
        gmsh.finalize()


def _candidate(bbox_max: tuple[float, float, float]) -> GeometryCandidate:
    return geometry_candidate_from_summary(
        CADGeometrySummary(
            source_format="step",
            bbox_min=(0.0, 0.0, 0.0),
            bbox_max=bbox_max,
            volume=1.0,
            surface_area=1.0,
            solid_count=1,
            face_count=6,
            edge_count=12,
        )
    )


def test_bridge_beam_candidate_to_model_params() -> None:
    params = parse_static_model_params_from_geometry(
        _candidate((1000.0, 40.0, 40.0)),
        "材料钢，一端固支，端部向下1000N集中力",
    )
    assert params.case_id == "STATIC-BEAM"
    assert params.geometry.type is GeometryType.BEAM
    assert params.geometry.dimensions["length"] == 1000.0
    assert params.loads[0].type.value == "force"
    assert params.metadata["geometry_source"] == "cad"


def test_bridge_plate_candidate_to_model_params() -> None:
    params = parse_static_model_params_from_geometry(
        _candidate((300.0, 200.0, 5.0)),
        "材料铝，四边简支，承受0.01MPa均布压力",
    )
    assert params.case_id == "STATIC-PLATE"
    assert params.geometry.type is GeometryType.PLATE
    assert params.loads[0].type.value == "pressure"


def test_bridge_solid_candidate_to_model_params() -> None:
    params = parse_static_model_params_from_geometry(
        _candidate((100.0, 80.0, 60.0)),
        "材料钢，左端固定，右端承受10MPa轴向拉伸",
    )
    assert params.case_id == "STATIC-SOLID"
    assert params.geometry.type is GeometryType.SOLID


def test_bridge_requires_completion() -> None:
    with pytest.raises(ValueError):
        build_static_request_from_geometry(_candidate((1000.0, 40.0, 40.0)), "   ")


def test_geometry_agent_to_model_params_from_step(tmp_path: Path) -> None:
    step = tmp_path / "beam.step"
    _write_box_step(step, 1000.0, 40.0, 40.0)

    params = GeometryAgent(MechAgentConfig(), tmp_path).to_model_params(
        step, "材料钢，一端固支，端部向下1000N集中力"
    )

    assert params.case_id == "STATIC-BEAM"
    assert params.geometry.dimensions["length"] == 1000.0
    assert params.metadata["geometry_source"] == "cad"


def test_geometry_agent_can_reuse_analysis_result(tmp_path: Path) -> None:
    step = tmp_path / "solid.step"
    _write_box_step(step, 100.0, 40.0, 30.0)
    agent = GeometryAgent(MechAgentConfig(), tmp_path)
    analysis = agent.analyze(step)

    params = agent.to_model_params(
        step,
        "材料钢，左端固定，右端承受10MPa轴向拉伸",
        analysis=analysis,
    )

    artifact = params.metadata["cad_geometry"]["artifact"]
    assert isinstance(artifact, dict)
    assert analysis.artifact is not None
    assert artifact["source_sha256"] == analysis.artifact.source_sha256


def test_cad_topology_regions_reach_execution_case(tmp_path: Path) -> None:
    step = tmp_path / "beam.step"
    _write_box_step(step, 1000.0, 40.0, 40.0)

    params = GeometryAgent(MechAgentConfig(), tmp_path).to_model_params(
        step, "材料钢，一端固支，端部向下1000N集中力"
    )
    case = params.to_simulation_case(provenance_confidence=1.0)

    assert case.regions["root"].kind == "topology"
    assert case.regions["root"].stable_id.startswith("topology-")
    assert case.regions["root"].topology_ids
    assert case.regions["tip"].kind == "topology"
    assert case.execution_ready is True


def test_simulation_case_projection_preserves_region_topology_contract(tmp_path: Path) -> None:
    step = tmp_path / "solid.step"
    _write_box_step(step, 100.0, 40.0, 30.0)

    params = GeometryAgent(MechAgentConfig(), tmp_path).to_model_params(
        step, "材料钢，左端固定，右端承受10MPa轴向拉伸"
    )
    case = params.to_simulation_case(provenance_confidence=1.0)
    projected = case.to_model_params()
    attached = case.attach_region_contract(params)

    regions = projected.metadata["case_regions"]
    assert regions["root"]["kind"] == "topology"
    assert regions["root"]["topology_ids"] == case.regions["root"].topology_ids
    assert regions["end_face"]["stable_id"] == case.regions["end_face"].stable_id
    assert attached.metadata["case_regions"] == regions


def test_cad_region_with_unknown_topology_id_is_not_executable(tmp_path: Path) -> None:
    step = tmp_path / "solid.step"
    _write_box_step(step, 100.0, 40.0, 30.0)

    params = GeometryAgent(MechAgentConfig(), tmp_path).to_model_params(
        step, "材料钢，左端固定，右端承受10MPa轴向拉伸"
    )
    cad_geometry = dict(params.metadata["cad_geometry"])
    candidates = [dict(item) for item in cad_geometry["region_candidates"]]
    x_min = next(item for item in candidates if item["name"] == "x_min")
    x_min["topology_ids"] = ["topology-2d-missing"]
    cad_geometry["region_candidates"] = candidates
    bad_params = params.model_copy(
        update={"metadata": {**params.metadata, "cad_geometry": cad_geometry}}
    )

    case = bad_params.to_simulation_case(provenance_confidence=1.0)

    assert case.execution_ready is False
    assert any("未完成拓扑或语义映射" in item for item in case.execution_readiness().blockers)


def test_cad_mesh_rejects_unknown_explicit_case_region(tmp_path: Path) -> None:
    step = tmp_path / "solid.step"
    _write_box_step(step, 100.0, 40.0, 30.0)

    config = MechAgentConfig()
    params = GeometryAgent(config, tmp_path).to_model_params(
        step, "材料钢，左端固定，右端承受10MPa轴向拉伸"
    )
    case = params.to_simulation_case(provenance_confidence=1.0)
    bad_region = RegionSpec(
        name="root",
        kind="topology",
        stable_id="topology-2d-missing",
        topology_ids=["topology-2d-missing"],
        provenance=Provenance(source="import", reference="test", confidence=1.0),
    )
    bad_case = case.model_copy(update={"regions": {**case.regions, "root": bad_region}})

    output = MeshAgent(config, tmp_path / "mesh-explicit-drift").generate_with_trace(
        bad_case.to_model_params()
    )

    assert output.mesh_result.success is False
    assert "未知拓扑 ID" in (output.mesh_result.error_message or "")


def test_cad_mesh_rejects_solid_topology_for_face_region(tmp_path: Path) -> None:
    step = tmp_path / "solid.step"
    _write_box_step(step, 100.0, 40.0, 30.0)

    config = MechAgentConfig()
    params = GeometryAgent(config, tmp_path).to_model_params(
        step, "材料钢，左端固定，右端承受10MPa轴向拉伸"
    )
    case = params.to_simulation_case(provenance_confidence=1.0)
    projected = case.to_model_params()
    topology = projected.metadata["cad_geometry"]["topology_entities"]
    solid_id = next(item["stable_id"] for item in topology if item["dimension"] == 3)
    case_regions = dict(projected.metadata["case_regions"])
    root = dict(case_regions["root"])
    root["topology_ids"] = [solid_id]
    root["stable_id"] = solid_id
    case_regions["root"] = root
    bad_params = projected.model_copy(
        update={"metadata": {**projected.metadata, "case_regions": case_regions}}
    )

    output = MeshAgent(config, tmp_path / "mesh-wrong-dimension").generate_with_trace(bad_params)

    assert output.mesh_result.success is False
    assert "必须绑定同维度的面或边" in (output.mesh_result.error_message or "")


def test_cad_mesh_does_not_fallback_for_unresolved_case_region(tmp_path: Path) -> None:
    step = tmp_path / "solid.step"
    _write_box_step(step, 100.0, 40.0, 30.0)

    config = MechAgentConfig()
    params = GeometryAgent(config, tmp_path).to_model_params(
        step, "材料钢，左端固定，右端承受10MPa轴向拉伸"
    )
    case = params.to_simulation_case(provenance_confidence=1.0)
    unresolved = RegionSpec(
        name="root",
        kind="unknown",
        provenance=Provenance(source="import", reference="test", confidence=1.0),
    )
    bad_case = case.model_copy(update={"regions": {**case.regions, "root": unresolved}})

    output = MeshAgent(config, tmp_path / "mesh-unresolved").generate_with_trace(
        bad_case.to_model_params()
    )

    assert output.mesh_result.success is False
    assert "没有映射到网格" in (output.mesh_result.error_message or "")


def test_cad_region_without_unique_topology_is_not_executable() -> None:
    params = parse_static_model_params_from_geometry(
        _candidate((1000.0, 40.0, 40.0)),
        "材料钢，一端固支，端部向下1000N集中力",
    )
    case = params.to_simulation_case(provenance_confidence=1.0)

    assert case.regions["root"].kind == "unknown"
    assert case.execution_ready is False
    assert any("未完成拓扑或语义映射" in item for item in case.execution_readiness().blockers)


def test_cad_solid_direct_mesh_preserves_region_node_sets(tmp_path: Path) -> None:
    step = tmp_path / "solid.step"
    _write_box_step(step, 100.0, 40.0, 30.0)

    config = MechAgentConfig()
    params = GeometryAgent(config, tmp_path).to_model_params(
        step, "材料钢，左端固定，右端承受10MPa轴向拉伸"
    )
    output = MeshAgent(config, tmp_path / "mesh").generate_with_trace(params)

    assert output.model_params is not None
    assert output.model_params.mesh.element_type.value == "C3D4"
    assert output.mesh_result.success is True
    assert output.mesh_result.metadata["direct_cad"] is True
    assert output.mesh_result.metadata["quality_metric"] == "min_sicn"
    assert output.mesh_result.metadata["quality_source"] == "gmsh_minSICN"
    assert output.mesh_result.metadata["quality_gate"]["status"] == "passed"
    assert output.mesh_result.metadata["region_node_sets"]["root"]
    assert output.mesh_result.metadata["region_node_sets"]["end_face"]
    assert output.mesh_result.mesh_file is not None
    mesh_text = output.mesh_result.mesh_file.read_text(encoding="utf-8")
    assert "*ELEMENT, TYPE=C3D4" in mesh_text
    assert "*NSET, NSET=ROOT" in mesh_text
    assert "*NSET, NSET=END_FACE" in mesh_text
    bound = prepare_cad_static(
        output.model_params.model_copy(update={"mesh_file": output.mesh_result.mesh_file})
    )
    assert len(bound.surface_faces) == 6
    assert not bound.unmapped_exterior_nodes


@pytest.mark.parametrize(
    "failure", ["surface_moved", "optimizer_unavailable", "quality_incomplete"]
)
def test_cad_mesh_preserves_quality_and_boundary_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    step = tmp_path / "solid.step"
    _write_box_step(step, 30.0, 20.0, 10.0)
    config = MechAgentConfig.model_validate({"mesher": {"cad_volume_optimization": "netgen"}})
    params = GeometryAgent(config, tmp_path).to_model_params(
        step, "材料钢，左端固定，右端承受10MPa轴向拉伸"
    )
    original_quality = gmsh.model.mesh.getElementQualities

    def bad_quality(*args: Any, **kwargs: Any) -> Any:
        return original_quality(*args, **kwargs)[:-1]

    def bad_optimizer(method: str, *, niter: int, dimTags: list[tuple[int, int]]) -> None:
        assert method == "Netgen" and niter == 3
        assert dimTags and all(dim == 3 for dim, _ in dimTags)
        if failure == "optimizer_unavailable":
            raise RuntimeError("Netgen unavailable")
        face = gmsh.model.getEntities(2)[0][1]
        tags, _, _ = gmsh.model.mesh.getNodes(2, face, includeBoundary=True)
        label = int(tags[0])
        xyz, parametric, _, _ = gmsh.model.mesh.getNode(label)
        gmsh.model.mesh.setNode(label, [float(xyz[0]) + 0.01, *xyz[1:]], parametric)

    if failure == "quality_incomplete":
        monkeypatch.setattr(gmsh.model.mesh, "getElementQualities", bad_quality)
    else:
        monkeypatch.setattr(gmsh.model.mesh, "optimize", bad_optimizer)
    result = MeshAgent(config, tmp_path / "mesh-invalid").generate_with_trace(params).mesh_result

    assert result.success is False and result.mesh_file is None
    assert not list((tmp_path / "mesh-invalid").glob("*.inp"))
    if failure == "quality_incomplete":
        assert "质量记录不完整" in (result.error_message or "")
        return
    optimization = result.metadata["volume_optimization"]
    assert optimization["initial_quality"]["min_sicn"] > 0.0
    assert result.quality == {}
    if failure == "surface_moved":
        assert optimization["boundary_preserved"] is False
        assert "改变了边界或共享面片" in (result.error_message or "")
    else:
        assert optimization["boundary_preserved"] is None
        assert "Netgen unavailable" in (result.error_message or "")


def test_cad_mesh_applies_region_bound_local_size_field(tmp_path: Path) -> None:
    step = tmp_path / "solid.step"
    _write_box_step(step, 100.0, 40.0, 30.0)

    config = MechAgentConfig()
    params = GeometryAgent(config, tmp_path).to_model_params(
        step, "材料钢，左端固定，右端承受10MPa轴向拉伸"
    )
    params = params.model_copy(
        update={
            "mesh": params.mesh.model_copy(
                update={
                    "seed_size": 20.0,
                    "element_type": ElementType.C3D4,
                    "local_size_fields": [
                        MeshSizeFieldSpec(region="root", size=4.0, distance=12.0)
                    ],
                }
            )
        }
    )

    output = MeshAgent(config, tmp_path / "mesh-local-size").generate_with_trace(params)

    assert output.mesh_result.success is True
    fields = output.mesh_result.metadata["local_size_fields"]
    assert len(fields) == 1
    assert fields[0]["region"] == "root"
    assert fields[0]["size_mm"] == pytest.approx(4.0)
    assert fields[0]["distance_mm"] == pytest.approx(12.0)
    assert fields[0]["topology_dimensions"] == [2]
    assert output.mesh_result.provenance is not None
    assert output.mesh_result.provenance.local_size_fields[0].topology_ids


def test_cad_mesh_merges_multiple_local_size_fields(tmp_path: Path) -> None:
    step = tmp_path / "solid.step"
    _write_box_step(step, 100.0, 40.0, 30.0)

    config = MechAgentConfig().model_copy(
        update={"mesher": MechAgentConfig().mesher.model_copy(update={"min_quality": 0.25})}
    )
    params = GeometryAgent(config, tmp_path).to_model_params(
        step, "材料钢，左端固定，右端承受10MPa轴向拉伸"
    )
    params = params.model_copy(
        update={
            "mesh": params.mesh.model_copy(
                update={
                    "seed_size": 20.0,
                    "element_type": ElementType.C3D4,
                    "local_size_fields": [
                        MeshSizeFieldSpec(region="root", size=4.0, distance=12.0),
                        MeshSizeFieldSpec(region="tip", size=6.0, distance=14.0),
                    ],
                }
            )
        }
    )

    output = MeshAgent(config, tmp_path / "mesh-local-size-multiple").generate_with_trace(params)

    assert output.mesh_result.success is True
    assert [item["region"] for item in output.mesh_result.metadata["local_size_fields"]] == [
        "root",
        "tip",
    ]


def test_cad_mesh_rejects_unresolved_local_size_region(tmp_path: Path) -> None:
    step = tmp_path / "solid.step"
    _write_box_step(step, 100.0, 40.0, 30.0)

    config = MechAgentConfig()
    params = GeometryAgent(config, tmp_path).to_model_params(
        step, "材料钢，左端固定，右端承受10MPa轴向拉伸"
    )
    params = params.model_copy(
        update={
            "mesh": params.mesh.model_copy(
                update={
                    "local_size_fields": [
                        MeshSizeFieldSpec(region="unresolved", size=4.0, distance=12.0)
                    ]
                }
            )
        }
    )

    result = MeshAgent(config, tmp_path / "mesh-local-size-failure").generate(params)

    assert result.success is False
    assert "局部网格尺寸场无效" in (result.error_message or "")
    assert "没有唯一的 CAD 拓扑绑定" in (result.error_message or "")


def test_cad_mesh_rejects_local_size_region_alias_duplicates(tmp_path: Path) -> None:
    step = tmp_path / "solid.step"
    _write_box_step(step, 100.0, 40.0, 30.0)

    config = MechAgentConfig()
    params = GeometryAgent(config, tmp_path).to_model_params(
        step, "材料钢，左端固定，右端承受10MPa轴向拉伸"
    )
    params = params.model_copy(
        update={
            "mesh": params.mesh.model_copy(
                update={
                    "local_size_fields": [
                        MeshSizeFieldSpec(region="root", size=4.0, distance=12.0),
                        MeshSizeFieldSpec(region="x_min", size=3.0, distance=10.0),
                    ]
                }
            )
        }
    )

    result = MeshAgent(config, tmp_path / "mesh-local-size-duplicate").generate(params)

    assert result.success is False
    assert "区域 x_min 与已有局部尺寸场区域重复" in (result.error_message or "")


def test_cad_mesh_rejects_geometry_validation_not_ready(tmp_path: Path) -> None:
    step = tmp_path / "solid.step"
    _write_box_step(step, 100.0, 40.0, 30.0)

    config = MechAgentConfig()
    params = GeometryAgent(config, tmp_path).to_model_params(
        step, "材料钢，左端固定，右端承受10MPa轴向拉伸"
    )
    cad_geometry = dict(params.metadata["cad_geometry"])
    validation = dict(cad_geometry["geometry_validation"])
    validation["execution_ready"] = False
    validation["blockers"] = ["测试校验阻断"]
    cad_geometry["geometry_validation"] = validation
    bad_params = params.model_copy(
        update={"metadata": {**params.metadata, "cad_geometry": cad_geometry}}
    )

    output = MeshAgent(config, tmp_path / "mesh-validation-blocked").generate_with_trace(bad_params)

    assert output.mesh_result.success is False
    assert "几何校验未达到可执行状态" in (output.mesh_result.error_message or "")


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("source_size", 0, "源文件大小"),
        ("topology_digest", "0" * 64, "拓扑摘要"),
    ],
)
def test_cad_mesh_rejects_artifact_contract_drift(
    tmp_path: Path, field: str, value: object, message: str
) -> None:
    step = tmp_path / "solid.step"
    _write_box_step(step, 100.0, 40.0, 30.0)

    config = MechAgentConfig()
    params = GeometryAgent(config, tmp_path).to_model_params(
        step, "材料钢，左端固定，右端承受10MPa轴向拉伸"
    )
    cad_geometry = dict(params.metadata["cad_geometry"])
    artifact = dict(cad_geometry["artifact"])
    artifact[field] = value
    cad_geometry["artifact"] = artifact
    bad_params = params.model_copy(
        update={"metadata": {**params.metadata, "cad_geometry": cad_geometry}}
    )

    output = MeshAgent(config, tmp_path / f"mesh-artifact-{field}").generate_with_trace(bad_params)

    assert output.mesh_result.success is False
    assert message in (output.mesh_result.error_message or "")


def test_cad_mesh_rejects_topology_digest_drift(tmp_path: Path) -> None:
    step = tmp_path / "solid.step"
    _write_box_step(step, 100.0, 40.0, 30.0)

    config = MechAgentConfig()
    params = GeometryAgent(config, tmp_path).to_model_params(
        step, "材料钢，左端固定，右端承受10MPa轴向拉伸"
    )
    cad_geometry = dict(params.metadata["cad_geometry"])
    cad_geometry["topology_digest"] = "0" * 64
    bad_params = params.model_copy(
        update={"metadata": {**params.metadata, "cad_geometry": cad_geometry}}
    )
    output = MeshAgent(config, tmp_path / "mesh-drift").generate_with_trace(bad_params)

    assert output.mesh_result.success is False
    assert "拓扑摘要" in (output.mesh_result.error_message or "")


def test_cad_mesh_rejects_low_confidence_region_mapping(tmp_path: Path) -> None:
    step = tmp_path / "solid.step"
    _write_box_step(step, 100.0, 40.0, 30.0)

    config = MechAgentConfig()
    params = GeometryAgent(config, tmp_path).to_model_params(
        step, "材料钢，左端固定，右端承受10MPa轴向拉伸"
    )
    cad_geometry = dict(params.metadata["cad_geometry"])
    candidates = [dict(item) for item in cad_geometry["region_candidates"]]
    candidates[0]["confidence"] = 0.79
    cad_geometry["region_candidates"] = candidates
    bad_params = params.model_copy(
        update={"metadata": {**params.metadata, "cad_geometry": cad_geometry}}
    )

    output = MeshAgent(config, tmp_path / "mesh-low-confidence").generate_with_trace(bad_params)

    assert output.mesh_result.success is False
    assert "区域没有映射" in (output.mesh_result.error_message or "")


def test_cad_direct_mesh_preserves_multi_solid_assembly_regions(tmp_path: Path) -> None:
    step = tmp_path / "assembly.step"
    _write_assembly_step(step)

    config = MechAgentConfig()
    params = GeometryAgent(config, tmp_path).to_model_params(
        step, "材料钢，左端固定，右端承受10MPa轴向拉伸"
    )
    output = MeshAgent(config, tmp_path / "mesh-assembly").generate_with_trace(params)

    assert output.mesh_result.success is True
    assert output.mesh_result.metadata["solid_count"] == 2
    assert output.mesh_result.metadata["assembly_mesh"] is True
    assert output.mesh_result.metadata["connection_semantics"] == "unconnected_parts"
    assert len(output.mesh_result.metadata["part_ids"]) == 2
    assert output.mesh_result.provenance is not None
    assert output.mesh_result.provenance.solid_count == 2
    assert output.mesh_result.provenance.connection_semantics == "unconnected_parts"
    assert output.mesh_result.metadata["region_node_sets"]["root"]
    assert output.mesh_result.metadata["region_node_sets"]["end_face"]
    assert output.mesh_result.mesh_file is not None

    assert output.model_params is not None
    model = output.model_params.model_copy(update={"mesh_file": output.mesh_result.mesh_file})
    for adapter in (
        CalculiXAdapter(SolverConfig(work_dir=tmp_path / "ccx")),
        AbaqusAdapter(SolverConfig(work_dir=tmp_path / "abaqus")),
    ):
        with pytest.raises(SolverError, match="连接或接触契约"):
            adapter.generate_input(model)


def test_multi_solid_cad_exposes_part_topology_without_execution_claim(tmp_path: Path) -> None:
    step = tmp_path / "assembly.step"
    _write_assembly_step(step)

    config = MechAgentConfig()
    analysis = GeometryAgent(config, tmp_path).analyze(step)

    assert analysis.success is True
    assert analysis.candidate is not None
    assert analysis.candidate.healing_applied is False
    assert len(analysis.candidate.parts) == 2
    assert all(len(part.face_ids) == 6 for part in analysis.candidate.parts)
    assert all(len(part.edge_ids) == 12 for part in analysis.candidate.parts)
    mapped = {item.name: item for item in analysis.candidate.region_candidates}
    assert len(mapped["x_min"].part_ids) == 1
    assert len(mapped["y_min"].part_ids) == 2
    assert mapped["y_min"].area == pytest.approx(2.0 * 40.0 * 40.0, rel=1.0e-6)

    params = GeometryAgent(config, tmp_path).to_model_params(
        step, "材料钢，左端固定，右端承受10MPa轴向拉伸"
    )
    parts = params.metadata["cad_geometry"]["parts"]
    assert len(parts) == 2
    assert {part["part_id"] for part in parts} == {
        item.part_id for item in analysis.candidate.parts
    }


@pytest.fixture
def cad_surface_model(tmp_path: Path) -> ModelParams:
    source = tmp_path / "block.step"
    _write_box_step(source, 100.0, 40.0, 30.0)
    config = MechAgentConfig()
    model = GeometryAgent(config, tmp_path).to_model_params(
        source, "材料钢，左端固定，右端承受10MPa轴向拉伸"
    )
    supports = [
        BCSpec(type=BCType.SYMMETRY, region=f"{axis}_min", dofs=[f"u{axis}"], values=[0.0])
        for axis in "xyz"
    ]
    loads = [
        LoadSpec(type=LoadType.PRESSURE, region="z_max", magnitude=2.0, direction=(0, 0, 1)),
        LoadSpec(type=LoadType.FORCE, region="Y traction", magnitude=100.0, direction=(3, 4, 0)),
        LoadSpec(type=LoadType.FORCE, region="Y traction", magnitude=50.0, direction=(0, -1, 0)),
    ]
    model = model.model_copy(update={"bcs": supports, "loads": loads})
    case = model.to_simulation_case(provenance_confidence=1.0)
    original = next(
        item
        for item in model.metadata["cad_geometry"]["region_candidates"]
        if item["name"] == "y_max"
    )
    traction = RegionSpec(
        name="Y traction",
        kind="topology",
        stable_id=original["topology_ids"][0],
        topology_ids=original["topology_ids"],
        part_ids=original["part_ids"],
        provenance=Provenance(source="user", reference="case.y_traction", confidence=1.0),
    )
    case = case.model_copy(update={"regions": {**case.regions, traction.name: traction}})
    case.ensure_execution_ready()
    source_model = case.to_model_params()
    output = MeshAgent(config, tmp_path / "mesh").generate_with_trace(source_model)
    assert output.mesh_result.success, output.mesh_result.error_message
    assert output.model_params is not None
    return output.model_params.model_copy(update={"mesh_file": output.mesh_result.mesh_file})


def test_cad_decks_apply_tractions_and_independent_dofs(
    cad_surface_model: ModelParams, tmp_path: Path
) -> None:
    # 100×40 mm 顶面的 2 MPa 牵引与 Y+ 面两个合力叠加，轴向对称约束各自独立。
    for adapter_type in (AbaqusAdapter, CalculiXAdapter):
        adapter = adapter_type(SolverConfig(work_dir=tmp_path / adapter_type.__name__))
        deck = adapter.generate_input(cad_surface_model).read_text(encoding="utf-8")
        constraints = deck.split("*BOUNDARY\n", 1)[1].split("*", 1)[0].splitlines()
        force_rows = deck.split("*CLOAD, OP=NEW\n", 1)[1].split("*", 1)[0].splitlines()
        force_components: list[list[float]] = [[], [], []]
        for row in force_rows:
            _, dof, force = row.split(", ")
            force_components[int(dof) - 1].append(float(force))
        assert [math.fsum(values) for values in force_components] == pytest.approx(
            [60.0, 30.0, 8000.0]
        )
        boundary = prepare_cad_static(cad_surface_model)
        for row in constraints:
            node, first, last, value = row.split(", ")
            assert float(value) == 0.0 and first == last
            assert boundary.nodes[int(node)][int(first) - 1] == pytest.approx(0.0)
        assert {int(row.split(", ")[1]) for row in constraints} == {1, 2, 3}


@pytest.mark.parametrize("cross_family_identity", [False, True])
def test_cad_archive_checks_compiled_mesh_beyond_manifest_hashes(
    tmp_path: Path, cross_family_identity: bool
) -> None:
    archive = tmp_path / "archive"
    archive.mkdir()
    cad = archive / "block.step"
    _write_box_step(cad, 10.0, 4.0, 3.0)
    config = MechAgentConfig()
    params = GeometryAgent(config, tmp_path / "cad").to_model_params(
        cad, "材料钢，左端固定，右端承受10MPa轴向拉伸"
    )
    meshed = MeshAgent(config, archive / "mesh").generate_with_trace(params)
    mesh = meshed.mesh_result.mesh_file
    assert meshed.mesh_result.success and mesh is not None and meshed.model_params is not None
    model = meshed.model_params.model_copy(update={"mesh_file": mesh})
    case = model.to_simulation_case(provenance_confidence=1.0)
    model = case.to_step_model_params(case.load_steps[0].step_id)
    bound = prepare_cad_static(model)
    deck = CalculiXAdapter(SolverConfig(work_dir=archive / "calculix")).generate_input(model)
    result_path = archive / "results" / "calculix.json"
    manifest_path = archive / "manifest.json"
    result = {
        "success": True,
        "solver_version": "2.23",
        "job_name": deck.stem,
        "nodes": {str(label): xyz for label, xyz in bound.nodes.items()},
        "elements": {str(label): row for label, row in bound.elements.items()},
        "element_types": dict.fromkeys(map(str, bound.elements), bound.element_type.value),
        "cad_element_parts": {str(label): part for label, part in bound.element_parts.items()},
        "cad_mesh_sha256": bound.mesh_sha256,
        "cad_continuum_digest": compute_cad_continuum_digest(case),
        "physical_case_digest": "a" * 64,
        "load_steps": [step.model_dump(mode="json") for step in case.load_steps],
    }
    if cross_family_identity:
        result["cad_physics_digest"] = compute_cad_physics_digest(case)
        result["physical_case_digest"] = compute_physical_case_digest(
            case, input_mesh_sha256=bound.mesh_sha256
        )
    archive_data = {
        "schema_version": 1,
        "status": "passed",
        "source": cad.name,
        "source_sha256": sha256(cad),
        "mesh": {
            "file": mesh.name,
            "sha256": sha256(mesh),
            "metadata": {"quality_metric": "min_sicn", "direct_cad": True},
            "quality": {"min_sicn": 0.5},
        },
        "case": case.model_dump(mode="json"),
        "result_artifacts": {"calculix": "results/calculix.json"},
        "provenance": runtime_provenance(tool_versions={"calculix": "2.23"}),
    }

    def seal_archive() -> None:
        atomic_json(result_path, {**result, "input_sha256": sha256(deck)})
        atomic_json(manifest_path, {**archive_data, "artifacts": artifact_records(archive)})
        assert verify_manifest(manifest_path, require_provenance=True) == []

    seal_archive()
    assert read_cad_result_archive(manifest_path, "calculix", 0.3).mesh.nodes == bound.nodes
    if cross_family_identity:
        digest = result["physical_case_digest"]
        result["physical_case_digest"] = "a" * 64
        seal_archive()
        with pytest.raises(ValueError, match="CAD 物理身份"):
            read_cad_result_archive(manifest_path, "calculix", 0.3)
        result["physical_case_digest"] = digest
    lines = deck.read_text(encoding="utf-8").splitlines()
    first_node = lines.index("*NODE") + 1
    label, _, y, z = lines[first_node].split(",")
    lines[first_node] = f"{label}, 0.125,{y},{z}"
    deck.write_text("\n".join(lines) + "\n", encoding="utf-8")
    seal_archive()
    with pytest.raises(ValueError, match="已执行 INP 中的网格"):
        read_cad_result_archive(manifest_path, "calculix", 0.3)


@pytest.mark.parametrize(
    ("region", "magnitude", "z_position", "total"),
    [("z_max", 2.0, 30.0, -8000.0), ("z_min", 2.0, 0.0, 8000.0), ("z_max", -2.0, 30.0, 8000.0)],
)
def test_cad_normal_pressure_uses_material_side_and_signed_magnitude(
    cad_surface_model: ModelParams, region: str, magnitude: float, z_position: float, total: float
) -> None:
    load = LoadSpec(type=LoadType.NORMAL_PRESSURE, magnitude=magnitude, region=region)
    boundary = prepare_cad_static(cad_surface_model.model_copy(update={"loads": [load]}))
    assert boundary.applied_resultant == pytest.approx((0.0, 0.0, total))
    assert boundary.nodal_loads
    assert all(
        dof == 3 and force * total > 0 and boundary.nodes[node][2] == pytest.approx(z_position)
        for (node, dof), force in boundary.nodal_loads.items()
    )


def test_cad_reaction_balance_uses_load_scale_when_net_force_cancels(
    cad_surface_model: ModelParams,
) -> None:
    loads = [
        LoadSpec(type=LoadType.NORMAL_PRESSURE, magnitude=2.0, region=region)
        for region in ("z_min", "z_max")
    ]
    model = cad_surface_model.model_copy(update={"loads": loads})
    boundary = prepare_cad_static(model)
    assert boundary.applied_resultant == pytest.approx((0.0, 0.0, 0.0), abs=1.0e-7)
    reactions = {str(node): [0.0, 0.0, 0.0] for node, _ in boundary.constrained}
    z_support = next(str(node) for node, dof in boundary.constrained if dof == 3)
    reactions[z_support][2] = 1.0
    result = {
        "success": True,
        "cad_mesh_sha256": boundary.mesh_sha256,
        "nodes": {str(key): value for key, value in boundary.nodes.items()},
        "fields": {"reaction_force": {"values": reactions, "source": "RF"}},
    }
    tolerance = ComparisonTolerance(relative=1.0e-3, absolute=1.0e-6)
    report = evaluate_reaction_balance(result, model, tolerance=tolerance)
    assert report.reference_force_n == pytest.approx(16000.0)
    assert report.status == "passed"
    reactions[z_support][2] = 25.0
    assert evaluate_reaction_balance(result, model, tolerance=tolerance).status == "failed"


def test_cad_decks_require_mesh_and_case_binding(
    cad_surface_model: ModelParams, tmp_path: Path
) -> None:
    metadata = dict(cad_surface_model.metadata)
    bindings = dict(metadata["case_regions"])
    bindings["Y traction"] = {**bindings["Y traction"], "kind": "unknown"}
    mismatched = cad_surface_model.model_copy(
        update={"metadata": {**metadata, "case_regions": bindings}}
    )
    underconstrained = cad_surface_model.model_copy(update={"bcs": cad_surface_model.bcs[:1]})
    for adapter_type in (AbaqusAdapter, CalculiXAdapter):
        adapter = adapter_type(SolverConfig(work_dir=tmp_path / adapter_type.__name__))
        with pytest.raises(SolverError, match="缺少直接网格文件"):
            adapter.generate_input(cad_surface_model.model_copy(update={"mesh_file": None}))
        with pytest.raises(SolverError, match="缺少与案例一致的面网格绑定"):
            adapter.generate_input(mismatched)
        with pytest.raises(SolverError, match="未消除六个刚体自由度"):
            adapter.generate_input(underconstrained)
    result = {"success": True, "fields": {}}
    balance = evaluate_reaction_balance(
        result, cad_surface_model.model_copy(update={"mesh_file": None})
    )
    assert balance.status == "unverified"
    assert balance.applied_resultant is None


def test_cad_compiler_rejects_interior_triangle_even_if_named_face(
    cad_surface_model: ModelParams, tmp_path: Path
) -> None:
    # 两个四面体共用 (1,2,3)；三个节点都可出现在同一命名集合中。
    lines = [
        "*NODE",
        "1, 0, 0, 0",
        "2, 1, 0, 0",
        "3, 0, 1, 0",
        "4, 0, 0, 1",
        "5, 0, 0, -1",
        "*ELEMENT, TYPE=C3D4, ELSET=EALL",
        "1, 1, 2, 3, 4",
        "2, 1, 3, 2, 5",
        "*NSET, NSET=X_MIN",
        "1, 2, 3",
    ]
    model = cad_surface_model
    cad = model.metadata["cad_geometry"]
    candidate = next(item for item in cad["region_candidates"] if item["name"] == "z_max")
    face_id = candidate["topology_ids"][0]
    entity = next(item for item in cad["topology_entities"] if item["stable_id"] == face_id)
    regions = {name: item["topology_ids"] for name, item in model.metadata["case_regions"].items()}
    regions["y_traction"] = regions.pop("Y traction")
    mesh = tmp_path / "interior.inp"
    mesh.write_text(
        "\n".join(
            encode_boundary_map(
                lines,
                source_sha256=cad["source_sha256"],
                topology_digest=cad["topology_digest"],
                regions=regions,
                faces={
                    face_id: CADSurfaceMesh(
                        part_id=candidate["part_ids"][0],
                        cad_area_mm2=entity["measure"],
                        triangles=[(1, 2, 3)],
                    )
                },
            )
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="非外部面片"):
        prepare_cad_static(model.model_copy(update={"mesh_file": mesh}))


def test_cad_equilibrium_requires_matching_mesh_and_all_support_components(
    cad_surface_model: ModelParams,
) -> None:
    boundary = prepare_cad_static(cad_surface_model)
    reactions = {str(node): [50.0, 50.0, 50.0] for node, _ in boundary.constrained}
    # 未约束分量特意包含无关值，CAD 评价只读取输入约束所指向的分量。
    for node, dof in boundary.constrained:
        reactions[str(node)][dof - 1] = 0.0
    for dof, load in enumerate((60.0, 30.0, 8000.0), start=1):
        node = next(
            node for node, constrained_dof in boundary.constrained if constrained_dof == dof
        )
        reactions[str(node)][dof - 1] = -load
    result = {
        "success": True,
        "nodes": {str(key): value for key, value in boundary.nodes.items()},
        "fields": {"reaction_force": {"values": reactions, "source": "RF"}},
    }
    assert evaluate_reaction_balance(result, cad_surface_model).status == "unverified"
    result["cad_mesh_sha256"] = boundary.mesh_sha256
    assert evaluate_reaction_balance(result, cad_surface_model).status == "passed"
    reactions.pop(next(iter(reactions)))
    assert evaluate_reaction_balance(result, cad_surface_model).status == "unverified"


@pytest.mark.real_solver
def test_cad_to_solve_closed_loop(tmp_path: Path) -> None:
    step = tmp_path / "beam.step"
    _write_box_step(step, 1000.0, 40.0, 40.0)

    analysis = GeometryAgent(MechAgentConfig(), tmp_path).analyze(step)
    assert analysis.candidate is not None
    request = build_static_request_from_geometry(
        analysis.candidate, "材料钢，一端固支，端部向下1000N集中力"
    )

    agent = MechAgent.from_config("config/mechagent.yaml")
    agent.config = agent.config.model_copy(
        update={"output": agent.config.output.model_copy(update={"output_dir": tmp_path / "runs"})}
    )
    result = agent.run(request)

    summary = result.summary
    assert summary["success"] is True
    solver_result = summary["tasks"][0]["solver_result"]
    assert solver_result["success"] is True
    assert solver_result["quantity"] == "tip_deflection"
    assert solver_result["predicted"] == pytest.approx(7.45, rel=0.05)
