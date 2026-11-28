"""对象存储和 Studio 备份测试。"""

from __future__ import annotations

import hashlib
import io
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
from scripts import check_s3_storage, drill_studio_recovery

from mechagent.evidence import atomic_json, verify_manifest
from mechagent.runtime.artifacts import ArtifactStore, ArtifactTransferError, S3ArtifactStore
from mechagent.runtime.backup import backup_studio, restore_studio, verify_backup
from mechagent.runtime.store import JobStore, StorageQuotaError


def test_artifact_store_deduplicates_and_restores_result(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "jobs.sqlite3")
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    job = store.submit("request", False, config, max_queued=2, idempotency_key="one")
    claimed = store.claim(1)
    assert claimed is not None
    assert store.register(job["job_id"], claimed["token"], 1, 1.0)
    store.directory(job["job_id"]).mkdir(parents=True, exist_ok=True)
    (store.directory(job["job_id"]) / "report.md").write_text("# report\n", encoding="utf-8")
    assert store.finish(
        job["job_id"],
        claimed["token"],
        "succeeded",
        result={"success": True, "value": 3},
    )
    result_path = store.directory(job["job_id"]) / "result.json"
    object_path = store.artifacts.path_for(store.get(job["job_id"])["result_hash"])
    result_path.unlink()

    payload = store.payload(store.get(job["job_id"]))

    assert payload["result"] == {"success": True, "value": 3}
    assert object_path.is_file()
    assert {item["path"] for item in store.list_artifacts(job["job_id"])} >= {
        "report.md",
        "result.json",
    }


def test_artifact_store_put_bytes_is_safe_for_same_process_concurrency(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "objects")
    payloads = [f"payload-{index}".encode() for index in range(16)]

    with ThreadPoolExecutor(max_workers=8) as executor:
        digests = list(executor.map(store.put_bytes, payloads))

    assert len(set(digests)) == len(payloads)
    assert [store.path_for(digest).read_bytes() for digest in digests] == payloads
    assert not list((tmp_path / "objects").rglob("*.tmp"))


def test_artifact_store_keeps_object_when_destination_is_object_path(tmp_path: Path) -> None:
    artifacts = ArtifactStore(tmp_path / "objects")
    digest = artifacts.put_bytes(b"immutable")
    object_path = artifacts.path_for(digest)

    assert artifacts.get_file(digest, object_path) == object_path
    assert object_path.read_bytes() == b"immutable"
    assert artifacts.verify(digest)


def test_artifact_store_preserves_destination_when_restore_integrity_fails(tmp_path: Path) -> None:
    artifacts = ArtifactStore(tmp_path / "objects")
    digest = artifacts.put_bytes(b"immutable")
    artifacts.path_for(digest).write_bytes(b"tampered")
    destination = tmp_path / "restored.bin"
    destination.write_bytes(b"keep")

    with pytest.raises(ValueError, match="完整性校验失败"):
        artifacts.get_file(digest, destination)

    assert destination.read_bytes() == b"keep"
    assert not list(tmp_path.rglob("*.tmp"))


def test_evidence_and_object_restore_accept_nested_job_paths(tmp_path: Path) -> None:
    # 目标文件在 Windows 普通路径范围内，暂存文件也必须可写。
    depth = 228 - len(str(tmp_path.resolve())) - 1
    if depth < 1:
        pytest.skip("测试目录过长，无法构造受控工作路径。")
    target = tmp_path / ("a" * depth) / "submitted-case.json"
    payload = {"case_id": "STATIC-CASE", "load_steps": ["load", "unload"]}
    atomic_json(target, payload)
    assert json.loads(target.read_text(encoding="utf-8")) == payload

    store = ArtifactStore(tmp_path / "objects")
    digest = store.put_file(target)
    target.unlink()
    assert store.get_file(digest, target) == target
    assert json.loads(target.read_text(encoding="utf-8")) == payload
    assert not list(target.parent.glob("*.tmp"))


def test_artifact_store_repairs_existing_corrupt_object(tmp_path: Path) -> None:
    artifacts = ArtifactStore(tmp_path / "objects")
    source = tmp_path / "source.bin"
    source.write_bytes(b"expected")
    digest = artifacts.put_file(source)
    artifacts.path_for(digest).write_bytes(b"corrupt")

    assert artifacts.put_file(source) == digest
    assert artifacts.verify(digest)
    assert artifacts.path_for(digest).read_bytes() == b"expected"


class S3TestError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__("provider diagnostic")
        self.response = {"Error": {"Code": code}}


