"""跨网格场量的身份、空间覆盖和逐帧回归。"""

from __future__ import annotations

import json
import math
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError
from scripts.compare_backends import main as compare_cli

from mechagent.core.cad_convergence import (
    CADSampledConvergenceReport,
    evaluate_cad_sampled_convergence,
)
from mechagent.core.cad_mesh import CADStaticBoundaries, CADSurfaceMesh, Vec3, canonical_facet
from mechagent.core.compare import (
    BackendComparison,
    BackendStepComparison,
    FieldErrorTolerance,
    SampledElementTolerance,
    compare_backend_results,
    compare_backend_step_fields,
)
from mechagent.core.field_sampling import CommonPoint, CommonPointPlan, TetrahedronLocator
from mechagent.core.mesh_transfer import (
    MeshTransferReport,
    MeshTransferSample,
    compare_backend_mesh_fields,
)
from mechagent.core.models import CoordinateSystem, ElementType, UnitSystem
from mechagent.core.results import compute_cad_sampling_digest, compute_mesh_digest
from mechagent.core.tetrahedral import (
    TETRAHEDRON_EDGES,
    determinant,
    tetrahedron_integration_points,
    tetrahedron_jacobian,
    tetrahedron_point,
)

_PART = "solid-upper"
_LOWER = "solid-lower"


def _displacement(point: Vec3) -> Vec3:
    x, y, z = point
    # 两分区沿 z=0 共节点，u 连续，法向导数在界面突变。
    return (x + 0.2 * y, -x + y, 3.0 * z if z > 0 else 2.0 * z)


def _result(*, refined: bool, split_lower: bool = False, quadratic: bool = False) -> dict[str, Any]:
    nodes: dict[str, Vec3] = {
        "1": (0.0, 0.0, 0.0),
        "2": (1.0, 0.0, 0.0),
        "3": (0.0, 1.0, 0.0),
        "4": (0.0, 0.0, 1.0),
        "5": (0.0, 0.0, -1.0),
    }
    if refined:
        nodes["6"] = (0.25, 0.25, 0.25)
        elements = {
            "30": ["2", "3", "4", "6"],
            "40": ["1", "3", "4", "6"],
            "50": ["1", "2", "4", "6"],
            "60": ["1", "2", "3", "6"],
            "90": ["1", "2", "3", "5"],
        }
    else:
        elements = {"1": ["1", "2", "3", "4"], "2": ["1", "2", "3", "5"]}
    lower = {"90" if refined else "2"}
    if split_lower:
        corners = elements.pop(lower.pop())
        nodes["7"] = (0.25, 0.25, -0.25)
        for index in range(len(corners)):
            label = str(100 + index)
            elements[label] = [*corners[:index], *corners[index + 1 :], "7"]
            lower.add(label)
    centroid = tetrahedron_integration_points(4)[0]
    for row in elements.values():
        if determinant(tetrahedron_jacobian([nodes[label] for label in row], centroid)) < 0.0:
            row[0], row[1] = row[1], row[0]
    if quadratic:
        midpoint_labels: dict[tuple[str, ...], str] = {}
        for row in elements.values():
            for i, j in TETRAHEDRON_EDGES:
                edge = tuple(sorted((row[i], row[j])))
                if edge not in midpoint_labels:
                    middle = str(len(nodes) + 1)
                    midpoint_labels[edge] = middle
                    x, y, z = (
                        (a + b) / 2 for a, b in zip(nodes[row[i]], nodes[row[j]], strict=True)
                    )
                    nodes[middle] = (x, y, z)
                row.append(midpoint_labels[edge])
    parts = {label: _LOWER if label in lower else _PART for label in elements}
    result: dict[str, Any] = {
        "success": True,
        "case_digest": ("a" if refined else "b") * 64,
        "physical_case_digest": ("c" if refined else "d") * 64,
        "cad_continuum_digest": ("f" if quadratic else "e") * 64,
        "cad_mesh_sha256": ("3" if split_lower else "1" if refined else "2") * 64,
        "units": UnitSystem().model_dump(mode="json"),
        "coordinate_system": CoordinateSystem().model_dump(mode="json"),
        "nodes": nodes,
        "elements": elements,
        "element_types": dict.fromkeys(elements, "C3D10" if quadratic else "C3D4"),
        "cad_element_parts": parts,
        "field_history": [],
        "step_results": [],
        "load_steps": [],
    }
    for index, (name, scale) in enumerate((("full", 1.0), ("half", 0.5), ("unload", 0.0)), 1):
        field = {
            "location": "node",
            "unit": "mm",
            "components": ["U1", "U2", "U3"] if refined else ["ux", "uy", "uz"],
            "values": {
                label: [scale * v for v in _displacement(point)] for label, point in nodes.items()
            },
        }
        frame = {"frame_index": 1, "frame_role": "solution", "total_time": float(index)}
        initial = {"frame_index": 0, "frame_role": "initial", "total_time": float(index - 1)}
        if refined:
            result["field_history"].append({**initial, "step_name": name, "displacement": field})
        result["field_history"].append({**frame, "step_name": name, "displacement": field})
        result["step_results"].append(
            {"step_id": name, "sequence": index, "frames": [initial, frame] if refined else [frame]}
        )
        result["load_steps"].append({"step_id": name, "sequence": index, "increments": 1})
        result["fields"] = {"displacement": field}
    _refresh_mesh_binding(result)
    return result


def _refresh_mesh_binding(result: dict[str, Any]) -> None:
    result["mesh_digest"] = compute_mesh_digest(result)
    result["cad_sampling_digest"] = compute_cad_sampling_digest(result)


def _point(point_id: str, xyz: Vec3, part: str = _PART) -> CommonPoint:
    return CommonPoint(point_id=point_id, xyz=xyz, part_id=part)


def _plan(*points: CommonPoint) -> CommonPointPlan:
    return CommonPointPlan(
        points=points
        or (
            _point("inside-upper", (0.16, 0.20, 0.12)),
            _point("inside-lower", (0.17, 0.23, -0.24), _LOWER),
            _point("shared-edge", (0.125, 0.125, 0.125)),
        )
    )


