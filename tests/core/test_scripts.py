"""项目脚本入口测试。"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pytest import MonkeyPatch
from scripts import (
    audit_abaqus_license,
    build_release_manifest,
    check_release_tag,
    check_wheel_install,
    generate_sbom,
    natural_language_cases,
    run_abaqus_multistep,
    run_backend_comparison,
    run_benchmarks,
    run_calculix_multistep,
    run_llm_smoke,
    run_multistep,
    run_natural_language_cases,
    sign_release,
    studio_http_smoke,
    verify_release,
)

from mechagent.config import MechAgentConfig, OutputSettings
from mechagent.core.models import CoordinateSystem, SimulationCase
from mechagent.core.results import attach_case_result_fields
from mechagent.core.validation import BenchmarkResult, tc05_model_params
from mechagent.evidence import verify_manifest
from mechagent.runtime.store import JobStore


@pytest.mark.parametrize("cancel_available", [True, False])
def test_solver_smoke_seals_only_terminal_jobs(
    tmp_path: Path, monkeypatch: MonkeyPatch, cancel_available: bool
) -> None:
    database = tmp_path / "runtime" / "jobs.sqlite3"
    config = tmp_path / "studio.json"
    studio_http_smoke._write_config(config, database, "test")
    store = JobStore(database)
    job = store.submit("TC-01", False, config, max_queued=1)
    job_id = job["job_id"]
    url = f"http://studio.test/api/v1/jobs/{job_id}"
    monkeypatch.setattr(
        studio_http_smoke, "_live_server", lambda _: nullcontext("http://studio.test")
    )

    def request(
        target: str, *, method: str = "GET", token: str, body: dict[str, Any] | None = None
    ) -> tuple[int, dict[str, Any], dict[str, str]]:
        assert token == "test"
        if method == "POST":
            assert body == {}
            assert target == f"{url}/cancel"
            if not cancel_available:
                return 503, {"code": "unavailable"}, {}
            store.cancel(job_id)
            return 202, {}, {}
        assert target == url
        return 200, {"status": store.get(job_id)["status"]}, {}

    monkeypatch.setattr(studio_http_smoke, "_request", request)
    with (
        pytest.raises((TimeoutError, RuntimeError), match="提交响应超时") as error,
        studio_http_smoke._solver_server(config, database, "test"),
    ):
        raise TimeoutError("提交响应超时")
    report = studio_http_smoke._solver_evidence(
        tmp_path,
        "report.json",
        {"status": "failed", "error": str(error.value)},
        (database,),
        config_paths=None,
        tool_commands={},
        tool_versions={},
    )
    manifest = tmp_path / report["manifest"]
    assert report["status"] == "failed"
    assert report["manifest_errors"] == []
    if cancel_available:
        assert manifest == tmp_path / "manifest.json"
        assert report["error"] == "提交响应超时"
        assert store.get(job_id)["status"] == "cancelled"
    else:
        assert manifest == tmp_path / "diagnostics/manifest.json"
        assert not (tmp_path / "manifest.json").exists()
        assert job_id in report["archive_error"]
        assert "503" in report["error"]
        # 模拟独立 worker 在验收服务退出后继续写入原始作业目录。
        assert store.cancel(job_id)
        (database.parent / "result.json").write_text("{}", encoding="utf-8")
    assert verify_manifest(manifest, require_provenance=True) == []
    assert verify_manifest(manifest, require_passed=True)


def test_solver_smoke_requires_database_for_success(tmp_path: Path) -> None:
    database = tmp_path / "jobs.sqlite3"
    report = studio_http_smoke._solver_evidence(
        tmp_path,
        "report.json",
        {"status": "passed"},
        (database,),
        config_paths=None,
        tool_commands={},
        tool_versions={},
    )
    assert not database.exists()
    assert report["status"] == "failed"
    assert report["manifest"] == "diagnostics/manifest.json"
    assert report["manifest_errors"] == []


def test_script_registry_covers_all_root_python_scripts() -> None:
    root = Path(__file__).parents[2]
    registry = json.loads((root / "scripts" / "registry.json").read_text(encoding="utf-8"))
    registered = sorted(entry["path"] for entry in registry["entries"])
    discovered = sorted(path.name for path in (root / "scripts").glob("*.py"))

    assert registry["schema"] == 1
    assert registered == discovered


def test_studio_http_smoke_verifies_independent_process_and_writes_manifest(tmp_path: Path) -> None:
    result = studio_http_smoke.run_smoke(tmp_path / "studio-http")

    assert result["status"] == "passed"
    assert result["server_stopped"] is True
    assert result["manifest_errors"] == []
    assert all(
        result["checks"][name]
        for name in (
            "database_checkpoint",
            "scoped_session",
            "expiry_returned",
            "expiry_preserved_on_patch",
            "expired_key_revoked",
            "expiry_cleared_explicitly",
            "cleared_key_allowed",
        )
    )
    assert verify_manifest(Path(result["manifest"])) == []


def test_studio_http_gate_fails_on_error_after_successful_checks(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    request = studio_http_smoke._request

    def fail_audit(*args: Any, **kwargs: Any) -> tuple[int, dict[str, Any], dict[str, str]]:
        if str(args[0]).endswith("audit?project_id=*"):
            raise OSError("审计请求连接中断。")
        return request(*args, **kwargs)

    monkeypatch.setattr(studio_http_smoke, "_request", fail_audit)
    result = studio_http_smoke.run_smoke(tmp_path / "interrupted-http")
    assert result["status"] == "failed"
    assert result["error"] == "审计请求连接中断。"
    assert all(result["checks"].values())
    assert result["manifest_errors"] == []


def test_structured_field_check_reports_all_steps_and_matches_node_labels() -> None:
    nodes = {"1": [0.0, 0.0, 0.0], "2": [10.0, 0.0, 0.0]}
    left = {
        "full": {"1": [0.0, 0.0, 0.0], "2": [1.0, 0.0, 0.0]},
        "unload": dict.fromkeys(nodes, [0.0, 0.0, 0.0]),
    }
    right = {
        "full": {"2": [1.03, 0.0, 0.0], "1": [0.0, 0.0, 0.0]},
        "unload": {"1": [0.0, 0.0, 1e-11], "2": [0.0, 0.0, 0.0]},
    }
    report = studio_http_smoke._compare_structured_fields(left, right, nodes=nodes)
    assert report["status"] == "failed"
    assert report["steps"]["full"]["max_difference_node"] == "2"
    assert report["steps"]["full"]["max_difference_mm"] == pytest.approx(0.03)
    assert report["steps"]["full"]["max_difference_position_mm"] == [10.0, 0.0, 0.0]
    assert report["steps"]["full"]["difference_vector_mm"] == pytest.approx([-0.03, 0.0, 0.0])
    assert report["steps"]["unload"]["status"] == "passed"
    del right["full"]["1"]
    with pytest.raises(RuntimeError, match="节点不一致"):
        studio_http_smoke._compare_structured_fields(left, right)


def test_solid_reaction_history_requires_matching_compiled_support_and_solution_frame() -> None:
    case = tc05_model_params().to_simulation_case()
    step = case.load_steps[0]
    constraints = {(10, 1), (10, 3)}
    nodes = {10: (0.0, 0.0, 0.0), 11: (1.0, 2.0, 3.0)}
    deck = b"*NSET, NSET=root\n10\n*BOUNDARY\nroot, 1, 1, 0.\n10, 3, 3, 0.\n*STEP\n"
    points = {str(label): list(point) for label, point in nodes.items()}
    source: dict[str, Any] = {
        "coordinate_system": CoordinateSystem().model_dump(mode="json"),
        "units": {"length": "mm"},
        "mesh_nodes": points,
        "nodes": points,
        "field_history": [
            {
                "step_index": step.sequence,
                "frame_index": 1,
                "frame_role": "solution",
                "total_time": step.duration,
                "reaction_force": {
                    "location": "node",
                    "unit": "N",
                    "components": ["RF1", "RF2", "RF3"],
                    "values": {"10": [0.0, 0.0, 0.0]},
                },
            }
        ],
    }
    history = studio_http_smoke._solid_reaction_history(case, deck, source, nodes, constraints)
    comparison = studio_http_smoke._compare_solid_reactions(history, history)
    assert comparison["status"] == "passed"
    assert comparison["steps"][step.step_id]["expected_dofs"] == 2
    delayed = replace(history.frames[step.step_id], total_time=step.duration + 0.25)
    with pytest.raises(RuntimeError, match="反力帧不对应"):
        studio_http_smoke._compare_solid_reactions(
            history, replace(history, frames={step.step_id: delayed})
        )
    with pytest.raises(RuntimeError, match="区域映射不一致"):
        studio_http_smoke._solid_reaction_history(case, deck, source, nodes, {(10, 1)})
    source["nodes"] = {**points, "10": [0.1, 0.0, 0.0]}
    with pytest.raises(RuntimeError, match="支承节点 10"):
        studio_http_smoke._solid_reaction_history(case, deck, source, nodes, constraints)


def test_abaqus_license_audit_writes_redacted_pass_manifest(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    raw_output = """License server status: 27800@HOST-PRIVATE
License file(s): D:/private/licenses/abaqus.lic
HOST-PRIVATE: license server UP (MASTER)
ABAQUSLM: UP
Users of abaqus: (Total of 1 license issued)
"""
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout=raw_output, stderr=""),
    )
    output = tmp_path / "license" / "manifest.json"

    report = audit_abaqus_license.audit_license(Path("abaqus.bat"), output=output)

    assert report["status"] == "passed"
    assert all(report["checks"].values())
    saved = output.read_text(encoding="utf-8")
    assert "HOST-PRIVATE" not in saved
    assert "abaqus.lic" not in saved
    assert report["stdout_sha256"]
    assert verify_manifest(output) == []


def test_abaqus_license_audit_preserves_timeout_failure(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    def timeout(*_args: object, **_kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd="abaqus", timeout=1, output="partial")

    monkeypatch.setattr(subprocess, "run", timeout)
    output = tmp_path / "manifest.json"

    report = audit_abaqus_license.audit_license(Path("abaqus.bat"), output=output, timeout=1)

    assert report["status"] == "failed"
    assert report["timed_out"] is True
    assert output.is_file()


def test_release_tag_matches_both_package_versions(tmp_path: Path) -> None:
    for package in ("mechagent-core", "mechagent"):
        path = tmp_path / "packages" / package
        path.mkdir(parents=True)
        path.joinpath("pyproject.toml").write_text(
            '[project]\nname = "demo"\nversion = "1.2.3"\n', encoding="utf-8"
        )

    assert check_release_tag.validate_release_tag(tmp_path, "v1.2.3") == "1.2.3"
    with pytest.raises(ValueError, match="不一致"):
        check_release_tag.validate_release_tag(tmp_path, "v1.2.4")


def test_sign_release_requires_complete_keyless_identity(tmp_path: Path) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({"provenance": {"source": {"gitDirty": False}}}), encoding="utf-8"
    )

    with pytest.raises(ValueError, match="certificate-identity"):
        sign_release.main(
            [
                "--manifest",
                str(manifest),
                "--bundle",
                str(tmp_path / "bundle.json"),
            ]
        )


def test_sign_release_rejects_mixed_signing_modes(tmp_path: Path) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}", encoding="utf-8")

    with pytest.raises(ValueError, match="只提供 --key 和 --signature"):
        sign_release.main(
            [
                "--manifest",
                str(manifest),
                "--key",
                str(tmp_path / "key.pem"),
                "--signature",
                str(tmp_path / "signature.sig"),
                "--bundle",
                str(tmp_path / "bundle.json"),
            ]
        )


def test_sign_release_validates_artifact_integrity_before_signing(tmp_path: Path) -> None:
    artifact = tmp_path / "packages" / "mechagent" / "dist" / "package.whl"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"package")
    manifest = tmp_path / "dist" / "manifest.json"
    manifest.parent.mkdir()
    manifest.write_text(
        json.dumps(
            {
                "schemaVersion": "mechagent.release-manifest.v1",
                "version": "1.2.3",
                "provenance": {"source": {"gitDirty": False}},
                "artifacts": [
                    {
                        "path": "packages/mechagent/dist/package.whl",
                        "size": artifact.stat().st_size,
                        "sha256": verify_release._sha256(artifact),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    artifact.write_bytes(b"tampered")

    with pytest.raises(ValueError, match="摘要不匹配"):
        sign_release.main(
            [
                "--manifest",
                str(manifest),
                "--root",
                str(tmp_path),
                "--bundle",
                str(tmp_path / "bundle.json"),
                "--certificate-identity",
                "https://github.com/example/repo/.github/workflows/release.yml@refs/tags/v1.2.3",
            ]
        )


def test_verify_release_checks_artifact_digest_and_rejects_tampering(tmp_path: Path) -> None:
    artifact = tmp_path / "package.whl"
    artifact.write_bytes(b"package")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schemaVersion": "mechagent.release-manifest.v1",
                "version": "1.2.3",
                "provenance": {"source": {"gitDirty": False}},
                "artifacts": [
                    {
                        "path": artifact.name,
                        "size": artifact.stat().st_size,
                        "sha256": verify_release._sha256(artifact),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    assert verify_release.load_manifest(manifest)["version"] == "1.2.3"
    artifact.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="摘要不匹配"):
        verify_release.load_manifest(manifest)


def test_verify_release_resolves_repository_relative_artifacts(tmp_path: Path) -> None:
    artifact = tmp_path / "packages" / "mechagent" / "dist" / "package.whl"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"package")
    manifest = tmp_path / "dist" / "manifest.json"
    manifest.parent.mkdir()
    manifest.write_text(
        json.dumps(
            {
                "schemaVersion": "mechagent.release-manifest.v1",
                "version": "1.2.3",
                "provenance": {"source": {"gitDirty": False}},
                "artifacts": [
                    {
                        "path": "packages/mechagent/dist/package.whl",
                        "size": artifact.stat().st_size,
                        "sha256": verify_release._sha256(artifact),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    assert verify_release.load_manifest(manifest, root=tmp_path)["version"] == "1.2.3"


def test_release_download_requires_every_manifest_asset(tmp_path: Path) -> None:
    # 发布下载目录不保留构建路径；每项已签名摘要仍必须对应一个实际文件。
    artifact = tmp_path / "mechagent-python-runtime-audit.json"
    artifact.write_text('{"dependencies": []}', encoding="utf-8")
    manifest = tmp_path / "mechagent-release-manifest.json"
    record = {
        "path": f"dist/{artifact.name}",
        "size": artifact.stat().st_size,
        "sha256": verify_release._sha256(artifact),
    }
    document = {
        "schemaVersion": "mechagent.release-manifest.v1",
        "version": "1.2.3",
        "provenance": {"source": {"gitDirty": False}},
        "artifacts": [record],
    }
    manifest.write_text(json.dumps(document), encoding="utf-8")
    assert verify_release.load_manifest(manifest, layout="download") == document
    with pytest.raises(FileNotFoundError, match=artifact.name):
        verify_release.load_manifest(manifest)
    artifact.unlink()
    with pytest.raises(FileNotFoundError, match=artifact.name):
        verify_release.load_manifest(manifest, layout="download")
    artifact.write_text('{"dependencies": []}', encoding="utf-8")
    document["artifacts"] = [record, {**record, "path": f"other/{artifact.name}"}]
    manifest.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match="重复的资产文件名"):
        verify_release.load_manifest(manifest, layout="download")


def test_release_manifest_can_bind_commit_and_version(tmp_path: Path) -> None:
    artifact = tmp_path / "package.whl"
    artifact.write_bytes(b"package")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schemaVersion": "mechagent.release-manifest.v1",
                "version": "1.2.3",
                "gitCommit": "abc123",
                "provenance": {"source": {"gitDirty": False, "gitCommit": "abc123"}},
                "artifacts": [
                    {
                        "path": artifact.name,
                        "size": artifact.stat().st_size,
                        "sha256": verify_release._sha256(artifact),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    assert (
        verify_release.load_manifest(manifest, expected_commit="abc123", expected_version="1.2.3")[
            "version"
        ]
        == "1.2.3"
    )
    with pytest.raises(ValueError, match="Git 提交"):
        verify_release.load_manifest(manifest, expected_commit="def456")
    with pytest.raises(ValueError, match="版本"):
        verify_release.load_manifest(manifest, expected_version="1.2.4")


def test_verify_release_invokes_keyless_cosign_with_identity(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    artifact = tmp_path / "package.whl"
    artifact.write_bytes(b"package")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schemaVersion": "mechagent.release-manifest.v1",
                "version": "1.2.3",
                "provenance": {"source": {"gitDirty": False}},
                "artifacts": [
                    {
                        "path": artifact.name,
                        "size": artifact.stat().st_size,
                        "sha256": verify_release._sha256(artifact),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    bundle = tmp_path / "bundle.json"
    bundle.write_text("{}", encoding="utf-8")
    commands: list[list[str]] = []
    monkeypatch.setattr(shutil, "which", lambda _: "cosign.exe")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **_kwargs: commands.append(command),
    )

    verify_release.main(
        [
            "--manifest",
            str(manifest),
            "--bundle",
            str(bundle),
            "--certificate-identity",
            "https://github.com/example/repo/.github/workflows/release.yml@refs/tags/v1.2.3",
        ]
    )

    assert len(commands) == 1
    assert commands[0][1:3] == ["verify-blob", "--bundle"]
    assert "--certificate-identity" in commands[0]


def _two_step_odb_result() -> tuple[SimulationCase, dict[str, Any]]:
    case = run_multistep.multistep_case("abaqus")
    raw_steps: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []
    for step, scale in ((1, 1.0), (2, 0.5)):
        frames = []
        for increment, factor in ((0, 0.0 if step == 1 else 1.0), (1, scale)):
            fields = {
                "displacement": {"unit": "mm", "values": {"2": [0.0, -14.88095 * factor, 0.0]}},
                "stress": {"unit": "MPa", "values": {"1": [187.5 * factor, 0.0, 0.0]}},
                "strain": {"values": {"1": [0.001 * factor, 0.0, 0.0]}},
                "volume": {"unit": "mm^3", "values": {"1": 800000.0}},
                "strain_energy_density": {"unit": "N/mm^2", "values": {"1": 0.01 * factor**2}},
                "reaction_force": {"unit": "N", "values": {"1": [0.0, 1000.0 * factor, 0.0]}},
                "energy": {"unit": "N*mm", "values": {"ALLIE": 7440.476 * factor**2}},
            }
            metadata = {
                "frame_index": increment,
                "total_time": float(step - 1 + increment),
                "frame_role": "initial" if increment == 0 else "solution",
            }
            frames.append({**metadata, "fields": fields})
            history.append({**metadata, "step_name": f"step-{step}", **fields})
        raw_steps.append(
            {
                "name": f"step-{step}",
                "frames": frames,
                "history": {
                    name: [[0, 0], [1, 1]] for name in ("ALLIE", "ALLSE", "ALLWK", "ALLPD")
                },
            }
        )
    result = attach_case_result_fields(
        {
            "success": True,
            "solver_version": "2023",
            "nodes": {"1": [0.0, 0.0, 0.0], "2": [1000.0, 0.0, 0.0]},
            "fields": raw_steps[-1]["frames"][-1]["fields"],
            "field_history": history,
            "steps": raw_steps,
        },
        case,
    )
    return case, result


@pytest.mark.parametrize(
    "defect", ["step", "raw_frame", "requested_field", "selected_frame", "history"]
)
def test_multistep_evidence_rejects_incomplete_frame_records(defect: str) -> None:
    case, result = _two_step_odb_result()
    assert run_multistep.summarize(result, case, "abaqus")["status"] == "passed"
    if defect == "step":
        result["steps"][0] = None
    elif defect == "raw_frame":
        result["steps"][0]["frames"][0] = None
    elif defect == "requested_field":
        result["requested_fields"]["displacement"]["values"] = {}
    elif defect == "selected_frame":
        result["step_results"][0]["frames"].append({"frame_index": None})
    else:
        result["field_history"][0] = None
    assert run_multistep.summarize(result, case, "abaqus")["status"] == "failed"


@pytest.mark.parametrize(
    ("run", "args"),
    [
        (run_abaqus_multistep.main, ["--abaqus", "abaqus"]),
        (run_calculix_multistep.main, ["--calculix", "ccx"]),
        (run_backend_comparison.main, ["--calculix", "ccx", "--abaqus", "abaqus"]),
    ],
)
def test_solver_evidence_entrypoints_refuse_to_overwrite_results(
    tmp_path: Path, run: Callable[[list[str]], int], args: list[str]
) -> None:
    original = tmp_path / "result.json"
    original.write_text("retained result", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        run([*args, "--output-dir", str(tmp_path)])
    assert exc.value.code == 2
    assert original.read_text(encoding="utf-8") == "retained result"
    assert list(tmp_path.iterdir()) == [original]


def test_backend_comparison_script_writes_verifiable_manifest(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    def fake_run_case(*args: object, **_kwargs: object) -> dict[str, object]:
        return {"case_id": str(args[0]), "status": "passed"}

    monkeypatch.setattr(run_backend_comparison, "_run_case", fake_run_case)

    assert (
        run_backend_comparison.main(
            [
                "--case-id",
                "TC-01",
                "--calculix",
                "ccx",
                "--abaqus",
                "abaqus",
                "--output-dir",
                str(tmp_path),
            ]
        )
        == 0
    )
    manifest = tmp_path / "manifest.json"
    assert verify_manifest(manifest) == []
    manifest_payload = json.loads(manifest.read_text(encoding="utf-8"))
    assert manifest_payload["status"] == "passed"
    assert manifest_payload["tolerance"] == {
        "relative": 0.03,
        "absolute": 0.005,
        "mapped_relative": 0.1,
        "mapped_absolute": 0.005,
    }


def test_backend_comparison_includes_multistep_gate_in_case_status(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    calls = 0

    class FakeAdapter:
        def __init__(self, _config: object) -> None:
            nonlocal calls
            self.backend = "calculix" if calls == 0 else "abaqus"
            calls += 1

        def run_case(self, _case: object) -> dict[str, object]:
            frames: list[dict[str, Any]] = [
                {"fields": {"displacement": {"values": {"1": 0.0}}}},
                {"fields": {"displacement": {"values": {"1": 1.0}}}},
            ]
            if self.backend == "abaqus":
                frames = frames[:1]
            step_frames: list[dict[str, object]] = [
                {
                    "frame_index": index,
                    "fields": frame["fields"],
                }
                for index, frame in enumerate(frames)
            ]
            step_fields: dict[str, object] = {
                "step_id": "step-1",
                "frames": step_frames,
            }
            return {
                "success": True,
                "fields": {"displacement": {"location": "node", "values": {"1": 0.0}}},
                "requested_fields": {"displacement": {"location": "node", "values": {"1": 0.0}}},
                "step_results": [step_fields],
                "mapped_fields": {},
                "mapped_step_fields": [
                    {
                        "step_id": "step-1",
                        "frames": [
                            {
                                "frame_index": item["frame_index"],
                                "mapped_fields": {},
                            }
                            for item in step_frames
                        ],
                    }
                ],
            }

    monkeypatch.setattr(run_backend_comparison, "CalculiXAdapter", FakeAdapter)
    monkeypatch.setattr(run_backend_comparison, "AbaqusAdapter", FakeAdapter)

    row = run_backend_comparison._run_case(
        "TC-01",
        calculix="ccx",
        abaqus="abaqus",
        output_dir=tmp_path,
        timeout=10,
        tolerance=run_backend_comparison.ComparisonTolerance(relative=0.03, absolute=0.005),
        mapped_tolerance=run_backend_comparison.ComparisonTolerance(relative=0.1, absolute=0.005),
    )

    comparison = row["comparison"]
    assert isinstance(comparison, dict)
    assert comparison["requested_step_fields"]["status"] == "failed"
    assert comparison["mapped_step_fields"]["status"] == "failed"
    assert row["status"] == "failed"


def test_backend_comparison_paths_are_portable() -> None:
    root = Path("C:/evidence")
    assert (
        run_backend_comparison._portable_path(root, root / "TC-01" / "calculix" / "result.json")
        == "TC-01/calculix/result.json"
    )


def test_run_benchmarks_script_uses_configured_output_dir(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    output_dir = tmp_path / "reports"
    config_path = tmp_path / "mechagent.yaml"
    config_path.write_text(
        f"""