class MemoryS3:
    """以 S3 客户端的响应结构记录对象、读取流和请求次数。"""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, dict[str, str]]] = {}
        self.reads: list[io.BytesIO] = []
        self.get_count = 0
        self.upload_count = 0
        self.read_error: str | None = None
        self.missing_error = "NoSuchKey"
        self.list_error: str | None = None
        self.list_response: dict[str, Any] | None = None
        self.list_requests: list[dict[str, object]] = []
        self.upload_error: str | None = None
        self.tamper_upload = False
        self.content_length: int | None = None

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.get_count += 1
        if self.read_error:
            raise S3TestError(self.read_error)
        try:
            content, metadata = self.objects[Bucket, Key]
        except KeyError as exc:
            raise S3TestError(self.missing_error) from exc
        stream = io.BytesIO(content)
        self.reads.append(stream)
        return {
            "ContentLength": len(content) if self.content_length is None else self.content_length,
            "Metadata": metadata,
            "Body": stream,
        }

    def upload_file(self, source: str, bucket: str, key: str, *, ExtraArgs: dict[str, Any]) -> None:
        with Path(source).open("rb") as stream:
            self.upload_fileobj(stream, bucket, key, ExtraArgs=ExtraArgs)

    def upload_fileobj(
        self, stream: Any, bucket: str, key: str, *, ExtraArgs: dict[str, Any]
    ) -> None:
        self.upload_count += 1
        content = b"altered" if self.tamper_upload else stream.read()
        self.objects[bucket, key] = content, dict(ExtraArgs["Metadata"])
        if self.upload_error:
            raise S3TestError(self.upload_error)

    def list_objects_v2(self, **kwargs: object) -> dict[str, object]:
        self.list_requests.append(kwargs)
        if self.list_error:
            raise S3TestError(self.list_error)
        if self.list_response is not None:
            return self.list_response
        prefix = str(kwargs["Prefix"])
        contents = [
            {"Key": key}
            for bucket, key in self.objects
            if bucket == kwargs["Bucket"] and key.startswith(prefix)
        ]
        return {
            "Prefix": prefix,
            "IsTruncated": False,
            "Contents": contents,
            "KeyCount": len(contents),
        }

    def delete_object(self, *, Bucket: str, Key: str) -> None:
        self.objects.pop((Bucket, Key), None)


@pytest.mark.parametrize(
    ("rules", "conflicts"),
    [
        ([], []),
        ([{"Filter": {"Prefix": "live/probes/"}}], []),
        ([{"Prefix": "live/objects2/"}], []),
        ([{"Prefix": "live/objects/"}], [1]),
        ([{"Filter": {"Prefix": "live/"}}], [1]),
        ([{"Filter": {"And": {"Prefix": "live/objects/ab/", "ObjectSizeGreaterThan": 2}}}], [1]),
        ([{"Filter": {"Tag": {"Key": "purge", "Value": "yes"}}}], [1]),
        ([{"Filter": {}}], [1]),
        ([{"Status": "Disabled", "Filter": {}}], []),
        ([{"Expiration": {"ExpiredObjectDeleteMarker": True}, "Filter": {}}], []),
    ],
)
def test_s3_expiration_detects_rules_covering_archive(
    rules: list[dict[str, Any]], conflicts: list[int]
) -> None:
    class PolicyReader:
        def get_bucket_lifecycle_configuration(self, *, Bucket: str) -> dict[str, Any]:
            assert Bucket == "results"
            return {"Rules": [{"Status": "Enabled", "Expiration": {"Days": 7}, **r} for r in rules]}

    client = PolicyReader()
    store = S3ArtifactStore("results", "live/", client=client)
    report = check_s3_storage.check_expiration_scope(client, store)

    assert report["object_prefix"] == "live/objects/"
    assert report["status"] == ("failed" if conflicts else "passed")
    assert [rule["index"] for rule in report["conflicting_rules"]] == conflicts


@pytest.mark.parametrize("code", ["NoSuchLifecycleConfiguration", "AccessDenied"])
def test_s3_expiration_distinguishes_absent_and_unreadable_policy(code: str) -> None:
    class PolicyReader:
        def get_bucket_lifecycle_configuration(self, *, Bucket: str) -> dict[str, Any]:
            assert Bucket == "results"
            raise S3TestError(code)

    client = PolicyReader()
    store = S3ArtifactStore("results", client=client)
    report = check_s3_storage.check_expiration_scope(client, store)

    assert report["status"] == ("failed" if code == "AccessDenied" else "passed")
    if code == "AccessDenied":
        assert "AccessDenied" in report["errors"][0]
        assert "provider diagnostic" not in report["errors"][0]