def _compare(
    left: dict[str, Any], right: dict[str, Any], plan: CommonPointPlan | None = None
) -> BackendStepComparison:
    return compare_backend_step_fields(
        left,
        right,
        left_backend="calculix",
        right_backend="abaqus",
        field_source="sampled_displacement",
        sampling=plan or _plan(),
    )


def test_affine_solution_is_recovered_on_independent_tetrahedra() -> None:
    left, right = _result(refined=False), _result(refined=True)
    result = _compare(left, right)
    assert result.status == "passed"
    assert len(result.unmatched_frames) == 3
    assert {row.step_id for row in result.steps} == {"full", "half", "unload"}
    for row in result.steps:
        evidence = row.comparison.common_points
        assert evidence is not None
        assert evidence.left_mesh_digest != evidence.right_mesh_digest
        values = row.comparison.field_results["displacement"]
        assert values.compared_count == len(evidence.samples) == 3
        assert values.left_coverage == values.right_coverage == 1.0
        assert values.max_absolute_error is not None and values.max_absolute_error < 1.0e-14
        assert row.step_id is not None
        for sample in evidence.samples:
            scale = {"full": 1.0, "half": 0.5, "unload": 0.0}[row.step_id]
            expected = tuple(scale * v for v in _displacement(sample.point.xyz))
            assert sample.left.value_mm == pytest.approx(expected)
            assert sample.right.value_mm == pytest.approx(expected)
    assert (
        compare_backend_results(
            left, right, left_backend="calculix", right_backend="abaqus"
        ).differences[0]["reason"]
        == "physical_case_digest_mismatch"
    )


def test_sampling_rejects_exterior_wrong_part_and_material_interface() -> None:
    plan = _plan(
        _point("within", (0.16, 0.20, 0.12)),
        _point("outside", (0.8, 0.8, 0.8)),
        _point("wrong-part", (0.17, 0.23, -0.24)),
        _point("interface", (0.3, 0.2, 0.0)),
    )
    result = _compare(_result(refined=False), _result(refined=True), plan)
    assert result.status == "unverified"
    first = result.steps[0].comparison
    field = first.field_results["displacement"]
    assert field.compared_count == 1
    assert field.left_coverage == field.right_coverage == 0.25
    assert first.common_points is not None
    for sample, reason in zip(
        first.common_points.samples,
        (None, "outside_mesh", "different_part", "material_interface"),
        strict=True,
    ):
        assert sample.left.issue == sample.right.issue == reason
        if reason:
            assert sample.absolute_error_mm is None
            assert sample.left.value_mm is None and sample.right.value_mm is None


def test_missing_node_does_not_substitute_another_frame_or_element() -> None:
    left, right = _result(refined=False), _result(refined=True)
    right["field_history"][1]["displacement"]["values"].pop("6")
    result = _compare(left, right)
    assert result.status == "unverified"
    by_step = {row.step_id: row.comparison for row in result.steps}
    full = by_step["full"].field_results["displacement"]
    assert full.left_coverage == 1.0
    assert full.right_coverage == pytest.approx(1 / 3)
    assert full.compared_count == 1
    assert by_step["half"].status == by_step["unload"].status == "passed"


def test_sampling_compares_direction_as_well_as_magnitude() -> None:
    left, right = _result(refined=False), _result(refined=True)
    field = right["field_history"][1]["displacement"]
    field["values"] = {node: [-v for v in vector] for node, vector in field["values"].items()}
    result = _compare(left, right, _plan(_point("inside", (0.16, 0.20, 0.12))))
    assert result.status == "failed"
    comparison = result.steps[0].comparison
    assert comparison.status == "failed"
    assert comparison.max_relative_error == pytest.approx(2.0)
    assert comparison.differences[0]["label"] == "inside"


@pytest.mark.parametrize(
    ("evidence", "status", "reason"),
    (
        ("continuum", "failed", "cad_continuum_digest_mismatch"),
        ("old-result", "unverified", "cad_continuum_identity_missing"),
        ("partition", "unverified", "sampling_mesh_unverified"),
        ("coordinates", "unverified", "sampling_mesh_unverified"),
        ("degenerate", "unverified", "sampling_mesh_invalid"),
        ("units", "failed", "units_mismatch"),
    ),
)
def test_sampling_requires_matching_case_and_verified_mesh(
    evidence: str, status: str, reason: str
) -> None:
    left, right = _result(refined=False), _result(refined=True)
    if evidence == "continuum":
        right["cad_continuum_digest"] = "f" * 64
        _refresh_mesh_binding(right)
    elif evidence == "old-result":
        del right["cad_continuum_digest"]
    elif evidence == "partition":
        right["cad_element_parts"]["30"] = _LOWER
    elif evidence in {"coordinates", "degenerate"}:
        right["nodes"]["6"] = (0.0, 0.0, 0.0)
        if evidence == "degenerate":
            _refresh_mesh_binding(right)
    else:
        right["units"]["length"] = "cm"
    result = _compare(left, right)
    assert result.status == status
    assert result.reason == reason


def test_sampling_rejects_unpaired_or_inconsistent_native_frames() -> None:
    left, right = _result(refined=False), _result(refined=True)
    right["field_history"][1]["total_time"] = 1.25
    result = _compare(left, right)
    assert result.status == "failed"
    assert result.invalid_records and result.missing_frames


def test_sampling_does_not_pass_if_both_results_omit_a_declared_step() -> None:
    left, right = _result(refined=False), _result(refined=True)
    for result in (left, right):
        result["step_results"].pop(1)
    comparison = _compare(left, right)
    assert comparison.status == "failed"
    assert len(comparison.invalid_records) == 2


def test_last_frame_sampling_requires_consistency_with_raw_history() -> None:
    left, right = _result(refined=False), _result(refined=True)
    result = compare_backend_results(
        left,
        right,
        left_backend="calculix",
        right_backend="abaqus",
        field_source="sampled_displacement",
        sampling=_plan(),
    )
    assert result.status == "passed"
    right["fields"] = deepcopy(right["fields"])
    right["fields"]["displacement"]["values"]["1"] = [1, 2, 3]
    result = compare_backend_results(
        left,
        right,
        left_backend="calculix",
        right_backend="abaqus",
        field_source="sampled_displacement",
        sampling=_plan(),
    )
    assert result.status == "unverified"
    assert result.differences[0]["reason"] == "sampling_solution_frame_unverified"


