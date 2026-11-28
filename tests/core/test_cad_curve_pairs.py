"""用真实 CAD 网格核对边配对、载荷积分及求解输入绑定。"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from scripts.run_cad_topology_case import (
    _SECTOR_ANGLE,
    _SECTOR_HEIGHT,
    _SECTOR_INNER_RADIUS,
    _SOLID_BOUNDS,
    _pressure_sector_case,
    _write_fixture_geometry,
)

from mechagent.config import MechAgentConfig, MesherSettings
from mechagent.core import (
    compute_cad_continuum_digest,
    compute_case_digest,
    compute_physical_case_digest,
)
from mechagent.core.cad import CADTopologyEntity
from mechagent.core.cad_mesh import prepare_cad_static
from mechagent.core.models import (
    CADCurvePairSpec,
    ElementType,
    MeshSizeFieldSpec,
    MeshSpec,
    SimulationCase,
    UnitSystem,
)
from mechagent.orchestrator.agents import GeometryAgent
from mechagent.orchestrator.agents.mesh import MeshAgent
from mechagent.orchestrator.llm_advisor import AgentLLMTrace


@pytest.fixture
def paired_pressure_case(tmp_path: Path) -> SimulationCase:
    source = tmp_path / "sector.step"
    _write_fixture_geometry(source, "pressure_sector")
    analysis = GeometryAgent(MechAgentConfig(), tmp_path / "cad").analyze(source)
    assert analysis.candidate is not None
    candidate = analysis.candidate
    height = _SECTOR_HEIGHT
    length = _SECTOR_INNER_RADIUS * _SECTOR_ANGLE
    arcs = sorted(
        (
            curve
            for curve in candidate.topology_entities
            if curve.dimension == 1
            and math.isclose(curve.measure, length, rel_tol=1e-8)
            and math.isclose(curve.bbox_min[2], curve.bbox_max[2], abs_tol=1e-6)
        ),
        key=lambda curve: curve.bbox_min[2],
    )
    assert len(arcs) == 2
    pair = CADCurvePairSpec(
        reference_topology_id=arcs[0].stable_id,
        target_topology_id=arcs[1].stable_id,
        translation=(0.0, 0.0, height),
    )
    case = _pressure_sector_case(candidate, 1.35)
    mesh = case.model.mesh.model_copy(
        update={
            "local_size_fields": [MeshSizeFieldSpec(region="bore", size=0.70, distance=12.0)],
            "translated_curve_pairs": [pair],
        }
    )
    return case.model_copy(update={"model": case.model.model_copy(update={"mesh": mesh})})


def test_paired_pressure_mesh_retains_nodes_and_integrates_load(
    paired_pressure_case: SimulationCase, tmp_path: Path
) -> None:
    case = paired_pressure_case
    config = MechAgentConfig(mesher=MesherSettings(cad_volume_optimization="netgen"))
    output = MeshAgent(config, tmp_path / "mesh").generate_with_trace(case.attach_region_contract())
    mesh = output.mesh_result
    assert mesh.success, mesh.error_message
    assert mesh.mesh_file is not None and mesh.provenance is not None
    (mapping,) = mesh.provenance.translated_curve_pairs
    assert mapping.spec == case.model.mesh.translated_curve_pairs[0]
    # 两条弧各保留多段网格，并使用不同的节点编号。
    assert len(mapping.node_pairs) > 2
    assert set(dict(mapping.node_pairs)).isdisjoint(dict(mapping.node_pairs).values())
    assert mapping.max_offset_error_mm < 1e-8
    assert output.model_params is not None
    model = output.model_params.model_copy(update={"mesh_file": mesh.mesh_file})
    boundaries = prepare_cad_static(model)
    radial = model.loads[0].magnitude * _SECTOR_INNER_RADIUS * _SECTOR_HEIGHT
    assert boundaries.applied_resultant == pytest.approx((radial, radial, 0.0), abs=1e-8, rel=0)

    # 案例未声明该离散约束时，不能复用带配对的网格。
    unpaired = model.mesh.model_copy(update={"translated_curve_pairs": []})
    with pytest.raises(ValueError, match="边配对与案例声明不一致"):
        prepare_cad_static(model.model_copy(update={"mesh": unpaired}))


@pytest.mark.parametrize("element_type", [ElementType.C3D4, ElementType.C3D10])
def test_cad_mesh_pairs_translated_line_segments(tmp_path: Path, element_type: ElementType) -> None:
    source = tmp_path / "box.step"
    _write_fixture_geometry(source, "box")
    config = MechAgentConfig()
    model = GeometryAgent(config, tmp_path / "cad").to_model_params(
        source, "材料钢，左端固定，右端承受10MPa轴向拉伸"
    )
    length, width, _ = _SOLID_BOUNDS
    edges = [
        CADTopologyEntity.model_validate(item)
        for item in model.metadata["cad_geometry"]["topology_entities"]
        if item["dimension"] == 1 and math.isclose(item["measure"], length, rel_tol=1e-8)
    ]
    low, high = sorted(
        (edge for edge in edges if math.isclose(edge.center[2], 0.0, abs_tol=1e-6)),
        key=lambda edge: edge.center[1],
    )
    pair = CADCurvePairSpec(
        reference_topology_id=low.stable_id,
        target_topology_id=high.stable_id,
        translation=(0.0, width, 0.0),
    )
    spec = MeshSpec(element_type=element_type, seed_size=10.0, translated_curve_pairs=[pair])
    result = MeshAgent(config, tmp_path / "mesh").generate(model.model_copy(update={"mesh": spec}))
    assert result.success, result.error_message
    assert result.provenance is not None
    (mapping,) = result.provenance.translated_curve_pairs
    assert len(mapping.node_pairs) > 2
    assert mapping.max_offset_error_mm < 1e-8


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"translation": (0.0, 0.0, 10.0)}, "平移下不全等"),
        ({"target_topology_id": "absent-curve"}, "当前 CAD 拓扑中的两条边"),
    ],
)
def test_cad_mesh_rejects_invalid_pair_before_export(
    paired_pressure_case: SimulationCase, tmp_path: Path, changes: dict[str, object], message: str
) -> None:
    case = paired_pressure_case
    pair = case.model.mesh.translated_curve_pairs[0]
    mesh = case.model.mesh.model_copy(
        update={"translated_curve_pairs": [pair.model_copy(update=changes)]}
    )
    model = case.attach_region_contract(case.model.model_copy(update={"mesh": mesh}))
    result = MeshAgent(MechAgentConfig(), tmp_path / "mesh").generate(model)
    assert not result.success and result.mesh_file is None
    assert message in (result.error_message or "")
    assert not list((tmp_path / "mesh").glob("*.inp"))


def test_cad_curve_pair_uses_length_units_and_only_changes_discrete_identity(
    paired_pressure_case: SimulationCase,
) -> None:
    case = paired_pressure_case
    mesh = case.model.mesh.model_copy(update={"translated_curve_pairs": []})
    unpaired = case.model_copy(update={"model": case.model.model_copy(update={"mesh": mesh})})
    assert compute_case_digest(case) != compute_case_digest(unpaired)
    assert compute_physical_case_digest(case) != compute_physical_case_digest(unpaired)
    continuum = compute_cad_continuum_digest(case)
    assert continuum is not None and continuum == compute_cad_continuum_digest(unpaired)
    converted = UnitSystem(length="cm").to_canonical_model(case.model)
    assert converted.mesh.translated_curve_pairs[0].translation == pytest.approx(
        (0.0, 0.0, 10.0 * _SECTOR_HEIGHT)
    )


@pytest.mark.parametrize(
    ("proposal", "expected_seed", "error"),
    [
        ({"seed_size": 1.25, "element_type": "C3D4"}, 1.25, None),
        ({"seed_size": 0.60, "element_type": "C3D4"}, 1.35, "不能大于全局 seed_size"),
        ({"seed_size": 1.25, "element_type": "C3D8R"}, 1.35, "gmsh-cad-inp"),
        ({"seed_size": True, "element_type": "C3D4"}, 1.35, "LLM 网格尺寸"),
    ],
)
def test_cad_mesh_agent_enforces_adapter_and_local_constraints_on_llm_proposals(
    paired_pressure_case: SimulationCase,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    proposal: dict[str, object],
    expected_seed: float,
    error: str | None,
) -> None:
    case = paired_pressure_case
    config = MechAgentConfig(mesher=MesherSettings(cad_volume_optimization="netgen"))
    agent = MeshAgent(config, tmp_path / "mesh")
    trace = AgentLLMTrace(agent="MeshAgent", used=True, response=json.dumps(proposal))
    monkeypatch.setattr(agent.advisor, "complete", lambda *_: trace)
    output = agent.generate_with_trace(case.attach_region_contract())
    assert output.mesh_result.success, output.mesh_result.error_message
    provenance = output.mesh_result.provenance
    assert provenance is not None
    assert provenance.seed_size_mm == expected_seed
    assert provenance.element_type == "C3D4"
    assert [
        item.spec for item in provenance.translated_curve_pairs
    ] == case.model.mesh.translated_curve_pairs
    if error is None:
        assert output.mesh_llm_trace.error is None
    else:
        assert error in (output.mesh_llm_trace.error or "")