def test_s3_artifact_upload_read_and_deduplication(tmp_path: Path) -> None:
    client = MemoryS3()
    store = S3ArtifactStore("results", client=client)
    content = b"result" * 500_000
    path = tmp_path / "source.bin"
    path.write_bytes(content)
    digest = store.put_file(path)
    assert digest == hashlib.sha256(content).hexdigest()
    assert client.get_count == 2  # 查询既有对象、校验上传读回。
    assert store.put_bytes(content) == digest
    assert client.upload_count == 1
    assert client.get_count == 3

    destination = tmp_path / "restored.bin"
    assert store.get_file(digest, destination).read_bytes() == content
    assert client.get_count == 4
    assert all(stream.closed for stream in client.reads)

    client.objects["results", store._key(digest)] = (b"invalid", {"sha256": digest})
    assert store.check_integrity(digest) == "invalid"
    assert store.put_file(path) == digest
    assert store.verify(digest)
    assert client.upload_count == 2


@pytest.mark.parametrize("fault", ["hash", "metadata", "truncated", "missing", "denied"])
def test_s3_rejects_invalid_read_without_replacing_target(tmp_path: Path, fault: str) -> None:
    client = MemoryS3()
    store = S3ArtifactStore("results", client=client)
    content = b"valid object"
    digest = hashlib.sha256(content).hexdigest()
    if fault != "missing":
        client.objects["results", store._key(digest)] = (
            b"bad object!" if fault == "hash" else content,
            {} if fault == "metadata" else {"sha256": digest},
        )
    if fault == "truncated":
        client.content_length = len(content) + 1
    if fault == "denied":
        client.read_error = "AccessDenied"
    destination = tmp_path / "restored.bin"
    destination.write_bytes(b"keep")

    if fault == "denied":
        with pytest.raises(ArtifactTransferError, match="读取请求失败"):
            store.get_file(digest, destination)
    else:
        with pytest.raises(ValueError, match="缺失" if fault == "missing" else "完整性校验失败"):
            store.get_file(digest, destination)
    assert client.get_count == 1
    assert destination.read_bytes() == b"keep"
    assert not list(tmp_path.rglob("*.tmp"))
    assert all(stream.closed for stream in client.reads)


def test_s3_put_uses_scoped_listing_to_confirm_new_key() -> None:
    client = MemoryS3()
    client.missing_error = "AccessDenied"
    store = S3ArtifactStore("results", "project/archives", client=client)
    content = b"archived result"
    digest = hashlib.sha256(content).hexdigest()
    key = f"project/archives/objects/{digest[:2]}/{digest[2:]}"

    with pytest.raises(ArtifactTransferError, match="读取请求失败"):
        store.check_integrity(digest)
    assert client.list_requests == []

    assert store.put_bytes(content) == digest
    assert store.put_bytes(content) == digest
    assert client.list_requests == [{"Bucket": "results", "Prefix": key, "MaxKeys": 1}]
    assert client.objects[("results", key)] == (content, {"sha256": digest})
    assert client.upload_count == 1


@pytest.mark.parametrize(
    "failure",
    [
        "existing",
        "list_denied",
        "wrong_prefix",
        "truncated",
        "nonempty",
        "invalid_count",
        "grouped",
        "unexpected_token",
        "signature",
    ],
)
def test_s3_put_does_not_write_when_absence_is_unproven(failure: str) -> None:
    client = MemoryS3()
    store = S3ArtifactStore("results", "archive", client=client)
    content = b"archived result"
    digest = hashlib.sha256(content).hexdigest()
    key = f"archive/objects/{digest[:2]}/{digest[2:]}"
    client.missing_error = "AccessDenied"
    if failure == "existing":
        client.read_error = "AccessDenied"
        client.objects[("results", key)] = (content, {"sha256": digest})
    elif failure == "list_denied":
        client.list_error = "AccessDenied"
    elif failure == "signature":
        client.missing_error = "SignatureDoesNotMatch"
    else:
        client.list_response = {"Prefix": key, "IsTruncated": False, "KeyCount": 0}
        overrides: dict[str, dict[str, Any]] = {
            "wrong_prefix": {"Prefix": "archive/objects/other"},
            "truncated": {"IsTruncated": True, "NextContinuationToken": "next"},
            "nonempty": {"Contents": [{"Key": f"{key}.suffix"}], "KeyCount": 1},
            "invalid_count": {"KeyCount": 1},
            "grouped": {"CommonPrefixes": [{"Prefix": f"{key}/"}]},
            "unexpected_token": {"NextContinuationToken": "unexpected"},
        }
        client.list_response.update(overrides[failure])
    before = client.objects.copy()

    with pytest.raises(ArtifactTransferError):
        store.put_bytes(content)

    assert client.upload_count == 0
    assert client.objects == before
    assert len(client.list_requests) == (0 if failure == "signature" else 1)


def test_s3_artifact_store_rejects_tampered_upload(tmp_path: Path) -> None:
    client = MemoryS3()
    client.tamper_upload = True
    store = S3ArtifactStore("results", client=client)
    source = tmp_path / "result.bin"
    source.write_bytes(b"expected")

    with pytest.raises(ValueError, match="内容校验失败"):
        store.put_file(source)
    with pytest.raises(ValueError, match="内容校验失败"):
        store.put_bytes(b"expected-bytes")