def test_result_sampling_rejects_previous_frame_when_final_step_missing() -> None:
    left, right = _result(refined=False), _result(refined=True)
    for result in (left, right):
        result["step_results"].pop()
        result["fields"]["displacement"] = next(
            frame["displacement"]
            for frame in result["field_history"]
            if frame["step_name"] == "half" and frame["frame_role"] == "solution"
        )
    report = compare_backend_results(
        left,
        right,
        left_backend="calculix",
        right_backend="abaqus",
        field_source="sampled_displacement",
        sampling=_plan(),
    )
    assert report.status == "unverified"
    assert report.differences == [{"reason": "sampling_solution_frame_unverified"}]


def test_plan_rejects_duplicate_points_and_invalid_coordinates() -> None:
    first = _point("point", (0.1, 0.2, 0.3))
    with pytest.raises(ValidationError, match="point_id"):
        _plan(first, _point("point", (0.3, 0.2, 0.1)))
    with pytest.raises(ValidationError, match="坐标不能重复"):
        _plan(first, _point("copy", first.xyz))
    with pytest.raises(ValidationError, match="有限"):
        CommonPoint.model_validate({"point_id": "invalid", "part_id": _PART, "xyz": [1, 2, True]})


def test_compare_cli_reads_common_point_plan(tmp_path: Path) -> None:
    left, right, plan, output = [
        tmp_path / f"{name}.json" for name in ("left", "right", "plan", "out")
    ]
    left.write_text(json.dumps(_result(refined=False)), encoding="utf-8")
    right.write_text(json.dumps(_result(refined=True)), encoding="utf-8")
    plan.write_text(_plan().model_dump_json(), encoding="utf-8")
    code = compare_cli(
        [
            "--left",
            str(left),
            "--right",
            str(right),
            "--left-backend",
            "calculix",
            "--right-backend",
            "abaqus",
            "--field-source",
            "sampled_displacement",
            "--steps",
            "--points",
            str(plan),
            "--output",
            str(output),
        ]
    )
    assert code == 0
    result = json.loads(output.read_text(encoding="utf-8"))
    assert result["status"] == "passed"
    assert len(result["steps"][0]["comparison"]["common_points"]["samples"]) == 3


_ELEMENT_TOLERANCE = SampledElementTolerance(
    coordinate=1.0e-5,
    stress=FieldErrorTolerance(absolute=1.0e-7, relative=1.0e-7),
    strain=FieldErrorTolerance(absolute=1.0e-9, relative=1.0e-7),
    strain_energy_density=FieldErrorTolerance(absolute=1.0e-10, relative=1.0e-7),
)


def _element_result(
    *, refined: bool, split_lower: bool = False, quadratic: bool = False
) -> dict[str, Any]:
    result = _result(refined=refined, split_lower=split_lower, quadratic=quadratic)
    nodes, elements = result["nodes"], result["elements"]
    refs = tetrahedron_integration_points(10 if quadratic else 4)
    coordinates = {
        f"{label}@ip{i}": tetrahedron_point([nodes[node] for node in row], barycentric)
        for label, row in elements.items()
        for i, barycentric in enumerate(refs, 1)
    }
    order = (0, 1, 2, 3, 5, 4) if refined else tuple(range(6))
    semantics = {"location": "integration_point", "basis": "global_cartesian"}
    for frame in result["field_history"]:
        if frame["frame_role"] != "solution":
            continue
        scale = {"full": 1.0, "half": 0.5, "unload": 0.0}[frame["step_name"]]
        stress, strain, energy = {}, {}, {}
        for key in coordinates:
            # 两个分区使用不同的值，不能从相邻单元借值。
            label = key.split("@")[0]
            part_scale = scale * (2.0 if result["cad_element_parts"][label] == _LOWER else 1.0)
            stress[key] = [part_scale * (i + 1.0) for i in order]
            strain[key] = [
                1.0e-4 * part_scale * (i + 1.0) * (2.0 if refined and i >= 3 else 1.0)
                for i in order
            ]
            energy[key] = 0.01 * part_scale**2
        native = {
            "coordinates_ip": {
                **semantics,
                "unit": "mm",
                "components": ["x", "y", "z"],
                "values": coordinates,
            },
            "stress" if refined else "stress_ip": {
                **semantics,
                "unit": "MPa",
                "components": ["S11", "S22", "S33", "S12", "S13", "S23"]
                if refined
                else ["sxx", "syy", "szz", "sxy", "syz", "sxz"],
                "values": stress,
            },
            "strain" if refined else "strain_ip": {
                **semantics,
                "unit": "",
                "components": ["E11", "E22", "E33", "E12", "E13", "E23"]
                if refined
                else ["exx", "eyy", "ezz", "exy", "eyz", "exz"],
                "shear_convention": "engineering" if refined else "tensor",
                "values": strain,
            },
            "strain_energy_density" if refined else "strain_energy_density_ip": {
                **semantics,
                "unit": "N/mm^2",
                "values": energy,
            },
        }
        if not refined:
            # 节点应力与积分点应力同名时，节点值不能供此比较使用。
            frame["stress"] = {"location": "node", "values": {label: [0.0] * 6 for label in nodes}}
        frame.update(native)
        if frame["step_name"] == "unload":
            result["fields"].update(native)
    return result


def _compare_elements(
    left: dict[str, Any], right: dict[str, Any], sampling: CommonPointPlan | None = None
) -> BackendStepComparison:
    return compare_backend_step_fields(
        left,
        right,
        left_backend="calculix",
        right_backend="abaqus",
        field_source="sampled_element_fields",
        sampling=sampling or _plan(*_plan().points[:2]),
        tolerance=_ELEMENT_TOLERANCE,
    )