solver:
  calculix:
    path: custom-ccx
output:
  output_dir: {output_dir.as_posix()}
""".strip(),
        encoding="utf-8",
    )

    def fake_run_core_benchmarks(
        solver_path: str,
        work_dir: Path | None,
        num_cpus: int,
        timeout: int,
    ) -> list[BenchmarkResult]:
        assert solver_path == "custom-ccx"
        assert work_dir is None
        assert num_cpus == 1
        assert timeout == 3600
        return [
            BenchmarkResult(
                case_id="TC-XX",
                description="unit",
                predicted=1.0,
                reference=1.0,
                relative_error=0.0,
                tolerance=0.01,
                quantity="u",
                unit="mm",
                solver="unit",
            )
        ]

    monkeypatch.setattr(run_benchmarks, "run_core_benchmarks", fake_run_core_benchmarks)

    result = run_benchmarks.main(["--config", str(config_path)])

    assert result == 0
    assert (output_dir / "benchmark_results.json").exists()


def test_run_benchmarks_script_writes_independent_evidence_manifest(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    config_path = tmp_path / "mechagent.yaml"
    config_path.write_text("output:\n  output_dir: reports\n", encoding="utf-8")
    evidence_dir = tmp_path / "evidence"

    monkeypatch.setattr(
        run_benchmarks,
        "run_core_benchmarks",
        lambda **_kwargs: [
            BenchmarkResult(
                case_id="TC-XX",
                description="unit",
                predicted=1.0,
                reference=1.0,
                relative_error=0.0,
                tolerance=0.01,
                quantity="u",
                unit="mm",
                solver="unit",
            )
        ],
    )

    result = run_benchmarks.main(["--config", str(config_path), "--output-dir", str(evidence_dir)])

    manifest = evidence_dir / "manifest.json"
    assert result == 0
    assert json.loads(manifest.read_text(encoding="utf-8"))["status"] == "passed"
    assert verify_manifest(manifest) == []


@pytest.mark.parametrize(
    ("reference_required", "reference_status", "equilibrium_status", "expected_exit"),
    [
        (True, "passed", "passed", 0),
        (True, "passed", "failed", 1),
        (True, "passed", "unverified", 1),
        (True, "unverified", "passed", 1),
        (False, "unverified", "passed", 0),
        (False, "unverified", "failed", 1),
    ],
)
def test_run_natural_language_cases_requires_equilibrium_and_applicable_reference(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    reference_required: bool,
    reference_status: str,
    equilibrium_status: str,
    expected_exit: int,
) -> None:
    output_dir = tmp_path / "runs"
    config = MechAgentConfig(output=OutputSettings(output_dir=output_dir))
    captured: dict[str, object] = {}

    class FakeResult:
        summary = {
            "tasks": [
                {
                    "model_params": {
                        "case_id": "STATIC-BEAM",
                        "geometry": {"type": "beam"},
                        "loads": [{"type": "force"}],
                    },
                    "solver_result": {
                        "success": True,
                        "verification_status": reference_status,
                        "reference": 0.5 if reference_status == "passed" else None,
                        "equilibrium": {"status": equilibrium_status},
                    },
                }
            ],
            "report_path": "report.md",
        }

    class FakeAgent:
        def __init__(self, active_config: MechAgentConfig) -> None:
            captured["output_dir"] = active_config.output.output_dir
            self.config = active_config

        @classmethod
        def from_config(cls, _path: Path) -> "FakeAgent":
            return cls(config)

        def run(self, _request: str) -> FakeResult:
            return FakeResult()

    monkeypatch.setattr(run_natural_language_cases, "MechAgent", FakeAgent)
    monkeypatch.setattr(
        run_natural_language_cases,
        "STATIC_LANGUAGE_CASES",
        [
            natural_language_cases.StaticLanguageCase(
                case_id="SC-XX",
                request="unit",
                geometry_type="beam",
                load_type="force",
                model_case_id="STATIC-BEAM",
                reference_required=reference_required,
            )
        ],
    )

    result = run_natural_language_cases.main(["--config", str(tmp_path / "config.yaml")])

    assert result == expected_exit
    assert captured["output_dir"] == output_dir / "natural_language_cases"
    evidence_dir = output_dir / "natural_language_cases"
    rows = json.loads((evidence_dir / "results.json").read_text(encoding="utf-8"))
    manifest = json.loads((evidence_dir / "manifest.json").read_text(encoding="utf-8"))
    assert rows[0]["solver_success"] is True
    assert rows[0]["verification_status"] == reference_status
    assert rows[0]["equilibrium"]["status"] == equilibrium_status
    assert rows[0]["passed"] is (expected_exit == 0)
    assert manifest["status"] == ("passed" if expected_exit == 0 else "failed")


def test_run_natural_language_cases_records_case_failure_in_manifest(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    output_dir = tmp_path / "runs"
    config = MechAgentConfig(output=OutputSettings(output_dir=output_dir))

    class FakeAgent:
        @classmethod
        def from_config(cls, _path: Path) -> "FakeAgent":
            return cls(config)

        def __init__(self, active_config: MechAgentConfig) -> None:
            self.config = active_config

        def run(self, _request: str) -> object:
            raise RuntimeError("求解器返回码为 7")

    monkeypatch.setattr(run_natural_language_cases, "MechAgent", FakeAgent)
    monkeypatch.setattr(
        run_natural_language_cases,
        "STATIC_LANGUAGE_CASES",
        [
            natural_language_cases.StaticLanguageCase(
                case_id="SC-FAIL",
                request="unit",
                geometry_type="beam",
                load_type="force",
                model_case_id="STATIC-BEAM",
            )
        ],
    )

    result = run_natural_language_cases.main(["--config", str(tmp_path / "config.yaml")])

    evidence_dir = output_dir / "natural_language_cases"
    payload = json.loads((evidence_dir / "results.json").read_text(encoding="utf-8"))
    manifest = json.loads((evidence_dir / "manifest.json").read_text(encoding="utf-8"))
    assert result == 1
    assert payload[0]["passed"] is False
    assert payload[0]["error"] == "求解器返回码为 7"
    assert manifest["status"] == "failed"
    assert verify_manifest(evidence_dir / "manifest.json") == []


def test_run_llm_smoke_uses_configured_output_dir_and_validates_trace_summary(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    output_dir = tmp_path / "runs"
    report_path = output_dir / "llm_smoke" / "RUN" / "report.md"
    report_path.parent.mkdir(parents=True)
    report_path.write_text("# unit\n\n## LLM 工程解释\n\n### 综合结论\n\n- ok\n", encoding="utf-8")
    config = MechAgentConfig(output=OutputSettings(output_dir=output_dir))
    captured: dict[str, object] = {}

    class FakeResult:
        summary = {
            "success": True,
            "work_dir": str(output_dir / "llm_smoke" / "RUN"),
            "report_path": str(report_path),
            "reporter_llm_trace": _trace_summary("ReporterAgent"),
            "tasks": [
                {
                    "task_id": "TASK_1",
                    "capability_id": "structural_static",
                    "planner_llm_trace": _trace_summary("Planner"),
                    "designer_llm_trace": _trace_summary("Designer"),
                    "mesh_llm_trace": _trace_summary("MeshAgent"),
                    "model_params": {"case_id": "STATIC-BEAM"},
                    "solver_result": {
                        "success": True,
                        "passed": True,
                        "verification_status": "passed",
                        "quantity": "tip_deflection",
                        "relative_error": 0.001,
                        "solver_llm_trace": _trace_summary("SolverAgent"),
                    },
                    "post_summary": {
                        "postproc_llm_trace": _trace_summary("PostProcAgent"),
                        "analyst_llm_trace": _trace_summary("AnalystAgent"),
                    },
                }
            ],
        }

    class FakeAgent:
        def __init__(self, active_config: MechAgentConfig) -> None:
            captured["output_dir"] = active_config.output.output_dir
            captured["llm_enabled"] = active_config.orchestrator.use_llm_agents
            self.config = active_config

        @classmethod
        def from_config(cls, _path: Path) -> "FakeAgent":
            return cls(config)

        def run(self, _request: str, use_llm_agents: bool | None = None) -> FakeResult:
            assert use_llm_agents is True
            return FakeResult()

    monkeypatch.setattr(run_llm_smoke, "MechAgent", FakeAgent)

    result = run_llm_smoke.main(["--config", str(tmp_path / "config.yaml")])

    assert result == 0
    assert captured["output_dir"] == output_dir / "llm_smoke"
    assert captured["llm_enabled"] is True


def test_run_llm_smoke_rejects_missing_agent_trace() -> None:
    summary = {
        "success": True,
        "reporter_llm_trace": _trace_summary("ReporterAgent"),
        "tasks": [
            {
                "task_id": "TASK_1",
                "planner_llm_trace": _trace_summary("Planner"),
                "designer_llm_trace": {"agent": "Designer", "used": False},
                "mesh_llm_trace": _trace_summary("MeshAgent"),
                "model_params": {"case_id": "STATIC-BEAM"},
                "solver_result": {
                    "success": True,
                    "passed": True,
                    "verification_status": "passed",
                    "solver_llm_trace": _trace_summary("SolverAgent"),
                },
                "post_summary": {
                    "postproc_llm_trace": _trace_summary("PostProcAgent"),
                    "analyst_llm_trace": _trace_summary("AnalystAgent"),
                },
            }
        ],
    }

    smoke = run_llm_smoke.evaluate_llm_smoke_summary(summary)

    assert smoke["passed"] is False
    assert any(
        item["name"] == "TASK_1.designer_llm_trace" and item["passed"] is False
        for item in smoke["checks"]
    )


def test_run_llm_smoke_accepts_noncritical_advisory_errors(tmp_path: Path) -> None:
    report_path = tmp_path / "RUN" / "report.md"
    report_path.parent.mkdir()
    report_path.write_text("# unit\n\n## LLM 工程解释\n\n### 综合结论\n\n- ok\n", encoding="utf-8")
    summary = {
        "success": True,
        "report_path": str(report_path),
        "reporter_llm_trace": _trace_summary("ReporterAgent"),
        "tasks": [
            {
                "task_id": "TASK_1",
                "planner_llm_trace": _trace_summary("Planner", error="请求超时"),
                "designer_llm_trace": _trace_summary("Designer"),
                "mesh_llm_trace": _trace_summary("MeshAgent", error="请求超时"),
                "model_params": {"case_id": "STATIC-BEAM"},
                "solver_result": {
                    "success": True,
                    "passed": True,
                    "verification_status": "passed",
                    "solver_llm_trace": _trace_summary("SolverAgent", error="请求超时"),
                },
                "post_summary": {
                    "postproc_llm_trace": _trace_summary("PostProcAgent", error="请求超时"),
                    "analyst_llm_trace": _trace_summary("AnalystAgent", error="请求超时"),
                },
            }
        ],
    }

    smoke = run_llm_smoke.evaluate_llm_smoke_summary(summary)

    assert smoke["passed"] is True
    assert any(
        item["name"] == "TASK_1.mesh_llm_trace_attempted" and item["passed"] is True
        for item in smoke["checks"]
    )


def test_check_wheel_install_finds_single_wheel(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    wheel = dist / "mechagent-0.1.0-py3-none-any.whl"
    wheel.write_text("unit", encoding="utf-8")

    assert check_wheel_install._find_single_wheel(dist, "mechagent-*.whl") == wheel


def test_check_wheel_install_rejects_missing_or_ambiguous_wheels(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()

    with pytest.raises(FileNotFoundError, match="数量必须为 1"):
        check_wheel_install._find_single_wheel(dist, "mechagent-*.whl")
    (dist / "mechagent-0.1.0-py3-none-any.whl").write_text("unit", encoding="utf-8")
    (dist / "mechagent-0.1.1-py3-none-any.whl").write_text("unit", encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="数量必须为 1"):
        check_wheel_install._find_single_wheel(dist, "mechagent-*.whl")


def test_generate_sbom_contains_python_and_npm_packages(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    lockfile = tmp_path / "apps/mechagent-studio/package-lock.json"
    lockfile.parent.mkdir(parents=True)
    lockfile.write_text(
        '{"packages": {"": {"name": "studio"}, '
        '"node_modules/@scope/widget": {"version": "1.2.3"}}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        generate_sbom,
        "_pip_packages",
        lambda: [
            generate_sbom._package(
                package_id="SPDXRef-PyPI-demo-1-0",
                name="demo",
                version="1.0",
                purl="pkg:pypi/demo@1.0",
                license_declared="MIT",
            )
        ],
    )

    document = generate_sbom.build_document(tmp_path)

    assert document["spdxVersion"] == "SPDX-2.3"
    packages = {item["name"]: item for item in document["packages"]}
    assert packages["demo"]["licenseDeclared"] == "MIT"
    assert packages["demo"]["licenseConcluded"] == "NOASSERTION"
    assert packages["@scope/widget"]["externalRefs"][0]["referenceLocator"] == (
        "pkg:npm/@scope/widget@1.2.3"
    )
    assert len(document["documentDescribes"]) == 2


def test_build_release_manifest_records_hashes_and_versions(tmp_path: Path) -> None:
    for distribution in ("mechagent-core", "mechagent"):
        package_dir = tmp_path / "packages" / distribution
        package_dir.mkdir(parents=True)
        (package_dir / "pyproject.toml").write_text(
            '[project]\nversion = "1.2.3"\n', encoding="utf-8"
        )
        dist_dir = package_dir / "dist"
        dist_dir.mkdir()
        normalized = distribution.replace("-", "_")
        (dist_dir / f"{normalized}-1.2.3-py3-none-any.whl").write_bytes(b"wheel")
        (dist_dir / f"{normalized}-1.2.3.tar.gz").write_bytes(b"sdist")
    sbom = tmp_path / "dist" / "mechagent-sbom.spdx.json"
    sbom.parent.mkdir()
    sbom.write_text("{}", encoding="utf-8")

    document = build_release_manifest.build_document(tmp_path)

    assert document["schemaVersion"] == "mechagent.release-manifest.v1"
    assert document["version"] == "1.2.3"
    assert len(document["artifacts"]) == 5
    assert all(len(item["sha256"]) == 64 for item in document["artifacts"])
    assert document["provenance"]["schemaVersion"] == "mechagent.build-provenance.v1"
    assert document["provenance"]["source"]["gitCommit"] == document["gitCommit"]
    assert document["provenance"]["builder"]["pythonVersion"]


def test_build_release_manifest_rejects_missing_artifacts(tmp_path: Path) -> None:
    for distribution in ("mechagent-core", "mechagent"):
        package_dir = tmp_path / "packages" / distribution
        package_dir.mkdir(parents=True)
        (package_dir / "pyproject.toml").write_text(
            '[project]\nversion = "1.2.3"\n', encoding="utf-8"
        )

    with pytest.raises(FileNotFoundError, match="wheel 数量必须为 1"):
        build_release_manifest.build_document(tmp_path)


def test_build_release_manifest_source_state_detects_untracked_files(tmp_path: Path) -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git 不在测试环境 PATH 中。")
    subprocess.run([git, "init", "--quiet"], cwd=tmp_path, check=True)
    tracked = tmp_path / "tracked.txt"
    tracked.write_text("tracked", encoding="utf-8")
    subprocess.run([git, "add", "tracked.txt"], cwd=tmp_path, check=True)
    subprocess.run(
        [
            git,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "init",
            "--quiet",
        ],
        cwd=tmp_path,
        check=True,
    )
    assert build_release_manifest._git_dirty(tmp_path) is False
    (tmp_path / "untracked.txt").write_text("untracked", encoding="utf-8")
    assert build_release_manifest._git_dirty(tmp_path) is True


def test_check_wheel_install_import_check_validates_type_markers() -> None:
    assert "app_typed.exists()" in check_wheel_install._IMPORT_CHECK_CODE
    assert "core_typed.exists()" in check_wheel_install._IMPORT_CHECK_CODE


def test_check_wheel_install_import_check_validates_license_files() -> None:
    assert 'single_path("mechagent-*.dist-info")' in check_wheel_install._IMPORT_CHECK_CODE
    assert 'single_path("mechagent_core-*.dist-info")' in check_wheel_install._IMPORT_CHECK_CODE
    assert '"licenses" / "LICENSE"' in check_wheel_install._IMPORT_CHECK_CODE
    assert "Requires-Dist: mechagent-core=={version('mechagent-core')}" in (
        check_wheel_install._IMPORT_CHECK_CODE
    )
    assert "Requires-Dist: langgraph>=0.2" in check_wheel_install._IMPORT_CHECK_CODE
    assert "Requires-Dist: gmsh>=4.13" in check_wheel_install._IMPORT_CHECK_CODE
    assert "entry_points.txt" in check_wheel_install._IMPORT_CHECK_CODE
    assert "mechagent = mechagent.cli:app" in check_wheel_install._IMPORT_CHECK_CODE


def _trace_summary(agent: str, error: str | None = None) -> dict[str, object]:
    return {
        "agent": agent,
        "used": True,
        "error": error,
        "prompt_chars": 10,
        "response_chars": 0 if error else 10,
    }