def test_s3_probe_writes_verifiable_evidence_without_retaining_object(tmp_path: Path) -> None:
    client = MemoryS3()
    store = S3ArtifactStore("results", "probe", client=client)
    result = check_s3_storage.run_probe(client, store, require_lifecycle_id=None, keep_object=False)
    assert result["status"] == "passed"
    assert "lifecycle_policy" not in result["checks"]
    assert client.objects == {}
    manifest = check_s3_storage.write_probe_evidence(result, tmp_path / "evidence")
    assert verify_manifest(manifest, require_provenance=True) == []
    assert json.loads(manifest.read_text(encoding="utf-8"))["status"] == "passed"


def test_s3_probe_cleans_object_after_reported_put_failure() -> None:
    client = MemoryS3()
    client.upload_error = "AccessDenied"
    store = S3ArtifactStore("results", "probe", client=client)
    result = check_s3_storage.run_probe(client, store, require_lifecycle_id=None, keep_object=False)

    assert result["status"] == "failed"
    assert result["checks"] == {"put": False, "get_sha256": False, "list": False, "delete": True}
    assert client.objects == {}
    assert result["errors"] == ["对象写入失败：S3TestError(AccessDenied)"]


def test_s3_probe_lists_paginated_prefix() -> None:
    class PaginatedS3(MemoryS3):
        def __init__(self) -> None:
            super().__init__()
            self.list_calls = 0

        def list_objects_v2(self, **kwargs: object) -> dict[str, object]:
            self.list_calls += 1
            if self.list_calls == 1:
                return {
                    "IsTruncated": True,
                    "NextContinuationToken": "page-2",
                    "Contents": [{"Key": f"{kwargs['Prefix']}unrelated"}],
                }
            assert kwargs["ContinuationToken"] == "page-2"
            return super().list_objects_v2(**kwargs)

    client = PaginatedS3()
    store = S3ArtifactStore("results", "probe", client=client)
    result = check_s3_storage.run_probe(client, store, require_lifecycle_id=None, keep_object=False)

    assert result["status"] == "passed"
    assert client.list_calls == 2


def test_s3_probe_rejects_a_repeated_pagination_token() -> None:
    class RepeatingS3(MemoryS3):
        calls = 0

        def list_objects_v2(self, **kwargs: object) -> dict[str, object]:
            self.calls += 1
            if self.calls > 2:
                raise AssertionError("unexpected list request after repeated token")
            return {
                "IsTruncated": True,
                "NextContinuationToken": "same",
                "Contents": [{"Key": f"{kwargs['Prefix']}another-object"}],
            }

    client = RepeatingS3()
    store = S3ArtifactStore("results", "probe", client=client)
    result = check_s3_storage.run_probe(client, store, require_lifecycle_id=None, keep_object=False)

    assert result["status"] == "failed"
    assert "分页令牌" in result["errors"][0]
    assert client.calls == 2
    assert not client.objects


def test_local_artifact_pruning_keeps_referenced_objects(tmp_path: Path) -> None:
    database = tmp_path / "jobs.sqlite3"
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    store = JobStore(database)
    job = store.submit("kept", False, config, max_queued=2)
    claimed = store.claim(1)
    assert claimed is not None
    assert store.register(job["job_id"], claimed["token"], 1, 1.0)
    assert store.finish(job["job_id"], claimed["token"], "succeeded", result={"ok": True})
    kept_digest = str(store.get(job["job_id"])["result_hash"])
    orphan_digest = store.artifacts.put_bytes(b"orphan")
    orphan_path = store.artifacts.path_for(orphan_digest)
    old = (datetime.now(timezone.utc) - timedelta(days=10)).timestamp()
    os.utime(orphan_path, (old, old))

    candidates = store.prune_artifacts(older_than=time.time() - 86400)
    assert candidates == [orphan_digest]
    assert orphan_path.is_file()
    assert store.artifacts.path_for(kept_digest).is_file()

    assert store.prune_artifacts(older_than=time.time() - 86400, apply=True) == [orphan_digest]
    assert not orphan_path.exists()
    assert store.artifacts.path_for(kept_digest).is_file()


def test_artifact_pruning_rejects_active_jobs(tmp_path: Path) -> None:
    database = tmp_path / "jobs.sqlite3"
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    store = JobStore(database)
    store.submit("active", False, config, max_queued=1)

    with pytest.raises(RuntimeError, match="未终态"):
        store.prune_artifacts(older_than=time.time() - 86400)


