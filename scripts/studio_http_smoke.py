"""通过独立 Studio 服务验收 HTTP、浏览器权限、双后端作业和归档恢复。"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import gmsh

from mechagent import CADCaseInput, CADPreview, StructuredCaseInput, StudioClient
from mechagent.config import (
    DEFAULT_STATIC_NODE_FRAME_LIMIT,
    MechAgentConfig,
    OutputSettings,
    StudioStorageSettings,
)
from mechagent.core.adapters.static_inp import (
    case_cload_steps,
    fixed_translation_axes,
    iter_inp_cards,
)
from mechagent.core.cad_mesh import (
    CADStaticBoundaries,
    DofKey,
    Vec3,
    cad_input_mesh_digest,
    cad_shared_faces,
    native_node_matches,
    prepare_cad_static,
)
from mechagent.core.compare import SUPPORT_REACTION_TOLERANCE, compare_support_reactions
from mechagent.core.exceptions import SolverError
from mechagent.core.integration_points import finite_value
from mechagent.core.models import (
    CoordinateSystem,
    ElementType,
    LoadStepSpec,
    MaterialSpec,
    StructuredRootRefinement,
    StructuredSectionDivisions,
    StructuredSectionEdgeRefinement,
)
from mechagent.core.models.case import SimulationCase
from mechagent.core.models.geometry import STRUCTURED_HEXAHEDRA
from mechagent.core.results import (
    CaseEndFrame,
    case_end_frames,
    compute_mesh_digest,
    compute_physical_case_digest,
)
from mechagent.core.structured_hex import STRUCTURED_LAYOUT_FIELDS, plan_structured_model
from mechagent.core.validation import axial_bar_end_displacement, tc05_model_params
from mechagent.evidence import atomic_json, sha256, verify_manifest, write_manifest
from mechagent.orchestrator.cad_case import prepare_cad_case
from mechagent.redaction import redact_sensitive_text
from mechagent.runtime.artifacts import S3ArtifactStore
from mechagent.runtime.store import TERMINAL, JobStore

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from scripts.drill_studio_recovery import run_recovery_drill  # noqa: E402

_STRUCTURED_SEED_SIZE_MM = 5.0


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _request(
    url: str, *, method: str = "GET", token: str | None = None, body: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any], dict[str, str]]:
    data = None
    headers = {"Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
            return response.status, payload, dict(response.headers.items())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"detail": raw}
        return exc.code, payload, dict(exc.headers.items())


def _write_config(
    path: Path,
    database: Path,
    admin_key: str,
    *,
    storage: StudioStorageSettings | None = None,
    calculix: Path | None = None,
    abaqus: Path | None = None,
    output: OutputSettings | None = None,
) -> None:
    settings: dict[str, Any] = {
        "database": str(database),
        "artifact_root": str(database.parent / "objects"),
        "artifact_backend": "filesystem",
        "max_workers": 1,
        "max_queued": 4,
        "auth_required": True,
        "auth_api_key_sha256": hashlib.sha256(admin_key.encode("utf-8")).hexdigest(),
        "auth_subject": "http-admin",
        "auth_organization": "engineering",
        "auth_roles": ["admin"],
        "auth_projects": ["default"],
    }
    if storage is not None:
        settings.update(storage.model_dump(mode="json"))
    config = {"studio": settings}
    if output is not None:
        config["output"] = output.model_dump(mode="json")
    if calculix is not None:
        config["solver"] = {
            "default": "calculix",
            "calculix": {"path": str(calculix), "timeout": 90},
        }
    if abaqus is not None:
        config.setdefault("solver", {})["abaqus"] = {"path": str(abaqus), "timeout": 180}
    atomic_json(path, config)


def _start_server(config: Path, port: int) -> subprocess.Popen[str]:
    code = (
        "import sys, uvicorn; "
        "from pathlib import Path; "
        "from mechagent.ui.server import create_studio_app; "
        "uvicorn.run(create_studio_app(Path(sys.argv[1])), host='127.0.0.1', "
        "port=int(sys.argv[2]), log_level='warning')"
    )
    return subprocess.Popen(
        [sys.executable, "-c", code, str(config), str(port)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )


def _stop_server(process: subprocess.Popen[str]) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    for stream in (process.stdout, process.stderr):
        if stream is not None:
            stream.close()


@contextmanager
def _live_server(config: Path) -> Iterator[str]:
    port = _free_port()
    process = _start_server(config, port)
    try:
        base_url = f"http://127.0.0.1:{port}"
        _wait_ready(process, base_url)
        yield base_url
    finally:
        _stop_server(process)


def _wait_ready(process: subprocess.Popen[str], base_url: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            stderr = process.stderr.read() if process.stderr is not None else ""
            raise RuntimeError(f"Studio HTTP 进程提前退出：{stderr[-1000:]}")
        try:
            status, _, _ = _request(f"{base_url}/api/health")
            if status == 200:
                return
        except (OSError, urllib.error.URLError):
            pass
        time.sleep(0.2)
    raise TimeoutError("Studio HTTP 服务未在限定时间内就绪。")


def _checkpoint_database(database: Path) -> None:
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True)) as connection:
        result = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if result is None or int(result[0]) != 0:
        raise RuntimeError(f"SQLite WAL checkpoint 未完成：{database}")


def run_smoke(output_dir: Path) -> dict[str, Any]:
    """启动独立 HTTP 服务并返回不含凭据的验证结果。"""

    output_dir = output_dir.resolve()
    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError(f"HTTP smoke 输出目录必须为空：{output_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)
    config = output_dir / "studio-config.json"
    database = output_dir / "jobs.sqlite3"
    admin_key = secrets.token_urlsafe(32)
    _write_config(config, database, admin_key)
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    process = _start_server(config, port)
    checks: dict[str, bool] = {}
    observations: dict[str, Any] = {"endpoint": base_url, "port": port}
    child_key = ""
    rotated_key = ""
    try:
        _wait_ready(process, base_url)
        status, _, _ = _request(f"{base_url}/api/v1/capabilities")
        checks["missing_credentials_rejected"] = status == 401

        status, _, headers = _request(f"{base_url}/api/v1/capabilities", token=admin_key)
        checks["admin_authentication"] = status == 200
        checks["version_header"] = (
            next(
                (
                    value
                    for key, value in headers.items()
                    if key.lower() == "x-mechagent-api-version"
                ),
                None,
            )
            == "v1"
        )

        # 预检应拒绝单位错误，即使几何、材料、载荷和支承字段齐全。
        ready_request = "梁长1000mm、截面20mmx40mm、材料钢，一端固支，端部向下1000N静力分析"
        inspect_url = f"{base_url}/api/v1/inspect?project_id=default"
        status, report, _ = _request(
            inspect_url, method="POST", token=admin_key, body={"request": ready_request}
        )
        checks["request_ready"] = status == 200 and report.get("ready") is True
        status, report, _ = _request(
            inspect_url,
            method="POST",
            token=admin_key,
            body={"request": ready_request.replace("1000mm", "1000mm²")},
        )
        checks["request_invalid_unit_blocked"] = (
            status == 200
            and report.get("ready") is False
            and any(
                error.get("code") == "invalid_required_inputs"
                for error in report.get("errors", [])
                if isinstance(error, dict)
            )
        )

        status, created, _ = _request(
            f"{base_url}/api/v1/identities",
            method="POST",
            token=admin_key,
            body={
                "subject": "http-runner",
                "organization": "engineering",
                "roles": ["runner"],
                "projects": ["project-a"],
                "expires_at": "2099-01-01T00:00:00Z",
            },
        )
        child_key = str(created.get("api_key", ""))
        checks["identity_creation"] = status == 201 and child_key.startswith("mech_")
        checks["key_not_returned_as_digest"] = "api_key_sha256" not in json.dumps(
            created, ensure_ascii=False
        )
        status, identities, _ = _request(f"{base_url}/api/v1/identities", token=admin_key)
        listed = identities.get("identities", []) if isinstance(identities, dict) else []
        checks["expiry_returned"] = status == 200 and any(
            item.get("subject") == "http-runner"
            and item.get("expires_at") == "2099-01-01T00:00:00+00:00"
            for item in listed
            if isinstance(item, dict)
        )
        status, preserved, _ = _request(
            f"{base_url}/api/v1/identities/http-runner",
            method="PATCH",
            token=admin_key,
            body={"organization": "engineering"},
        )
        checks["expiry_preserved_on_patch"] = (
            status == 200
            and preserved.get("identity", {}).get("expires_at") == "2099-01-01T00:00:00+00:00"
        )

        status, _, _ = _request(f"{base_url}/api/v1/jobs?project_id=project-a", token=child_key)
        checks["project_scope_allowed"] = status == 200
        status, _, _ = _request(f"{base_url}/api/v1/jobs?project_id=project-b", token=child_key)
        checks["project_scope_denied"] = status == 403

        status, identity, headers = _request(
            f"{base_url}/api/v1/session?project_id=project-a", token=child_key
        )
        checks["scoped_session"] = (
            status == 200
            and identity
            == {
                "auth_required": True,
                "subject": "http-runner",
                "organization": "engineering",
                "roles": ["runner"],
                "projects": ["project-a"],
                "scope": {
                    "organization": "engineering",
                    "project_id": "project-a",
                    "can_submit": True,
                },
            }
            and {key.lower(): value for key, value in headers.items()}.get("cache-control")
            == "no-store"
        )

        status, rotated, _ = _request(
            f"{base_url}/api/v1/identities/http-runner/rotate",
            method="POST",
            token=admin_key,
        )
        rotated_key = str(rotated.get("api_key", ""))
        checks["key_rotation"] = status == 200 and rotated_key.startswith("mech_")
        status, _, _ = _request(f"{base_url}/api/v1/jobs?project_id=project-a", token=child_key)
        checks["old_key_revoked"] = status == 401
        status, _, _ = _request(f"{base_url}/api/v1/jobs?project_id=project-a", token=rotated_key)
        checks["rotated_key_allowed"] = status == 200

        with sqlite3.connect(database) as connection:
            connection.execute(
                "UPDATE identities SET expires_at=? WHERE subject=?",
                (time.time() - 1, "http-runner"),
            )
        status, _, _ = _request(f"{base_url}/api/v1/jobs?project_id=project-a", token=rotated_key)
        checks["expired_key_revoked"] = status == 401

        status, cleared, _ = _request(
            f"{base_url}/api/v1/identities/http-runner",
            method="PATCH",
            token=admin_key,
            body={"organization": "engineering", "expires_at": None},
        )
        checks["expiry_cleared_explicitly"] = (
            status == 200 and cleared.get("identity", {}).get("expires_at") is None
        )
        status, _, _ = _request(f"{base_url}/api/v1/jobs?project_id=project-a", token=rotated_key)
        checks["cleared_key_allowed"] = status == 200

        status, _, _ = _request(
            f"{base_url}/api/v1/identities/http-runner",
            method="DELETE",
            token=admin_key,
        )
        checks["identity_disable"] = status == 200
        status, _, _ = _request(f"{base_url}/api/v1/jobs?project_id=project-a", token=rotated_key)
        checks["disabled_key_revoked"] = status == 401

        status, audit, _ = _request(f"{base_url}/api/v1/audit?project_id=*", token=admin_key)
        events = audit.get("events", []) if isinstance(audit, dict) else []
        actions = {str(item.get("action")) for item in events if isinstance(item, dict)}
        checks["audit_events_visible"] = status == 200 and {
            "identity.create",
            "identity.update",
            "identity.rotate",
            "identity.disable",
        }.issubset(actions)
        observations["audit_event_count"] = len(events)
    except Exception as exc:
        observations["error"] = redact_sensitive_text(
            str(exc), extra_secrets=(admin_key, child_key, rotated_key)
        )
    finally:
        _stop_server(process)
    if database.exists():
        try:
            _checkpoint_database(database)
            checks["database_checkpoint"] = True
        except (OSError, RuntimeError, sqlite3.DatabaseError) as exc:
            checks["database_checkpoint"] = False
            observations["database_checkpoint_error"] = redact_sensitive_text(
                str(exc), extra_secrets=(admin_key, child_key, rotated_key)
            )
    else:
        checks["database_checkpoint"] = False
    observations["checks"] = checks
    observations["status"] = (
        "passed" if "error" not in observations and checks and all(checks.values()) else "failed"
    )
    observations["server_stopped"] = process.poll() is not None
    observations.pop("port", None)
    atomic_json(output_dir / "http-smoke.json", observations)
    manifest = write_manifest(output_dir, status=observations["status"], details=observations)
    observations["manifest"] = str(manifest)
    observations["manifest_errors"] = verify_manifest(manifest, require_provenance=True)
    if observations["manifest_errors"]:
        observations["status"] = "failed"
    return observations


_ARCHIVE_REQUEST = (
    "求解长1000mm、截面20mmx40mm、材料钢的悬臂梁，一端固支，端部向下1000N集中力静力分析"
)


def _fetch_json(
    url: str,
    token: str,
    *,
    status: int = 200,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    actual, data, _ = _request(
        url, method="GET" if body is None else "POST", token=token, body=body
    )
    if actual != status:
        raise RuntimeError(f"HTTP {actual}（预期 {status}）：{data.get('code', 'unknown')}")
    return data


def _wait_for_job(url: str, token: str, seconds: float = 120) -> dict[str, Any]:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        status, data, headers = _request(url, token=token)
        if status == 200:
            if data["status"] in TERMINAL:
                return data
            interval = 1.0
        elif status == 429 and data.get("code") == "rate_limited":
            # 读取轮询遵守服务端速率窗口，不追加作业或延长验收时限。
            retry_after = headers.get("Retry-After", "1")
            interval = float(max(1, int(retry_after)))
        else:
            raise RuntimeError(f"作业查询返回 HTTP {status}：{data.get('code', 'unknown')}")
        time.sleep(max(0.0, min(interval, deadline - time.monotonic())))
    raise TimeoutError("作业未在限定时间内进入终态。")


def _unfinished_jobs(database: Path) -> list[str]:
    """从独立验收库读取作业，即使提交响应中断也能找到已入队的任务。"""
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return [
            job_id
            for job_id, status in db.execute("SELECT job_id, status FROM jobs")
            if status not in TERMINAL
        ]


@contextmanager
def _solver_server(config: Path, database: Path, token: str) -> Iterator[str]:
    with _live_server(config) as base_url:
        try:
            yield base_url
        except BaseException as cause:
            # 独立 worker 可以在 API 退出后继续写入，取消必须在服务停止前完成。
            try:
                urls = [f"{base_url}/api/v1/jobs/{job_id}" for job_id in _unfinished_jobs(database)]
                for url in urls:
                    _fetch_json(f"{url}/cancel", token, status=202, body={})
                for url in urls:
                    _wait_for_job(url, token, seconds=30)
            except Exception as exc:
                raise RuntimeError(f"{cause} 验收作业取消确认失败：{exc}") from cause
            raise


def _solver_evidence(
    directory: Path,
    filename: str,
    report: dict[str, Any],
    databases: tuple[Path, ...],
    *,
    config_paths: dict[str, Path] | None,
    tool_commands: dict[str, str | Path | tuple[str, ...]],
    tool_versions: dict[str, str],
) -> dict[str, Any]:
    scope = directory
    try:
        for database in databases:
            if not database.exists() and report["status"] == "failed":
                # 预检失败时可能尚未创建源库或启动恢复。
                continue
            unfinished = _unfinished_jobs(database)
            if unfinished:
                raise RuntimeError(
                    f"{database.relative_to(directory)} 有未结束作业：{', '.join(unfinished)}"
                )
            _checkpoint_database(database)
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        # 保留原始作业目录。独立诊断清单只覆盖已写完的报告。
        scope = directory / "diagnostics"
        report.update(status="failed", archive_error=str(exc), evidence_scope="diagnostics")
        atomic_json(directory / filename, report)
    atomic_json(scope / filename, report)
    manifest = write_manifest(
        scope,
        status=report["status"],
        details=report,
        config_paths=config_paths,
        tool_commands=tool_commands,
        tool_versions=tool_versions,
    )
    report["manifest"] = manifest.relative_to(directory).as_posix()
    report["manifest_errors"] = verify_manifest(manifest, require_provenance=True)
    if report["manifest_errors"]:
        report["status"] = "failed"
    return report


def _download_archive(
    job_url: str, token: str, job_directory: Path, records: list[dict[str, Any]]
) -> None:
    """移开已校验的工作副本，经 HTTP 恢复每个对象并核对实际载荷。"""

    if not records:
        raise RuntimeError("作业未登记归档对象。")
    job_directory = job_directory.resolve()
    with tempfile.TemporaryDirectory(
        prefix=".archive-read-", dir=job_directory.parent
    ) as directory:
        cached = Path(directory) / "object"
        for record in records:
            relative = str(record["path"])
            digest = str(record["sha256"])
            original = job_directory / relative
            if (
                not original.is_file()
                or not original.resolve().is_relative_to(job_directory)
                or sha256(original) != digest
            ):
                raise ValueError(f"作业文件与对象记录不一致：{relative}")
            original.rename(cached)
            try:
                request = urllib.request.Request(
                    f"{job_url}/artifacts/{quote(relative, safe='/')}",
                    headers={"Authorization": f"Bearer {token}"},
                )
                actual = hashlib.sha256()
                size = 0
                with urllib.request.urlopen(request, timeout=20) as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        size += len(chunk)
                        actual.update(chunk)
                    if (
                        stream.status != 200
                        or stream.headers.get("X-MechAgent-Artifact-SHA256") != digest
                        or stream.headers.get("ETag") != f'"sha256:{digest}"'
                        or actual.hexdigest() != digest
                        or size != record["size"]
                    ):
                        raise RuntimeError(f"HTTP 下载不匹配：{relative}")
            finally:
                # 服务端仍可能持有下载句柄；已有正确副本时只删除旁路暂存文件。
                if original.is_file() and sha256(original) == digest:
                    cached.unlink()
                else:
                    cached.replace(original)


def _s3_store(settings: StudioStorageSettings) -> S3ArtifactStore:
    return S3ArtifactStore(
        settings.artifact_s3_bucket,
        settings.artifact_s3_prefix,
        endpoint_url=settings.artifact_s3_endpoint_url,
        region_name=settings.artifact_s3_region,
    )


def run_archive_smoke(
    output_dir: Path,
    calculix: Path,
    source: StudioStorageSettings,
    target: StudioStorageSettings,
    *,
    storage_version: str = "unknown",
) -> dict[str, Any]:
    """运行梁基准并用两个已配置的 S3 目标验收真实上传与冷恢复。"""

    output_dir = output_dir.resolve()
    calculix = calculix.resolve(strict=True)
    if (source.artifact_s3_endpoint_url, source.artifact_s3_bucket) == (
        target.artifact_s3_endpoint_url,
        target.artifact_s3_bucket,
    ):
        raise ValueError("源端和目标端须使用不同 S3 桶或服务端点。")
    if source.artifact_backend != "s3" or target.artifact_backend != "s3":
        raise ValueError("归档验收的源端和目标端均须配置 S3。")
    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError(f"HTTP smoke 输出目录必须为空：{output_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)
    source_config = output_dir / "source-config.json"
    target_config = output_dir / "target-config.json"
    source = source.model_copy(update={"database": output_dir / "source" / "jobs.sqlite3"})
    target = target.model_copy(
        update={"database": output_dir / "recovery" / "restore" / "jobs.sqlite3"}
    )
    token = secrets.token_urlsafe(32)
    checks: dict[str, bool] = {}
    solver_version = "unavailable"
    report: dict[str, Any] = {
        "case": "TC-01",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "checks": checks,
        "storage": {
            "version": storage_version,
            "source_prefix": source.artifact_s3_prefix,
            "target_prefix": target.artifact_s3_prefix,
        },
    }
    try:
        _write_config(source_config, source.database, token, storage=source, calculix=calculix)
        _write_config(target_config, target.database, token, storage=target, calculix=calculix)
        with _solver_server(source_config, source.database, token) as base_url:
            submitted = _fetch_json(
                f"{base_url}/api/v1/jobs", token, status=202, body={"request": _ARCHIVE_REQUEST}
            )
            job_id = str(submitted["job_id"])
            report["job_id"] = job_id
            url = f"{base_url}/api/v1/jobs/{job_id}"
            job = _wait_for_job(url, token)
            if job["status"] != "succeeded":
                raise RuntimeError(f"TC-01 未通过：{job.get('error_code')} {job.get('error')}")
            result = job["result"]
            solver = result["summary"]["tasks"][0]["solver_result"]
            report["engineering"] = {
                key: solver[key]
                for key in (
                    "solver",
                    "quantity",
                    "unit",
                    "predicted",
                    "reference",
                    "relative_error",
                    "tolerance",
                    "verification_status",
                )
            }
            version = solver["values"].get("solver_version")
            if isinstance(version, str) and version:
                solver_version = version
            report["engineering"]["solver_version"] = solver_version
            checks["solver_version_recorded"] = solver_version != "unavailable"
            checks["reference_passed"] = (
                solver["solver"] == "calculix" and solver["verification_status"] == "passed"
            )
            checks["job_manifest"] = _fetch_json(f"{url}/evidence", token)["valid"] is True
            records = _fetch_json(f"{url}/artifacts", token)["artifacts"]
            _download_archive(url, token, source.database.parent / "jobs" / job_id, records)
            checks["source_downloads"] = True
            report["artifact_count"] = len(records)
        _checkpoint_database(source.database)
        drill = run_recovery_drill(
            source.database,
            output_dir / "recovery",
            rto_target_seconds=60,
            rpo_max_lost_jobs=0,
            source_artifact_store=_s3_store(source),
            target_artifact_store=_s3_store(target),
        )
        checks["recovery_drill"] = drill["status"] == "passed"
        if not checks["recovery_drill"]:
            raise RuntimeError("冷恢复演练失败，见 recovery/recovery-drill.json。")
        report["recovery"] = {key: drill[key] for key in ("rpo", "rto", "artifacts")}
        with _solver_server(target_config, target.database, token) as base_url:
            url = f"{base_url}/api/v1/jobs/{job_id}"
            recovered = _fetch_json(url, token)
            checks["restored_job"] = (
                recovered["status"] == job["status"] and recovered["result"] == result
            )
            checks["restored_index"] = (
                _fetch_json(f"{url}/artifacts", token)["artifacts"] == records
            )
            checks["restored_manifest"] = _fetch_json(f"{url}/evidence", token)["valid"] is True
            _download_archive(url, token, target.database.parent / "jobs" / job_id, records)
            checks["target_downloads"] = True
    except Exception as exc:
        report["error"] = redact_sensitive_text(str(exc), extra_secrets=(token,))
    report["status"] = (
        "passed" if checks and all(checks.values()) and "error" not in report else "failed"
    )
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    return _solver_evidence(
        output_dir,
        "studio-archive.json",
        report,
        (source.database, target.database),
        config_paths={"studio_source": source_config, "studio_target": target_config},
        tool_commands={"calculix": calculix},
        tool_versions={"calculix": solver_version, "s3_service": storage_version},
    )


def _verified_download(
    client: StudioClient, job_id: str, path: str, records: dict[str, dict[str, Any]]
) -> bytes:
    """从归档读取对象，核对索引记录的长度与摘要。"""

    record = records[path]
    raw = client.download_artifact(job_id, path)
    if len(raw) != record["size"] or hashlib.sha256(raw).hexdigest() != record["sha256"]:
        raise RuntimeError(f"作业对象长度或摘要不一致：{path}")
    return raw


def _production_step_evaluations(
    result: dict[str, Any], solver: dict[str, Any], steps: list[LoadStepSpec], *, reference: str
) -> dict[str, dict[str, Any]]:
    """核对逐步评价、兼容末步摘要及报告使用同一组判定。"""

    rows = solver["step_evaluations"]
    if len(rows) != len(steps) or solver["case_verification_status"] != reference:
        raise RuntimeError("案例评价没有覆盖全部声明步，或整体状态不符。")
    evaluations = {}
    for row, step in zip(rows, steps, strict=True):
        if (row["step_id"], row["sequence"]) != (step.step_id, step.sequence):
            raise RuntimeError("案例评价的分析步顺序或名称不符。")
        if row["verification_status"] != reference:
            raise RuntimeError(f"{step.step_id} 的参考解状态不符。")
        if f"| {step.sequence}. `{step.step_id}` | {row['increment']} | " not in result["report"]:
            raise RuntimeError(f"报告没有记录 {step.step_id} 的结束帧校核。")
        evaluations[step.step_id] = row
    final = rows[-1]
    if solver["verification_step"] != final["step_id"] or any(
        solver[key] != final[key]
        for key in (
            "quantity",
            "unit",
            "predicted",
            "reference",
            "absolute_error",
            "absolute_tolerance",
            "relative_error",
            "tolerance",
            "equilibrium",
            "verification_status",
        )
    ):
        raise RuntimeError("末步摘要与逐步评价不一致。")
    return evaluations


def _check_production_step(
    row: dict[str, Any],
    index: dict[str, Any],
    *,
    quantity: str,
    predicted: float,
    applied: tuple[float, ...],
    reaction: tuple[float, ...],
) -> float:
    """用归档帧和独立计算值核对生产评价。"""

    residual = tuple(force + response for force, response in zip(applied, reaction, strict=True))
    error = max(map(abs, residual))
    report = row["equilibrium"]
    if (
        index["role"] != "solution"
        or (row["step_id"], row["sequence"], row["increment"], row["total_time"])
        != (index["step_name"], index["step"], index["increment"], index["total_time"])
        or row["quantity"] != quantity
        or row["unit"] != "mm"
        or not math.isclose(row["predicted"], predicted, rel_tol=1e-12, abs_tol=1e-15)
        or report["status"] != "passed"
        or any(
            not math.isclose(actual, expected, rel_tol=1e-12, abs_tol=1e-10)
            for key, vector in (
                ("applied_resultant", applied),
                ("reaction_resultant", reaction),
                ("residual", residual),
            )
            for actual, expected in zip(report[key], vector, strict=True)
        )
        or not math.isclose(report["max_absolute_error"], error, abs_tol=1e-10)
    ):
        raise RuntimeError(f"{row['step_id']} 的生产评价与原生帧或独立反力计算不一致。")
    return error


def _check_reference_error(row: dict[str, Any], predicted: float, reference: float) -> None:
    if not math.isclose(row["reference"], reference, rel_tol=1e-12, abs_tol=1e-15):
        raise RuntimeError(f"{row['step_id']} 的参考值与该步载荷不一致。")
    if reference == 0:
        valid = (
            math.isclose(row["absolute_error"], abs(predicted), abs_tol=1e-15)
            and row["absolute_tolerance"] == 1e-9
            and row["relative_error"] is None
            and row["tolerance"] is None
        )
    else:
        valid = (
            row["absolute_error"] is None
            and row["absolute_tolerance"] is None
            and row["tolerance"] == 0.08
            and math.isclose(row["relative_error"], abs(predicted - reference) / reference)
        )
    if not valid:
        raise RuntimeError(f"{row['step_id']} 的参考误差或公差与原生场不一致。")


@dataclass(frozen=True)
class _SolidReactionHistory:
    """同一求解输入的支承约束、节点位置和结束解帧。"""

    nodes: dict[int, Vec3]
    constrained: set[DofKey]
    frames: dict[str, CaseEndFrame]


def _solid_reaction_history(
    case: SimulationCase,
    input_deck: bytes,
    source: dict[str, Any],
    nodes: dict[int, Vec3],
    expected_constraints: set[DofKey],
) -> _SolidReactionHistory:
    # 归档 INP 的约束必须与案例及执行网格的区域映射一致。
    axes = fixed_translation_axes(iter_inp_cards(input_deck.decode("utf-8").splitlines()))
    constrained = {(label, axis + 1) for label, components in axes.items() for axis in components}
    if constrained != expected_constraints:
        raise RuntimeError("归档 INP 的平动支承与案例区域映射不一致。")
    if (
        source.get("coordinate_system") != CoordinateSystem().model_dump(mode="json")
        or source.get("units", {}).get("length") != "mm"
        or source.get("mesh_nodes") != {str(label): list(point) for label, point in nodes.items()}
    ):
        raise RuntimeError("原生字段档案的输入网格、坐标系或长度单位不一致。")
    native_nodes = source["nodes"]
    for label in axes:
        point = native_nodes.get(str(label))
        if (
            not isinstance(point, list)
            or len(point) != 3
            or not all(finite_value(value) for value in point)
            or not native_node_matches(nodes[label], (point[0], point[1], point[2]))
        ):
            raise RuntimeError(f"支承节点 {label} 的原生坐标缺失或与执行网格不一致。")
    try:
        frames = case_end_frames(case, source["field_history"], output_schedule_time_rtol=1e-7)
    except SolverError as exc:
        raise RuntimeError(f"支承反力缺少可对应的原生解帧：{exc}") from exc
    return _SolidReactionHistory(
        nodes, constrained, {frame.step.step_id: frame for frame in frames}
    )


def _compare_solid_reactions(
    calculix: _SolidReactionHistory, abaqus: _SolidReactionHistory
) -> dict[str, Any]:
    """在同一离散模型上按结束解帧对照支承反力。"""

    if calculix.nodes != abaqus.nodes or calculix.constrained != abaqus.constrained:
        raise RuntimeError("双后端反力的网格节点、坐标或约束自由度不一致。")
    if not calculix.frames or calculix.frames.keys() != abaqus.frames.keys():
        raise RuntimeError("双后端支承反力缺少对应的分析步结束解帧。")
    steps = {}
    for step, left in calculix.frames.items():
        right = abaqus.frames[step]
        if (
            left.step != right.step
            or left.increment != right.increment
            or left.total_time is None
            or right.total_time is None
            or not math.isclose(left.total_time, right.total_time, rel_tol=1e-7, abs_tol=1e-12)
        ):
            raise RuntimeError(f"{step} 的双后端支承反力帧不对应。")
        fields = [frame.fields.get("reaction_force") for frame in (left, right)]
        comparison = compare_support_reactions(
            *fields,
            nodes=calculix.nodes,
            constrained=calculix.constrained,
            tolerance=SUPPORT_REACTION_TOLERANCE,
        )
        steps[step] = {
            "sequence": left.step.sequence,
            "increment": left.increment,
            "total_time": left.total_time,
            "calculix_source": fields[0].get("source") if isinstance(fields[0], dict) else None,
            "abaqus_source": fields[1].get("source") if isinstance(fields[1], dict) else None,
            **comparison.model_dump(mode="json", exclude_none=True),
        }
    statuses = {row["status"] for row in steps.values()}
    return {
        "status": "failed"
        if "failed" in statuses
        else "unverified"
        if "unverified" in statuses
        else "passed",
        "support_nodes": len({label for label, _ in calculix.constrained}),
        "absolute_n": SUPPORT_REACTION_TOLERANCE.absolute,
        "relative": SUPPORT_REACTION_TOLERANCE.relative,
        "steps": steps,
    }


def _check_structured_job(
    client: StudioClient,
    job: dict[str, Any],
    submission: StructuredCaseInput,
    preflight: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, dict[str, list[float]]], _SolidReactionHistory]:
    """核对可下载工程文件、每帧的原生位移和外力平衡。"""

    job_id = job["job_id"]
    if job["status"] != "succeeded" or job["input_kind"] != "case":
        errors = (job.get("result") or {}).get("summary", {}).get("errors")
        raise RuntimeError(f"{submission.solver} 作业未完成：{job.get('error_code')} {errors}")
    if not client.evidence(job_id)["valid"]:
        raise RuntimeError(f"{submission.solver} 作业清单校验失败。")
    records = {record["path"]: record for record in client.list_artifacts(job_id)["artifacts"]}
    names = {
        "submitted-case.json",
        "TC-05_mesh.inp",
        "TC-05.inp",
        "TC-05.odb" if submission.solver == "abaqus" else "TC-05.frd",
    }
    provenance: dict[str, str] = {}
    input_deck = b""
    run_manifest_path = ""
    for path, record in records.items():
        name = path.rsplit("/", 1)[-1]
        if name not in names:
            continue
        raw = _verified_download(client, job_id, path, records)
        if name == "submitted-case.json":
            if json.loads(raw) != submission.model_dump(mode="json"):
                raise RuntimeError("归档案例与提交参数不一致。")
            run_manifest_path = Path(path).with_name("manifest.json").as_posix()
        provenance[name] = record["sha256"]
        if name == "TC-05.inp":
            input_deck = raw
    if set(provenance) != names or run_manifest_path not in records:
        raise RuntimeError("作业缺少案例、求解输入、原生结果或运行清单。")
    manifest = json.loads(_verified_download(client, job_id, run_manifest_path, records))
    budget = preflight["output_budget"]
    if manifest["details"]["case_input"]["output_budget"] != budget:
        raise RuntimeError("执行端使用的节点帧预算与 HTTP 预检不一致。")
    result = job["result"]
    task_row = result["summary"]["tasks"][0]
    task = task_row["solver_result"]
    quality = task_row["mesh_result"]["quality"]
    predicted_quality = preflight["mesh"]["quality"]
    if not math.isclose(
        quality["min_edge_ratio"], predicted_quality["min_edge_ratio"], rel_tol=1e-12
    ):
        raise RuntimeError("生成网格的最小边长比与预检不一致。")
    version = task["values"].get("solver_version")
    if (
        task["solver"] != submission.solver
        or task["verification_status"] != "passed"
        or not version
    ):
        raise RuntimeError("求解后端、参考解状态或版本记录不符合要求。")
    archive = result["visualizations"][0]["archive"]
    if len(archive["frames"]) != budget["estimated_frames"]:
        raise RuntimeError("归档的结果帧数与静力分析步估计不一致。")
    raw_mesh = _verified_download(client, job_id, archive["mesh_artifact"], records)
    if hashlib.sha256(raw_mesh).hexdigest() != archive["mesh_sha256"]:
        raise RuntimeError("视口网格摘要不一致。")
    mesh = json.loads(raw_mesh)
    nodes = {str(node["id"]): node["position"] for node in mesh["nodes"]}
    element_type = submission.case.model.mesh.element_type.value
    if (
        len(nodes) != preflight["mesh"]["node_count"]
        or len(mesh["elements"]) != preflight["mesh"]["element_count"]
        or {element["type"] for element in mesh["elements"]} != {element_type}
        or preflight["mesh"]["element_type"] != element_type
    ):
        raise RuntimeError("归档网格规模或单元类型与提交案例不一致。")
    model = submission.case.model
    plan = plan_structured_model(model)
    layout = plan.layout_metadata()
    if any(
        archive_mesh.get(key) != layout.get(key)
        for archive_mesh in (preflight["mesh"], task["mesh_metadata"])
        for key in STRUCTURED_LAYOUT_FIELDS
    ):
        raise RuntimeError("归档的结构化划分与预检不一致。")
    planned_nodes, planned_elements = plan.build()
    expected_nodes = {
        str(label): [float(f"{value:.12g}") for value in point]
        for label, point in planned_nodes.items()
    }
    elements = {str(row["id"]): row["nodes"] for row in mesh["elements"]}
    if nodes != expected_nodes or elements != {
        str(label): list(cell) for label, cell in enumerate(planned_elements, 1)
    }:
        raise RuntimeError("视口节点坐标或连接与案例划分不一致。")
    observed_axes = [sorted({point[i] for point in nodes.values()}) for i in range(3)]
    source = json.loads(_verified_download(client, job_id, task["field_artifact"], records))
    if source.get("input_mesh_sha256") != provenance["TC-05_mesh.inp"]:
        raise RuntimeError("求解字段缺少与归档网格文件一致的输入摘要。")
    # 网格文件摘要核对同一求解输入，原生摘要核对各自坐标的输出精度和连接。
    native_nodes = source["nodes"]
    if (
        source["mesh_nodes"] != nodes
        or {label: list(map(str, cell)) for label, cell in source["elements"].items()}
        != {label: list(map(str, cell)) for label, cell in elements.items()}
        or str(source.get("mesh_digest")) != compute_mesh_digest(source)
        or native_nodes.keys() != nodes.keys()
        or any(
            not native_node_matches(tuple(point), tuple(native_nodes[label]))
            for label, point in nodes.items()
        )
    ):
        raise RuntimeError("原生网格摘要或节点连接无法对应执行网格。")
    solutions = {}
    observations = []
    ordered_steps = sorted(submission.case.load_steps, key=lambda step: step.sequence)
    steps = {step.step_id: step for step in ordered_steps}
    evaluations = _production_step_evaluations(result, task, ordered_steps, reference="passed")
    support = [label for label, point in nodes.items() if point[0] == 0]
    reaction_history = _solid_reaction_history(
        submission.case,
        input_deck,
        source,
        {int(label): (point[0], point[1], point[2]) for label, point in nodes.items()},
        {(int(label), dof) for label in support for dof in range(1, 4)},
    )
    compiled_loads = case_cload_steps(
        list(iter_inp_cards(input_deck.decode("utf-8").splitlines())),
        ordered_steps,
        submission.solver,
    )
    elapsed = 0.0
    end_times = {}
    for step in ordered_steps:
        elapsed += step.duration
        end_times[step.step_id] = elapsed
    length, width, height = plan.dimensions
    for entry, native in zip(archive["frames"], source["field_history"], strict=True):
        step = steps[entry["step_name"]]
        if (
            entry["role"] != native["frame_role"]
            or entry["total_time"] != native["total_time"]
            or entry["step"] != step.sequence
            or entry["increment"] != native["frame_index"]
            or native.get("step_name", step.step_id) != step.step_id
            or native.get("step_index", step.sequence) != step.sequence
        ):
            raise RuntimeError("视口帧与原生步、帧角色或累计时间不一致。")
        values = native["displacement"]["values"]
        if set(values) != set(nodes) or any(
            len(vector) != 3 or not all(math.isfinite(value) for value in vector)
            for vector in values.values()
        ):
            raise RuntimeError("原生位移场未提供覆盖求解网格的有限三维向量。")
        frame = json.loads(_verified_download(client, job_id, entry["artifact"], records))
        native_values = [values[label] for label in nodes]
        if (
            frame["mesh_sha256"] != archive["mesh_sha256"]
            or frame["id"] != entry["id"]
            or frame["displacements"] != native_values
        ):
            raise RuntimeError("视口帧的位移数据或网格身份与原生结果不一致。")
        if entry["role"] != "solution":
            continue
        if step.step_id in solutions or not math.isclose(
            entry["total_time"], end_times[step.step_id], rel_tol=1e-7, abs_tol=1e-9
        ):
            raise RuntimeError("原生解帧重复或不在声明的分析步结束时间。")
        axial = max(abs(values[label][0]) for label, point in nodes.items() if point[0] == length)
        reference = axial_bar_end_displacement(
            model.loads[0].magnitude * step.load_scale, length, width * height, model.material.E
        )
        discrepancy = abs(axial - reference)
        threshold = abs(reference) * 0.08 if reference else 1e-9
        if discrepancy > threshold:
            raise RuntimeError(f"{step.step_id} 轴向端面位移超出参考公差。")
        peak = max(math.hypot(*vector) for vector in native_values)
        if reference == 0 and peak > threshold:
            raise RuntimeError(f"{step.step_id} 卸载后的全网格位移未回到零公差内。")
        reactions = native["reaction_force"]["values"]
        specified_force = model.loads[0].magnitude * step.load_scale
        step_loads = compiled_loads[step.sequence - 1]
        if any(
            str(label) not in nodes
            or (vector != (0.0, 0.0, 0.0) and nodes[str(label)][0] != length)
            or vector[1:] != (0.0, 0.0)
            for label, vector in step_loads.items()
        ):
            raise RuntimeError(f"{step.step_id} 的节点力不在加载端面或不沿 X 轴。")
        axial_force = math.fsum(vector[0] for vector in step_loads.values())
        if not math.isclose(axial_force, specified_force, rel_tol=5e-12, abs_tol=1e-10):
            raise RuntimeError(f"{step.step_id} 的 INP 合力与案例载荷不一致。")
        # 生产评价分别用 CalculiX 输入节点力或 Abaqus 案例声明合力。
        applied = (axial_force if submission.solver == "calculix" else specified_force, 0.0, 0.0)
        reaction = tuple(
            math.fsum(reactions[label][axis] for label in support) for axis in range(3)
        )
        equilibrium_error = _check_production_step(
            evaluations[step.step_id],
            entry,
            quantity="axial_displacement",
            predicted=axial,
            applied=applied,
            reaction=reaction,
        )
        if equilibrium_error > max(0.005, 0.01 * applied[0]):
            raise RuntimeError(f"{step.step_id} 的反力残差超过阈值。")
        _check_reference_error(evaluations[step.step_id], axial, reference)
        point_error = None
        if model.material.nu == 0:
            # 横向收缩为零时，固支端与均匀单轴应变的解析场相容。
            point_error = max(
                math.dist(values[label], (reference * point[0] / length, 0, 0))
                for label, point in nodes.items()
            )
            if point_error > 1e-8:
                raise RuntimeError(f"{step.step_id} 的全节点位移超过均匀单轴参考场公差。")
        solutions[step.step_id] = values
        observations.append(
            {
                "step": step.step_id,
                "time": entry["total_time"],
                "axial_mm": axial,
                "reference_mm": reference,
                "discrepancy_mm": discrepancy,
                "pointwise_reference_error_mm": point_error,
                "max_u_mm": peak,
                "max_reaction_residual_n": equilibrium_error,
            }
        )
    if set(solutions) != set(steps):
        raise RuntimeError("原生解帧未覆盖全部分析步。")
    return (
        {
            "job_id": job_id,
            "version": version,
            "mesh": preflight["mesh"],
            "axial_breakpoints_mm": observed_axes[0],
            "input_mesh_quality": quality,
            "output_budget": budget,
            "mesh_digest": source["mesh_digest"],
            "input_mesh_sha256": source["input_mesh_sha256"],
            "physical_case_digest": source["physical_case_digest"],
            "input_physical_case_digest": preflight["input_physical_case_digest"],
            "relative_error": task["relative_error"],
            "step_evaluations": list(evaluations.values()),
            "frames": len(archive["frames"]),
            "solutions": observations,
            "native_artifacts": provenance,
        },
        solutions,
        reaction_history,
    )


def _compare_structured_fields(
    left_frames: dict[str, dict[str, list[float]]],
    right_frames: dict[str, dict[str, list[float]]],
    *,
    nodes: dict[str, list[float]] | None = None,
) -> dict[str, Any]:
    """在同一离散网格上按步、节点编号和全局 XYZ 分量比较原生位移。"""

    if not left_frames or left_frames.keys() != right_frames.keys():
        raise RuntimeError("两套后端的原生解帧未覆盖相同分析步。")
    comparisons = {}
    for step, left in left_frames.items():
        right = right_frames[step]
        if (
            not left
            or left.keys() != right.keys()
            or (nodes is not None and left.keys() != nodes.keys())
        ):
            raise RuntimeError(f"{step} 的双后端位移场节点不一致。")
        maximum = max(math.hypot(*vector) for vector in left.values())
        difference, label = max(
            (math.dist(value, right[node]), node) for node, value in left.items()
        )
        tolerance = max(1e-9, 0.02 * maximum)
        comparisons[step] = {
            "status": "passed" if difference <= tolerance else "failed",
            "nodes": len(left),
            "max_difference_node": label,
            "max_difference_mm": difference,
            "max_difference_position_mm": nodes[label] if nodes is not None else None,
            "difference_vector_mm": [a - b for a, b in zip(left[label], right[label], strict=True)],
            "left_peak_mm": maximum,
            "tolerance_mm": tolerance,
        }
    return {
        "status": "passed"
        if all(row["status"] == "passed" for row in comparisons.values())
        else "failed",
        "relative_to_calculix_peak": 0.02,
        "absolute_mm": 1e-9,
        "steps": comparisons,
    }


def run_structured_smoke(
    output_dir: Path,
    calculix: Path,
    abaqus: Path,
    *,
    seed_size: float = _STRUCTURED_SEED_SIZE_MM,
    element_type: ElementType = ElementType.C3D8R,
    poisson_ratio: float | None = None,
    root_refinement: StructuredRootRefinement | None = None,
    section_divisions: StructuredSectionDivisions | None = None,
    section_edge_refinement: StructuredSectionEdgeRefinement | None = None,
    end_at_unload: bool = False,
    browser: bool = False,
    scope: Literal["solve", "solve-and-recovery"] = "solve-and-recovery",
    node_frame_limit: int = DEFAULT_STATIC_NODE_FRAME_LIMIT,
) -> dict[str, Any]:
    """在独立 Studio 库核对双后端多步原生结果，按指定范围验收恢复。"""

    output = OutputSettings(static_node_frame_limit=node_frame_limit)
    if scope not in {"solve", "solve-and-recovery"}:
        raise ValueError("不支持的结构化验收范围。")
    if browser and scope != "solve-and-recovery":
        raise ValueError("结构化浏览器验收依赖恢复后的作业。")
    node = shutil.which("node") if browser else None
    if browser and node is None:
        raise OSError("结构化作业的浏览器验收要求 Node.js。")
    output_dir = output_dir.resolve()
    calculix = calculix.resolve(strict=True)
    abaqus = abaqus.resolve(strict=True)
    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError(f"HTTP smoke 输出目录必须为空：{output_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)
    model = tc05_model_params()
    if not math.isfinite(seed_size) or seed_size <= 0:
        raise ValueError("结构化网格种子尺寸必须为有限正数。")
    if element_type not in STRUCTURED_HEXAHEDRA:
        raise ValueError("结构化双后端验收使用 C3D8 或 C3D8R 单元。")
    model.mesh.seed_size = seed_size
    model.mesh.element_type = element_type
    model.mesh.root_refinement = root_refinement
    model.mesh.section_divisions = section_divisions
    model.mesh.section_edge_refinement = section_edge_refinement
    if poisson_ratio is not None:
        model.material = MaterialSpec.model_validate(
            {**model.material.model_dump(), "nu": poisson_ratio}
        )
    case = model.to_simulation_case(provenance_confidence=1.0)
    load_program = [("full", 1.0), ("half", 0.5), ("unload", 0.0)]
    if not end_at_unload:
        load_program.append(("reload", 0.75))
    case.load_steps = [
        LoadStepSpec(step_id=name, sequence=sequence, load_scale=scale)
        for sequence, (name, scale) in enumerate(load_program, start=1)
    ]
    database = output_dir / "runtime" / "jobs.sqlite3"
    results: dict[Literal["calculix", "abaqus"], Any] = {}
    report: dict[str, Any] = {
        "status": "failed",
        "case_id": case.case_id,
        "scope": scope,
        "static_node_frame_limit": output.static_node_frame_limit,
        "seed_size_mm": model.mesh.seed_size,
        **({"root_refinement": root_refinement.model_dump()} if root_refinement else {}),
        **({"section_divisions": section_divisions.model_dump()} if section_divisions else {}),
        **(
            {"section_edge_refinement": section_edge_refinement.model_dump()}
            if section_edge_refinement is not None
            else {}
        ),
        "element_type": model.mesh.element_type.value,
        "poisson_ratio": model.material.nu,
        "load_steps": [step.model_dump(mode="json") for step in case.load_steps],
        "backends": results,
    }
    frames: dict[str, dict[str, dict[str, list[float]]]] = {}
    reactions: dict[str, _SolidReactionHistory] = {}
    token = secrets.token_urlsafe(32)
    with tempfile.TemporaryDirectory(prefix="mechagent-structured-http-") as temp:
        config = Path(temp) / "studio.json"
        try:
            _write_config(config, database, token, calculix=calculix, abaqus=abaqus, output=output)
            backends: tuple[Literal["calculix"], Literal["abaqus"]] = ("calculix", "abaqus")
            submissions = {
                backend: StructuredCaseInput(case=case, solver=backend) for backend in backends
            }
            with (
                _solver_server(config, database, token) as base_url,
                StudioClient(f"{base_url}/api/v1", api_key=token) as client,
            ):
                # 两端均通过预算和案例预检后才占用许可证与计算资源。
                preflights = {
                    backend: client.inspect_case(submission)
                    for backend, submission in submissions.items()
                }
                for backend in backends:
                    submission = submissions[backend]
                    preflight = preflights[backend]
                    key = f"structured-{backend}"
                    submitted = client.create_case_job(submission, idempotency_key=key)
                    replay = client.create_case_job(submission, idempotency_key=key)
                    if replay["job_id"] != submitted["job_id"]:
                        raise RuntimeError("相同提交没有返回同一个作业。")
                    url = f"{base_url}/api/v1/jobs/{submitted['job_id']}"
                    job = _wait_for_job(url, token, seconds=240)
                    results[backend], frames[backend], reactions[backend] = _check_structured_job(
                        client, job, submission, preflight
                    )
            for key in (
                "input_physical_case_digest",
                "physical_case_digest",
                "input_mesh_sha256",
            ):
                if results["calculix"][key] != results["abaqus"][key]:
                    raise RuntimeError(f"双后端 {key} 不一致。")
            report["reaction_comparison"] = _compare_solid_reactions(
                reactions["calculix"], reactions["abaqus"]
            )
            report["comparison"] = _compare_structured_fields(
                frames["calculix"],
                frames["abaqus"],
                nodes={
                    str(label): list(point) for label, point in reactions["calculix"].nodes.items()
                },
            )
            if scope == "solve-and-recovery":
                _checkpoint_database(database)
                drill = run_recovery_drill(
                    database, output_dir / "recovery", rto_target_seconds=60, rpo_max_lost_jobs=0
                )
                if drill["status"] != "passed":
                    raise RuntimeError("结构化作业恢复未通过，见 recovery/recovery-drill.json。")
                restored_path = output_dir / "recovery/restore/jobs.sqlite3"
                restored = JobStore(restored_path)
                for backend, record in results.items():
                    stored = StructuredCaseInput.model_validate_json(
                        restored.get(record["job_id"])["case_input_json"]
                    )
                    if stored.solver != backend or stored.case != case:
                        raise RuntimeError("恢复后的案例参数或后端不一致。")
                restored_config = Path(temp) / "restored.json"
                _write_config(restored_config, restored_path, token)
                with (
                    _solver_server(restored_config, restored_path, token) as base_url,
                    StudioClient(f"{base_url}/api/v1", api_key=token) as client,
                ):
                    for backend, record in results.items():
                        job = client.get_job(record["job_id"])
                        submission = StructuredCaseInput(case=case, solver=backend)
                        checked, values, restored_reactions = _check_structured_job(
                            client, job, submission, record
                        )
                        if (
                            checked != record
                            or values != frames[backend]
                            or restored_reactions != reactions[backend]
                        ):
                            raise RuntimeError(f"恢复后的 {backend} 网格或求解结果不一致。")
                    report["recovery"] = {
                        key: drill[key] for key in ("status", "rpo", "rto", "artifacts")
                    }
                    if node:
                        report["browser"] = {"status": "failed"}
                        observed = _run_browser(
                            node,
                            "studio_solver_live.mjs",
                            {
                                "baseUrl": base_url,
                                "apiKey": token,
                                "outputDir": str(output_dir),
                                "structured": results,
                            },
                            protected=(token,),
                            timeout=120,
                        )
                        if set(observed) != set(results) or any(
                            observed[backend].get("job_id") != record["job_id"]
                            for backend, record in results.items()
                        ):
                            raise RuntimeError("浏览器记录与恢复后的结构化作业不一致。")
                        report["browser"] = {"status": "passed", "backends": observed}
            report["status"] = (
                report["reaction_comparison"]["status"]
                if report["comparison"]["status"] == "passed"
                else "failed"
            )
        except Exception as exc:
            report["error"] = redact_sensitive_text(str(exc), extra_secrets=(token,))
        return _solver_evidence(
            output_dir,
            "studio-structured.json",
            report,
            (database, output_dir / "recovery/restore/jobs.sqlite3")
            if scope == "solve-and-recovery"
            else (database,),
            config_paths={"studio": config} if config.is_file() else None,
            tool_commands={
                "calculix": calculix,
                "abaqus": abaqus,
                **({"node": node} if node else {}),
            },
            tool_versions={name: record["version"] for name, record in results.items()},
        )


_CAD_LENGTH = 20.0
_CAD_OUTER_RADIUS = 8.0
_CAD_BORE = 4.0
_CAD_PRESSURE = 10.0
_CAD_E = 200_000.0
_CAD_DISPLACEMENT_ATOL_MM = 1e-6
_CAD_REACTION_RTOL = 0.01
_CAD_REACTION_ATOL_N = 1e-6
_PARTITION_JOINT = 12.0
_PARTITION_SIDE = 8.0
_PARTITION_E = 80_000.0
_PARTITION_DENSITY = 2.7e-9
_PARTITION_U_ATOL = 2e-8
_PARTITION_S_ATOL = 2e-3
_PARTITION_E_ATOL = 2e-8


def _write_cad_fixture(path: Path, *, partitioned: bool) -> None:
    """生成环形 STEP 或保留同一共享面的异材 BREP 试件。"""

    gmsh.initialize(interruptible=False)
    try:
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.model.add(path.stem)
        occ = gmsh.model.occ
        if partitioned:
            first = occ.addBox(0, 0, 0, _PARTITION_JOINT, _PARTITION_SIDE, _PARTITION_SIDE)
            second = occ.addBox(
                _PARTITION_JOINT,
                0,
                0,
                _CAD_LENGTH - _PARTITION_JOINT,
                _PARTITION_SIDE,
                _PARTITION_SIDE,
            )
            occ.fragment([(3, first)], [(3, second)])
        else:
            stock = occ.addCylinder(0, 0, 0, _CAD_LENGTH, 0, 0, _CAD_OUTER_RADIUS)
            bore = occ.addCylinder(-1, 0, 0, _CAD_LENGTH + 2, 0, 0, _CAD_BORE)
            occ.cut([(3, stock)], [(3, bore)])
        occ.synchronize()
        gmsh.write(str(path))
    finally:
        gmsh.finalize()


def _cad_area(partitioned: bool) -> float:
    return _PARTITION_SIDE**2 if partitioned else math.pi * (_CAD_OUTER_RADIUS**2 - _CAD_BORE**2)


def _cad_fixture_case(preview: CADPreview, *, partitioned: bool) -> dict[str, Any]:
    """根据回读拓扑确认外部端面和材料归属。"""

    area = _cad_area(partitioned)
    geometry = preview.geometry
    min_box = (0, 0, 0) if partitioned else (0, -_CAD_OUTER_RADIUS, -_CAD_OUTER_RADIUS)
    side = _PARTITION_SIDE if partitioned else _CAD_OUTER_RADIUS
    max_box = (_CAD_LENGTH, side, side)
    if (
        preview.solve_blockers
        or not preview.validation.execution_ready
        or geometry.solid_count != (2 if partitioned else 1)
        or geometry.face_count != (11 if partitioned else 4)
        or not math.isclose(geometry.volume, area * _CAD_LENGTH, rel_tol=1e-8)
        or any(
            not math.isclose(a, b, abs_tol=1e-6)
            for a, b in zip(geometry.bbox_min, min_box, strict=True)
        )
        or any(
            not math.isclose(a, b, abs_tol=1e-6)
            for a, b in zip(geometry.bbox_max, max_box, strict=True)
        )
    ):
        raise RuntimeError("CAD 回读的实体数量、面数量或几何度量与试件不一致。")
    regions = {
        candidate.name: candidate.topology_ids
        for candidate in geometry.region_candidates
        if candidate.name in {"x_min", "x_max"} and candidate.status == "mapped"
    }
    faces = {
        entity.stable_id: entity for entity in geometry.topology_entities if entity.dimension == 2
    }
    if regions.keys() != {"x_min", "x_max"} or any(
        len(ids) != 1 or not math.isclose(faces[ids[0]].measure, area, rel_tol=1e-8)
        for ids in regions.values()
    ):
        raise RuntimeError("试件两端必须为面积与解析截面一致的独立外部面。")
    case: dict[str, Any] = {
        "case_id": "CAD-AXIAL-PARTITION" if partitioned else "CAD-AXIAL-TUBE",
        "source": preview.source,
        "material": {"E": _CAD_E, "nu": 0, "rho": 7.85e-9},
        "seed_size": 3,
        "fixed_faces": regions["x_min"],
        "loaded_faces": regions["x_max"],
        "load": {"type": "normal_pressure", "magnitude": _CAD_PRESSURE},
    }
    if partitioned:
        topology = {entity.stable_id: entity for entity in geometry.topology_entities}
        shared = cad_shared_faces(topology)
        left, right = sorted(geometry.parts, key=lambda part: part.bbox_min[0])
        if (
            len(shared) != 1
            or not math.isclose(faces[next(iter(shared))].measure, area, rel_tol=1e-8)
            or not math.isclose(left.volume, area * _PARTITION_JOINT, rel_tol=1e-8)
            or not math.isclose(right.volume, area * (_CAD_LENGTH - _PARTITION_JOINT), rel_tol=1e-8)
            or regions["x_min"][0] not in left.face_ids
            or regions["x_max"][0] not in right.face_ids
        ):
            raise RuntimeError("分区 BREP 缺少正确的双侧共享面或端面归属。")
        material_by_part = {
            left.part_id: case["material"],
            right.part_id: {"E": _PARTITION_E, "nu": 0, "rho": _PARTITION_DENSITY},
        }
        # 表单以预览的第一个实体作为 material 的显式引用；物理分区仍按 X 位置。
        first = geometry.parts[0].part_id
        case["material"] = material_by_part[first]
        case["cad_partition"] = {
            "materials": {
                part: None if part == first else material
                for part, material in material_by_part.items()
            },
            "shared_face_ids": sorted(shared),
        }
    return case


def _axial_displacement(x: float, *, partitioned: bool) -> float:
    # 泊松比为零时，各段各自产生 -p/E 的轴向应变；位移在共享面连续。
    if partitioned:
        return -_CAD_PRESSURE * (
            min(x, _PARTITION_JOINT) / _CAD_E + max(0.0, x - _PARTITION_JOINT) / _PARTITION_E
        )
    return -_CAD_PRESSURE * x / _CAD_E


def _check_partition_fields(
    boundary: CADStaticBoundaries, frame: dict[str, Any], backend: str, pressure: float
) -> dict[str, Any]:
    """以网格单元和材料为索引，核对所有求解器原生积分点。"""

    assembly = boundary.assembly
    if assembly is None or len(assembly.element_ids_by_part) != 2 or len(assembly.interfaces) != 1:
        raise RuntimeError("网格缺少两实体及唯一界面的分区记录。")
    interface_nodes = {
        label for facets in assembly.interfaces.values() for facet in facets for label in facet
    }
    nodes_by_material: dict[float, set[int]] = {}
    elements_by_material: dict[float, list[int]] = {}
    for part, elements in assembly.element_ids_by_part.items():
        modulus = boundary.materials_by_part[part].E
        elements_by_material[modulus] = elements
        nodes_by_material[modulus] = {
            label for elem in elements for label in boundary.elements[elem]
        }
    if (
        nodes_by_material.keys() != {_CAD_E, _PARTITION_E}
        or not interface_nodes
        or nodes_by_material[_CAD_E] & nodes_by_material[_PARTITION_E] != interface_nodes
        or any(
            not math.isclose(boundary.nodes[n][0], _PARTITION_JOINT, abs_tol=1e-6)
            for n in interface_nodes
        )
        or any(boundary.nodes[n][0] > _PARTITION_JOINT + 1e-6 for n in nodes_by_material[_CAD_E])
        or any(
            boundary.nodes[n][0] < _PARTITION_JOINT - 1e-6 for n in nodes_by_material[_PARTITION_E]
        )
    ):
        raise RuntimeError("分区材料的节点范围或界面共用节点与 CAD 试件不一致。")
    expected_modulus = {
        f"{elem}@ip{point}": modulus
        for modulus, elements in elements_by_material.items()
        for elem in elements
        for point in range(1, 5)
    }
    # C3D10 的两套档案均按单元和积分点编号提供六分量及全局坐标。
    stress_key, strain_key = (
        ("stress_ip", "strain_ip") if backend == "calculix" else ("stress", "strain")
    )
    native_fields = [frame[key] for key in (stress_key, strain_key, "coordinates_ip")]
    if any(
        field["location"] != "integration_point"
        or field["values"].keys() != expected_modulus.keys()
        for field in native_fields
    ):
        raise RuntimeError("原生分区应力、应变或坐标未覆盖每个 C3D10 积分点。")
    stress, strain, coordinates = (field["values"] for field in native_fields)
    if any(
        not math.isfinite(point[0])
        or (point[0] < _PARTITION_JOINT) != (expected_modulus[label] == _CAD_E)
        for label, point in coordinates.items()
    ):
        raise RuntimeError("原生积分点坐标与分区单元材料归属不一致。")
    stress_error = max(math.dist(value, (-pressure, 0, 0, 0, 0, 0)) for value in stress.values())
    strain_error = max(
        math.dist(value, (-pressure / expected_modulus[label], 0, 0, 0, 0, 0))
        for label, value in strain.items()
    )
    if not (
        math.isfinite(stress_error)
        and stress_error <= _PARTITION_S_ATOL
        and math.isfinite(strain_error)
        and strain_error <= _PARTITION_E_ATOL
    ):
        raise RuntimeError("材料分区的原生应力或应变与分段解析场的误差超过公差。")
    return {
        "shared_face_count": len(assembly.interfaces),
        "shared_node_count": len(interface_nodes),
        "element_count_by_part": {
            part: len(elements) for part, elements in assembly.element_ids_by_part.items()
        },
        "integration_points": len(expected_modulus),
        "max_stress_error_mpa": stress_error,
        "stress_atol_mpa": _PARTITION_S_ATOL,
        "max_strain_error": strain_error,
        "strain_atol": _PARTITION_E_ATOL,
    }


def _check_cad_job(
    client: StudioClient,
    job: dict[str, Any],
    submission: CADCaseInput,
    source: Path,
    work_dir: Path,
) -> tuple[dict[str, Any], dict[str, dict[str, list[float]]], _SolidReactionHistory]:
    job_id = job["job_id"]
    result = job.get("result") or {}
    summary = result.get("summary", {})
    if job["status"] != "succeeded" or job["input_kind"] != "cad":
        raise RuntimeError(
            f"{submission.solver} CAD 作业失败：{job.get('error_code')} {summary.get('errors')}"
        )
    if not client.evidence(job_id)["valid"]:
        raise RuntimeError("CAD 作业清单校验失败。")
    records = {record["path"]: record for record in client.list_artifacts(job_id)["artifacts"]}
    if (
        _verified_download(client, job_id, submission.source.artifact_path, records)
        != source.read_bytes()
    ):
        raise RuntimeError("归档的 CAD 源文件与提交字节不同。")
    by_name = {path.rsplit("/", 1)[-1]: path for path in records}
    case_json = _verified_download(client, job_id, by_name["submitted-case.json"], records)
    if json.loads(case_json) != submission.model_dump(mode="json"):
        raise RuntimeError("归档 CAD 案例与提交字段不同。")
    case_id = submission.case_id
    extension = "frd" if submission.solver == "calculix" else "odb"
    names = (f"{case_id}_cad_mesh.inp", f"{case_id}.inp", f"{case_id}.{extension}")
    work_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        (work_dir / name).write_bytes(_verified_download(client, job_id, by_name[name], records))
    input_mesh = work_dir / names[0]
    case = prepare_cad_case(submission, source, MechAgentConfig()).case
    model = case.attach_region_contract().model_copy(update={"mesh_file": input_mesh})
    case = case.model_copy(update={"model": model})
    boundary = prepare_cad_static(model)
    if cad_input_mesh_digest(work_dir / names[1]) != boundary.mesh_sha256:
        raise RuntimeError("求解输入缺少与 CAD 面映射一致的网格摘要。")
    task = summary["tasks"][0]["solver_result"]
    version = task["values"].get("solver_version")
    if (
        task["solver"] != submission.solver
        or not version
        or task["verification_status"] != "unverified"
        or task["equilibrium"]["status"] != "passed"
    ):
        raise RuntimeError("求解版本、参考解状态或离散反力平衡不符合要求。")
    metadata = task["mesh_metadata"]
    if (
        metadata.get("source_sha256") != submission.source.sha256
        or metadata.get("topology_digest") != submission.source.topology_digest
        or metadata.get("quality_gate", {}).get("status") != "passed"
    ):
        raise RuntimeError("网格拓扑来源或质量门禁不一致。")
    partitioned = submission.cad_partition is not None
    geometry_metrics: dict[str, Any] = {}
    if partitioned:
        if metadata.get("connection_semantics") != "shared_nodes":
            raise RuntimeError("分区案例必须由同一共节点网格求解。")
    else:
        bore_nodes = {
            label
            for label, (x, y, z) in boundary.nodes.items()
            if 1e-6 < x < _CAD_LENGTH - 1e-6
            and math.isclose(math.hypot(y, z), _CAD_BORE, abs_tol=1e-6)
        }
        if (
            not bore_nodes
            or min(math.hypot(y, z) for _, y, z in boundary.nodes.values()) < _CAD_BORE - 1e-6
        ):
            raise RuntimeError("体网格未保留贯穿孔壁。")
        geometry_metrics["interior_bore_nodes"] = len(bore_nodes)
    archive = result["visualizations"][0]["archive"]
    raw_mesh = _verified_download(client, job_id, archive["mesh_artifact"], records)
    mesh = json.loads(raw_mesh)
    node_order = [str(node["id"]) for node in mesh["nodes"]]
    if (
        {int(node["id"]): tuple(node["position"]) for node in mesh["nodes"]} != boundary.nodes
        or len(mesh["elements"]) != len(boundary.elements)
        or any(element["type"] != "C3D10" for element in mesh["elements"])
        or hashlib.sha256(raw_mesh).hexdigest() != archive["mesh_sha256"]
    ):
        raise RuntimeError("视口与 CAD 直接网格的节点、单元或摘要不一致。")
    field_content = _verified_download(client, job_id, task["field_artifact"], records)
    field_data = json.loads(field_content)
    mesh_hash = boundary.mesh_sha256
    physical_digest = compute_physical_case_digest(case, input_mesh_sha256=mesh_hash)
    if (
        field_data.get("input_mesh_sha256") != mesh_hash
        or field_data.get("physical_case_digest") != physical_digest
    ):
        raise RuntimeError("归档场量与源 CAD、分析步或执行网格的物理摘要不一致。")
    reaction_history = _solid_reaction_history(
        case,
        (work_dir / names[1]).read_bytes(),
        field_data,
        boundary.nodes,
        boundary.constrained,
    )
    steps = case.load_steps
    evaluations = _production_step_evaluations(result, task, steps, reference="unverified")
    solutions: dict[str, dict[str, list[float]]] = {}
    observations: dict[str, Any] = {}
    elapsed = 0.0
    end_times = {}
    for step in steps:
        end_times[step.step_id] = (elapsed, elapsed + step.duration)
        elapsed += step.duration
    for index, frame in zip(archive["frames"], field_data["field_history"], strict=True):
        sequence = index["step"]
        if type(sequence) is not int or not 1 <= sequence <= len(steps):
            raise RuntimeError("CAD 档案包含未声明的分析步。")
        step = steps[sequence - 1]
        role = index["role"]
        start_time, end_time = end_times[step.step_id]
        expected_time = start_time if role == "initial" else end_time
        if (
            index["step_name"] != step.step_id
            or frame.get("step_name", step.step_id) != step.step_id
            or frame.get("step_index", step.sequence) != step.sequence
            or role != frame["frame_role"]
            or index["increment"] != frame["frame_index"]
            or index["total_time"] != frame["total_time"]
            or role not in ("initial", "solution")
            or index["increment"] != (0 if role == "initial" else 1)
            or not math.isclose(index["total_time"], expected_time, rel_tol=1e-7)
        ):
            raise RuntimeError(f"{step.step_id} 的归档帧与原生帧或分析时间不一致。")
        if role == "initial":
            continue
        if step.step_id in solutions:
            raise RuntimeError(f"{step.step_id} 的结束解帧重复。")
        native = index["native_fields"]
        offset, length = native["offset"], native["length"]
        stress_key = "stress_ip" if submission.solver == "calculix" else "stress"
        if (
            native["artifact"] != task["field_artifact"]
            or json.loads(field_content[offset : offset + length]) != frame
            or stress_key not in native["field_keys"]
            or set(frame[stress_key]["values"]) != set(frame["coordinates_ip"]["values"])
        ):
            raise RuntimeError(f"{step.step_id} 的积分点索引与归档字节、应力或坐标不一致。")
        values = frame["displacement"]["values"]
        if set(values) != set(node_order) or any(
            len(vector) != 3 or not all(math.isfinite(value) for value in vector)
            for vector in values.values()
        ):
            raise RuntimeError(f"{step.step_id} 的原生位移场未覆盖网格节点。")
        displayed = json.loads(_verified_download(client, job_id, index["artifact"], records))
        if (
            displayed["mesh_sha256"] != archive["mesh_sha256"]
            or displayed["id"] != index["id"]
            or displayed["displacements"] != [values[label] for label in node_order]
        ):
            raise RuntimeError(f"{step.step_id} 的视口帧、网格或位移与原生场不一致。")
        observations[step.step_id] = _check_cad_reference(
            boundary, frame, submission.solver, step, partitioned=partitioned
        )
        evaluation = evaluations[step.step_id]
        step_boundary = prepare_cad_static(case.to_step_model_params(step.step_id))
        _check_production_step(
            evaluation,
            index,
            quantity="max_displacement",
            predicted=max(math.hypot(*vector) for vector in values.values()),
            applied=step_boundary.applied_resultant,
            reaction=tuple(observations[step.step_id]["reaction_resultant_n"]),
        )
        if (
            any(
                evaluation[key] is not None
                for key in (
                    "reference",
                    "relative_error",
                    "tolerance",
                    "absolute_error",
                    "absolute_tolerance",
                )
            )
            or not evaluation["reference_reason"]
        ):
            raise RuntimeError("通用 CAD 评价不能使用试件的专用解析参考。")
        solutions[step.step_id] = values
    if list(solutions) != [step.step_id for step in steps]:
        raise RuntimeError("CAD 求解档案没有按序覆盖每个分析步。")
    return (
        {
            "job_id": job_id,
            "version": version,
            "mesh_sha256": mesh_hash,
            "physical_case_digest": physical_digest,
            "mesh_nodes": len(boundary.nodes),
            "mesh_elements": len(boundary.elements),
            "min_sicn": summary["tasks"][0]["mesh_result"]["quality"]["min_sicn"],
            **geometry_metrics,
            "step_evaluations": list(evaluations.values()),
            **(
                {"steps": observations}
                if submission.load_steps
                else next(iter(observations.values()))
            ),
            "native_artifacts": {name: records[by_name[name]]["sha256"] for name in names},
        },
        solutions,
        reaction_history,
    )


def _check_cad_reference(
    boundary: CADStaticBoundaries,
    frame: dict[str, Any],
    backend: str,
    step: LoadStepSpec,
    *,
    partitioned: bool,
) -> dict[str, Any]:
    """按步比对所有节点的位移、约束合反力及异材分区的原生积分点场。"""

    load_scale = step.load_scale
    pressure = _CAD_PRESSURE * load_scale
    observations: dict[str, Any] = {
        "sequence": step.sequence,
        "load_scale": load_scale,
        "total_time": frame["total_time"],
    }
    if partitioned:
        observations["material_partition"] = _check_partition_fields(
            boundary, frame, backend, pressure
        )
    reference = load_scale * _axial_displacement(_CAD_LENGTH, partitioned=partitioned)
    displacement_error = max(
        math.dist(
            vector,
            (
                load_scale
                * _axial_displacement(boundary.nodes[int(label)][0], partitioned=partitioned),
                0,
                0,
            ),
        )
        for label, vector in frame["displacement"]["values"].items()
    )
    displacement_atol = _PARTITION_U_ATOL if partitioned else _CAD_DISPLACEMENT_ATOL_MM
    if displacement_error > displacement_atol:
        raise RuntimeError(f"{step.step_id} 的位移与轴向压缩解析场误差超过公差。")
    reactions = frame["reaction_force"]["values"]
    resultant = tuple(
        math.fsum(
            reactions[str(label)][axis] for label, dof in boundary.constrained if dof == axis + 1
        )
        for axis in range(3)
    )
    reaction_reference = pressure * _cad_area(partitioned)
    reaction_error = math.dist(resultant, (reaction_reference, 0, 0))
    if not math.isfinite(reaction_error) or reaction_error > max(
        _CAD_REACTION_ATOL_N, abs(reaction_reference) * _CAD_REACTION_RTOL
    ):
        raise RuntimeError(f"{step.step_id} 的支撑反力与 CAD 端面积乘压力所得的合力不一致。")
    return {
        **observations,
        "loaded_displacement_reference_mm": reference,
        "max_displacement_error_mm": displacement_error,
        "displacement_atol_mm": displacement_atol,
        "reaction_n": resultant[0],
        "reaction_resultant_n": list(resultant),
        "reaction_reference_n": reaction_reference,
        "reaction_error_n": reaction_error,
        "reaction_rtol": _CAD_REACTION_RTOL,
        "reaction_atol_n": _CAD_REACTION_ATOL_N,
    }


def _run_browser(
    node: str,
    script: str,
    inputs: dict[str, Any],
    *,
    protected: tuple[str, ...],
    timeout: int,
) -> dict[str, Any]:
    """标准输入传递临时凭据；输出只接受浏览器验收报告。"""

    try:
        process = subprocess.run(
            [node, str(Path(ROOT) / "apps/mechagent-studio/e2e" / script)],
            input=json.dumps(inputs),
            capture_output=True,
            encoding="utf-8",
            timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Studio 浏览器验收未在 {timeout} 秒内结束。") from exc
    if process.returncode:
        detail = redact_sensitive_text(process.stderr.strip(), extra_secrets=protected)
        raise RuntimeError(f"Studio 浏览器验收失败：{detail}")
    result = json.loads(process.stdout)
    if not isinstance(result, dict):
        raise RuntimeError("Studio 浏览器未返回验收对象。")
    return result


def run_browser_auth_smoke(output_dir: Path) -> dict[str, Any]:
    """验证真实工作台连接、项目切换和归档读取；不启动商业求解器。"""

    node = shutil.which("node")
    if node is None:
        raise OSError("Studio 浏览器验收要求 Node.js。")
    output_dir = output_dir.resolve()
    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError(f"Studio 浏览器验收输出目录必须为空：{output_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)
    admin_key = secrets.token_urlsafe(32)
    keys = [admin_key]
    report: dict[str, Any] = {"status": "failed"}
    with tempfile.TemporaryDirectory(prefix="mechagent-browser-auth-") as tmp:
        config = Path(tmp) / "studio-config.json"
        _write_config(config, Path(tmp) / "jobs.sqlite3", admin_key)
        try:
            with _live_server(config) as base_url:
                for subject, roles, projects in (
                    ("studio-browser-runner", ["runner"], ["bracket", "housing"]),
                    ("studio-browser-viewer", ["viewer"], ["housing"]),
                ):
                    status, identity, _ = _request(
                        f"{base_url}/api/v1/identities",
                        method="POST",
                        token=admin_key,
                        body={
                            "subject": subject,
                            "organization": "engineering",
                            "roles": roles,
                            "projects": projects,
                        },
                    )
                    api_key = identity.get("api_key")
                    if status != 201 or not isinstance(api_key, str) or not api_key:
                        raise RuntimeError(f"无法建立浏览器验收主体：{subject} (HTTP {status})")
                    keys.append(api_key)
                outcome = _run_browser(
                    node,
                    "studio_auth_live.mjs",
                    {
                        "baseUrl": base_url,
                        "adminKey": keys[0],
                        "runnerKey": keys[1],
                        "otherKey": keys[2],
                        "outputDir": str(output_dir),
                    },
                    protected=tuple(keys),
                    timeout=120,
                )
                checks = outcome.get("checks")
                if not isinstance(checks, dict) or not checks or not all(checks.values()):
                    raise RuntimeError("Studio 浏览器权限检查未通过。")
                report = {**outcome, "status": "passed"}
        except (OSError, RuntimeError, ValueError) as exc:
            report["error"] = redact_sensitive_text(str(exc), extra_secrets=tuple(keys))
        atomic_json(output_dir / "studio-browser-auth.json", report)
        manifest = write_manifest(
            output_dir,
            status=report["status"],
            details=report,
            config_paths={"studio": config},
            tool_commands={"node": node},
        )
    report["manifest_errors"] = verify_manifest(manifest, require_provenance=True)
    if report["manifest_errors"]:
        report["status"] = "failed"
    return report


def _cad_in_browser(
    base_url: str,
    token: str,
    source: Path,
    output_dir: Path,
    submission: CADCaseInput,
    *,
    restored_job_id: str | None = None,
) -> dict[str, Any]:
    """通过工作台提交 CAD 作业，或从恢复后的作业读取原生场。"""

    node = shutil.which("node")
    if node is None:
        raise OSError("CAD 浏览器验收要求 Node.js。")
    result = _run_browser(
        node,
        "studio_solver_live.mjs",
        {
            "baseUrl": base_url,
            "apiKey": token,
            "source": str(source),
            "outputDir": str(output_dir),
            "submission": submission.model_dump(mode="json"),
            "restoredJobId": restored_job_id,
        },
        protected=(token,),
        timeout=300,
    )
    if restored_job_id is not None:
        if result.get("job_id") != restored_job_id or not result.get("native_fields"):
            raise RuntimeError("CAD 浏览器未返回恢复作业的积分点数据。")
    elif not result.get("idempotency_key") or not result.get("job_id"):
        raise RuntimeError("CAD 浏览器未返回作业标识和提交幂等键。")
    return result


def run_cad_smoke(
    output_dir: Path,
    calculix: Path,
    abaqus: Path,
    *,
    browser: bool = False,
    partitioned: bool = False,
    multistep: bool = False,
) -> dict[str, Any]:
    """通过真实 HTTP 作业验证文件、面区域、双后端和冷恢复。"""

    output_dir = output_dir.resolve()
    calculix, abaqus = calculix.resolve(strict=True), abaqus.resolve(strict=True)
    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError(f"HTTP smoke 输出目录必须为空：{output_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)
    source = output_dir / ("axial-partition.brep" if partitioned else "axial-tube.step")
    database = output_dir / "runtime" / "jobs.sqlite3"
    token = secrets.token_urlsafe(32)
    backends: dict[str, Any] = {}
    same_mesh_values = {}
    reactions: dict[str, _SolidReactionHistory] = {}
    cases = {}
    report: dict[str, Any] = {"status": "failed", "backends": backends}
    with tempfile.TemporaryDirectory(prefix="mechagent-cad-http-") as tmp:
        temp = Path(tmp)
        config = temp / "studio.json"
        try:
            _write_cad_fixture(source, partitioned=partitioned)
            _write_config(config, database, token, calculix=calculix, abaqus=abaqus)
            with (
                _solver_server(config, database, token) as base_url,
                StudioClient(f"{base_url}/api/v1", api_key=token) as client,
            ):
                preview = client.inspect_cad(source)
                fixture = _cad_fixture_case(preview, partitioned=partitioned)
                if multistep:
                    fixture["load_steps"] = [
                        LoadStepSpec(
                            step_id=name, sequence=index, load_scale=scale, duration=duration
                        )
                        for index, (name, scale, duration) in enumerate(
                            (
                                ("load", 1.0, 0.25),
                                ("half", 0.5, 0.5),
                                ("unload", 0.0, 0.125),
                                ("reload", 0.75, 0.625),
                            ),
                            start=1,
                        )
                    ]
                report["geometry"] = preview.model_dump(mode="json")
                for backend in ("calculix", "abaqus"):
                    submission = CADCaseInput.model_validate({**fixture, "solver": backend})
                    cases[backend] = submission
                    if browser and backend == "calculix":
                        queued = _cad_in_browser(base_url, token, source, output_dir, submission)
                        key = queued["idempotency_key"]
                        report["browser"] = {
                            "status": "passed",
                            "job_id": queued["job_id"],
                            "screenshots": queued["screenshots"],
                            "surface": queued["surface"],
                        }
                    else:
                        key = f"cad-{backend}"
                        queued = client.create_cad_job(submission, source, idempotency_key=key)
                    replay = client.create_cad_job(submission, source, idempotency_key=key)
                    if queued["job_id"] != replay["job_id"]:
                        raise RuntimeError("同一 CAD 输入的幂等提交产生不同作业。")
                    job = _wait_for_job(
                        f"{base_url}/api/v1/jobs/{queued['job_id']}", token, seconds=240
                    )
                    backends[backend], same_mesh_values[backend], reactions[backend] = (
                        _check_cad_job(
                            client,
                            job,
                            submission,
                            source,
                            temp / backend,
                        )
                    )
            if any(
                backends["calculix"][key] != backends["abaqus"][key]
                for key in ("mesh_sha256", "physical_case_digest")
            ):
                raise RuntimeError("双后端的 CAD 物理案例或执行网格摘要不同。")
            report["reaction_comparison"] = _compare_solid_reactions(
                reactions["calculix"], reactions["abaqus"]
            )
            left, right = same_mesh_values["calculix"], same_mesh_values["abaqus"]
            if left.keys() != right.keys():
                raise RuntimeError("双后端结果的分析步不一致。")
            tolerance = _PARTITION_U_ATOL if partitioned else _CAD_DISPLACEMENT_ATOL_MM
            differences = {}
            for step, left_values in left.items():
                right_values = right[step]
                if left_values.keys() != right_values.keys():
                    raise RuntimeError(f"{step} 的双后端结果节点标签不一致。")
                difference = max(
                    math.dist(left_values[label], right_values[label]) for label in left_values
                )
                if difference > tolerance:
                    raise RuntimeError(f"{step} 的双后端逐节点位移差超过公差。")
                differences[step] = difference
            report["comparison"] = {
                "status": "passed",
                "max_node_difference_mm": max(differences.values()),
                "atol_mm": tolerance,
                **({"steps_max_node_difference_mm": differences} if multistep else {}),
            }
            _checkpoint_database(database)
            drill = run_recovery_drill(
                database, output_dir / "recovery", rto_target_seconds=60, rpo_max_lost_jobs=0
            )
            if drill["status"] != "passed":
                raise RuntimeError("CAD 作业恢复未通过，见 recovery/recovery-drill.json。")
            restored_path = output_dir / "recovery/restore/jobs.sqlite3"
            restored = JobStore(restored_path)
            restored_config = temp / "restored.json"
            _write_config(restored_config, restored_path, token)
            with (
                _solver_server(restored_config, restored_path, token) as base_url,
                StudioClient(f"{base_url}/api/v1", api_key=token) as client,
            ):
                for backend, record in backends.items():
                    stored = CADCaseInput.model_validate_json(
                        restored.get(record["job_id"])["case_input_json"]
                    )
                    if stored != cases[backend]:
                        raise RuntimeError("恢复后的 CAD 面确认和求解参数不一致。")
                    checked, values, restored_reactions = _check_cad_job(
                        client,
                        client.get_job(record["job_id"]),
                        stored,
                        source,
                        temp / f"restore-{backend}",
                    )
                    if (
                        checked != record
                        or values != same_mesh_values[backend]
                        or restored_reactions != reactions[backend]
                    ):
                        raise RuntimeError("恢复后的 CAD 网格、字段或证据不一致。")
                    if browser:
                        native = _cad_in_browser(
                            base_url,
                            token,
                            source,
                            output_dir,
                            stored,
                            restored_job_id=record["job_id"],
                        )
                        report["browser"].setdefault("restored_native_fields", {})[backend] = native
            report["recovery"] = {key: drill[key] for key in ("status", "rpo", "rto", "artifacts")}
            report["status"] = report["reaction_comparison"]["status"]
        except Exception as exc:
            report["error"] = redact_sensitive_text(str(exc), extra_secrets=(token,))
        return _solver_evidence(
            output_dir,
            "studio-cad.json",
            report,
            (database, output_dir / "recovery/restore/jobs.sqlite3"),
            config_paths={"studio": config} if config.is_file() else None,
            tool_commands={"calculix": calculix, "abaqus": abaqus},
            tool_versions={name: record["version"] for name, record in backends.items()},
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--browser-auth",
        action="store_true",
        help="通过 Chromium 验收真实连接、项目隔离和归档下载。",
    )
    parser.add_argument("--calculix", type=Path, help="真实作业验收使用的 CalculiX 可执行文件。")
    parser.add_argument(
        "--abaqus", type=Path, help="与 CalculiX 执行同一结构化案例的 Abaqus launcher。"
    )
    parser.add_argument(
        "--structured-seed-size", type=float, help="双后端验收的全局网格尺寸（mm）。"
    )
    parser.add_argument(
        "--structured-element-type",
        choices=sorted(kind.value for kind in STRUCTURED_HEXAHEDRA),
        help="结构化双后端验收的单元类型，默认 C3D8R。",
    )
    parser.add_argument("--structured-poisson-ratio", type=float, help="结构化双后端验收的泊松比。")
    parser.add_argument(
        "--structured-root-refinement",
        nargs=2,
        type=float,
        metavar=("SIZE_MM", "DEPTH_MM"),
        help="固定端加密的最大层厚及最小覆盖深度。",
    )
    parser.add_argument(
        "--structured-section-divisions",
        nargs=2,
        type=int,
        metavar=("Y", "Z"),
        help="矩形实体截面沿 Y、Z 方向的等距基准划分数。",
    )
    parser.add_argument(
        "--structured-section-edge-refinement",
        nargs=2,
        type=int,
        metavar=("Y_LAYERS", "Z_LAYERS"),
        help="沿 Y、Z 各方向每侧二等分的截面基准层数。",
    )
    parser.add_argument(
        "--structured-section-edge-offset",
        nargs=2,
        type=int,
        metavar=("Y_OFFSET", "Z_OFFSET"),
        help="沿 Y、Z 各方向每侧加密区外保留的基准层数。",
    )
    parser.add_argument(
        "--structured-node-frame-limit",
        type=int,
        help="独立服务的静力节点帧预算。",
    )
    parser.add_argument(
        "--structured-scope",
        choices=("solve", "solve-and-recovery"),
        help="验收双后端求解归档，或同时验收本机冷恢复（默认）。",
    )
    parser.add_argument(
        "--structured-end-at-unload", action="store_true", help="以零载荷步结束双后端案例。"
    )
    parser.add_argument(
        "--structured-browser", action="store_true", help="在 Chromium 中读取恢复后的实体作业。"
    )
    cad_modes = parser.add_mutually_exclusive_group()
    cad_modes.add_argument("--cad", action="store_true", help="验收贯穿孔 STEP 的双后端 CAD 作业。")
    cad_modes.add_argument(
        "--cad-partition", action="store_true", help="验收共节点 BREP 分区的双后端 CAD 作业。"
    )
    parser.add_argument(
        "--cad-multistep", action="store_true", help="执行加载、半载、卸载及再加载四步。"
    )
    parser.add_argument(
        "--cad-browser", action="store_true", help="通过 Chromium 表单提交并打开 CalculiX 结果。"
    )
    parser.add_argument("--s3-provider-version", default="unknown")
    for role in ("source", "target"):
        parser.add_argument(f"--{role}-bucket")
        parser.add_argument(f"--{role}-endpoint-url", default="")
        parser.add_argument(f"--{role}-region", default="")
    args = parser.parse_args(argv)
    storage_options = (
        args.source_bucket,
        args.target_bucket,
        args.source_endpoint_url,
        args.target_endpoint_url,
        args.source_region,
        args.target_region,
    )
    structured_options = (
        args.structured_end_at_unload
        or args.structured_browser
        or any(
            value is not None
            for value in (
                args.structured_seed_size,
                args.structured_element_type,
                args.structured_poisson_ratio,
                args.structured_root_refinement,
                args.structured_section_divisions,
                args.structured_section_edge_refinement,
                args.structured_section_edge_offset,
                args.structured_scope,
                args.structured_node_frame_limit,
            )
        )
    )
    if args.browser_auth and (
        args.calculix is not None
        or args.abaqus is not None
        or any(storage_options)
        or structured_options
    ):
        parser.error("--browser-auth 使用独立本机服务，不接受求解器或对象存储参数。")
    if args.abaqus is not None and (args.calculix is None or any(storage_options)):
        parser.error("结构化双后端验收要求 --calculix 和 --abaqus，使用本地对象存储。")
    cad_fixture = args.cad or args.cad_partition
    if (args.cad_browser or args.cad_multistep) and not cad_fixture:
        parser.error("--cad-browser 和 --cad-multistep 要求 --cad 或 --cad-partition。")
    if cad_fixture and (args.abaqus is None or structured_options):
        parser.error("CAD 验收要求双后端，且不使用结构化多步选项。")
    if args.abaqus is None and structured_options:
        parser.error("结构化案例参数只适用于双后端验收。")
    if (
        args.structured_section_edge_offset is not None
        and args.structured_section_edge_refinement is None
    ):
        parser.error("--structured-section-edge-offset 要求 --structured-section-edge-refinement。")
    if args.structured_browser and args.structured_scope == "solve":
        parser.error("--structured-browser 要求 --structured-scope solve-and-recovery。")
    if args.calculix is None and any(storage_options):
        parser.error("S3 归档验收要求 --calculix。")
    if (
        args.calculix is not None
        and args.abaqus is None
        and not (args.source_bucket and args.target_bucket)
    ):
        parser.error("S3 归档验收要求 --source-bucket 和 --target-bucket。")
    try:
        if args.browser_auth:
            result = run_browser_auth_smoke(args.output_dir)
        elif args.calculix is None:
            result = run_smoke(args.output_dir)
        elif cad_fixture:
            result = run_cad_smoke(
                args.output_dir,
                args.calculix,
                args.abaqus,
                browser=args.cad_browser,
                partitioned=args.cad_partition,
                multistep=args.cad_multistep,
            )
        elif args.abaqus is not None:
            result = run_structured_smoke(
                args.output_dir,
                args.calculix,
                args.abaqus,
                seed_size=args.structured_seed_size
                if args.structured_seed_size is not None
                else _STRUCTURED_SEED_SIZE_MM,
                element_type=ElementType(args.structured_element_type or "C3D8R"),
                poisson_ratio=args.structured_poisson_ratio,
                root_refinement=(
                    StructuredRootRefinement(
                        size=args.structured_root_refinement[0],
                        depth=args.structured_root_refinement[1],
                    )
                    if args.structured_root_refinement is not None
                    else None
                ),
                section_divisions=(
                    StructuredSectionDivisions(
                        y=args.structured_section_divisions[0],
                        z=args.structured_section_divisions[1],
                    )
                    if args.structured_section_divisions is not None
                    else None
                ),
                section_edge_refinement=(
                    StructuredSectionEdgeRefinement(
                        y_layers=args.structured_section_edge_refinement[0],
                        z_layers=args.structured_section_edge_refinement[1],
                        y_offset=(args.structured_section_edge_offset or (0, 0))[0],
                        z_offset=(args.structured_section_edge_offset or (0, 0))[1],
                    )
                    if args.structured_section_edge_refinement is not None
                    else None
                ),
                end_at_unload=args.structured_end_at_unload,
                browser=args.structured_browser,
                scope=args.structured_scope or "solve-and-recovery",
                node_frame_limit=(
                    args.structured_node_frame_limit
                    if args.structured_node_frame_limit is not None
                    else DEFAULT_STATIC_NODE_FRAME_LIMIT
                ),
            )
        else:
            prefix = f"mechagent-studio-smoke/{secrets.token_hex(10)}"
            source, target = (
                StudioStorageSettings(
                    artifact_backend="s3",
                    artifact_s3_bucket=getattr(args, f"{role}_bucket"),
                    artifact_s3_endpoint_url=getattr(args, f"{role}_endpoint_url"),
                    artifact_s3_region=getattr(args, f"{role}_region"),
                    artifact_s3_prefix=f"{prefix}/{role}",
                )
                for role in ("source", "target")
            )
            result = run_archive_smoke(
                args.output_dir,
                args.calculix,
                source,
                target,
                storage_version=args.s3_provider_version,
            )
    except (OSError, RuntimeError, ValueError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
