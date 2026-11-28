"""从 Studio 作业库或传入的冷备份执行恢复演练，记录校验范围和用时。"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mechagent.evidence import atomic_json, public_value, sha256
from mechagent.runtime.artifacts import ArtifactStore, S3ArtifactStore, create_artifact_store
from mechagent.runtime.backup import (
    MANIFEST_NAME,
    _checked_path,
    artifact_references,
    backup_studio,
    restore_studio,
    verify_backup,
)
from mechagent.runtime.store import TERMINAL, JobStore

SCHEMA_VERSION = 1


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _database_snapshot(database: Path, *, immutable: bool = False) -> dict[str, Any]:
    """读取作业与产物引用；只对已经校验的离线副本禁用 WAL 访问。"""

    if database.is_symlink() or not database.is_file():
        raise FileNotFoundError(database)
    uri = database.as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
        if integrity != "ok":
            raise RuntimeError(f"数据库完整性检查失败: {integrity}")
        rows = connection.execute("SELECT job_id,status,result_hash FROM jobs").fetchall()
        references = artifact_references(connection)
        object_links = {
            ("result", str(job_id), ""): str(digest)
            for job_id, _, digest in rows
            if digest is not None
        }
        tables = {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "job_artifacts" in tables:
            object_links.update(
                (("artifact", str(job_id), str(path)), str(digest))
                for job_id, path, digest in connection.execute(
                    "SELECT job_id,path,digest FROM job_artifacts"
                )
            )
    statuses = {str(job_id): str(status) for job_id, status, _ in rows}
    status_counts: dict[str, int] = {}
    for status in statuses.values():
        status_counts[status] = status_counts.get(status, 0) + 1
    return {
        "integrity": integrity,
        "job_count": len(statuses),
        "job_ids": set(statuses),
        "job_statuses": statuses,
        "artifact_hashes": references,
        "artifact_links": object_links,
        "status_counts": status_counts,
        "active_job_count": sum(
            count for status, count in status_counts.items() if status not in TERMINAL
        ),
    }


def _tree_size(root: Path) -> int:
    """返回不跟随符号链接的目录文件字节数。"""

    total = 0
    for path in root.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        total += path.stat().st_size
    return total


def _ensure_absent(path: Path, label: str) -> None:
    if path.exists() or path.is_symlink():
        raise FileExistsError(f"{label} 已存在，演练不会覆盖已有数据：{path}")


def run_recovery_drill(
    database: Path | None,
    workspace: Path,
    *,
    rto_target_seconds: float,
    rpo_max_lost_jobs: int,
    backup: Path | None = None,
    expected_manifest_sha256: str | None = None,
    output: Path | None = None,
    source_artifact_store: ArtifactStore | S3ArtifactStore | None = None,
    target_artifact_store: ArtifactStore | S3ArtifactStore | None = None,
) -> dict[str, Any]:
    """从作业库或备份演练恢复，验证数据库、对象引用及结果载荷。

    传入备份时必须提供独立取得的清单摘要。此时数据保全以备份快照为基准，
    计时覆盖目标端校验和恢复，不含源端停机、备份及传输。
    """

    if not math.isfinite(rto_target_seconds) or rto_target_seconds < 0:
        raise ValueError("rto_target_seconds 必须是非负有限数。")
    if rpo_max_lost_jobs < 0:
        raise ValueError("rpo_max_lost_jobs 必须是非负整数。")
    if (database is None) == (backup is None):
        raise ValueError("演练须指定源数据库或传入备份之一。")
    workspace = _checked_path(workspace)
    report_path = _checked_path(output or workspace / "recovery-drill.json")
    restore_dir = workspace / "restore"
    if backup is not None:
        if not expected_manifest_sha256 or source_artifact_store is not None:
            raise ValueError("传入备份需要独立清单摘要，且不读取源对象存储。")
        backup_dir = _checked_path(backup)
        if backup_dir.is_relative_to(workspace) or workspace.is_relative_to(backup_dir):
            raise ValueError("传入备份与演练工作目录不得重叠。")
        source_database = backup_dir / "jobs.sqlite3"
    else:
        if expected_manifest_sha256 is not None or database is None:
            raise ValueError("独立清单摘要只用于传入备份。")
        source_database = _checked_path(database)
        backup_dir = workspace / "backup"
        _ensure_absent(backup_dir, "备份目录")
    if report_path.is_relative_to(backup_dir) or report_path.is_relative_to(restore_dir):
        raise ValueError("演练报告不得写入备份或恢复目录。")
    _ensure_absent(restore_dir, "恢复目录")
    _ensure_absent(report_path, "演练报告")

    started_at = _utc_now()
    started = time.perf_counter()
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "status": "failed",
        "started_at": started_at,
        "finished_at": None,
        "database": str(source_database),
        "measurement_scope": "restore_from_backup" if backup is not None else "backup_and_restore",
        "workspace": str(workspace),
        "targets": {
            "rto_seconds": rto_target_seconds,
            "rpo_max_lost_jobs": rpo_max_lost_jobs,
        },
        "checks": {},
    }
    try:
        report["backup"] = {"path": str(backup_dir)}
        if backup is not None:
            report["backup"]["expected_manifest_sha256"] = expected_manifest_sha256
            manifest_sha256 = _verify_backup_for_drill(
                backup_dir, expected_manifest_sha256, report["backup"]
            )
        source = _database_snapshot(source_database, immutable=backup is not None)
        report["source"] = {
            "integrity": source["integrity"],
            "job_count": source["job_count"],
            "status_counts": source["status_counts"],
        }
        if source["active_job_count"]:
            raise RuntimeError("源数据库包含未终态作业，必须停止调度器后再执行恢复演练。")
        if backup is not None:
            # 传入备份的校验已核对每条持久引用及其对象；无需访问源端存储。
            source_backend = "backup_snapshot"
            source_verification: dict[str, list[str]] = {"missing": [], "invalid": []}
        else:
            source_backend = _artifact_backend(source_artifact_store)
            source_store = source_artifact_store or ArtifactStore(
                source_database.parent / "objects"
            )
            source_verification = _verify_artifacts(source_store, source["artifact_hashes"])
        report["artifacts"] = {
            "source_backend": source_backend,
            "target_backend": _artifact_backend(target_artifact_store),
            "referenced_objects": len(source["artifact_hashes"]),
            "reference_count": len(source["artifact_links"]),
            "source_verified": source_verification,
        }
        if source_verification["missing"] or source_verification["invalid"]:
            raise RuntimeError("源对象存储包含缺失或摘要不一致的结果对象。")
        if backup is None:
            backup_started = time.perf_counter()
            backup_studio(source_database, backup_dir, artifact_store=source_artifact_store)
            report["backup"]["seconds"] = time.perf_counter() - backup_started
            manifest_sha256 = _verify_backup_for_drill(
                backup_dir, sha256(backup_dir / MANIFEST_NAME), report["backup"]
            )

        restore_started = time.perf_counter()
        restored_database = restore_studio(
            backup_dir,
            restore_dir,
            artifact_store=target_artifact_store,
            expected_manifest_sha256=manifest_sha256,
        )
        restore_seconds = time.perf_counter() - restore_started
        restored = _database_snapshot(restored_database)
        report["restore"] = {
            "path": str(restore_dir),
            "database": str(restored_database),
            "seconds": restore_seconds,
            "integrity": restored["integrity"],
            "job_count": restored["job_count"],
            "status_counts": restored["status_counts"],
        }

        target_store = target_artifact_store or ArtifactStore(restore_dir / "objects")
        target_verification = _verify_artifacts(target_store, source["artifact_hashes"])
        restored_store = JobStore(restored_database, artifact_store=target_store)
        payload_errors: list[str] = []
        for job_id in sorted(restored["job_ids"]):
            job = restored_store.get(job_id)
            if job is None or not job.get("result_hash"):
                continue
            try:
                restored_store.payload(job)
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                payload_errors.append(f"{job_id}:{type(exc).__name__}")
        report["artifacts"].update(
            {
                "target_verified": target_verification,
                "payload_errors": payload_errors,
            }
        )

        lost_job_ids = sorted(source["job_ids"] - restored["job_ids"])
        unexpected_job_ids = sorted(restored["job_ids"] - source["job_ids"])
        status_mismatches = sorted(
            job_id
            for job_id in source["job_ids"] & restored["job_ids"]
            if source["job_statuses"][job_id] != restored["job_statuses"][job_id]
        )
        report["restore"].update(
            unexpected_job_ids=unexpected_job_ids,
            status_mismatch_job_ids=status_mismatches,
        )
        restored_links = restored["artifact_links"]
        source_links = source["artifact_links"]
        report["artifacts"]["restored_reference_count"] = len(restored_links)
        rpo_lost_jobs = len(lost_job_ids)
        total_rto_seconds = time.perf_counter() - started
        report["rpo"] = {
            "lost_jobs": rpo_lost_jobs,
            "lost_job_ids": lost_job_ids,
        }
        report["rto"] = {"seconds": total_rto_seconds}
        report["checks"] = {
            "source_integrity": source["integrity"] == "ok",
            "backup_manifest": not report["backup"]["verification_errors"],
            "restored_integrity": restored["integrity"] == "ok",
            "job_ids_preserved": rpo_lost_jobs <= rpo_max_lost_jobs and not unexpected_job_ids,
            "job_states_preserved": not status_mismatches,
            "artifact_references_preserved": source_links == restored_links,
            "rto_within_target": total_rto_seconds <= rto_target_seconds,
        }
        if source["artifact_hashes"]:
            report["checks"]["artifact_objects_preserved"] = not (
                target_verification["missing"] or target_verification["invalid"] or payload_errors
            )
        report["status"] = "passed" if all(report["checks"].values()) else "failed"
    except Exception as exc:
        message = str(exc).strip()
        report["error"] = public_value(message or type(exc).__name__, sanitize_paths=True)
        report["rto"] = {"seconds": time.perf_counter() - started}
    report["finished_at"] = _utc_now()
    atomic_json(report_path, report)
    report["report"] = str(report_path)
    return report


def _verify_backup_for_drill(backup: Path, expected: str | None, record: dict[str, Any]) -> str:
    if expected is None:
        raise ValueError("缺少备份清单摘要。")
    errors = verify_backup(backup, expected_manifest_sha256=expected)
    record["verification_errors"] = errors
    if errors:
        raise RuntimeError("备份清单校验失败：" + "；".join(errors))
    record.update(bytes=_tree_size(backup), manifest_sha256=expected.lower())
    return expected


def _artifact_backend(
    store: ArtifactStore | S3ArtifactStore | None,
) -> str:
    if isinstance(store, S3ArtifactStore):
        return "s3"
    if isinstance(store, ArtifactStore):
        return "filesystem"
    return "database-local-default"


def _verify_artifacts(
    store: ArtifactStore | S3ArtifactStore,
    references: set[str],
) -> dict[str, list[str]]:
    missing: list[str] = []
    invalid: list[str] = []
    for digest in sorted(references):
        integrity = store.check_integrity(digest)
        if integrity == "missing":
            missing.append(digest)
        elif integrity == "invalid":
            invalid.append(digest)
    return {"missing": missing, "invalid": invalid}


def _artifact_store_from_args(
    args: argparse.Namespace, role: str
) -> ArtifactStore | S3ArtifactStore | None:
    backend = getattr(args, f"{role}_artifact_backend", None)
    if not backend:
        return None
    return create_artifact_store(
        backend,
        root=getattr(args, f"{role}_artifact_root", None),
        bucket=str(getattr(args, f"{role}_bucket", "")),
        prefix=str(getattr(args, f"{role}_prefix", "mechagent")),
        endpoint_url=str(getattr(args, f"{role}_endpoint_url", "")),
        region_name=str(getattr(args, f"{role}_region", "")),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--database", type=Path, help="停止调度器后的源作业库。")
    inputs.add_argument("--backup", type=Path, help="独立传入的冷备份目录。")
    parser.add_argument("--expected-manifest-sha256", help="源端独立记录的备份清单 SHA-256。")
    parser.add_argument(
        "--workspace",
        type=Path,
        required=True,
        help="独立演练目录；作业库模式在其中创建备份，两种模式均写入恢复和报告。",
    )
    parser.add_argument("--rto-target-seconds", type=float, required=True)
    parser.add_argument("--rpo-max-lost-jobs", type=int, required=True)
    parser.add_argument("--output", type=Path)
    for role in ("source", "target"):
        parser.add_argument(
            f"--{role}-artifact-backend",
            choices=("filesystem", "s3"),
            help=f"{role} 结果对象存储；省略时使用数据库目录内的对象。",
        )
        parser.add_argument(f"--{role}-artifact-root", type=Path)
        parser.add_argument(f"--{role}-bucket", default="")
        parser.add_argument(f"--{role}-prefix", default="mechagent")
        parser.add_argument(f"--{role}-endpoint-url", default="")
        parser.add_argument(f"--{role}-region", default="")
    args = parser.parse_args(argv)
    if (args.backup is None) != (args.expected_manifest_sha256 is None):
        parser.error("--backup 和 --expected-manifest-sha256 必须一起指定。")
    if args.backup is not None and (
        args.source_artifact_backend
        or args.source_artifact_root is not None
        or args.source_bucket
        or args.source_endpoint_url
        or args.source_region
        or args.source_prefix != "mechagent"
    ):
        parser.error("--backup 模式不使用源对象存储选项。")
    try:
        report = run_recovery_drill(
            args.database,
            args.workspace,
            rto_target_seconds=args.rto_target_seconds,
            rpo_max_lost_jobs=args.rpo_max_lost_jobs,
            backup=args.backup,
            expected_manifest_sha256=args.expected_manifest_sha256,
            output=args.output,
            source_artifact_store=_artifact_store_from_args(args, "source"),
            target_artifact_store=_artifact_store_from_args(args, "target"),
        )
    except (FileExistsError, FileNotFoundError, RuntimeError, ValueError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