def test_s3_artifact_pruning_uses_age_and_reference_protection() -> None:
    digest_old = "a" * 64
    digest_recent = "b" * 64

    class FakeS3:
        def __init__(self) -> None:
            self.deleted: list[str] = []

        def list_objects_v2(self, **_kwargs: object) -> dict[str, object]:
            return {
                "IsTruncated": False,
                "Contents": [
                    {
                        "Key": f"mechagent/objects/aa/{digest_old[2:]}",
                        "LastModified": datetime.now(timezone.utc) - timedelta(days=10),
                    },
                    {
                        "Key": f"mechagent/objects/bb/{digest_recent[2:]}",
                        "LastModified": datetime.now(timezone.utc),
                    },
                ],
            }

        def delete_object(self, *, Bucket: str, Key: str) -> None:
            self.deleted.append(f"{Bucket}/{Key}")

    fake = FakeS3()
    store = S3ArtifactStore("results", client=fake)
    cutoff = datetime.now(timezone.utc).timestamp() - 86400

    assert store.prune_unreferenced({digest_recent}, older_than=cutoff) == [digest_old]
    assert fake.deleted == []
    assert store.prune_unreferenced({digest_recent}, older_than=cutoff, apply=True) == [digest_old]
    assert fake.deleted == [f"results/mechagent/objects/aa/{digest_old[2:]}"]


def test_studio_backup_round_trip_and_tamper_detection(tmp_path: Path) -> None:
    database = tmp_path / "jobs.sqlite3"
    store = JobStore(database)
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    job = store.submit("backup", False, config, max_queued=2)
    store.cancel(job["job_id"])
    backup = backup_studio(database, tmp_path / "backup")

    assert verify_backup(backup) == []
    assert not list(tmp_path.glob(".backup.*"))
    tampered = backup / "jobs.sqlite3"
    tampered.write_bytes(tampered.read_bytes() + b"tamper")
    assert verify_backup(backup)

    tampered.write_bytes((backup / "backup-manifest.json").read_bytes())
    with pytest.raises(ValueError, match="备份校验失败"):
        restore_studio(backup, tmp_path / "restored")

    clean_backup = tmp_path / "backup-clean"
    backup_studio(database, clean_backup)
    assert not list(tmp_path.glob(".backup-clean.*"))
    restored_database = restore_studio(clean_backup, tmp_path / "restored-clean")
    assert restored_database.is_file()
    assert JobStore(restored_database).get(job["job_id"])["request"] == "backup"


def test_studio_restore_requires_an_absent_destination(tmp_path: Path) -> None:
    database = tmp_path / "jobs.sqlite3"
    store = JobStore(database)
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    job = store.submit("restore target", False, config, max_queued=1)
    store.cancel(job["job_id"])
    backup = backup_studio(database, tmp_path / "backup")
    destination = tmp_path / "restore"
    destination.mkdir()

    with pytest.raises(FileExistsError, match="必须不存在"):
        restore_studio(backup, destination)


def test_studio_restore_publishes_nothing_when_external_upload_fails(tmp_path: Path) -> None:
    database = tmp_path / "studio" / "jobs.sqlite3"
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    source_artifacts = ArtifactStore(tmp_path / "source-objects")
    store = JobStore(database, artifact_store=source_artifacts)
    job = store.submit("restore staging", False, config, max_queued=1)
    claimed = store.claim(1)
    assert claimed is not None
    assert store.register(job["job_id"], claimed["token"], 1, 1.0)
    assert store.finish(job["job_id"], claimed["token"], "succeeded", result={"ok": True})
    backup = backup_studio(database, tmp_path / "backup", artifact_store=source_artifacts)

    class FailingArtifactStore:
        def put_file(self, _source: Path) -> str:
            raise RuntimeError("target object store unavailable")

    destination = tmp_path / "restore"
    with pytest.raises(RuntimeError, match="target object store unavailable"):
        restore_studio(backup, destination, artifact_store=FailingArtifactStore())  # type: ignore[arg-type]

    assert not destination.exists()
    assert not list(tmp_path.glob(".mechagent-*"))


def test_studio_backup_stages_and_restores_referenced_external_objects(tmp_path: Path) -> None:
    database = tmp_path / "jobs.sqlite3"
    store = JobStore(database)
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    job = store.submit("remote backup", False, config, max_queued=2)
    claimed = store.claim(1)
    assert claimed is not None
    assert store.register(job["job_id"], claimed["token"], 1, 1.0)
    assert store.finish(job["job_id"], claimed["token"], "succeeded", result={"ok": True})
    digest = str(store.get(job["job_id"])["result_hash"])
    external = ArtifactStore(tmp_path / "external-objects")
    external.put_file(store.directory(job["job_id"]) / "result.json")

    backup = backup_studio(database, tmp_path / "external-backup", artifact_store=external)
    staged = backup / "objects" / digest[:2] / digest[2:]
    assert staged.is_file()
    target = ArtifactStore(tmp_path / "restored-objects")
    restored_database = restore_studio(
        backup,
        tmp_path / "external-restored",
        artifact_store=target,
    )

    assert target.verify(digest)
    restored_store = JobStore(restored_database, artifact_store=target)
    assert restored_store.payload(restored_store.get(job["job_id"]))["result"] == {"ok": True}


