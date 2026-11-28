"""备份快照、文件传输和恢复发布的完整性契约。"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from scripts import backup_studio as backup_cli
from scripts import drill_studio_recovery
from scripts import restore_studio as restore_cli

from mechagent.evidence import sha256
from mechagent.runtime.artifacts import ArtifactStore
from mechagent.runtime.backup import backup_studio, restore_studio, verify_backup
from mechagent.runtime.store import JobStore


@pytest.fixture
def finished_job(tmp_path: Path) -> tuple[JobStore, str]:
    return _finish_job(tmp_path)


def _finish_job(tmp_path: Path, artifact_root: Path | None = None) -> tuple[JobStore, str]:
    store = JobStore(tmp_path / "source" / "jobs.sqlite3", artifact_root=artifact_root)
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    job = store.submit("备份验收", False, config, max_queued=1)
    claimed = store.claim(1)
    assert claimed is not None
    job_id = str(job["job_id"])
    assert store.register(job_id, claimed["token"], 1, 1.0)
    directory = store.directory(job_id)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "report.md").write_text("# 结果报告\n", encoding="utf-8")
    assert store.finish(job_id, claimed["token"], "succeeded", result={"ok": True})
    return store, job_id


def _rewrite_manifest(backup: Path, **updates: Any) -> None:
    path = backup / "backup-manifest.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload.update(updates)
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_backup_rejects_damaged_referenced_object_before_publication(
    finished_job: tuple[JobStore, str], tmp_path: Path, damage: str
) -> None:
    store, job_id = finished_job
    path = store.artifacts.path_for(store.get(job_id)["result_hash"])
    if damage == "missing":
        path.unlink()
    else:
        path.write_bytes(b"corrupt")
    destination = tmp_path / "backup"

    with pytest.raises(ValueError, match="对象"):
        backup_studio(store.database, destination)

    assert not destination.exists()
    assert not list(tmp_path.glob(".backup.*"))
    assert store.get(job_id)["status"] == "succeeded"


@pytest.mark.parametrize("operation", ["backup", "restore"])
def test_copy_damage_rejects_report_before_publication(
    finished_job: tuple[JobStore, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    store, job_id = finished_job
    source = store.database.parent
    if operation == "restore":
        source = backup_studio(store.database, tmp_path / "backup")
    copytree = shutil.copytree

    def damaged_copy(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
        result = copytree(src, dst, *args, **kwargs)
        if os.path.samefile(src, source / "jobs"):
            (Path(dst) / job_id / "report.md").write_bytes(b"damaged during transfer")
        return result

    monkeypatch.setattr(shutil, "copytree", damaged_copy)
    destination = tmp_path / "target"
    with pytest.raises(ValueError, match="摘要"):
        if operation == "backup":
            backup_studio(store.database, destination)
        else:
            restore_studio(source, destination)
    assert not destination.exists()
    assert not list(tmp_path.glob(".mechagent-*"))
    assert (source / "jobs" / job_id / "report.md").read_text(encoding="utf-8") == "# 结果报告\n"


@pytest.mark.skipif(os.name != "nt", reason="检查 Windows 文件复制的路径长度限制。")
def test_backup_and_restore_accept_job_paths_near_windows_limit(
    finished_job: tuple[JobStore, str], tmp_path: Path
) -> None:
    store, job_id = finished_job
    backup = tmp_path / "backup"
    restored = tmp_path / "restore"
    directory = Path("jobs") / job_id / "runs" / "case" / "TASK_1"
    # 正式路径低于传统 Win32 上限，暂存目录名会让同一文件超过该长度。
    padding = 254 - len(str(restored / directory / "mesh.inp"))
    assert 0 < padding < 240
    relative = directory / ("mesh" + "x" * padding + ".inp")
    job_file = store.database.parent / relative
    job_file.parent.mkdir(parents=True)
    job_file.write_bytes(b"solver mesh evidence")

    backup_studio(store.database, backup)
    assert verify_backup(backup) == []
    assert restore_studio(backup, restored) == restored / "jobs.sqlite3"
    assert (restored / relative).read_bytes() == job_file.read_bytes()


@pytest.mark.parametrize("payload", [[], None, True, 7, "text"])
def test_manifest_non_object_returns_validation_errors(
    finished_job: tuple[JobStore, str], tmp_path: Path, payload: Any
) -> None:
    store, _ = finished_job
    backup = backup_studio(store.database, tmp_path / "backup")
    (backup / "backup-manifest.json").write_text(json.dumps(payload), encoding="utf-8")
    assert verify_backup(backup)


@pytest.mark.parametrize("version", [True, 1.0, "1", 99])
def test_manifest_version_is_an_explicit_supported_integer(
    finished_job: tuple[JobStore, str], tmp_path: Path, version: Any
) -> None:
    store, _ = finished_job
    backup = backup_studio(store.database, tmp_path / "backup")
    _rewrite_manifest(backup, schema_version=version)
    assert verify_backup(backup)


def test_manifest_rejects_unlisted_nested_manifest(
    finished_job: tuple[JobStore, str], tmp_path: Path
) -> None:
    store, job_id = finished_job
    backup = backup_studio(store.database, tmp_path / "backup")
    (backup / "jobs" / job_id / "backup-manifest.json").write_bytes(b"unlisted")
    assert any("未登记" in error for error in verify_backup(backup))


def test_manifest_rejects_files_outside_restore_layout(
    finished_job: tuple[JobStore, str], tmp_path: Path
) -> None:
    store, _ = finished_job
    backup = backup_studio(store.database, tmp_path / "backup")
    extra = backup / "unexpected.bin"
    extra.write_bytes(b"must not be silently discarded")
    payload = json.loads((backup / "backup-manifest.json").read_text(encoding="utf-8"))
    payload["files"][extra.name] = sha256(extra)
    _rewrite_manifest(backup, files=payload["files"])
    assert verify_backup(backup)
    with pytest.raises(ValueError):
        restore_studio(backup, tmp_path / "restore")


@pytest.mark.parametrize("count", [0, True, "2", -1])
def test_manifest_checks_object_reference_count(
    finished_job: tuple[JobStore, str], tmp_path: Path, count: Any
) -> None:
    store, _ = finished_job
    backup = backup_studio(store.database, tmp_path / "backup")
    _rewrite_manifest(backup, artifact_references=count)
    assert verify_backup(backup)


@pytest.mark.parametrize("status", ["queued", "running", "unrecognized"])
def test_restore_rejects_nonterminal_snapshot(
    finished_job: tuple[JobStore, str], tmp_path: Path, status: str
) -> None:
    store, job_id = finished_job
    backup = backup_studio(store.database, tmp_path / "backup")
    database = backup / "jobs.sqlite3"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("UPDATE jobs SET status=? WHERE job_id=?", (status, job_id))
        connection.commit()
    payload = json.loads((backup / "backup-manifest.json").read_text(encoding="utf-8"))
    payload["files"][database.name] = sha256(database)
    _rewrite_manifest(backup, files=payload["files"])
    with pytest.raises(ValueError, match="终态"):
        restore_studio(backup, tmp_path / "restore")
    assert not (tmp_path / "restore").exists()


def test_backup_rejects_future_database_schema(
    finished_job: tuple[JobStore, str], tmp_path: Path
) -> None:
    store, _ = finished_job
    with closing(sqlite3.connect(store.database)) as connection:
        connection.execute("PRAGMA user_version=99")
    with pytest.raises(ValueError, match="数据库版本"):
        backup_studio(store.database, tmp_path / "backup")


def test_backup_target_cannot_be_inside_source_jobs(finished_job: tuple[JobStore, str]) -> None:
    store, _ = finished_job
    destination = store.database.parent / "jobs" / "nested" / "backup"
    with pytest.raises(ValueError, match="重叠"):
        backup_studio(store.database, destination)
    assert not destination.parent.exists()


def test_restore_target_cannot_be_inside_backup(
    finished_job: tuple[JobStore, str], tmp_path: Path
) -> None:
    store, _ = finished_job
    backup = backup_studio(store.database, tmp_path / "backup")
    with pytest.raises(ValueError, match="重叠"):
        restore_studio(backup, backup / "restore")
    assert verify_backup(backup) == []


def test_restore_preserves_destination_created_during_copy(
    finished_job: tuple[JobStore, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ = finished_job
    backup = backup_studio(store.database, tmp_path / "backup")
    destination = tmp_path / "restore"
    copytree = shutil.copytree

    def competing_copy(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
        result = copytree(src, dst, *args, **kwargs)
        if os.path.samefile(src, backup / "jobs"):
            destination.mkdir()
            (destination / "keep.txt").write_bytes(b"keep")
        return result

    monkeypatch.setattr(shutil, "copytree", competing_copy)
    with pytest.raises(FileExistsError):
        restore_studio(backup, destination)
    assert (destination / "keep.txt").read_bytes() == b"keep"
    assert not (destination / "jobs.sqlite3").exists()
    assert not list(tmp_path.glob(".restore.*"))


def test_recovery_drill_counts_report_and_result_objects(
    finished_job: tuple[JobStore, str], tmp_path: Path
) -> None:
    store, _ = finished_job
    target = ArtifactStore(tmp_path / "target-objects")
    report = drill_studio_recovery.run_recovery_drill(
        store.database,
        tmp_path / "drill",
        rto_target_seconds=30,
        rpo_max_lost_jobs=0,
        target_artifact_store=target,
    )
    assert report["status"] == "passed"
    assert report["artifacts"]["referenced_objects"] == 2
    assert report["checks"]["artifact_objects_preserved"] is True


def test_recovery_drill_from_transferred_bundle_without_origin(
    tmp_path: Path, finished_job: tuple[JobStore, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, job_id = finished_job
    source_payload = store.payload(store.get(job_id))
    exported = backup_studio(store.database, tmp_path / "export" / "backup")
    digest = sha256(exported / "backup-manifest.json")
    received = tmp_path / "received" / "bundle"
    shutil.copytree(exported, received)
    before = {p.relative_to(received): sha256(p) for p in received.rglob("*") if p.is_file()}

    def unexpected_backup(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("目标端不得访问源库创建备份。")

    monkeypatch.setattr(drill_studio_recovery, "backup_studio", unexpected_backup)
    workspace = tmp_path / "target"
    object_root = tmp_path / "target-objects"
    code = drill_studio_recovery.main(
        [
            "--backup",
            str(received),
            "--expected-manifest-sha256",
            digest,
            "--workspace",
            str(workspace),
            "--rto-target-seconds",
            "30",
            "--rpo-max-lost-jobs",
            "0",
            "--target-artifact-backend",
            "filesystem",
            "--target-artifact-root",
            str(object_root),
        ]
    )

    assert code == 0
    report = json.loads((workspace / "recovery-drill.json").read_text(encoding="utf-8"))
    assert report["measurement_scope"] == "restore_from_backup"
    assert report["backup"]["manifest_sha256"] == digest
    assert report["rpo"]["lost_jobs"] == 0
    assert report["artifacts"]["source_backend"] == "backup_snapshot"
    assert report["artifacts"]["reference_count"] == 3
    assert report["artifacts"]["payload_errors"] == []
    assert not (workspace / "backup").exists()
    restored = JobStore(workspace / "restore" / "jobs.sqlite3", artifact_root=object_root)
    job = restored.get(job_id)
    assert restored.payload(job) == source_payload
    artifact = next(
        record for record in restored.list_artifacts(job_id) if record["path"] == "report.md"
    )
    assert (
        ArtifactStore(object_root).path_for(artifact["sha256"]).read_text(encoding="utf-8")
        == "# 结果报告\n"
    )
    assert {
        p.relative_to(received): sha256(p) for p in received.rglob("*") if p.is_file()
    } == before


@pytest.mark.parametrize("damage", ["manifest_digest", "job_file"])
def test_recovery_drill_rejects_invalid_transfer_with_evidence(
    tmp_path: Path, finished_job: tuple[JobStore, str], damage: str
) -> None:
    store, job_id = finished_job
    received = backup_studio(store.database, tmp_path / "received")
    digest = sha256(received / "backup-manifest.json")
    if damage == "manifest_digest":
        (received / "backup-manifest.json").write_bytes(
            (received / "backup-manifest.json").read_bytes() + b"\n"
        )
    else:
        (received / "jobs" / job_id / "report.md").write_bytes(b"incorrect report")
    workspace = tmp_path / "target"
    report = drill_studio_recovery.run_recovery_drill(
        None,
        workspace,
        backup=received,
        expected_manifest_sha256=digest,
        rto_target_seconds=30,
        rpo_max_lost_jobs=0,
    )
    assert report["status"] == "failed"
    assert report["backup"]["verification_errors"]
    assert not (workspace / "restore").exists()
    assert Path(report["report"]).is_file()


def test_recovery_drill_cannot_write_its_report_into_received_backup(
    tmp_path: Path, finished_job: tuple[JobStore, str]
) -> None:
    store, _ = finished_job
    received = backup_studio(store.database, tmp_path / "received")
    digest = sha256(received / "backup-manifest.json")
    workspace = tmp_path / "target"
    with pytest.raises(ValueError, match="演练报告不得写入备份"):
        drill_studio_recovery.run_recovery_drill(
            None,
            workspace,
            backup=received,
            expected_manifest_sha256=digest,
            output=received / "recovery-report.json",
            rto_target_seconds=30,
            rpo_max_lost_jobs=0,
        )
    assert not workspace.exists()
    assert verify_backup(received, expected_manifest_sha256=digest) == []


def test_backup_includes_committed_wal_without_checkpointing_source(
    finished_job: tuple[JobStore, str], tmp_path: Path
) -> None:
    store, job_id = finished_job
    with closing(sqlite3.connect(store.database)) as connection:
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("UPDATE jobs SET request='committed in WAL' WHERE job_id=?", (job_id,))
        connection.commit()
        wal = Path(str(store.database) + "-wal")
        before = (sha256(store.database), sha256(wal))
        backup = backup_studio(store.database, tmp_path / "backup")
        assert before == (sha256(store.database), sha256(wal))
    restored = JobStore(restore_studio(backup, tmp_path / "restore"))
    assert restored.get(job_id)["request"] == "committed in WAL"
    assert not list(backup.glob("*.sqlite3-*"))


def test_backup_accepts_schema_before_artifact_index(
    finished_job: tuple[JobStore, str], tmp_path: Path
) -> None:
    store, job_id = finished_job
    with closing(sqlite3.connect(store.database)) as connection:
        connection.execute("DROP TABLE job_artifacts")
        connection.execute("DELETE FROM schema_migrations WHERE version > 8")
        connection.execute("PRAGMA user_version=8")
        connection.commit()
    backup = backup_studio(store.database, tmp_path / "backup")
    assert verify_backup(backup) == []
    restored = JobStore(restore_studio(backup, tmp_path / "restore"))
    assert restored.payload(restored.get(job_id))["result"] == {"ok": True}


def test_local_backup_keeps_only_referenced_objects(
    finished_job: tuple[JobStore, str], tmp_path: Path
) -> None:
    store, _ = finished_job
    orphan = store.artifacts.put_bytes(b"unreferenced upload")
    backup = backup_studio(store.database, tmp_path / "backup")
    manifest = json.loads((backup / "backup-manifest.json").read_text(encoding="utf-8"))
    assert not (backup / "objects" / orphan[:2] / orphan[2:]).exists()
    assert store.artifacts.verify(orphan)
    assert len([p for p in manifest["files"] if p.startswith("objects/")]) == 2
    assert verify_backup(backup) == []


@pytest.mark.parametrize("reference", ["result", "artifact"])
def test_backup_check_blocks_inconsistent_object_size_metadata(
    finished_job: tuple[JobStore, str], tmp_path: Path, reference: str
) -> None:
    store, job_id = finished_job
    # 内容仍匹配摘要；独立的索引大小也必须与实际对象一致。
    backup = backup_studio(store.database, tmp_path / "backup")
    with closing(sqlite3.connect(backup / "jobs.sqlite3")) as connection:
        if reference == "result":
            connection.execute(
                "UPDATE jobs SET result_bytes=result_bytes+1 WHERE job_id=?", (job_id,)
            )
        else:
            connection.execute(
                "UPDATE job_artifacts SET size=size+1 WHERE job_id=? AND path='report.md'",
                (job_id,),
            )
        connection.commit()
    manifest = json.loads((backup / "backup-manifest.json").read_text(encoding="utf-8"))
    manifest["files"]["jobs.sqlite3"] = sha256(backup / "jobs.sqlite3")
    _rewrite_manifest(backup, files=manifest["files"])

    assert any("大小" in error for error in verify_backup(backup))
    with pytest.raises(ValueError, match="大小"):
        restore_studio(backup, tmp_path / "restore")
    assert not (tmp_path / "restore").exists()


def test_backup_does_not_capture_an_upload_before_job_registration(
    finished_job: tuple[JobStore, str], tmp_path: Path
) -> None:
    store, _ = finished_job
    digest = store.artifacts.put_bytes(b"pending CAD input")
    with store.transaction() as connection:
        connection.execute(
            "INSERT INTO input_uploads(upload_id,digest,expires_at) VALUES (?,?,?)",
            ("pending", digest, time.time() + 300),
        )
    with pytest.raises(RuntimeError, match="上传"):
        backup_studio(store.database, tmp_path / "backup")
    assert not (tmp_path / "backup").exists()
    assert store.artifacts.verify(digest)


def test_restore_binds_to_separately_known_manifest_bytes(
    finished_job: tuple[JobStore, str], tmp_path: Path
) -> None:
    store, _ = finished_job
    backup = backup_studio(store.database, tmp_path / "backup")
    manifest = backup / "backup-manifest.json"
    expected = sha256(manifest).upper()
    assert verify_backup(backup, expected_manifest_sha256=expected) == []
    _rewrite_manifest(backup, artifact_backend="s3")
    assert verify_backup(backup) == []
    assert any(
        "清单摘要" in error for error in verify_backup(backup, expected_manifest_sha256=expected)
    )
    with pytest.raises(ValueError, match="清单摘要"):
        restore_studio(backup, tmp_path / "restore", expected_manifest_sha256=expected)
    assert not (tmp_path / "restore").exists()


def test_cli_uses_configured_object_roots_and_checks_source_manifest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source_root = tmp_path / "source-objects"
    store, job_id = _finish_job(tmp_path, artifact_root=source_root)
    expected_result = store.payload(store.get(job_id))["result"]
    (store.directory(job_id) / "report.md").unlink()
    backup = tmp_path / "backup"
    assert (
        backup_cli.main(
            [
                "create",
                "--database",
                str(store.database),
                "--destination",
                str(backup),
                "--artifact-root",
                str(source_root),
            ]
        )
        == 0
    )
    capsys.readouterr()

    backup_args = ["--backup", str(backup), "--expected-manifest-sha256"]
    expected = sha256(backup / "backup-manifest.json")
    assert backup_cli.main(["verify", *backup_args, expected]) == 0
    assert backup_cli.main(["verify", *backup_args, "0" * 64]) == 1
    assert "清单摘要" in capsys.readouterr().out

    destination = tmp_path / "restore"
    target_root = tmp_path / "target-objects"
    target_args = ["--destination", str(destination), "--artifact-root", str(target_root)]
    assert restore_cli.main([*backup_args, "0" * 64, *target_args]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "failed"
    assert not destination.exists()
    assert not target_root.exists()

    assert restore_cli.main([*backup_args, expected, *target_args]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "restored" and report["jobs"] == 1
    assert not (destination / "objects").exists()
    restored = JobStore(Path(report["database"]), artifact_root=target_root)
    assert restored.payload(restored.get(job_id))["result"] == expected_result
    assert (
        restored.materialize_artifact(job_id, "report.md").read_text(encoding="utf-8")
        == "# 结果报告\n"
    )


def test_restore_accepts_v1_backup_with_manifested_unreferenced_objects(
    finished_job: tuple[JobStore, str], tmp_path: Path
) -> None:
    store, job_id = finished_job
    backup = backup_studio(store.database, tmp_path / "backup")
    manifest = json.loads((backup / "backup-manifest.json").read_text(encoding="utf-8"))
    orphan = store.artifacts.put_bytes(b"unreferenced archived content")
    relative = f"objects/{orphan[:2]}/{orphan[2:]}"
    store.artifacts.get_file(orphan, backup / relative)
    manifest["files"][relative] = orphan
    _rewrite_manifest(backup, files=manifest["files"])

    assert verify_backup(backup) == []
    restored = JobStore(restore_studio(backup, tmp_path / "restored"))
    assert restored.artifacts.verify(orphan)
    assert restored.payload(restored.get(job_id))["result"] == {"ok": True}


def test_backup_rejects_job_file_inconsistent_with_object_index(
    finished_job: tuple[JobStore, str], tmp_path: Path
) -> None:
    store, job_id = finished_job
    (store.directory(job_id) / "report.md").write_bytes(b"changed after indexing")
    with pytest.raises(ValueError, match="对象引用摘要"):
        backup_studio(store.database, tmp_path / "backup")
    assert not (tmp_path / "backup").exists()


def test_backup_restores_artifacts_with_missing_local_cache(
    finished_job: tuple[JobStore, str], tmp_path: Path
) -> None:
    store, job_id = finished_job
    (store.directory(job_id) / "report.md").unlink()
    backup = backup_studio(store.database, tmp_path / "backup")
    restored = JobStore(restore_studio(backup, tmp_path / "restore"))
    report = restored.materialize_artifact(job_id, "report.md")
    assert report.read_text(encoding="utf-8") == "# 结果报告\n"


@pytest.mark.parametrize(
    "relative",
    [
        "../outside",
        "/outside",
        "C:/outside",
        "jobs/../outside",
        "jobs/./report",
        "jobs//report",
        "jobs\\report",
        "jobs/report:stream",
        "jobs/report. ",
    ],
)
def test_manifest_rejects_noncanonical_paths(
    finished_job: tuple[JobStore, str], tmp_path: Path, relative: str
) -> None:
    store, _ = finished_job
    backup = backup_studio(store.database, tmp_path / "backup")
    payload = json.loads((backup / "backup-manifest.json").read_text(encoding="utf-8"))
    payload["files"][relative] = "a" * 64
    _rewrite_manifest(backup, files=payload["files"])
    assert any("非法备份路径" in error for error in verify_backup(backup))


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("jobs/case/Report.md", "jobs/case/report.md"),
        ("jobs/case/Run/mesh.msh", "jobs/case/run/report.md"),
        ("jobs/case/café/mesh.msh", "jobs/case/cafe\u0301/report.md"),
    ],
)
def test_manifest_rejects_portable_path_collisions(
    finished_job: tuple[JobStore, str], tmp_path: Path, first: str, second: str
) -> None:
    store, _ = finished_job
    backup = backup_studio(store.database, tmp_path / "backup")
    payload = json.loads((backup / "backup-manifest.json").read_text(encoding="utf-8"))
    payload["files"].update({first: "a" * 64, second: "b" * 64})
    _rewrite_manifest(backup, files=payload["files"])
    assert any("文件系统可能冲突" in error for error in verify_backup(backup))
    with pytest.raises(ValueError, match="文件系统可能冲突"):
        restore_studio(backup, tmp_path / "restored")
    assert not (tmp_path / "restored").exists()


def test_restore_keeps_original_manifest_expectations_during_transfer(
    finished_job: tuple[JobStore, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, job_id = finished_job
    backup = backup_studio(store.database, tmp_path / "backup")
    copytree = shutil.copytree

    def mutate_copy(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
        result = copytree(src, dst, *args, **kwargs)
        if os.path.samefile(src, backup / "jobs"):
            report = Path(dst) / job_id / "report.md"
            report.write_bytes(b"changed during transfer")
            payload = json.loads((backup / "backup-manifest.json").read_text(encoding="utf-8"))
            payload["files"][f"jobs/{job_id}/report.md"] = sha256(report)
            _rewrite_manifest(backup, files=payload["files"])
        return result

    monkeypatch.setattr(shutil, "copytree", mutate_copy)
    with pytest.raises(ValueError, match="摘要"):
        restore_studio(backup, tmp_path / "restore")
    assert not (tmp_path / "restore").exists()


def test_backup_rejects_download_bytes_that_do_not_match_reference(
    finished_job: tuple[JobStore, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ = finished_job

    def corrupt_download(_digest: str, destination: Path) -> Path:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"invalid object download")
        return destination

    monkeypatch.setattr(store.artifacts, "get_file", corrupt_download)
    with pytest.raises(ValueError, match="摘要"):
        backup_studio(store.database, tmp_path / "backup", artifact_store=store.artifacts)
    assert not (tmp_path / "backup").exists()


@pytest.mark.parametrize("operation", ["backup", "restore"])
def test_publication_preserves_empty_destination_created_during_copy(
    finished_job: tuple[JobStore, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    store, _ = finished_job
    source = store.database.parent
    if operation == "restore":
        source = backup_studio(store.database, tmp_path / "backup")
    destination = tmp_path / "target"
    copytree = shutil.copytree

    def competing_copy(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
        result = copytree(src, dst, *args, **kwargs)
        if os.path.samefile(src, source / "jobs"):
            destination.mkdir()
        return result

    monkeypatch.setattr(shutil, "copytree", competing_copy)
    with pytest.raises(FileExistsError):
        if operation == "backup":
            backup_studio(store.database, destination)
        else:
            restore_studio(source, destination)
    assert destination.is_dir()
    assert list(destination.iterdir()) == []
    assert not list(tmp_path.glob(".mechagent-*"))


@pytest.mark.parametrize("location", ["jobs", "backup-root", "destination-parent", "nested"])
def test_directory_links_are_rejected_without_touching_link_target(
    finished_job: tuple[JobStore, str], tmp_path: Path, location: str
) -> None:
    store, job_id = finished_job
    backup = backup_studio(store.database, tmp_path / "backup")
    target = tmp_path / "linked-data"
    target.mkdir()
    marker = target / "keep.txt"
    marker.write_bytes(b"keep")
    link = tmp_path / "link"
    if location == "jobs":
        target = store.database.parent / "job-files"
        (store.database.parent / "jobs").rename(target)
        link = store.database.parent / "jobs"
    elif location == "backup-root":
        target = backup
    elif location == "nested":
        link = backup / "jobs" / job_id / "linked"
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            check=True,
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    else:
        link.symlink_to(target, target_is_directory=True)
    try:
        if location == "jobs":
            with pytest.raises(ValueError, match="链接|重解析点"):
                backup_studio(store.database, tmp_path / "blocked-backup")
        elif location == "destination-parent":
            with pytest.raises(ValueError, match="链接|重解析点"):
                restore_studio(backup, link / "restore")
            assert not (target / "restore").exists()
        else:
            errors = verify_backup(link if location == "backup-root" else backup)
            assert any("链接" in error or "重解析点" in error for error in errors)
        assert marker.read_bytes() == b"keep"
    finally:
        if os.name == "nt":
            link.rmdir()
        else:
            link.unlink()


@pytest.mark.parametrize("location", ["database", "manifest", "dangling-destination"])
def test_file_symlinks_are_rejected_before_resolving(
    finished_job: tuple[JobStore, str], tmp_path: Path, location: str
) -> None:
    store, _ = finished_job
    backup = backup_studio(store.database, tmp_path / "backup")
    link = tmp_path / "link"
    target = store.database
    if location == "manifest":
        link = backup / "backup-manifest.json"
        target = backup / "original-manifest.json"
        link.rename(target)
    elif location == "dangling-destination":
        target = tmp_path / "absent"
    try:
        link.symlink_to(target)
    except OSError as exc:
        if os.name == "nt" and exc.winerror == 1314:
            pytest.skip("Windows 未授权创建文件符号链接；目录 junction 单独测试。")
        raise
    try:
        if location == "manifest":
            assert any("链接" in error for error in verify_backup(backup))
        else:
            with pytest.raises(ValueError, match="链接"):
                if location == "database":
                    backup_studio(link, tmp_path / "blocked-backup")
                else:
                    restore_studio(backup, link)
            if location == "dangling-destination":
                assert not target.exists()
    finally:
        link.unlink()


def test_recovery_cli_uses_default_local_object_stores(
    finished_job: tuple[JobStore, str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store, _ = finished_job
    assert (
        drill_studio_recovery.main(
            [
                "--database",
                str(store.database),
                "--workspace",
                str(tmp_path / "cli-drill"),
                "--rto-target-seconds",
                "30",
                "--rpo-max-lost-jobs",
                "0",
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "passed"
    assert report["artifacts"]["referenced_objects"] == 2
    assert report["artifacts"]["target_backend"] == "database-local-default"
