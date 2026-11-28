"""Studio 对象回收的数据库、对象路径及失败边界。"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from scripts import prune_artifacts

from mechagent.runtime.artifacts import ArtifactStore, ArtifactTransferError, S3ArtifactStore
from mechagent.runtime.store import JobStore, prune_studio_artifacts


def _old_file(path: Path) -> None:
    old = time.time() - 5 * 86400
    os.utime(path, (old, old))


def _finish_job(store: JobStore, tmp_path: Path) -> str:
    config = tmp_path / "studio.yaml"
    config.write_text("{}", encoding="utf-8")
    job = store.submit("retained", False, config, max_queued=1)
    claimed = store.claim(1)
    assert claimed is not None
    assert store.register(job["job_id"], claimed["token"], 1, 1.0)
    assert store.finish(job["job_id"], claimed["token"], "succeeded", result={"ok": True})
    return str(store.get(job["job_id"])["result_hash"])


def test_apply_does_not_initialize_a_missing_job_database(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    objects = ArtifactStore(tmp_path / "storage")
    artifact = objects.path_for(objects.put_bytes(b"retain"))
    _old_file(artifact)
    database = tmp_path / "missing" / "jobs.sqlite3"

    rc = prune_artifacts.main(
        [
            "--database",
            str(database),
            "--artifact-root",
            str(objects.root),
            "--older-than-days",
            "1",
            "--apply",
        ]
    )

    assert rc == 1
    assert json.loads(capsys.readouterr().out)["status"] == "failed"
    assert not database.parent.exists()
    assert artifact.read_bytes() == b"retain"


@pytest.mark.parametrize("apply", [False, True])
def test_retention_does_not_migrate_the_database(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], apply: bool
) -> None:
    store = JobStore(tmp_path / "jobs.sqlite3")
    artifact = store.artifacts.path_for(store.artifacts.put_bytes(b"retain"))
    _old_file(artifact)
    with store.connect() as connection:
        connection.execute("PRAGMA user_version=10")
    before = store.database.read_bytes()
    args = ["--database", str(store.database), "--older-than-days", "1"]
    if apply:
        args.append("--apply")

    assert prune_artifacts.main(args) == 1
    assert "数据库版本" in json.loads(capsys.readouterr().out)["error"]
    assert store.database.read_bytes() == before
    assert artifact.is_file()


def test_config_pairs_the_queue_with_its_custom_storage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    objects = ArtifactStore(tmp_path / "custom")
    store = JobStore(tmp_path / "data" / "jobs.sqlite3", artifact_store=objects)
    protected = _finish_job(store, tmp_path)
    digest = objects.put_bytes(b"old unreferenced")
    candidate = objects.path_for(digest)
    _old_file(candidate)
    config = tmp_path / "studio.json"
    config.write_text(
        json.dumps(
            {
                "studio": {
                    "database": str(store.database),
                    "artifact_root": str(objects.root),
                }
            }
        ),
        encoding="utf-8",
    )
    args = ["--config", str(config), "--older-than-days", "1"]
    database_before = store.database.read_bytes()

    assert prune_artifacts.main(args) == 0
    assert json.loads(capsys.readouterr().out)["candidates"] == [digest]
    assert candidate.is_file()
    assert store.database.read_bytes() == database_before
    assert not (store.database.parent / "objects").exists()
    assert prune_artifacts.main([*args, "--apply"]) == 0
    assert json.loads(capsys.readouterr().out)["candidates"] == [digest]
    assert not candidate.exists()
    assert objects.verify(protected)


def test_apply_rejects_an_empty_database_even_when_storage_has_objects(tmp_path: Path) -> None:
    empty = JobStore(tmp_path / "jobs.sqlite3")
    live = JobStore(tmp_path / "live" / "jobs.sqlite3")
    digest = _finish_job(live, tmp_path)
    protected = live.artifacts.path_for(digest)
    _old_file(protected)
    before = empty.database.read_bytes()

    with pytest.raises(RuntimeError, match="没有已登记的对象引用"):
        prune_studio_artifacts(
            empty.database, live.artifacts, older_than=time.time() - 86400, apply=True
        )

    assert live.artifacts.verify(digest)
    assert empty.database.read_bytes() == before


def test_retention_rejects_unrecognized_job_status(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "jobs.sqlite3")
    config = tmp_path / "studio.yaml"
    config.write_text("{}", encoding="utf-8")
    job = store.submit("protected", False, config, max_queued=1)
    with closing(sqlite3.connect(store.database)) as connection:
        connection.execute("UPDATE jobs SET status='reconciling' WHERE job_id=?", (job["job_id"],))
        connection.commit()
    digest = store.artifacts.put_bytes(b"keep while state is unknown")
    artifact = store.artifacts.path_for(digest)
    _old_file(artifact)

    with pytest.raises(RuntimeError, match="未终态"):
        store.prune_artifacts(older_than=time.time() - 86400, apply=True)
    assert artifact.is_file()


def test_apply_with_unrelated_storage_refuses_missing_job_outputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = JobStore(tmp_path / "jobs.sqlite3")
    _finish_job(store, tmp_path)
    unrelated = ArtifactStore(tmp_path / "unrelated")
    orphan = unrelated.path_for(unrelated.put_bytes(b"different deployment"))
    _old_file(orphan)

    assert (
        prune_artifacts.main(
            [
                "--database",
                str(store.database),
                "--artifact-root",
                str(unrelated.root),
                "--older-than-days",
                "1",
                "--apply",
            ]
        )
        == 1
    )
    assert "缺少" in json.loads(capsys.readouterr().out)["error"]
    assert orphan.read_bytes() == b"different deployment"


def test_apply_keeps_valid_input_upload_leases(tmp_path: Path) -> None:
    storage = ArtifactStore(tmp_path / "storage")
    store = JobStore(tmp_path / "jobs.sqlite3", artifact_store=storage)
    _finish_job(store, tmp_path)
    active = storage.put_bytes(b"valid upload")
    expired = storage.put_bytes(b"expired upload")
    for digest in (active, expired):
        _old_file(storage.path_for(digest))
    now = time.time()
    with store.transaction() as connection:
        connection.executemany(
            "INSERT INTO input_uploads VALUES (?, ?, ?)",
            [
                ("active", active, now + 60),
                ("expired", expired, now - 60),
                ("not-written", "0" * 64, now + 60),
            ],
        )

    assert store.prune_artifacts(older_than=now - 86400, apply=True) == [expired]
    assert storage.verify(active)
    assert not storage.path_for(expired).exists()


def test_application_holds_the_write_lock_through_inventory_scan(tmp_path: Path) -> None:
    entered, resume = Event(), Event()

    class DelayedStorage(ArtifactStore):
        def prune_unreferenced(
            self,
            referenced: set[str],
            *,
            older_than: float,
            apply: bool = False,
            required_references: set[str] | None = None,
        ) -> list[str]:
            entered.set()
            assert resume.wait(5)
            return super().prune_unreferenced(
                referenced,
                older_than=older_than,
                apply=apply,
                required_references=required_references,
            )

    store = JobStore(tmp_path / "jobs.sqlite3", artifact_store=DelayedStorage(tmp_path / "objects"))
    _finish_job(store, tmp_path)
    with ThreadPoolExecutor(max_workers=1) as pool:
        cleanup = pool.submit(store.prune_artifacts, older_than=time.time() - 86400, apply=True)
        try:
            assert entered.wait(5)
            with (
                closing(sqlite3.connect(store.database, timeout=0.1)) as connection,
                pytest.raises(sqlite3.OperationalError, match="locked"),
            ):
                connection.execute("BEGIN IMMEDIATE")
        finally:
            resume.set()
        assert cleanup.result(timeout=5) == []


def test_filesystem_retention_uses_the_canonical_digest_shard(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "storage")
    digest = store.put_bytes(b"eligible")
    _old_file(store.path_for(digest))
    unrelated = store.objects / "a" / ("b" * 63)
    unrelated.parent.mkdir()
    unrelated.write_bytes(b"not a canonical object path")
    _old_file(unrelated)

    assert store.prune_unreferenced(set(), older_than=time.time() - 86400, apply=True) == [digest]
    assert not store.path_for(digest).exists()
    assert unrelated.is_file()


class ListingS3:
    """按令牌返回对象页，记录已经完成的删除。"""

    def __init__(self, pages: dict[str | None, dict[str, Any] | Exception]) -> None:
        self.pages = pages
        self.deleted: list[str] = []
        self.seen: set[str] = set()
        self.fail_on: str | None = None

    def list_objects_v2(
        self, *, Bucket: str, Prefix: str, ContinuationToken: str | None = None
    ) -> dict[str, Any]:
        assert Bucket == "test-bucket" and Prefix == "jobs/objects/"
        if ContinuationToken is not None:
            if ContinuationToken in self.seen:
                raise OSError("repeated list request")
            self.seen.add(ContinuationToken)
        response = self.pages[ContinuationToken]
        if isinstance(response, Exception):
            raise response
        return response

    def delete_object(self, *, Bucket: str, Key: str) -> None:
        assert Bucket == "test-bucket"
        if Key == self.fail_on:
            raise OSError("service unavailable")
        self.deleted.append(Key)


def _item(shard: str, remainder: str) -> dict[str, Any]:
    return {
        "Key": f"jobs/objects/{shard}/{remainder}",
        "LastModified": datetime.now(timezone.utc) - timedelta(days=5),
    }


@pytest.mark.parametrize("fault", ["read", "repeat", "invalid_age", "missing_page_state"])
def test_s3_listing_must_finish_before_deleting_any_object(fault: str) -> None:
    valid = _item("aa", "a" * 62)
    invalid_age = {**_item("bb", "b" * 62), "LastModified": None}
    failures: dict[str, dict[str, Any] | Exception] = {
        "read": OSError("provider disconnected"),
        "repeat": {"IsTruncated": True, "NextContinuationToken": "second", "Contents": []},
        "invalid_age": {"IsTruncated": False, "Contents": [invalid_age]},
        "missing_page_state": {"Contents": []},
    }
    client = ListingS3(
        {
            None: {"IsTruncated": True, "NextContinuationToken": "second", "Contents": [valid]},
            "second": failures[fault],
        }
    )
    store = S3ArtifactStore("test-bucket", "jobs", client=client)

    with pytest.raises(ArtifactTransferError):
        store.prune_unreferenced(set(), older_than=time.time() - 86400, apply=True)
    assert client.deleted == []


def test_s3_required_references_are_checked_before_delete() -> None:
    client = ListingS3({None: {"IsTruncated": False, "Contents": [_item("aa", "a" * 62)]}})
    store = S3ArtifactStore("test-bucket", "jobs", client=client)

    with pytest.raises(ArtifactTransferError, match="缺少 1 个"):
        store.prune_unreferenced(
            set(),
            older_than=time.time() - 86400,
            apply=True,
            required_references={"b" * 64},
        )
    assert client.deleted == []


def test_s3_retention_uses_canonical_keys_and_reports_partial_delete() -> None:
    first = _item("aa", "a" * 62)
    keeps = _item("bb", "b" * 62)
    last = _item("cc", "c" * 62)
    client = ListingS3(
        {
            None: {
                "IsTruncated": False,
                "Contents": [
                    first,
                    keeps,
                    last,
                    _item("d", "d" * 63),
                    {**_item("ee", "e" * 62), "Key": "ee/" + "e" * 62},
                ],
            }
        }
    )
    store = S3ArtifactStore("test-bucket", "jobs", client=client)
    client.fail_on = last["Key"]
    cutoff = time.time() - 86400

    assert store.prune_unreferenced({"b" * 64}, older_than=cutoff) == ["a" * 64, "c" * 64]
    with pytest.raises(ArtifactTransferError, match="已删除 1") as error:
        store.prune_unreferenced({"b" * 64}, older_than=cutoff, apply=True)
    assert "c" * 64 in str(error.value)
    assert client.deleted == [first["Key"]]