def _mixed_tetrahedra() -> tuple[dict[str, Any], dict[str, Any]]:
    left, right = _element_result(refined=False), _element_result(refined=True, quadratic=True)
    for run in (left, right):
        run["cad_physics_digest"] = "9" * 64
        _refresh_mesh_binding(run)
    return left, right


def test_mixed_tetrahedra_sample_the_same_physical_model() -> None:
    left, right = _mixed_tetrahedra()
    displacements = _compare(left, right)
    elements = _compare_elements(left, right)
    assert displacements.status == elements.status == "passed"
    assert len(displacements.steps) == len(elements.steps) == 3
    for frame in displacements.steps:
        evidence = frame.comparison.common_points
        assert evidence is not None
        assert evidence.cad_physics_digest == left["cad_physics_digest"]
        assert evidence.cad_continuum_digest is None
        assert evidence.left_element_type == "C3D4" and evidence.right_element_type == "C3D10"
        assert evidence.left_method == "c3d4-barycentric"
        assert evidence.right_method == "c3d10-isoparametric"
        assert evidence.coverage_by_field["displacement"][_PART].paired == 2
    for frame in elements.steps:
        element_evidence = frame.comparison.element_samples
        assert element_evidence is not None
        assert element_evidence.right_method == "c3d10-reference-linear-from-four-native-points"
        assert element_evidence.left_cad_mesh_sha256 != element_evidence.right_cad_mesh_sha256
        for sample in element_evidence.samples:
            assert sample.left.integration_point_xyz_mm is not None
            assert len(sample.right.integration_points_mm or {}) == 4
            assert sample.errors["stress"].absolute < 1e-13


@pytest.mark.parametrize(
    ("mutation", "status", "reason"),
    (
        ("physical-model", "failed", "cad_physics_digest_mismatch"),
        ("legacy", "failed", "cad_continuum_digest_mismatch"),
        ("legacy-invalid", "unverified", "cad_physics_identity_invalid"),
        ("step-scale", "unverified", "sampling_mesh_unverified"),
    ),
)
def test_mixed_tetrahedra_require_bound_physical_and_mesh_evidence(
    mutation: str, status: str, reason: str
) -> None:
    left, right = _mixed_tetrahedra()
    if mutation == "physical-model":
        right["cad_physics_digest"] = "8" * 64
        _refresh_mesh_binding(right)
    elif mutation == "legacy":
        del right["cad_physics_digest"]
        _refresh_mesh_binding(right)
    elif mutation == "legacy-invalid":
        right["cad_physics_digest"] = None
        _refresh_mesh_binding(right)
    else:
        right["load_steps"][0]["load_scale"] = 0.5
    report = _compare_elements(left, right)
    assert report.status == status and report.reason == reason
    if mutation == "step-scale":
        assert report.sampling_issues == [{"reason": reason, "side": "right"}]
    assert report.steps == []


def test_mixed_tetrahedra_report_field_loss_by_partition_and_frame() -> None:
    left, right = _mixed_tetrahedra()
    raw = _compare_elements(left, right).steps[0].comparison.element_samples
    assert raw is not None
    label = raw.samples[1].right.element_id
    right["field_history"][1]["strain"]["values"].pop(f"{label}@ip3")
    report = _compare_elements(left, right)
    assert report.status == "unverified"
    full = next(frame.comparison for frame in report.steps if frame.step_id == "full")
    assert full.element_samples is not None
    coverage = full.element_samples.coverage_by_field
    assert coverage["strain"][_LOWER].model_dump() == {
        "planned": 1,
        "left_valid": 1,
        "right_valid": 0,
        "paired": 0,
    }
    assert coverage["strain"][_PART].paired == coverage["stress"][_LOWER].paired == 1
    assert all(
        frame.comparison.status == "passed" for frame in report.steps if frame.step_id != "full"
    )


def test_element_samples_use_native_centroids_and_canonical_tensor_components() -> None:
    report = _compare_elements(_element_result(refined=False), _element_result(refined=True))
    assert report.status == "passed"
    assert len(report.unmatched_frames) == 3
    assert BackendStepComparison.model_validate_json(report.model_dump_json()) == report
    frame = report.steps[0].comparison
    assert frame.max_absolute_error is None
    assert frame.field_results["stress"].unit == "MPa"
    assert frame.field_results["strain"].unit == ""
    assert frame.field_results["strain_energy_density"].unit == "N/mm^2"
    assert all(field.compared_count == 2 for field in frame.field_results.values())
    assert frame.element_samples is not None
    first, second = frame.element_samples.samples
    assert first.left.integration_point_xyz_mm == (0.25, 0.25, 0.25)
    assert first.right.integration_point_xyz_mm != first.left.integration_point_xyz_mm
    assert first.left.values["stress"] == first.right.values["stress"] == (1, 2, 3, 4, 5, 6)
    assert first.right.values["strain"] == pytest.approx(
        (0.0001, 0.0002, 0.0003, 0.0004, 0.0005, 0.0006)
    )
    assert second.right.values["strain_energy_density"] == pytest.approx(0.04)


def test_sampled_convergence_requires_two_successive_stable_changes() -> None:
    coarse = _element_result(refined=False)
    middle = _element_result(refined=True)
    fine = _element_result(refined=True, split_lower=True)
    sampling = _plan(*_plan().points[:2])

    def evaluate(*results: dict[str, Any]) -> CADSampledConvergenceReport:
        return evaluate_cad_sampled_convergence(
            backend="abaqus", results=iter(results), sampling=sampling, tolerance=_ELEMENT_TOLERANCE
        )

    pair = evaluate(coarse, middle)
    assert pair.status == "unverified"
    assert pair.reason == "three_mesh_levels_required"
    assert pair.changes[0].comparison.status == "passed"

    series = evaluate(coarse, middle, fine)
    assert series.status == "passed"
    assert [(pair.coarse_level, pair.fine_level) for pair in series.changes] == [(1, 2), (2, 3)]
    assert all(
        {frame.step_id for frame in pair.comparison.steps} == {"full", "half", "unload"}
        for pair in series.changes
    )

    for frame in middle["field_history"]:
        if frame["step_name"] == "full" and frame["frame_role"] == "solution":
            for tensor in frame["stress"]["values"].values():
                tensor[0] += 3.0
    changed = evaluate(coarse, middle, fine)
    assert changed.status == "failed"
    assert all(pair.comparison.status == "failed" for pair in changed.changes)