def test_studio_backup_round_trip_uses_s3_store_for_source_and_target(tmp_path: Path) -> None:
    source_client = MemoryS3()
    source_artifacts = S3ArtifactStore("source", "results", client=source_client)
    database = tmp_path / "studio" / "jobs.sqlite3"
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    store = JobStore(database, artifact_store=source_artifacts)
    job = store.submit("s3 backup", False, config, max_queued=2)
    claimed = store.claim(1)
    assert claimed is not None
    assert store.register(job["job_id"], claimed["token"], 1, 1.0)
    assert store.finish(job["job_id"], claimed["token"], "succeeded", result={"ok": True})
    digest = str(store.get(job["job_id"])["result_hash"])

    backup = backup_studio(database, tmp_path / "s3-backup", artifact_store=source_artifacts)
    manifest = json.loads((backup / "backup-manifest.json").read_text(encoding="utf-8"))
    assert manifest["artifact_backend"] == "s3"
    assert manifest["artifact_references"] == 1

    target_client = MemoryS3()
    target_artifacts = S3ArtifactStore("target", "restored", client=target_client)
    restored_database = restore_studio(
        backup,
        tmp_path / "s3-restored",
        artifact_store=target_artifacts,
    )
    assert not (restored_database.parent / "objects").exists()
    assert target_artifacts.verify(digest)
    restored_store = JobStore(restored_database, artifact_store=target_artifacts)
    assert restored_store.payload(restored_store.get(job["job_id"]))["result"] == {"ok": True}


def test_studio_backup_rejects_active_jobs_and_unlisted_files(tmp_path: Path) -> None:
    database = tmp_path / "jobs.sqlite3"
    store = JobStore(database)
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    store.submit("active", False, config, max_queued=2)
    with pytest.raises(RuntimeError, match="未终态"):
        backup_studio(database, tmp_path / "active-backup")

    store.cancel(store.list_jobs()[0]["job_id"])
    backup = backup_studio(database, tmp_path / "backup-extra")
    (backup / "unexpected.bin").write_bytes(b"unexpected")
    assert any("未登记文件" in error for error in verify_backup(backup))


def test_job_store_enforces_project_active_quota(tmp_path: Path) -> None:
    database = tmp_path / "jobs.sqlite3"
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    store = JobStore(database, max_active_jobs_per_project=1)
    store.submit("first", False, config, max_queued=10, project_id="project-a")

    with pytest.raises(ValueError, match="项目作业配额已满"):
        store.submit("second", False, config, max_queued=10, project_id="project-a")

    store.submit("other-project", False, config, max_queued=10, project_id="project-b")


def test_job_store_marks_oversized_result_failed(tmp_path: Path) -> None:
    database = tmp_path / "jobs.sqlite3"
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    store = JobStore(database, max_result_bytes=1024)
    job = store.submit("large", False, config, max_queued=2)
    claimed = store.claim(1)
    assert claimed is not None
    assert store.register(job["job_id"], claimed["token"], 1, 1.0)
    assert store.finish(
        job["job_id"],
        claimed["token"],
        "succeeded",
        result={"payload": "x" * 2000},
    )

    finished = store.get(job["job_id"])
    assert finished["status"] == "failed"
    assert finished["error_code"] == "result_too_large"
    assert store.payload(finished)["result"] is None


def test_job_store_rejects_submission_over_storage_quota(tmp_path: Path) -> None:
    database = tmp_path / "jobs.sqlite3"
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    store = JobStore(database, max_storage_bytes=1024)

    with pytest.raises(StorageQuotaError, match="存储配额"):
        store.submit("quota", False, config, max_queued=1)


def test_job_store_marks_success_failed_when_storage_quota_is_exceeded(
    tmp_path: Path,
) -> None:
    database = tmp_path / "jobs.sqlite3"
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    store = JobStore(database, max_storage_bytes=10 * 1024 * 1024)
    job = store.submit("quota-finish", False, config, max_queued=1)
    claimed = store.claim(1)
    assert claimed is not None
    assert store.register(job["job_id"], claimed["token"], 1, 1.0)
    store.max_storage_bytes = store.storage_usage_bytes() + 10
    run_dir = store.directory(job["job_id"]) / "runs"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "oversized.bin").write_bytes(b"x" * 100)

    assert store.finish(job["job_id"], claimed["token"], "succeeded", result={"ok": True})
    finished = store.get(job["job_id"])
    assert finished["status"] == "failed"
    assert finished["error_code"] == "storage_quota_exceeded"
    assert store.metrics()["storage"]["over_quota"] is True


