"""独立 Abaqus 工具检查的参考值与失败门禁。"""

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from pytest import MonkeyPatch
from scripts import run_abaqus_smoke
from scripts.run_abaqus_smoke import validate_result

from mechagent.evidence import verify_manifest


def result() -> dict[str, Any]:
    return {
        "end_ux_mm": 100 / 210000,
        "reference_ux_mm": 100 / 210000,
        "mean_s11_mpa": 1.0,
        "reference_s11_mpa": 1.0,
        "volume_mm3": 10000.0,
        "job_status": "COMPLETED",
        "node_count": 189,
        "element_count": 80,
    }


def test_abaqus_reference_case_passes() -> None:
    assert validate_result(result())["passed"] is True


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("end_ux_mm", 0),
        ("mean_s11_mpa", 1.02),
        ("volume_mm3", 9999),
        ("node_count", 0),
        ("element_count", 0),
        ("job_status", "ABORTED"),
    ],
)
def test_abaqus_invalid_results_fail(key: str, value: Any) -> None:
    assert validate_result({**result(), key: value})["passed"] is False


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("end_ux_mm", float("nan")),
        ("mean_s11_mpa", float("inf")),
        ("volume_mm3", float("nan")),
        ("reference_ux_mm", 0),
        ("reference_s11_mpa", 2),
    ],
)
def test_abaqus_nonfinite_or_changed_reference_is_rejected(key: str, value: float) -> None:
    with pytest.raises(ValueError):
        validate_result({**result(), key: value})


def test_abaqus_smoke_requires_native_files_for_passing_report(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    def incomplete_run(launcher: str, script: Path, timeout: int) -> int:
        assert launcher == sys.executable and timeout == 300
        # 即使工具返回零且参考数值吻合，缺少 ODB 也不能作为通过证据。
        (script.parent / "native-result.json").write_text(
            json.dumps({**result(), "solver_version": "test"}), encoding="utf-8"
        )
        for filename in ("mechagent_abaqus_smoke.inp", "mechagent_abaqus_smoke.sta"):
            (script.parent / filename).write_text("test", encoding="utf-8")
        return 0

    monkeypatch.setattr(run_abaqus_smoke, "_execute", incomplete_run)
    assert run_abaqus_smoke.main(["--abaqus", sys.executable, "--output-dir", str(tmp_path)]) == 1
    (run_directory,) = tmp_path.iterdir()
    report = json.loads((run_directory / "result.json").read_text(encoding="utf-8"))
    assert report["status"] == "failed"
    assert report["error_code"] == "native_output_missing"
    assert report["missing"] == ["mechagent_abaqus_smoke.odb"]
    manifest = run_directory / "manifest.json"
    assert verify_manifest(manifest, require_provenance=True) == []
    assert json.loads(manifest.read_text(encoding="utf-8"))["status"] == "failed"
