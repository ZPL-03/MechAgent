"""圆筒原生积分点覆盖、参考误差和体积权重测试。"""

from __future__ import annotations

import math
from typing import Any

import pytest

from mechagent.core.cad_mesh import CADStaticBoundaries
from mechagent.core.cad_stress import NativePressureStressFrame, evaluate_cylinder_native_stress
from mechagent.core.exceptions import SolverError
from mechagent.core.integration_points import GLOBAL_CARTESIAN, POINT_COORDINATES
from mechagent.core.models import (
    AnalysisSpec,
    AnalysisType,
    BCSpec,
    BCType,
    ElementType,
    GeometrySpec,
    GeometryType,
    LoadSpec,
    LoadStepSpec,
    LoadType,
    MaterialSpec,
    MeshSpec,
    ModelParams,
    SimulationCase,
)

_INNER = "10@ip1"
_OUTER = "20@ip1"


def _mesh() -> CADStaticBoundaries:
    return CADStaticBoundaries(
        mesh_lines=[],
        mesh_sha256="",
        nodes={
            1: (15.0, -0.25, 0.0),
            2: (16.0, -0.25, 0.0),
            3: (15.0, 0.75, 0.0),
            4: (15.0, -0.25, 1.0),
            5: (21.0, -0.75, 0.0),
            6: (22.0, -0.75, 0.0),
            7: (21.0, 2.25, 0.0),
            8: (21.0, -0.75, 7.0),
        },
        constrained=set(),
        nodal_loads={},
        applied_resultant=(0.0, 0.0, 0.0),
        reference_force_n=0.0,
        elements={10: (1, 2, 3, 4), 20: (5, 6, 7, 8)},
        element_type=ElementType.C3D4,
        assembly=None,
        materials_by_part={},
        element_parts={},
        surface_faces={},
        unmapped_exterior_nodes=frozenset(),
    )


def _fixture() -> tuple[SimulationCase, list[dict[str, Any]]]:
    model = ModelParams(
        geometry=GeometrySpec(
            type=GeometryType.SOLID, dimensions={"length": 30.0, "width": 30.0, "height": 12.0}
        ),
        material=MaterialSpec(E=210000.0, nu=0.3, rho=7.85e-9),
        loads=[LoadSpec(type=LoadType.NORMAL_PRESSURE, region="x_max", magnitude=10.0)],
        bcs=[BCSpec(type=BCType.SYMMETRY, region="x_min", dofs=["ux"], values=[0.0])],
        mesh=MeshSpec(element_type=ElementType.C3D4, seed_size=1.0),
        analysis=AnalysisSpec(type=AnalysisType.STATIC),
    )
    case = model.to_simulation_case().model_copy(
        update={
            "load_steps": [
                LoadStepSpec(step_id=step, sequence=i, load_scale=scale)
                for i, (step, scale) in enumerate(
                    (("full", 1.0), ("half", 0.5), ("unload", 0.0)), 1
                )
            ]
        },
    )
    rows = []
    for step in case.load_steps:
        a = 10.0 * step.load_scale / 3.0
        values = {}
        for label, radius, error in ((_INNER, 15.25, 0.6), (_OUTER, 21.25, 0.12)):
            b_over_r2 = 900.0 * a / radius**2
            # 积分点在 x 轴上，全局 xx、yy 分别等于径向和环向应力。
            values[label] = [
                a - b_over_r2 + error * step.load_scale,
                a + b_over_r2,
                0.0,
                2.0 * case.model.material.nu * a,
                0.0,
                0.0,
            ]
        rows.append(
            {
                "step_name": step.step_id,
                "step_index": step.sequence,
                "total_time": float(step.sequence),
                "frame_index": 1,
                "frame_role": "solution",
                POINT_COORDINATES: {
                    "location": "integration_point",
                    "unit": "mm",
                    "basis": GLOBAL_CARTESIAN,
                    "components": ["x", "y", "z"],
                    "values": {_INNER: [15.25, 0.0, 0.25], _OUTER: [21.25, 0.0, 1.75]},
                },
                "stress_ip": {
                    "location": "integration_point",
                    "unit": "MPa",
                    "basis": GLOBAL_CARTESIAN,
                    "components": ["S11", "S22", "S12", "S33", "S13", "S23"],
                    "values": values,
                },
            }
        )
    return case, rows


def _evaluate(
    case: SimulationCase, frames: list[dict[str, Any]]
) -> list[NativePressureStressFrame]:
    return evaluate_cylinder_native_stress(
        case,
        _mesh(),
        {"field_history": frames},
        inner_radius_mm=15.0,
        outer_radius_mm=30.0,
        bore_band_outer_radius_mm=18.0,
        pressure_mpa=10.0,
    )


def test_native_stress_uses_volume_weights_and_preserves_peak_location() -> None:
    full, half, unloaded = _evaluate(*_fixture())
    assert full.status == half.status == unloaded.status == "passed"
    assert full.verified_points == full.expected_points == 2
    assert full.whole and full.bore_band and full.outside_band and half.whole and unloaded.whole
    assert full.whole.component_rms_mpa == pytest.approx(math.sqrt((0.6**2 + 0.12**2) / 12))
    assert full.whole.weighted_component_rms_mpa == pytest.approx(
        math.sqrt((0.6**2 + 21 * 0.12**2) / (6 * 22))
    )
    assert full.whole.weighted_p95_point_max_mpa == pytest.approx(0.12)
    assert full.whole.peak.label == _INNER
    assert full.whole.peak.component == "sxx"
    assert full.whole.peak.xyz_mm == (15.25, 0.0, 0.25)
    assert full.bore_band.quadrature_volume_mm3 == pytest.approx(1 / 6)
    assert full.outside_band.quadrature_volume_mm3 == pytest.approx(21 / 6)
    assert half.whole.component_rms_mpa == pytest.approx(full.whole.component_rms_mpa / 2)
    assert unloaded.rms_limit_mpa == 1.0e-5
    assert unloaded.whole.component_rms_mpa == 0.0


def test_native_stress_cannot_pass_when_stress_and_coordinate_omit_same_element() -> None:
    case, rows = _fixture()
    for key in (POINT_COORDINATES, "stress_ip"):
        rows[0][key]["values"].pop(_INNER)
    full = _evaluate(case, rows)[0]
    assert full.status == "unverified"
    assert full.verified_points == 1 and full.expected_points == 2
    assert full.issues["integration_point_coordinates_unverified"] == 1
    assert full.whole is None


def test_native_stress_rejects_extra_labels_and_wrong_coordinate() -> None:
    case, rows = _fixture()
    rows[0]["stress_ip"]["values"]["25@ip1"] = [0.0] * 6
    rows[0][POINT_COORDINATES]["values"][_OUTER][0] += 0.01
    full = _evaluate(case, rows)[0]
    assert full.status == "unverified"
    assert full.issues["integration_point_centroid_mismatch"] == 1
    assert full.issues["unexpected_labels:stress"] == 1


def test_complete_over_limit_stress_is_failed() -> None:
    case, rows = _fixture()
    rows[0]["stress_ip"]["values"][_INNER][0] += 3.0
    full = _evaluate(case, rows)[0]
    assert full.status == "failed"
    assert full.verified_points == full.expected_points == 2
    assert not full.issues
    assert full.whole and full.whole.component_rms_mpa > full.rms_limit_mpa


def test_end_frame_time_must_match_declared_load_step() -> None:
    case, rows = _fixture()
    rows[1]["total_time"] = 1.5
    with pytest.raises(SolverError, match="累计时间不符合案例"):
        _evaluate(case, rows)
