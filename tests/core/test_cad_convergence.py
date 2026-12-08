"""CAD 直接网格独立性契约测试。"""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from mechagent.core.cad_convergence import (
    CADMeshConvergenceRun,
    evaluate_cad_mesh_convergence,
    local_size_field_digest,
    region_contract_digest,
)
from mechagent.core.field_sampling import mean_nodal_ux

_SOURCE = hashlib.sha256(b"source").hexdigest()
_TOPOLOGY = hashlib.sha256(b"topology").hexdigest()
_REGIONS = hashlib.sha256(b"regions").hexdigest()


def _run(seed: float, value: float, *, topology: str = _TOPOLOGY) -> CADMeshConvergenceRun:
    return CADMeshConvergenceRun(
        seed_size=seed,
        value=value,
        node_count=int(800 / seed),
        element_count=int(2000 / seed),
        quality_metric="min_sicn",
        min_quality=0.45,
        quality_threshold=0.3,
        mesh_sha256=hashlib.sha256(f"mesh-{seed}".encode()).hexdigest(),
        source_sha256=_SOURCE,
        topology_digest=topology,
        region_contract_digest=_REGIONS,
        region_node_counts={"root": 4, "end_face": 4},
        solver_success=True,
    )


def test_cad_convergence_requires_reference_for_pass() -> None:
    report = evaluate_cad_mesh_convergence(
        case_id="CAD-BOX",
        quantity="end_face_mean_ux",
        unit="mm",
        solver="calculix",
        source_sha256=_SOURCE,
        topology_digest=_TOPOLOGY,
        region_contract_digest=_REGIONS,
        runs=[_run(20.0, 0.0045), _run(10.0, 0.0047), _run(5.0, 0.00471)],
        stabilization_tolerance=0.01,
        quality_threshold=0.3,
    )
    assert report.status == "unverified"
    assert report.runs[-1].relative_change is not None


def test_cad_convergence_passes_with_reference_and_quality() -> None:
    report = evaluate_cad_mesh_convergence(
        case_id="CAD-BOX",
        quantity="end_face_mean_ux",
        unit="mm",
        solver="calculix",
        source_sha256=_SOURCE,
        topology_digest=_TOPOLOGY,
        region_contract_digest=_REGIONS,
        runs=[_run(20.0, 0.0045), _run(10.0, 0.0047), _run(5.0, 0.00471)],
        stabilization_tolerance=0.01,
        quality_threshold=0.3,
        reference=0.0047619,
        reference_tolerance=0.03,
    )
    assert report.status == "passed"
    assert report.failure_reasons == []


def test_cad_convergence_rejects_quality_metric_and_region_drift() -> None:
    runs = [
        _run(20.0, 0.0045),
        _run(10.0, 0.0047).model_copy(
            update={"quality_metric": "scaled_jacobian", "region_node_counts": {"root": 8}}
        ),
    ]
    report = evaluate_cad_mesh_convergence(
        case_id="CAD-BOX",
        quantity="end_face_mean_ux",
        unit="mm",
        solver="calculix",
        source_sha256=_SOURCE,
        topology_digest=_TOPOLOGY,
        region_contract_digest=_REGIONS,
        runs=runs,
        stabilization_tolerance=0.1,
        quality_threshold=0.3,
        reference=0.0047,
        reference_tolerance=0.1,
    )
    assert report.status == "failed"
    assert any("质量指标" in reason for reason in report.failure_reasons)
    assert any("区域名称" in reason for reason in report.failure_reasons)


def test_cad_convergence_rejects_unknown_schema_version() -> None:
    report = evaluate_cad_mesh_convergence(
        case_id="CAD-BOX",
        quantity="end_face_mean_ux",
        unit="mm",
        solver="calculix",
        source_sha256=_SOURCE,
        topology_digest=_TOPOLOGY,
        region_contract_digest=_REGIONS,
        runs=[_run(20.0, 0.0045), _run(10.0, 0.0047)],
        stabilization_tolerance=0.1,
        quality_threshold=0.3,
    )
    payload = report.model_dump(mode="json")
    assert type(report).model_validate(payload) == report
    with pytest.raises(ValueError, match="schema_version"):
        type(report).model_validate(payload | {"schema_version": 99})


