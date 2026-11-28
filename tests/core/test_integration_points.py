"""原生积分点的时空对应与结果位置契约。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from mechagent.core.adapters.calculix import _attach_dat_fields
from mechagent.core.compare import compare_backend_results, compare_backend_step_fields
from mechagent.core.exceptions import SolverError
from mechagent.core.integration_points import POINT_COORDINATES
from mechagent.core.models import CoordinateSystem, ResultFieldSpec, SimulationCase
from mechagent.core.results import attach_case_result_fields, compute_mesh_digest
from mechagent.core.validation import tc04_model_params


def _result(*, engineering: bool) -> dict[str, Any]:
    """两个共享同一三角面的 C3D4 单元及其原生坐标。"""

    location = {"location": "integration_point", "basis": "global_cartesian"}
    values = [1.0, 2.0, 3.0, 8.0, 12.0, 10.0] if engineering else [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
    fields = {
        POINT_COORDINATES: {
            **location,
            "unit": "mm",
            "components": ["x", "y", "z"],
            "values": {"10@ip1": [0.25, 0.25, 0.25], "11@ip1": [0.25, 0.25, -0.25]},
        },
        "strain" if engineering else "strain_ip": {
            **location,
            "unit": "",
            "shear_convention": "engineering" if engineering else "tensor",
            "components": ["E11", "E22", "E33", "E12", "E13", "E23"]
            if engineering
            else ["exx", "eyy", "ezz", "exy", "eyz", "exz"],
            "values": {"10@ip1": list(values), "11@ip1": list(values)},
        },
    }
    frame = {"frame_index": 1, "frame_role": "solution", "total_time": 2.0}
    result: dict[str, Any] = {
        "coordinate_system": CoordinateSystem().model_dump(mode="json"),
        "physical_case_digest": "a" * 64,
        "nodes": {
            "1": [0.0, 0.0, 0.0],
            "2": [1.0, 0.0, 0.0],
            "3": [0.0, 1.0, 0.0],
            "4": [0.0, 0.0, 1.0],
            "5": [0.0, 0.0, -1.0],
        },
        "elements": {"10": ["1", "2", "3", "4"], "11": ["1", "3", "2", "5"]},
        "element_types": {"10": "C3D4", "11": "C3D4"},
        "fields": fields,
        "step_results": [{"step_id": "full", "sequence": 1, "frames": [{**frame}]}],
        "field_history": [{"step_index": 1, **frame, **fields}],
    }
    result["mesh_digest"] = compute_mesh_digest(result)
    return result


def test_point_comparison_normalizes_component_layout_and_engineering_shear() -> None:
    left, right = _result(engineering=False), _result(engineering=True)
    # 两侧网格分别校验自身指纹，允许原生坐标写出精度不同。
    right["nodes"]["5"][2] -= 1.0e-8
    right["mesh_digest"] = compute_mesh_digest(right)
    assert left["mesh_digest"] != right["mesh_digest"]
    report = compare_backend_step_fields(
        left,
        right,
        left_backend="calculix",
        right_backend="abaqus",
        field_source="integration_point_fields",
        field_names=frozenset({"strain"}),
    )
    assert report.status == "passed"
    assert report.steps[0].comparison.field_results["strain"].compared_count == 2
    assert report.steps[0].comparison.max_absolute_error == 0.0
    assert right["fields"]["strain"]["values"]["10@ip1"][3:] == [8.0, 12.0, 10.0]


@pytest.mark.parametrize(
    ("defect", "reason"),
    [
        ("missing_physical_digest", "integration_point_physical_identity_missing"),
        ("mesh_digest", "integration_point_c3d4_mesh_unverified"),
        ("different_connectivity", "integration_point_mesh_mismatch"),
        ("missing_position", "integration_point_native_coordinates_missing"),
        ("partial_position", "integration_point_coordinate_coverage_incomplete"),
        ("swapped_position", "integration_point_coordinate_mismatch"),
        ("missing_point_value", "integration_point_field_coverage_incomplete"),
        ("component_labels", "integration_point_field_semantics_unverified"),
        ("wrong_tensor_shape", "integration_point_field_semantics_unverified"),
        ("frame_time_missing", "integration_point_frame_identity_missing"),
        ("frame_time_drift", "integration_point_frame_mismatch"),
    ],
)
def test_point_alignment_requires_complete_physical_evidence(defect: str, reason: str) -> None:
    left, right = _result(engineering=False), _result(engineering=True)
    field = right["fields"]["strain"]
    frame = right["step_results"][0]["frames"][0]
    coords = right["fields"][POINT_COORDINATES]["values"]
    if defect == "missing_physical_digest":
        del right["physical_case_digest"]
    elif defect == "mesh_digest":
        right["mesh_digest"] = "0" * 64
    elif defect == "different_connectivity":
        right["elements"]["11"] = ["2", "3", "1", "5"]
        right["mesh_digest"] = compute_mesh_digest(right)
    elif defect == "missing_position":
        del right["fields"][POINT_COORDINATES]
    elif defect == "partial_position":
        del coords["11@ip1"]
    elif defect == "swapped_position":
        coords["10@ip1"], coords["11@ip1"] = coords["11@ip1"], coords["10@ip1"]
    elif defect == "missing_point_value":
        # 两侧缺相同标签也不能以剩余值通过。
        del field["values"]["10@ip1"]
        del left["fields"]["strain_ip"]["values"]["10@ip1"]
    elif defect == "component_labels":
        field["components"][5] = "UNKNOWN"
    elif defect == "wrong_tensor_shape":
        field["values"]["10@ip1"] = [1.0, 2.0]
    elif defect == "frame_time_missing":
        del frame["total_time"]
    elif defect == "frame_time_drift":
        frame["total_time"] = 2.1
    report = compare_backend_results(
        left,
        right,
        left_backend="calculix",
        right_backend="abaqus",
        field_source="integration_point_fields",
        field_names=frozenset({"strain"}),
    )
    assert report.status == "unverified"
    assert report.field_results["strain"].reason == reason
    assert not report.compared_fields


def test_point_comparison_distinguishes_value_difference_from_alignment() -> None:
    left, right = _result(engineering=False), _result(engineering=True)
    right["fields"]["strain"]["values"]["10@ip1"][5] = 12.0
    report = compare_backend_results(
        left,
        right,
        left_backend="calculix",
        right_backend="abaqus",
        field_source="integration_point_fields",
        field_names=frozenset({"strain"}),
    )
    assert report.status == "failed"
    assert report.field_results["strain"].compared_count == 2
    assert report.field_results["strain"].reason == "value_difference"
    assert report.differences[0]["component"] == 4


def test_result_spec_selects_node_and_point_strain_without_overwriting_native_values() -> None:
    case = SimulationCase.from_model_params(tc04_model_params(), provenance_confidence=1.0)
    case = case.model_copy(
        update={
            "result_fields": [
                ResultFieldSpec(name="strain_node", quantity="E", location="node", component="exx"),
                ResultFieldSpec(
                    name="strain_e23", quantity="E", location="integration_point", component="e23"
                ),
            ]
        }
    )
    result = _result(engineering=False)
    result["fields"]["strain"] = {
        "location": "node",
        "unit": "",
        "values": {"1": [0.25, 0.0, 0.0]},
    }
    result["field_history"][0]["strain"] = result["fields"]["strain"]
    result = attach_case_result_fields(result, case)
    assert result["requested_fields"]["strain_node"]["values"] == {"1": 0.25}
    assert result["requested_fields"]["strain_e23"]["values"] == {"10@ip1": 5.0, "11@ip1": 5.0}
    assert result["fields"]["strain_ip"]["values"]["10@ip1"] == [1, 2, 3, 4, 5, 6]


def test_dat_points_keep_frd_nodal_fields_and_attach_only_on_matching_increment(
    tmp_path: Path,
) -> None:
    dat = tmp_path / "run.dat"
    dat.write_text(
        " S T E P 1\n INCREMENT 2\n"
        " stresses (elem, integ.pnt.,sxx,syy,szz,sxy,sxz,syz) for set EALL and time 2.0D+00\n"
        "\n10 1 1 2 3 4 5 6\n\n"
        " global coordinates (elem, integ.pnt.,x,y,z) for set EALL and time 2.0D+00\n"
        "\n10 1 .25 .25 .25\n\n",
        encoding="ascii",
    )
    stress = {"location": "node", "values": {"1": [1.0, 0.0, 0.0]}}
    parsed: dict[str, Any] = {
        "field_history": [
            {"step_index": 1, "frame_index": 1, "total_time": 1.0},
            {"step_index": 1, "frame_index": 2, "total_time": 2.0, "stress": stress},
        ]
    }
    _attach_dat_fields(parsed, dat)
    assert "stress_ip" not in parsed["field_history"][0]
    assert parsed["fields"]["stress"] == stress
    assert parsed["fields"]["stress_ip"]["values"] == {"10@ip1": [1, 2, 3, 4, 5, 6]}
    assert parsed["fields"][POINT_COORDINATES]["values"] == {"10@ip1": [0.25, 0.25, 0.25]}


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ("10 1 0.25 0.25 0.25\n10 1 0.25 0.25 0.25\n", "重复"),
        ("10 1 0.25 0.25 NaN\n", "非有限数"),
        ("10 1 0.25 0.25 0.25\n", "时间无法对应"),
    ],
)
def test_invalid_dat_point_block_does_not_produce_a_point_field(
    tmp_path: Path, rows: str, message: str
) -> None:
    dat = tmp_path / "run.dat"
    dat.write_text(
        " S T E P 1\n INCREMENT 1\n"
        " global coordinates (elem, integ.pnt.,x,y,z) for set EALL and time 2.0\n"
        f"\n{rows}\n",
        encoding="ascii",
    )
    with pytest.raises(SolverError, match=message):
        _attach_dat_fields(
            {"field_history": [{"step_index": 1, "frame_index": 1, "total_time": 1.0}]}, dat
        )