def test_job_store_checks_storage_quota_after_result_write(tmp_path: Path) -> None:
    database = tmp_path / "jobs.sqlite3"
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    store = JobStore(database, max_storage_bytes=10 * 1024 * 1024)
    job = store.submit("quota-result", False, config, max_queued=1)
    claimed = store.claim(1)
    assert claimed is not None
    assert store.register(job["job_id"], claimed["token"], 1, 1.0)
    store.max_storage_bytes = store.storage_usage_bytes() + 50

    assert store.finish(job["job_id"], claimed["token"], "succeeded", result={"value": "x" * 200})
    finished = store.get(job["job_id"])
    assert finished["status"] == "failed"
    assert finished["error_code"] == "storage_quota_exceeded"
    assert finished["result_hash"] is None
    assert not (store.directory(job["job_id"]) / "result.json").exists()


def test_job_store_counts_local_artifacts_outside_database_parent(tmp_path: Path) -> None:
    database = tmp_path / "studio" / "jobs.sqlite3"
    artifact_root = tmp_path / "objects"
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    store = JobStore(database, artifact_root=artifact_root)
    (artifact_root / "objects" / "aa").mkdir(parents=True)
    (artifact_root / "objects" / "aa" / "payload").write_bytes(b"x" * 17)

    assert store.storage_usage_bytes() >= 17


def test_recovery_drill_records_rto_rpo_and_restores_jobs(tmp_path: Path) -> None:
    database = tmp_path / "studio" / "jobs.sqlite3"
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    store = JobStore(database)
    job = store.submit("recovery", False, config, max_queued=2)
    store.cancel(job["job_id"])

    report = drill_studio_recovery.run_recovery_drill(
        database,
        tmp_path / "drill",
        rto_target_seconds=30,
        rpo_max_lost_jobs=0,
    )

    assert report["status"] == "passed"
    assert report["rpo"]["lost_jobs"] == 0
    assert report["source"]["job_count"] == report["restore"]["job_count"] == 1
    assert report["checks"] == {
        "source_integrity": True,
        "backup_manifest": True,
        "restored_integrity": True,
        "job_ids_preserved": True,
        "job_states_preserved": True,
        "artifact_references_preserved": True,
        "rto_within_target": True,
    }
    assert Path(report["report"]).is_file()
    assert not list((tmp_path / "drill").rglob("*.sqlite3-wal"))
    assert not list((tmp_path / "drill").rglob("*.sqlite3-shm"))


def test_recovery_drill_verifies_cross_store_result_objects(tmp_path: Path) -> None:
    database = tmp_path / "studio" / "jobs.sqlite3"
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    source_artifacts = ArtifactStore(tmp_path / "source-objects")
    target_artifacts = ArtifactStore(tmp_path / "target-objects")
    store = JobStore(database, artifact_store=source_artifacts)
    job = store.submit("recovery-result", False, config, max_queued=2)
    claimed = store.claim(1)
    assert claimed is not None
    assert store.register(job["job_id"], claimed["token"], 1, 1.0)
    assert store.finish(job["job_id"], claimed["token"], "succeeded", result={"value": 42})

    report = drill_studio_recovery.run_recovery_drill(
        database,
        tmp_path / "cross-store-drill",
        rto_target_seconds=30,
        rpo_max_lost_jobs=0,
        source_artifact_store=source_artifacts,
        target_artifact_store=target_artifacts,
    )

    assert report["status"] == "passed"
    assert report["artifacts"]["source_backend"] == "filesystem"
    assert report["artifacts"]["target_backend"] == "filesystem"
    assert report["artifacts"]["referenced_objects"] == 1
    assert report["artifacts"]["source_verified"] == {"missing": [], "invalid": []}
    assert report["artifacts"]["target_verified"] == {"missing": [], "invalid": []}
    assert report["artifacts"]["payload_errors"] == []
    assert report["checks"]["artifact_objects_preserved"] is True