@pytest.mark.parametrize("repeated", [False, True])
def test_sampled_convergence_rejects_reordered_or_repeated_meshes(repeated: bool) -> None:
    fine = _element_result(refined=True)
    report = evaluate_cad_sampled_convergence(
        backend="abaqus",
        results=(fine, fine if repeated else _element_result(refined=False)),
        sampling=_plan(*_plan().points[:2]),
        tolerance=_ELEMENT_TOLERANCE,
    )
    assert report.status == "failed"
    assert report.changes[0].comparison.reason == (
        "identical_refinement_meshes" if repeated else "non_increasing_element_count"
    )


def test_linear_face_uses_the_coordinate_side_before_selecting_node_support() -> None:
    nodes: dict[str, Vec3] = {
        "a": (1.0, 0.0, 0.0),
        "b": (0.0, 1.0, 0.0),
        "c": (0.0, 0.0, 1.0),
        "d": (0.0, 0.0, 0.0),
        "e": (1.0, 1.0, 1.0),
    }
    cells: dict[str, tuple[str, ...]] = {"1": ("d", "a", "b", "c"), "2": ("e", "a", "b", "c")}
    part = frozenset((_PART,))
    locator = TetrahedronLocator(nodes, cells, dict.fromkeys(cells, _PART))
    # 两个单元的包围盒相同，但斜面两侧的相邻浮点坐标属于不同单元。
    face = (0.25, 0.25, 0.5)
    above = (0.25, 0.25, math.nextafter(0.5, math.inf))
    below = (0.25, 0.25, math.nextafter(0.5, -math.inf))
    assert dict(locator.locate(face, part).node_weights) == {"a": 0.25, "b": 0.25, "c": 0.5}
    upper = locator.locate(above, part)
    assert upper.element_id == "2"
    assert dict(upper.node_weights)["e"] > 0.0
    lower = locator.locate(below, part)
    assert lower.element_id == "1"
    assert dict(lower.node_weights)["d"] > 0.0
    assert locator.locate(above, part, require_interior=True).issue == "element_boundary"

    one_cell = TetrahedronLocator(nodes, {"1": cells["1"]}, {"1": _PART})
    assert one_cell.locate(above, part).issue == "outside_mesh"

    interface = TetrahedronLocator(nodes, cells, {"1": _PART, "2": _LOWER})
    assert interface.locate(face, part).issue == "material_interface"
    assert interface.locate(face, part | {_LOWER}).issue is None
    assert interface.locate(above, frozenset((_LOWER,))).element_id == "2"

    nodes["f"] = (0.125, 0.125, 0.125)
    overlapping = {**cells, "2": ("f", "a", "b", "c")}
    overlap = TetrahedronLocator(nodes, overlapping, dict.fromkeys(cells, _PART))
    assert overlap.locate(below, part).issue == "ambiguous_element"


def test_element_samples_require_interior_in_the_declared_partition() -> None:
    left, right = _element_result(refined=False), _element_result(refined=True)
    plan = _plan(
        _plan().points[0],
        _plan().points[2],
        _point("boundary", (0.3, 0.0, 0.2)),
        _point("near-boundary", (0.3, 1.0e-14, 0.2)),
        _point("wrong-part", (0.17, 0.23, -0.24)),
        _point("interface", (0.3, 0.2, 0.0)),
        _point("outside", (1.1, 0.0, 0.1)),
    )
    comparison = _compare_elements(left, right, plan).steps[0].comparison
    assert comparison.status == "unverified"
    assert comparison.element_samples is not None
    assert [(row.left.issue, row.right.issue) for row in comparison.element_samples.samples] == [
        (None, None),
        (None, "element_boundary"),
        ("element_boundary", "element_boundary"),
        ("element_boundary", "element_boundary"),
        ("different_part", "different_part"),
        ("material_interface", "material_interface"),
        ("outside_mesh", "outside_mesh"),
    ]
    stress = comparison.field_results["stress"]
    assert stress.compared_count == 1
    assert stress.left_coverage == 2 / 7 and stress.right_coverage == 1 / 7


def test_coverage_tracks_missing_and_invalid_fields_independently() -> None:
    left, right = _element_result(refined=False), _element_result(refined=True)
    label = next(label for label, part in left["cad_element_parts"].items() if part == _LOWER)
    del left["field_history"][0]["strain_ip"]["values"][f"{label}@ip1"]
    right["field_history"][1]["stress"]["basis"] = "local_cartesian"
    del right["field_history"][1]["strain_energy_density"]
    comparison = _compare_elements(left, right).steps[0].comparison
    assert comparison.status == "unverified"
    assert comparison.element_samples is not None
    first, second = comparison.element_samples.samples
    assert second.left.field_issues == {"strain": "integration_point_value_missing_or_invalid"}
    assert first.right.field_issues == {
        "stress": "field_semantics_invalid",
        "strain_energy_density": "field_missing",
    }
    assert comparison.field_results["strain"].compared_count == 1
    assert comparison.field_results["strain"].left_coverage == 0.5
    assert comparison.field_results["strain"].right_coverage == 1.0
    assert comparison.field_results["stress"].right_coverage == 0.0


@pytest.mark.parametrize("bad_coordinate", [None, (100.0, 100.0, 100.0)])
def test_centroid_validation_is_local_to_the_sample(bad_coordinate: Vec3 | None) -> None:
    left, right = _element_result(refined=False), _element_result(refined=True)
    label = next(label for label, part in left["cad_element_parts"].items() if part == _LOWER)
    frame = left["field_history"][0]
    frame["coordinates_ip"] = {
        **frame["coordinates_ip"],
        "values": {**frame["coordinates_ip"]["values"], f"{label}@ip1": bad_coordinate},
    }
    comparison = _compare_elements(left, right).steps[0].comparison
    assert comparison.status == "unverified"
    assert all(
        field.compared_count == 1 and field.left_coverage == 0.5
        for field in comparison.field_results.values()
    )
    assert comparison.element_samples is not None
    observation = comparison.element_samples.samples[1].left
    assert observation.integration_point_xyz_mm == bad_coordinate
    assert observation.issue == (
        "integration_point_coordinates_unverified"
        if bad_coordinate is None
        else "integration_point_centroid_mismatch"
    )
    assert not observation.values


