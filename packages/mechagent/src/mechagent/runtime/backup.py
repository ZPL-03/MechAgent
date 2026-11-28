"""Studio SQLite 队列及其对象的可验证备份与恢复。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unicodedata
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from mechagent.core.paths import is_link_stat
from mechagent.evidence import atomic_json, sha256
from mechagent.runtime.artifacts import ArtifactStore, S3ArtifactStore
from mechagent.runtime.store import DATABASE_SCHEMA_VERSION, TERMINAL

BACKUP_SCHEMA_VERSION = 1
MANIFEST_NAME = "backup-manifest.json"


@dataclass(frozen=True)
class _Manifest:
    files: dict[str, str]
    artifact_references: int | None = None


def artifact_references(connection: sqlite3.Connection) -> set[str]:
    """读取结果及作业产物的去重对象引用，兼容没有产物表的历史数据库。"""

    return set(_object_inventory(connection, _table_names(connection)))


def _table_names(connection: sqlite3.Connection) -> set[str]:
    return {
        name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


def _object_inventory(
    connection: sqlite3.Connection,
    tables: set[str],
    cached_files: dict[str, str] | None = None,
) -> dict[str, int | None]:
    # 同一内容摘要对应唯一字节数；旧数据库未记录大小时仅验证摘要。
    sizes: dict[str, int | None] = {}

    def record(job_id: str, path: str, digest: str, size: int | None) -> None:
        if not isinstance(digest, str) or not _is_digest(digest):
            raise ValueError("jobs.sqlite3 包含无效对象摘要")
        if size is not None:
            if type(size) is not int or size < 0:
                raise ValueError(f"数据库记录了无效的对象大小：{digest}")
            previous = sizes.get(digest)
            if previous is not None and previous != size:
                raise ValueError(f"数据库对同一摘要记录了不同的对象大小：{digest}")
            sizes[digest] = size
        else:
            sizes.setdefault(digest, None)
        if cached_files is not None:
            relative = f"jobs/{job_id}/{path}"
            if relative in cached_files and cached_files[relative] != digest:
                raise ValueError(f"作业文件与对象引用摘要不匹配：{relative}")

    results: dict[str, str] = {}
    columns = {row[1] for row in connection.execute("PRAGMA table_info(jobs)")}
    result_size = "result_bytes" if "result_bytes" in columns else "NULL"
    for job_id, digest, size in connection.execute(
        f"SELECT job_id,result_hash,{result_size} FROM jobs WHERE result_hash IS NOT NULL"
    ):
        record(job_id, "result.json", digest, size)
        results[job_id] = digest
    if "job_artifacts" in tables:
        for job_id, path, digest, size in connection.execute(
            "SELECT job_id,path,digest,size FROM job_artifacts"
        ):
            if path == "result.json" and job_id in results and digest != results[job_id]:
                raise ValueError(f"作业结果与产物索引摘要不匹配：{job_id}/result.json")
            if size is None:
                raise ValueError(f"产物索引缺少对象大小：{job_id}/{path}")
            record(job_id, path, digest, size)
    return sizes


def _explicit_local_root(
    artifact_store: ArtifactStore | S3ArtifactStore | None, artifact_root: Path | None
) -> Path | None:
    """解析显式本地存储位置，不创建目录。"""

    if artifact_root is not None:
        if artifact_store is not None:
            raise ValueError("不能同时指定对象存储和本地对象根目录。")
        return _checked_path(artifact_root)
    return _checked_path(artifact_store.root) if isinstance(artifact_store, ArtifactStore) else None


def backup_studio(
    database: Path,
    destination: Path,
    *,
    artifact_store: ArtifactStore | S3ArtifactStore | None = None,
    artifact_root: Path | None = None,
) -> Path:
    """在调度器停止、所有作业终态时创建数据库、作业文件及对象的冷备份。

    本地和外部存储均只复制快照引用的对象；在途上传阻止快照发布。
    文件摘要、数据库索引大小和实际对象内容一致时才发布目标目录。
    """

    database = _checked_path(database)
    if not database.is_file():
        raise FileNotFoundError(database)
    for suffix in ("-wal", "-shm"):
        _checked_path(Path(str(database) + suffix))
    destination = _checked_path(destination)
    _ensure_absent(destination)
    source_jobs = _checked_path(database.parent / "jobs")
    local_root = _explicit_local_root(artifact_store, artifact_root)
    object_root = local_root or database.parent / "objects"
    source_objects = object_root / "objects"
    for source in (database, source_jobs, object_root):
        _reject_overlap(destination, source)
    if local_root is not None or artifact_store is None:
        _checked_path(source_objects)

    with _staged_directory(destination) as staging:
        snapshot = staging / "jobs.sqlite3"
        snapshot_started_at = time.time()
        # SQLite backup API 包含 WAL 中已提交的数据，不对源库执行 checkpoint 或迁移。
        with (
            closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as source_connection,
            closing(sqlite3.connect(snapshot)) as target,
        ):
            source_connection.backup(target)
            target.execute("PRAGMA journal_mode=DELETE")
        references = _snapshot_inventory(snapshot, cold_snapshot_at=snapshot_started_at)
        files = {"jobs.sqlite3": sha256(snapshot)}
        if source_jobs.exists():
            files.update(
                {
                    f"jobs/{relative}": sha256(path)
                    for relative, path in _tree_files(source_jobs).items()
                }
            )
            _copy_tree(source_jobs, staging / "jobs")
        for digest in sorted(references):
            relative = _object_record_path(digest)
            files[relative] = digest
            saved = _tree_path(staging / relative)
            if artifact_store is None:
                source_object = _tree_path(_checked_path(source_objects / digest[:2] / digest[2:]))
                if not source_object.is_file():
                    raise ValueError(f"对象缺失：{digest}")
                saved.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source_object, saved)
            else:
                if isinstance(artifact_store, ArtifactStore):
                    _checked_path(artifact_store.path_for(digest))
                artifact_store.get_file(digest, saved)
        manifest = _Manifest(files, len(references))
        _require_valid(staging, manifest)
        atomic_json(
            _tree_path(staging / MANIFEST_NAME),
            {
                "schema_version": BACKUP_SCHEMA_VERSION,
                "artifact_backend": "s3"
                if isinstance(artifact_store, S3ArtifactStore)
                else "filesystem",
                "artifact_references": len(references),
                "files": files,
            },
        )
    return destination


def verify_backup(backup: Path, *, expected_manifest_sha256: str | None = None) -> list[str]:
    """核对快照及对象；提供源清单摘要时同时核对传输的备份身份。"""

    try:
        backup = _checked_path(backup)
        manifest = _read_manifest(backup, expected_manifest_sha256)
        return _verify_contents(backup, manifest)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        return [str(exc)]


def restore_studio(
    backup: Path,
    destination_root: Path,
    *,
    artifact_store: ArtifactStore | S3ArtifactStore | None = None,
    artifact_root: Path | None = None,
    expected_manifest_sha256: str | None = None,
) -> Path:
    """恢复到不存在的目录；文件校验和可选对象上传均在目录发布前完成。"""

    backup = _checked_path(backup)
    # 同一份清单同时约束源端和暂存副本，复制过程中不能重新定义预期摘要。
    manifest = _read_manifest(backup, expected_manifest_sha256)
    _require_valid(backup, manifest)
    destination_root = _checked_path(destination_root)
    _ensure_absent(destination_root)
    _reject_overlap(destination_root, backup)
    local_root = _explicit_local_root(artifact_store, artifact_root)
    if local_root is not None:
        _checked_path(local_root / "objects")
        _reject_overlap(local_root, backup)
        _reject_overlap(destination_root, local_root)
    with _staged_directory(destination_root) as staging:
        for name in ("jobs.sqlite3", "jobs", "objects"):
            source = backup / name
            if source.is_dir():
                _copy_tree(source, staging / name)
            elif source.is_file():
                shutil.copy2(source, staging / name)
        _require_valid(staging, manifest)
        if local_root is not None and artifact_store is None:
            artifact_store = ArtifactStore(local_root)
        if artifact_store is not None:
            for relative, digest in manifest.files.items():
                if not relative.startswith("objects/"):
                    continue
                if isinstance(artifact_store, ArtifactStore):
                    _checked_path(artifact_store.path_for(digest))
                if artifact_store.put_file(_tree_path(staging / relative)) != digest:
                    raise ValueError(f"恢复对象写入摘要不匹配：{digest}")
            # 指定存储负责对象内容；恢复目录仅保留数据库与作业文件。
            objects = _checked_path(staging / "objects")
            if objects.is_dir():
                if objects.parent != staging:
                    raise ValueError("恢复暂存对象目录越界。")
                shutil.rmtree(_tree_path(objects))
        elif (staging / "objects").exists():
            # 默认 JobStore 的对象路径为 objects/objects；重命名保留已校验文件的字节。
            objects = staging / ".objects"
            (staging / "objects").rename(objects)
            (staging / "objects").mkdir()
            objects.rename(staging / "objects" / "objects")
    return destination_root / "jobs.sqlite3"


def _is_digest(value: str) -> bool:
    return len(value) == 64 and all(char in "0123456789abcdef" for char in value)


def _object_record_path(digest: str) -> str:
    return f"objects/{digest[:2]}/{digest[2:]}"


def _read_manifest(backup: Path, expected_sha256: str | None) -> _Manifest:
    path = _checked_path(backup / MANIFEST_NAME)
    if not path.is_file():
        raise ValueError(f"{MANIFEST_NAME} 缺失")
    raw = path.read_bytes()
    if expected_sha256 is not None:
        expected = expected_sha256.lower()
        if not _is_digest(expected):
            raise ValueError("源清单摘要必须是 64 位十六进制 SHA-256。")
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError("备份清单摘要与独立提供的源摘要不匹配。")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{MANIFEST_NAME} 无法解析") from exc
    if not isinstance(payload, dict):
        raise ValueError("备份清单必须是对象")
    version = payload.get("schema_version")
    if type(version) is not int or version != BACKUP_SCHEMA_VERSION:
        raise ValueError("不支持的备份版本")
    files = payload.get("files")
    if not isinstance(files, dict) or any(
        not isinstance(relative, str) or not isinstance(digest, str)
        for relative, digest in files.items()
    ):
        raise ValueError("备份清单 files 必须包含路径与摘要字符串")
    # 对象计数与后端字段是可选元数据；存在时验证类型和取值。
    count = payload.get("artifact_references")
    if "artifact_references" in payload and (type(count) is not int or count < 0):
        raise ValueError("备份清单 artifact_references 必须是非负整数")
    if "artifact_backend" in payload and payload["artifact_backend"] not in ("filesystem", "s3"):
        raise ValueError("备份清单 artifact_backend 不受支持")
    return _Manifest(files, count)


def _file_record_error(relative: str, digest: str) -> str | None:
    """只接受可恢复的规范相对路径；对象文件名就是其内容摘要。"""

    parts = relative.split("/")
    if any(
        not part
        or part in (".", "..")
        or part.rstrip(" .") != part
        or any(char in '\\:<>"|?*' or ord(char) < 32 for char in part)
        or PureWindowsPath(part).is_reserved()
        for part in parts
    ):
        return f"非法备份路径：{relative}"
    if not _is_digest(digest):
        return f"无效文件摘要：{relative}"
    if relative == "jobs.sqlite3" or (parts[0] == "jobs" and len(parts) > 1):
        return None
    if parts[0] == "objects" and len(parts) == 3 and len(parts[1]) == 2:
        if _is_digest(parts[1] + parts[2]) and parts[1] + parts[2] == digest:
            return None
        return f"对象路径与摘要不匹配：{relative}"
    return f"不支持的备份文件路径：{relative}"


def _verify_contents(root: Path, manifest: _Manifest) -> list[str]:
    errors = [
        error
        for relative, digest in manifest.files.items()
        if (error := _file_record_error(relative, digest))
    ]
    if "jobs.sqlite3" not in manifest.files:
        errors.append("备份清单缺少 jobs.sqlite3")
    if not errors and (collision := _portable_path_collision(manifest.files)):
        errors.append(collision)
    if errors:
        return errors
    actual = _tree_files(root)
    actual.pop(MANIFEST_NAME, None)
    for relative in sorted(actual.keys() - manifest.files.keys()):
        errors.append(f"备份包含未登记文件：{relative}")
    for relative, digest in manifest.files.items():
        path = actual.get(relative)
        kind = "对象" if relative.startswith("objects/") else "文件"
        if path is None:
            errors.append(f"{kind}缺失：{relative}")
        elif sha256(path) != digest:
            errors.append(f"{kind}摘要不匹配：{relative}")
    if errors:
        return errors
    inventory = _snapshot_inventory(root / "jobs.sqlite3", manifest.files)
    if manifest.artifact_references is not None and manifest.artifact_references != len(inventory):
        errors.append("备份清单对象引用数量与数据库不一致")
    for digest, size in sorted(inventory.items()):
        path = actual.get(_object_record_path(digest))
        if path is None:
            errors.append(f"对象缺失：{digest}")
        elif size is not None and path.stat().st_size != size:
            errors.append(f"对象大小与数据库索引不匹配：{digest}")
    return errors


def _portable_path_collision(files: dict[str, str]) -> str | None:
    # 同时核对目录前缀，避免大小写或 Unicode 规范化差异导致目录在目标合并。
    seen: dict[str, str] = {}
    for filename in files:
        path = ""
        for name in filename.split("/"):
            path = f"{path}/{name}" if path else name
            key = unicodedata.normalize("NFC", path).casefold()
            previous = seen.setdefault(key, path)
            if previous != path:
                return f"备份路径在目标文件系统可能冲突：{previous}；{path}"
    return None


def _require_valid(root: Path, manifest: _Manifest) -> None:
    try:
        errors = _verify_contents(root, manifest)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        raise ValueError(f"备份校验失败：{exc}") from exc
    if errors:
        raise ValueError("备份校验失败：" + "；".join(errors))


def _snapshot_inventory(
    database: Path,
    files: dict[str, str] | None = None,
    *,
    cold_snapshot_at: float | None = None,
) -> dict[str, int | None]:
    """只读核对独立快照，不迁移数据库。"""

    with closing(
        sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)
    ) as connection:
        integrity = connection.execute("PRAGMA integrity_check").fetchall()
        if integrity != [("ok",)] or connection.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("jobs.sqlite3 完整性检查失败")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if not 0 <= version <= DATABASE_SCHEMA_VERSION:
            raise ValueError(f"不支持的作业数据库版本：{version}")
        tables = _table_names(connection)
        if version >= 9 and "job_artifacts" not in tables:
            raise ValueError("jobs.sqlite3 缺少 job_artifacts 表")
        if version >= 11 and "input_uploads" not in tables:
            raise ValueError("jobs.sqlite3 缺少 input_uploads 表")
        statuses = {row[0] for row in connection.execute("SELECT DISTINCT status FROM jobs")}
        if statuses - set(TERMINAL):
            raise RuntimeError("存在未终态或未知状态 Studio 作业，冷备份要求所有作业终态。")
        # 已登记输入属于作业对象；在途上传没有作业归属，不能进入冷备份。
        if (
            cold_snapshot_at is not None
            and "input_uploads" in tables
            and connection.execute(
                "SELECT 1 FROM input_uploads WHERE expires_at>? LIMIT 1", (cold_snapshot_at,)
            ).fetchone()
        ):
            raise RuntimeError("存在未完成的 CAD 输入上传，冷备份要求所有上传已结束。")
        return _object_inventory(connection, tables, files)


def _reject_link(path: Path) -> None:
    if is_link_stat(path.lstat()):
        raise ValueError(f"路径包含符号链接或重解析点：{path}")


def _checked_path(path: Path) -> Path:
    # 必须先检查再 resolve，否则链接身份会在解析时丢失，包括 Windows junction。
    path = path.absolute()
    for component in (*reversed(path.parents), path):
        try:
            _reject_link(component)
        except FileNotFoundError:
            continue
    return path.resolve()


def _tree_path(path: Path) -> Path:
    """为 Windows 文件树使用绝对路径命名空间；SQLite URI 和清单路径不使用此前缀。"""

    if os.name != "nt":
        return path
    absolute = os.path.abspath(path)
    if absolute.startswith(("\\\\?\\", "\\\\.\\")):
        return Path(absolute)
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def _copy_tree(source: Path, destination: Path) -> None:
    # 同级暂存目录的随机名称不应限制正常可用的作业文件路径。
    shutil.copytree(_tree_path(source), _tree_path(destination))


def _tree_files(root: Path) -> dict[str, Path]:
    """列出普通文件；在遍历子目录前拒绝链接、junction 和特殊文件。"""

    root = _tree_path(_checked_path(root))
    files: dict[str, Path] = {}
    pending = [root]
    while pending:
        directory = pending.pop()
        for path in directory.iterdir():
            _reject_link(path)
            if path.is_dir():
                pending.append(path)
            elif path.is_file():
                files[path.relative_to(root).as_posix()] = path
            else:
                raise ValueError(f"备份目录包含非普通文件：{path}")
    return files


def _reject_overlap(destination: Path, source: Path) -> None:
    if destination.is_relative_to(source) or source.is_relative_to(destination):
        raise ValueError(f"源与目标路径重叠：{source}；{destination}")


def _ensure_absent(destination: Path) -> None:
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"目标目录必须不存在：{destination}")


@contextmanager
def _staged_directory(destination: Path) -> Iterator[Path]:
    """在目标同级暂存，只有校验成功后才发布。"""

    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".mechagent-", dir=destination.parent))
    try:
        yield staging
        _publish(staging, destination)
    finally:
        if staging.exists():
            checked = _checked_path(staging)
            if checked != staging or checked.parent != destination.parent:
                raise ValueError(f"暂存目录不在目标同级：{staging}")
            shutil.rmtree(_tree_path(checked))


def _publish(staging: Path, destination: Path) -> None:
    # 复制期间创建的目标仍属于其他调用方，不能由发布操作覆盖。
    _checked_path(destination)
    _ensure_absent(destination)
    os.rename(staging, destination)