def test_s3_archive_failure_keeps_local_evidence_and_no_references(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    client = MemoryS3()
    store = JobStore(
        tmp_path / "jobs.sqlite3", artifact_store=S3ArtifactStore("results", client=client)
    )
    job_id = store.submit("result", False, config, max_queued=2)["job_id"]
    claimed = store.claim(1)
    assert claimed and store.register(job_id, claimed["token"], 1, 1.0)
    client.upload_error = "AccessDenied"

    assert store.finish(
        job_id, claimed["token"], "succeeded", result={"ok": True}, record_evidence=True
    )

    job = store.get(job_id)
    assert job["status"] == "failed"
    assert job["error_code"] == "artifact_archive_failed"
    assert job["result_hash"] is None and store.list_artifacts(job_id) == []
    manifest = store.directory(job_id) / "manifest.json"
    assert verify_manifest(manifest, require_provenance=True) == []
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert data["status"] == "failed"
    assert data["details"]["error_code"] == "artifact_archive_failed"
    assert json.loads((manifest.parent / "result.json").read_bytes()) == {"ok": True}


def test_s3_archive_does_not_block_cancellation(tmp_path: Path) -> None:
    started, release = Event(), Event()

    class PausedS3(MemoryS3):
        def upload_file(
            self, source: str, bucket: str, key: str, *, ExtraArgs: dict[str, Any]
        ) -> None:
            started.set()
            if not release.wait(5):
                raise TimeoutError("archive release not signalled")
            super().upload_file(source, bucket, key, ExtraArgs=ExtraArgs)

    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    store = JobStore(
        tmp_path / "jobs.sqlite3", artifact_store=S3ArtifactStore("results", client=PausedS3())
    )
    job_id = store.submit("result", False, config, max_queued=2)["job_id"]
    claimed = store.claim(1)
    assert claimed and store.register(job_id, claimed["token"], 1, 1.0)

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(
            store.finish, job_id, claimed["token"], "succeeded", result={"ok": True}
        )
        try:
            assert started.wait(5)
            pool.submit(store.cancel, job_id).result(timeout=2)
        finally:
            release.set()
        assert pending.result(timeout=5) is False
    assert store.get(job_id)["status"] == "cancelling"
    assert store.list_artifacts(job_id) == []


def test_recovery_drill_uses_default_job_store_object_root(tmp_path: Path) -> None:
    database = tmp_path / "studio" / "jobs.sqlite3"
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    store = JobStore(database)
    job = store.submit("default-artifacts", False, config, max_queued=2)
    claimed = store.claim(1)
    assert claimed is not None
    assert store.register(job["job_id"], claimed["token"], 1, 1.0)
    assert store.finish(job["job_id"], claimed["token"], "succeeded", result={"ok": True})

    report = drill_studio_recovery.run_recovery_drill(
        database,
        tmp_path / "default-artifact-drill",
        rto_target_seconds=30,
        rpo_max_lost_jobs=0,
    )

    assert report["status"] == "passed"
    assert report["checks"]["artifact_objects_preserved"] is True
    assert report["artifacts"]["source_verified"] == {"missing": [], "invalid": []}
    assert report["artifacts"]["target_verified"] == {"missing": [], "invalid": []}


@pytest.mark.parametrize("change", ["status", "path"])
def test_recovery_drill_rejects_changed_job_and_object_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    database = tmp_path / "source" / "jobs.sqlite3"
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    store = JobStore(database)
    job_id = store.submit("recovery", False, config, max_queued=1)["job_id"]
    claimed = store.claim(1)
    assert claimed and store.register(job_id, claimed["token"], 1, 1.0)
    assert store.finish(job_id, claimed["token"], "succeeded", result={"ok": True})

    def altered_restore(backup: Path, destination: Path, **options: Any) -> Path:
        restored = restore_studio(backup, destination, **options)
        with closing(sqlite3.connect(restored)) as connection:
            if change == "status":
                connection.execute("UPDATE jobs SET status='failed' WHERE job_id=?", (job_id,))
            else:
                connection.execute(
                    "UPDATE job_artifacts SET path='different.json' WHERE job_id=?", (job_id,)
                )
            connection.commit()
        return restored

    monkeypatch.setattr(drill_studio_recovery, "restore_studio", altered_restore)
    report = drill_studio_recovery.run_recovery_drill(
        database, tmp_path / "drill", rto_target_seconds=60, rpo_max_lost_jobs=0
    )
    assert report["status"] == "failed"
    assert report["rpo"]["lost_jobs"] == 0
    assert report["checks"]["job_states_preserved"] is (change != "status")
    assert report["checks"]["artifact_references_preserved"] is (change != "path")


def test_recovery_drill_reports_failed_rto_without_hiding_evidence(tmp_path: Path) -> None:
    database = tmp_path / "jobs.sqlite3"
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    store = JobStore(database)
    job = store.submit("recovery", False, config, max_queued=2)
    store.cancel(job["job_id"])

    report = drill_studio_recovery.run_recovery_drill(
        database,
        tmp_path / "drill",
        rto_target_seconds=0,
        rpo_max_lost_jobs=0,
    )

    assert report["status"] == "failed"
    assert report["checks"]["rto_within_target"] is False
    assert report["rpo"]["lost_jobs"] == 0
    assert (tmp_path / "drill" / "recovery-drill.json").is_file()