def test_element_criterion_uses_tensor_norm_and_distinct_field_tolerances() -> None:
    left, right = _element_result(refined=False), _element_result(refined=True)
    sample_label = next(
        label for label, part in left["cad_element_parts"].items() if part == _LOWER
    )
    # 只改变 E_xy，验证对称张量中的两个剪切位置均参与范数。
    left["field_history"][0]["strain_ip"]["values"][f"{sample_label}@ip1"][3] += 0.001
    comparison = _compare_elements(left, right).steps[0].comparison
    assert comparison.status == "failed"
    strain = comparison.field_results["strain"]
    assert strain.status == "failed" and strain.max_absolute_error == pytest.approx(0.001 * 2**0.5)
    assert comparison.field_results["stress"].status == "passed"
    assert comparison.field_results["strain_energy_density"].status == "passed"


def test_element_final_fields_must_match_native_frame() -> None:
    left, right = _element_result(refined=False), _element_result(refined=True)
    kwargs: dict[str, Any] = {
        "left_backend": "calculix",
        "right_backend": "abaqus",
        "field_source": "sampled_element_fields",
        "sampling": _plan(*_plan().points[:2]),
        "tolerance": _ELEMENT_TOLERANCE,
    }
    result = compare_backend_results(left, right, **kwargs)
    assert result.status == "passed"
    assert BackendComparison.model_validate_json(result.model_dump_json()) == result
    right["fields"]["strain"] = {**right["fields"]["strain"], "unit": "mm"}
    result = compare_backend_results(left, right, **kwargs)
    assert result.status == "unverified"
    assert result.differences == [{"reason": "sampling_solution_frame_unverified"}]
    assert _compare_elements(left, right).status == "passed"


def test_element_cli_reads_tolerances_by_quantity(tmp_path: Path) -> None:
    left, right, plan, thresholds, output = [
        tmp_path / f"{name}.json"
        for name in ("left", "right", "points", "tolerances", "comparison")
    ]
    left.write_text(json.dumps(_element_result(refined=False)), encoding="utf-8")
    right.write_text(json.dumps(_element_result(refined=True)), encoding="utf-8")
    plan.write_text(_plan(*_plan().points[:2]).model_dump_json(), encoding="utf-8")
    thresholds.write_text(_ELEMENT_TOLERANCE.model_dump_json(), encoding="utf-8")
    assert (
        compare_cli(
            [
                "--left",
                str(left),
                "--right",
                str(right),
                "--left-backend",
                "calculix",
                "--right-backend",
                "abaqus",
                "--field-source",
                "sampled_element_fields",
                "--points",
                str(plan),
                "--steps",
                "--element-tolerances",
                str(thresholds),
                "--output",
                str(output),
            ]
        )
        == 0
    )
    result = BackendStepComparison.model_validate_json(output.read_bytes())
    assert result.status == "passed"
    assert result.steps[0].comparison.tolerance == _ELEMENT_TOLERANCE


_TRANSFER_U_TOLERANCE = FieldErrorTolerance(absolute=1.0e-12, relative=1.0e-9)


def _mesh_transfer(
    source: dict[str, Any], target: dict[str, Any]
) -> tuple[MeshTransferReport, list[MeshTransferSample]]:
    samples: list[MeshTransferSample] = []
    return compare_backend_mesh_fields(
        source,
        target,
        displacement_tolerance=_TRANSFER_U_TOLERANCE,
        element_tolerance=_ELEMENT_TOLERANCE,
        emit=samples.append,
    ), samples


def test_mesh_transfer_counts_target_locations_for_all_frames() -> None:
    coarse, refined = _mixed_tetrahedra()
    report, samples = _mesh_transfer(coarse, refined)
    assert report.status == "passed"
    ip_count = 4 * len(refined["elements"])
    assert len(samples) == 3 * (len(refined["nodes"]) + ip_count)
    assert len(
        {(row["sequence"], row["target_location"], row["target_id"]) for row in samples}
    ) == len(samples)
    assert [frame.step_id for frame in report.frames] == ["full", "half", "unload"]
    for frame in report.frames:
        u = frame.fields["displacement"]
        assert u.coverage.planned == u.coverage.paired == len(refined["nodes"])
        assert sum(part.planned for part in u.parts.values()) == u.coverage.planned + 6
        assert u.coverage.target_measure_mm3 is None
        for kind in ("stress", "strain", "strain_energy_density"):
            count = frame.fields[kind].coverage
            assert count.planned == count.paired == ip_count
            assert count.target_measure_mm3 == pytest.approx(1.0 / 3.0)
            assert count.paired_measure_mm3 == count.target_measure_mm3
        if frame.step_id == "unload":
            assert all(field.coverage.max_relative_error == 0.0 for field in frame.fields.values())
    shared = [row for row in samples if row["target_id"] == "2"]
    assert len(shared) == 3
    assert all(
        set(row["part_ids"]) == {_LOWER, _PART} and row["source_weights"] == (("2", 1.0),)
        for row in shared
    )


