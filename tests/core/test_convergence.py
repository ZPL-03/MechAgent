"""网格收敛契约测试。"""

from __future__ import annotations

from pathlib import Path

import pytest
from scripts.run_mesh_convergence import main as run_mesh_convergence

from mechagent.core.convergence import evaluate_mesh_convergence


def test_mesh_convergence_requires_reference_for_pass() -> None:
    report = evaluate_mesh_convergence(
        case_id="TC-01",
        quantity="tip_deflection",
        unit="mm",
        values=[(40.0, 14.0, 10, 9), (20.0, 14.8, 20, 19), (10.0, 14.9, 40, 39)],
        stabilization_tolerance=0.01,
    )
    assert report.status == "unverified"
    assert report.points[-1].relative_change is not None


def test_mesh_convergence_passes_only_when_change_and_reference_pass() -> None:
    report = evaluate_mesh_convergence(
        case_id="TC-01",
        quantity="tip_deflection",
        unit="mm",
        values=[(40.0, 14.0, 10, 9), (20.0, 14.8, 20, 19), (10.0, 14.88, 40, 39)],
        stabilization_tolerance=0.01,
        reference=14.880952,
        reference_tolerance=0.01,
    )
    assert report.status == "passed"
    assert report.failure_reasons == []


def test_mesh_convergence_rejects_non_decreasing_sizes() -> None:
    with pytest.raises(ValueError, match="严格递减"):
        evaluate_mesh_convergence(
            case_id="TC-01",
            quantity="tip_deflection",
            unit="mm",
            values=[(10.0, 14.0, 10, 9), (20.0, 14.8, 20, 19)],
            stabilization_tolerance=0.01,
            reference=14.88,
            reference_tolerance=0.01,
        )


def test_matching_reference_with_unchanged_element_count_fails() -> None:
    report = evaluate_mesh_convergence(
        case_id="TC-01",
        quantity="tip_deflection",
        unit="mm",
        values=[(40.0, 14.88, 10, 9), (39.0, 14.88, 10, 9)],
        stabilization_tolerance=0.01,
        reference=14.88,
        reference_tolerance=0.01,
    )
    assert report.status == "failed"
    assert "单元数" in report.failure_reasons[0]


def test_mesh_convergence_rejects_unknown_schema_version() -> None:
    report = evaluate_mesh_convergence(
        case_id="TC-01",
        quantity="tip_deflection",
        unit="mm",
        values=[(40.0, 14.0, 10, 9), (20.0, 14.8, 20, 19)],
        stabilization_tolerance=0.1,
    )
    payload = report.model_dump(mode="json")
    assert type(report).model_validate(payload) == report
    with pytest.raises(ValueError, match="schema_version"):
        type(report).model_validate(payload | {"schema_version": 99})


@pytest.mark.parametrize(
    "invalid_args",
    [
        ["--seed-size", "nan", "--seed-size", "5"],
        ["--seed-size", "inf", "--seed-size", "5"],
        ["--stabilization-tolerance", "inf"],
        ["--reference-tolerance", "nan"],
    ],
)
def test_mesh_convergence_cli_rejects_nonfinite_input_before_run(
    tmp_path: Path, invalid_args: list[str]
) -> None:
    output = tmp_path / "convergence"
    with pytest.raises(SystemExit) as exc:
        run_mesh_convergence(["--calculix", "unused", "--output-dir", str(output), *invalid_args])
    assert exc.value.code == 2
    assert not output.exists()