def test_cad_convergence_rejects_identity_drift() -> None:
    with pytest.raises(ValueError, match="同一源文件、拓扑摘要和区域契约"):
        evaluate_cad_mesh_convergence(
            case_id="CAD-BOX",
            quantity="end_face_mean_ux",
            unit="mm",
            solver="calculix",
            source_sha256=_SOURCE,
            topology_digest=_TOPOLOGY,
            region_contract_digest=_REGIONS,
            runs=[
                _run(20.0, 0.0045),
                _run(10.0, 0.0047, topology=hashlib.sha256(b"drift").hexdigest()),
            ],
            stabilization_tolerance=0.01,
            quality_threshold=0.3,
        )


def test_region_contract_digest_is_order_independent() -> None:
    assert region_contract_digest({"root": {"id": 1}, "end_face": {"id": 2}}) == (
        region_contract_digest({"end_face": {"id": 2}, "root": {"id": 1}})
    )


@pytest.mark.parametrize(
    ("update", "reason"),
    [
        ({"mesh_sha256": hashlib.sha256(b"mesh-20.0").hexdigest()}, "重复使用已有网格"),
        ({"element_count": 99}, "未超过前一档"),
    ],
)
def test_stable_scalar_requires_actual_mesh_refinement(update: dict[str, Any], reason: str) -> None:
    report = evaluate_cad_mesh_convergence(
        case_id="CAD-BOX",
        quantity="end_face_mean_ux",
        unit="mm",
        solver="calculix",
        source_sha256=_SOURCE,
        topology_digest=_TOPOLOGY,
        region_contract_digest=_REGIONS,
        runs=[_run(20.0, 0.0047), _run(10.0, 0.0047).model_copy(update=update)],
        stabilization_tolerance=0.01,
        quality_threshold=0.3,
        reference=0.0047,
        reference_tolerance=0.01,
    )
    assert report.status == "failed"
    assert any(reason in failure for failure in report.failure_reasons)


def test_region_displacement_uses_every_selected_node_once() -> None:
    field = {
        "location": "node",
        "unit": "mm",
        "components": ["ux", "uy", "uz"],
        "values": {"1": [-2, 1, 0], "2": [4, 0, 0], "3": [30, 2, 0]},
    }
    assert mean_nodal_ux(field, [1, 2]) == 1.0
    with pytest.raises(ValueError, match="节点 4"):
        mean_nodal_ux(field, [1, 4])
    with pytest.raises(ValueError, match="重复标签"):
        mean_nodal_ux(field, [1, 1, 2])
    with pytest.raises(ValueError, match="节点 2"):
        mean_nodal_ux({**field, "values": {"1": [-2, 1, 0], "2": [4, float("nan"), 0]}}, [1, 2])
    with pytest.raises(ValueError, match="单位为 mm"):
        mean_nodal_ux({**field, "unit": "m"}, [1, 2])


def test_local_size_field_digest_is_order_independent() -> None:
    assert local_size_field_digest({"root": {"size": 2.0}}) == local_size_field_digest(
        {"root": {"size": 2.0}}
    )


def test_cad_convergence_requires_matching_local_size_contract() -> None:
    digest = local_size_field_digest({"root": {"size_mm": 2.0, "distance_mm": 8.0}})
    with pytest.raises(ValueError, match="同一源文件、拓扑摘要和区域契约"):
        evaluate_cad_mesh_convergence(
            case_id="CAD-BOX",
            quantity="end_face_mean_ux",
            unit="mm",
            solver="calculix",
            source_sha256=_SOURCE,
            topology_digest=_TOPOLOGY,
            region_contract_digest=_REGIONS,
            runs=[
                _run(20.0, 0.0045).model_copy(update={"local_size_field_digest": digest}),
                _run(10.0, 0.0047).model_copy(update={"local_size_field_digest": ""}),
            ],
            stabilization_tolerance=0.1,
            quality_threshold=0.3,
            local_size_field_digest=digest,
        )