def test_partition_energy_uses_native_and_mapped_volumes() -> None:
    coarse, refined = _mixed_tetrahedra()

    def compare() -> MeshTransferReport:
        return compare_backend_mesh_fields(
            coarse,
            refined,
            displacement_tolerance=_TRANSFER_U_TOLERANCE,
            element_tolerance=_ELEMENT_TOLERANCE,
            energy_tolerance=_TRANSFER_U_TOLERANCE,
        )

    matched = compare()
    assert matched.status == "passed"
    for frame, scale in zip(matched.frames, (1.0, 0.25, 0.0), strict=True):
        assert frame.partition_energy is not None
        for part, density in ((_PART, 0.01), (_LOWER, 0.04)):
            balance = frame.partition_energy[part]
            assert balance.status == "passed"
            for integral in (balance.source_native, balance.mapped, balance.target_native):
                assert integral.energy_n_mm == pytest.approx(scale * density / 6)
                assert integral.volume_mm3 == pytest.approx(1 / 6)
                assert integral.valid == integral.planned
    # 目标域厚度减半，各点密度相同，但积分只保留一半能量。
    refined["nodes"] = {n: (x, y, z / 2) for n, (x, y, z) in refined["nodes"].items()}
    _refresh_mesh_binding(refined)
    for native in refined["field_history"]:
        if native["frame_role"] == "solution":
            displacement = native["displacement"]
            native["displacement"] = {
                **displacement,
                "values": {n: [x, y, z / 2] for n, (x, y, z) in displacement["values"].items()},
            }
            coords = native["coordinates_ip"]
            native["coordinates_ip"] = {
                **coords,
                "values": {n: (x, y, z / 2) for n, (x, y, z) in coords["values"].items()},
            }
    mismatch = compare()
    assert mismatch.status == "failed"
    full = mismatch.frames[0]
    assert all(field.status == "passed" for field in full.fields.values())
    assert full.partition_energy is not None
    for balance in full.partition_energy.values():
        assert balance.status == "failed"
        assert balance.conservation_error is not None
        assert balance.conservation_error.relative == pytest.approx(0.5)


def test_partition_energy_exposes_incomplete_mapping() -> None:
    coarse, refined = _mixed_tetrahedra()
    report = compare_backend_mesh_fields(
        refined,
        coarse,
        displacement_tolerance=_TRANSFER_U_TOLERANCE,
        element_tolerance=_ELEMENT_TOLERANCE,
        energy_tolerance=_TRANSFER_U_TOLERANCE,
    )
    full = report.frames[0].partition_energy
    assert full is not None
    upper = full[_PART]
    assert upper.source_native.status == upper.target_native.status == "complete"
    assert upper.status == "unverified" and upper.conservation_error is None
    assert upper.mapped.valid == 0 and upper.mapped.planned == 1
    assert upper.mapped.energy_n_mm is None
    assert full[_LOWER].status == "passed"


def test_transfer_summary_preserves_the_full_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    coarse, refined = _mixed_tetrahedra()

    def archive(path: Path, backend: str, _quality: float) -> SimpleNamespace:
        return SimpleNamespace(
            result=coarse if backend == "calculix" else refined,
            summary={"manifest": path.name},
            mesh=None,
        )

    monkeypatch.setattr("scripts.compare_backends.read_cad_result_archive", archive)
    displacement = tmp_path / "u.json"
    element = tmp_path / "element.json"
    displacement.write_text(_TRANSFER_U_TOLERANCE.model_dump_json(), encoding="utf-8")
    element.write_text(_ELEMENT_TOLERANCE.model_dump_json(), encoding="utf-8")
    args = [
        "transfer",
        "--source-manifest",
        "source.json",
        "--source-backend",
        "calculix",
        "--target-manifest",
        "target.json",
        "--target-backend",
        "abaqus",
        "--displacement-tolerances",
        str(displacement),
        "--element-tolerances",
        str(element),
        "--energy-tolerance",
        "1e-10",
        "1e-8",
    ]
    full, summary = tmp_path / "full", tmp_path / "summary"
    assert compare_cli([*args, "--output-dir", str(full)]) == 0
    assert compare_cli([*args, "--summary-only", "--output-dir", str(summary)]) == 0
    assert (full / "samples.jsonl").stat().st_size > 0
    assert {p.name for p in summary.iterdir()} == {"manifest.json", "transfer.json"}
    assert (full / "transfer.json").read_bytes() == (summary / "transfer.json").read_bytes()


def test_mesh_transfer_preserves_direction_and_source_interface() -> None:
    coarse, refined = _mixed_tetrahedra()
    report, samples = _mesh_transfer(refined, coarse)
    assert report.status == "unverified"
    for frame in report.frames:
        assert frame.fields["displacement"].status == "passed"
        stress = frame.fields["stress"]
        assert stress.coverage.planned == 2
        assert stress.coverage.paired == stress.parts[_LOWER].paired == 1
        assert stress.coverage.paired_measure_mm3 == pytest.approx(1.0 / 6.0)
    boundary = next(row for row in samples if row["target_id"] == "1@ip1")
    assert boundary["target_values"]["stress"] == (1.0, 2.0, 3.0, 4.0, 5.0, 6.0)
    assert boundary["source_issues"]["stress"] == "element_boundary"
    assert not boundary["source_values"]


def test_mesh_transfer_accounts_for_outside_nodes_and_invalid_native_points() -> None:
    coarse, refined = _mixed_tetrahedra()
    x, y, _ = refined["nodes"]["4"]
    refined["nodes"]["4"] = (x, y, 1.05)
    _refresh_mesh_binding(refined)
    native = refined["field_history"][1]
    coords = native["coordinates_ip"]
    native["coordinates_ip"] = {**coords, "values": {**coords["values"]}}
    del native["coordinates_ip"]["values"]["90@ip1"]
    native["coordinates_ip"]["values"]["90@ip2"] = [2.0, 2.0, 2.0]
    del native["strain"]["values"]["90@ip3"]
    report, samples = _mesh_transfer(coarse, refined)
    first = report.frames[0]
    assert first.fields["displacement"].coverage.source_issues["outside_mesh"] >= 1
    strain_coverage = first.fields["strain"].coverage
    assert strain_coverage.target_issues["integration_point_coordinates_unverified"] == 1
    assert strain_coverage.target_issues["quadratic_integration_point_coordinate_mismatch"] >= 1
    assert strain_coverage.target_issues["integration_point_value_missing_or_invalid"] == 1
    assert strain_coverage.target_valid < strain_coverage.planned
    assert strain_coverage.paired_measure_mm3 is not None
    assert strain_coverage.target_measure_mm3 is not None
    assert strain_coverage.paired_measure_mm3 < strain_coverage.target_measure_mm3
    assert not next(row for row in samples if row["target_id"] == "4")["source_values"]
    assert report.status == "unverified"


@pytest.mark.parametrize("defect", ["missing_step", "duplicate_solution", "duplicate_native_alias"])
def test_mesh_transfer_refuses_incomplete_or_ambiguous_frame_schedule(defect: str) -> None:
    coarse, refined = _mixed_tetrahedra()
    if defect == "missing_step":
        refined["step_results"].pop()
    elif defect == "duplicate_solution":
        frames = refined["step_results"][1]["frames"]
        frames.append(deepcopy(frames[-1]))
    else:
        duplicate = deepcopy(refined["field_history"][1])
        del duplicate["step_name"]
        duplicate["step_index"] = 1
        refined["field_history"].append(duplicate)
    report, samples = _mesh_transfer(coarse, refined)
    assert report.status == "failed"
    assert report.issues[0]["reason"] == "transfer_frames_invalid"
    assert not report.frames and not samples


def test_mesh_transfer_rejects_invalid_geometry_before_emitting_samples() -> None:
    coarse, refined = _mixed_tetrahedra()
    row = coarse["elements"]["2"]
    row[0], row[1] = row[1], row[0]
    _refresh_mesh_binding(coarse)
    report, samples = _mesh_transfer(refined, coarse)
    assert report.status == "failed"
    assert report.issues[0]["reason"] == "transfer_mesh_invalid"
    assert "2@ip1" in report.issues[0]["detail"]
    assert not report.frames and not samples


def test_mesh_transfer_error_takes_precedence_over_incomplete_coverage() -> None:
    coarse, refined = _mixed_tetrahedra()
    frame = refined["field_history"][1]
    del frame["strain"]["values"]["90@ip1"]
    frame["stress"]["values"]["90@ip2"] = [0.0] * 6
    report, samples = _mesh_transfer(coarse, refined)
    assert report.status == "failed"
    assert report.frames[0].fields["strain"].status == "unverified"
    stress = report.frames[0].fields["stress"].coverage
    assert stress.out_of_tolerance == 1 and stress.paired == stress.planned
    assert stress.max_relative_error == 1.0
    bad = next(row for row in samples if row["target_id"] == "90@ip2")
    assert bad["out_of_tolerance"] == ["stress"]
    assert bad["errors"]["stress"]["absolute"] == pytest.approx(
        2 * (1 + 4 + 9 + 2 * (16 + 25 + 36)) ** 0.5
    )


def test_mesh_transfer_rejects_unexpected_native_integration_points() -> None:
    coarse, refined = _mixed_tetrahedra()
    first = refined["field_history"][1]
    first["stress"]["values"]["90@ip5"] = [0.0] * 6
    report, samples = _mesh_transfer(coarse, refined)
    assert report.status == "failed"
    assert report.issues == [
        {
            "reason": "unexpected_integration_points",
            "side": "target",
            "step_id": "full",
            "field_counts": {"stress": 1},
        }
    ]
    assert not report.frames and not samples


def test_surface_sample_keeps_strict_displacement_coverage_separate() -> None:
    coarse, refined = _mixed_tetrahedra()
    refined["nodes"]["4"] = (0.0, 0.0, 1.05)
    _refresh_mesh_binding(refined)

    def bind(result: dict[str, Any], family: ElementType) -> CADStaticBoundaries:
        nodes = {int(label): point for label, point in result["nodes"].items()}
        elements = {int(label): tuple(map(int, row)) for label, row in result["elements"].items()}
        face = (1, 2, 4)
        cell = next(row for row in elements.values() if set(face).issubset(row[:4]))
        mids = (
            {
                (min(cell[i], cell[j]), max(cell[i], cell[j])): mid
                for (i, j), mid in zip(TETRAHEDRON_EDGES, cell[4:], strict=True)
            }
            if family is ElementType.C3D10
            else {}
        )
        return CADStaticBoundaries(
            mesh_lines=[],
            mesh_sha256=result["cad_mesh_sha256"],
            nodes=nodes,
            constrained=set(),
            nodal_loads={},
            applied_resultant=(0.0, 0.0, 0.0),
            reference_force_n=0.0,
            elements=elements,
            element_type=family,
            assembly=None,
            materials_by_part={},
            element_parts={int(label): part for label, part in result["cad_element_parts"].items()},
            surface_faces={
                "face": CADSurfaceMesh(
                    part_id=_PART, cad_area_mm2=0.5, triangles=[canonical_facet(face, mids)]
                )
            },
            unmapped_exterior_nodes=frozenset(),
        )

    samples: list[MeshTransferSample] = []
    report = compare_backend_mesh_fields(
        coarse,
        refined,
        displacement_tolerance=_TRANSFER_U_TOLERANCE,
        element_tolerance=_ELEMENT_TOLERANCE,
        source_mesh=bind(coarse, ElementType.C3D4),
        target_mesh=bind(refined, ElementType.C3D10),
        boundary_distance_mm=0.06,
        emit=samples.append,
    )
    assert report.status == "unverified"
    for frame in report.frames:
        assert frame.fields["displacement"].coverage.source_issues == {"outside_mesh": 1}
        approximation = frame.boundary_displacement
        assert approximation is not None and approximation.status == "passed"
        assert approximation.coverage.planned == approximation.coverage.paired == 1
        assert approximation.max_distance_mm == pytest.approx(0.05)
    row = next(row for row in samples if row["target_id"] == "4")
    assert row["xyz_mm"] == (0.0, 0.0, 1.05) and row["source_values"] == {}
    approximation_sample = row["boundary_displacement"]
    assert approximation_sample["source_xyz_mm"] == (0.0, 0.0, 1.0)
    assert approximation_sample["source_weights"] == (("4", 1.0),)
    assert approximation_sample["source_value_mm"] == (0.0, 0.0, 3.0)
    assert all(
        "boundary_displacement" not in row
        for row in samples
        if row["target_location"] == "integration_point"
    )
