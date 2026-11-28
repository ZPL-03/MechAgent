"""SQLite 队列。事务定义领取、取消和终态提交的竞争顺序。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import math
import mimetypes
import secrets
import shutil
import sqlite3
import time
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast
from uuid import uuid4

from mechagent.config import StudioStorageSettings
from mechagent.evidence import (
    artifact_records,
    atomic_json,
    public_value,
    sha256,
    verify_manifest,
    write_manifest,
)
from mechagent.runtime.artifacts import (
    ArtifactStore,
    ArtifactTransferError,
    create_studio_artifact_store,
)
from mechagent.runtime.auth import Principal, normalize_identity_fields

ACTIVE = ("starting", "running", "cancelling")
TERMINAL = ("succeeded", "failed", "cancelled", "interrupted")
DATABASE_SCHEMA_VERSION = 11
DEFAULT_MAX_RESULT_BYTES = 100 * 1024 * 1024
WORKER_STORE_SETTINGS_ENV = "MECHAGENT_WORKER_STORE_SETTINGS"
_INPUT_PREFIX = "inputs/"
_INPUT_UPLOAD_LEASE_SECONDS = 900


@dataclass(frozen=True)
class JobInput:
    """进入队列前归档的不可变输入。"""

    path: str
    content: bytes


class QueueFullError(ValueError):
    """队列达到配置容量。"""


class IdempotencyError(ValueError):
    """同一个幂等键对应不同请求。"""


class StorageQuotaError(ValueError):
    """Studio 工作目录超过配置的本机存储配额。"""


class PageCursorError(ValueError):
    """分页游标格式不受支持或内容无效。"""


def _encode_page_cursor(kind: str, values: dict[str, Any]) -> str:
    payload = json.dumps(
        {"version": 1, "kind": kind, **values},
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")


def _decode_page_cursor(token: str, expected_kind: str) -> dict[str, Any]:
    if not token or len(token) > 512:
        raise PageCursorError("分页游标无效。")
    try:
        padded = token.encode("ascii") + b"=" * (-len(token) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
    except (UnicodeError, ValueError, TypeError, binascii.Error, json.JSONDecodeError) as exc:
        raise PageCursorError("分页游标无效。") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("version") != 1
        or payload.get("kind") != expected_kind
    ):
        raise PageCursorError("分页游标无效。")
    return payload


def iso_time(value: float | None) -> str | None:
    return datetime.fromtimestamp(value, timezone.utc).isoformat() if value is not None else None


def _nonnegative_float(value: float | int | None) -> float | None:
    if value is None:
        return None
    normalized = float(value)
    if normalized < 0 or not math.isfinite(normalized):
        raise ValueError("资源 CPU 时间必须是非负有限数值。")
    return normalized


def _nonnegative_int(value: float | int | None) -> int | None:
    if value is None:
        return None
    normalized = int(value)
    if normalized < 0 or float(value) != normalized:
        raise ValueError("资源峰值内存必须是非负整数。")
    return normalized


def _validate_identity_expiry(value: float | None) -> float | None:
    """校验新建或明确设置的主体过期时间。"""

    if value is None:
        return None
    normalized = float(value)
    if not math.isfinite(normalized) or normalized <= time.time():
        raise ValueError("expires_at 必须是晚于当前时间的有限时间戳。")
    return normalized


def _normalize_artifact_path(value: str) -> str:
    """将对象路径限制为非空的相对 POSIX 路径。"""

    normalized = value.replace("\\", "/")
    path = PurePosixPath(normalized)
    if (
        not normalized
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
        or "\x00" in normalized
    ):
        raise ValueError("对象路径必须是非空的安全相对路径。")
    return path.as_posix()


def prune_studio_artifacts(
    database: Path, artifact_store: Any, *, older_than: float, apply: bool = False
) -> list[str]:
    """从已有作业库读取保留集合；删除期间阻止新的引用提交。"""

    database = database.resolve()
    if not database.is_file():
        raise FileNotFoundError(f"Studio 作业数据库不存在：{database}")
    prune = getattr(artifact_store, "prune_unreferenced", None)
    if not callable(prune):
        raise TypeError("对象存储后端不支持保留清理。")
    # URI mode 禁止 SQLite 初始化新库；不运行迁移或切换 journal 模式。
    mode = "rw" if apply else "ro"
    with closing(
        sqlite3.connect(
            f"{database.as_uri()}?mode={mode}", uri=True, timeout=15, isolation_level=None
        )
    ) as connection:
        connection.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version != DATABASE_SCHEMA_VERSION:
            raise ValueError(
                f"对象回收要求数据库版本 {DATABASE_SCHEMA_VERSION}，实际为 {version}。"
            )
        if apply and connection.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
            raise ValueError("Studio 作业数据库完整性检查失败。")
        placeholders = ",".join("?" for _ in TERMINAL)
        if connection.execute(
            f"SELECT 1 FROM jobs WHERE status IS NULL OR status NOT IN ({placeholders}) LIMIT 1",
            TERMINAL,
        ).fetchone():
            raise RuntimeError("存在未终态或未知状态 Studio 作业，拒绝回收对象。")
        required = {
            row[0]
            for row in connection.execute(
                "SELECT result_hash FROM jobs WHERE result_hash IS NOT NULL "
                "UNION SELECT digest FROM job_artifacts"
            )
        }
        # 无持久引用时无法核对作业库与对象范围，不允许据此删除对象。
        if apply and not required:
            raise RuntimeError("作业库没有已登记的对象引用，拒绝回收对象。")
        # 在途对象可能尚未写入；有效上传租约只用于保留，不参与缺失检查。
        uploading = {
            row[0]
            for row in connection.execute(
                "SELECT digest FROM input_uploads WHERE expires_at>?", (time.time(),)
            )
        }
        protected = required | uploading
        if apply:
            return list(
                prune(protected, older_than=older_than, apply=True, required_references=required)
            )
    # 预览使用读取时的引用快照；远端列表扫描不延长 SQLite 读事务。
    return list(prune(protected, older_than=older_than, apply=False, required_references=required))


class JobStore:
    def __init__(
        self,
        database: Path,
        artifact_root: Path | None = None,
        *,
        artifact_store: Any | None = None,
        max_active_jobs_per_project: int | None = 8,
        max_result_bytes: int = DEFAULT_MAX_RESULT_BYTES,
        max_storage_bytes: int | None = None,
    ) -> None:
        if max_active_jobs_per_project is not None and max_active_jobs_per_project < 1:
            raise ValueError("max_active_jobs_per_project 必须为正数。")
        if max_result_bytes < 1024:
            raise ValueError("max_result_bytes 不能小于 1024。")
        if max_storage_bytes is not None and max_storage_bytes < 1024:
            raise ValueError("max_storage_bytes 不能小于 1024。")
        self.database = database.resolve()
        self.max_active_jobs_per_project = max_active_jobs_per_project
        self.max_result_bytes = max_result_bytes
        self.max_storage_bytes = max_storage_bytes
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self.artifacts = artifact_store or ArtifactStore(
            artifact_root or self.database.parent / "objects"
        )
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            current = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if current > DATABASE_SCHEMA_VERSION:
                raise ValueError(f"不支持的作业数据库版本：{current}")
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._migrate(connection)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    @classmethod
    def from_settings(cls, settings: StudioStorageSettings) -> JobStore:
        """使用同一份配置构造 API 和 worker 的存储。"""

        return cls(
            settings.database,
            artifact_store=create_studio_artifact_store(settings),
            max_active_jobs_per_project=settings.max_active_jobs_per_project,
            max_result_bytes=settings.max_result_bytes,
            max_storage_bytes=settings.max_storage_bytes,
        )

    @staticmethod
    def _migrate(connection: sqlite3.Connection) -> None:
        """在一个事务中完成可重复执行的向前迁移。

        历史作业缺少组织和项目时归入 local/default；缺少结构化输入时视为自然语言作业。
        迁移只做可回滚的加法操作。缺少配置文件的历史作业保留空哈希，worker
        会拒绝执行并要求显式重新提交，避免把未经确认的旧输入静默求解。
        """

        connection.execute(
            """CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at REAL NOT NULL
            )"""
        )
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "jobs" not in tables:
            connection.execute(
                """
                CREATE TABLE jobs (
                    job_id TEXT PRIMARY KEY, request TEXT NOT NULL,
                    use_llm_agents INTEGER NOT NULL, config_path TEXT NOT NULL,
                    cwd TEXT NOT NULL, status TEXT NOT NULL,
                    created_at REAL NOT NULL, started_at REAL, finished_at REAL,
                    heartbeat REAL, token TEXT, pid INTEGER, process_created REAL,
                    error TEXT, error_code TEXT, idempotency_key TEXT UNIQUE,
                    parent_job_id TEXT REFERENCES jobs(job_id), result_hash TEXT,
                    result_bytes INTEGER,
                    cpu_user_seconds REAL, cpu_system_seconds REAL, peak_rss_bytes INTEGER,
                    worker_exit_code INTEGER, case_input_json TEXT,
                    config_hash TEXT NOT NULL, owner TEXT NOT NULL DEFAULT 'local',
                    project_id TEXT NOT NULL DEFAULT 'default',
                    organization TEXT NOT NULL DEFAULT 'local'
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL REFERENCES jobs(job_id), payload TEXT NOT NULL
                )
                """
            )
        else:
            columns = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(jobs)").fetchall()
            }
            if "config_hash" not in columns:
                connection.execute("ALTER TABLE jobs ADD COLUMN config_hash TEXT")
                rows = connection.execute("SELECT job_id,config_path FROM jobs").fetchall()
                for row in rows:
                    config = Path(str(row[1]))
                    value = sha256(config) if config.is_file() else None
                    connection.execute(
                        "UPDATE jobs SET config_hash=? WHERE job_id=?", (value, row[0])
                    )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL REFERENCES jobs(job_id), payload TEXT NOT NULL
                )"""
            )
            if "owner" not in columns:
                connection.execute(
                    "ALTER TABLE jobs ADD COLUMN owner TEXT NOT NULL DEFAULT 'local'"
                )
            if "project_id" not in columns:
                connection.execute(
                    "ALTER TABLE jobs ADD COLUMN project_id TEXT NOT NULL DEFAULT 'default'"
                )
            if "result_bytes" not in columns:
                connection.execute("ALTER TABLE jobs ADD COLUMN result_bytes INTEGER")
            if "cpu_user_seconds" not in columns:
                connection.execute("ALTER TABLE jobs ADD COLUMN cpu_user_seconds REAL")
            if "cpu_system_seconds" not in columns:
                connection.execute("ALTER TABLE jobs ADD COLUMN cpu_system_seconds REAL")
            if "peak_rss_bytes" not in columns:
                connection.execute("ALTER TABLE jobs ADD COLUMN peak_rss_bytes INTEGER")
            if "organization" not in columns:
                connection.execute(
                    "ALTER TABLE jobs ADD COLUMN organization TEXT NOT NULL DEFAULT 'local'"
                )
            if "worker_exit_code" not in columns:
                connection.execute("ALTER TABLE jobs ADD COLUMN worker_exit_code INTEGER")
            if "case_input_json" not in columns:
                connection.execute("ALTER TABLE jobs ADD COLUMN case_input_json TEXT")
        connection.execute("CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, created_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS events_job ON events(job_id, sequence)")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS job_artifacts (
                job_id TEXT NOT NULL REFERENCES jobs(job_id),
                path TEXT NOT NULL,
                digest TEXT NOT NULL,
                size INTEGER NOT NULL CHECK(size >= 0),
                media_type TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY(job_id, path)
            )"""
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS job_artifacts_digest ON job_artifacts(digest)"
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS input_uploads (
                upload_id TEXT PRIMARY KEY,
                digest TEXT NOT NULL,
                expires_at REAL NOT NULL
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS audit_events (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                subject TEXT NOT NULL,
                action TEXT NOT NULL,
                project_id TEXT NOT NULL,
                job_id TEXT,
                outcome TEXT NOT NULL,
                details TEXT NOT NULL
            )"""
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS audit_project ON audit_events(project_id, created_at)"
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS identities (
                subject TEXT PRIMARY KEY,
                organization TEXT NOT NULL,
                roles TEXT NOT NULL,
                projects TEXT NOT NULL,
                api_key_sha256 TEXT NOT NULL UNIQUE,
                active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                expires_at REAL
            )"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS identities_org ON identities(organization)")
        audit_columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(audit_events)").fetchall()
        }
        if "organization" not in audit_columns:
            connection.execute(
                "ALTER TABLE audit_events ADD COLUMN organization TEXT NOT NULL DEFAULT 'local'"
            )
        known = {
            int(row[0])
            for row in connection.execute("SELECT version FROM schema_migrations").fetchall()
        }
        now = time.time()
        connection.executemany(
            "INSERT INTO schema_migrations(version,applied_at) VALUES(?,?)",
            [
                (version, now)
                for version in range(1, DATABASE_SCHEMA_VERSION + 1)
                if version not in known
            ],
        )
        connection.execute(f"PRAGMA user_version={DATABASE_SCHEMA_VERSION}")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.database, timeout=15, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def directory(self, job_id: str) -> Path:
        if len(job_id) != 32 or any(char not in "0123456789abcdef" for char in job_id):
            raise KeyError(job_id)
        return self.database.parent / "jobs" / job_id

    def submit(
        self,
        request: str,
        use_llm_agents: bool,
        config_path: Path,
        *,
        max_queued: int,
        idempotency_key: str | None = None,
        parent_job_id: str | None = None,
        owner: str = "local",
        project_id: str = "default",
        organization: str = "local",
        case_input_json: str | None = None,
        input_file: JobInput | None = None,
    ) -> dict[str, Any]:
        if not organization.strip() or len(organization.strip()) > 128:
            raise ValueError("组织标识必须为 1 到 128 个字符。")
        input_record: tuple[str, str, int, str] | None = None
        if input_file is not None:
            relative = _normalize_artifact_path(input_file.path)
            if not relative.startswith(_INPUT_PREFIX):
                raise ValueError("作业输入必须位于 inputs/ 下。")
            input_record = (
                relative,
                hashlib.sha256(input_file.content).hexdigest(),
                len(input_file.content),
                "application/octet-stream",
            )
        resolved_config = str(config_path.resolve())
        values = (
            request,
            use_llm_agents,
            parent_job_id,
            resolved_config,
            owner,
            project_id,
            organization,
            case_input_json,
        )
        upload_id: str | None = None
        with ExitStack() as release:
            while True:
                with self.transaction() as connection:
                    replay = self._replay_submission(
                        connection, idempotency_key, values, input_record
                    )
                    if replay is not None:
                        return replay
                    # 接收后将源文件恢复到作业目录及独立运行目录。
                    source_copies = 3 if upload_id is None else 2
                    self._ensure_storage_quota(
                        source_copies * input_record[2] if input_record else 0
                    )
                    self._ensure_queue_capacity(connection, max_queued, project_id, organization)
                    if input_record is not None and upload_id is None:
                        upload_id = self._pin_input_upload(connection, input_record[1])
                    else:
                        job_id = uuid4().hex
                        connection.execute(
                            """INSERT INTO jobs (
                                job_id,request,use_llm_agents,config_path,cwd,status,created_at,
                                idempotency_key,parent_job_id,config_hash,owner,project_id,
                                organization,case_input_json)
                                VALUES (?,?,?,?,?,'queued',?,?,?,?,?,?,?,?)""",
                            (
                                job_id,
                                request,
                                int(use_llm_agents),
                                resolved_config,
                                str(Path.cwd()),
                                time.time(),
                                idempotency_key,
                                parent_job_id,
                                sha256(config_path),
                                owner,
                                project_id,
                                organization,
                                case_input_json,
                            ),
                        )
                        if input_record is not None:
                            found = connection.execute(
                                "SELECT 1 FROM input_uploads WHERE upload_id=? AND expires_at>?",
                                (upload_id, time.time()),
                            ).fetchone()
                            if found is None:
                                raise ArtifactTransferError("作业输入上传已超时，请重新提交。")
                            self._register_job_artifacts(connection, job_id, [input_record])
                        break
                assert upload_id is not None and input_file is not None and input_record is not None
                release.callback(self._release_input_upload, upload_id)
                # 远端传输不持有 SQLite 写锁；保留标记防止对象被并发回收。
                if self.artifacts.put_bytes(input_file.content) != input_record[1]:
                    raise ArtifactTransferError("作业输入对象写入后完整性校验失败。")
        return self.get(job_id)

    def _replay_submission(
        self,
        connection: sqlite3.Connection,
        key: str | None,
        values: tuple[str, bool, str | None, str, str, str, str, str | None],
        input_record: tuple[str, str, int, str] | None,
    ) -> dict[str, Any] | None:
        if key is None:
            return None
        existing = connection.execute(
            "SELECT * FROM jobs WHERE idempotency_key=?", (key,)
        ).fetchone()
        if existing is None:
            return None
        if (
            existing["request"],
            bool(existing["use_llm_agents"]),
            existing["parent_job_id"],
            existing["config_path"],
            existing["owner"],
            existing["project_id"],
            existing["organization"],
            existing["case_input_json"],
        ) != values:
            raise IdempotencyError("幂等键已用于不同请求。")
        recorded = self._input_records(connection, str(existing["job_id"]))
        expected = {input_record[0]: input_record[1]} if input_record is not None else {}
        if recorded != expected:
            raise IdempotencyError("幂等键已用于不同作业输入。")
        return dict(existing)

    def _ensure_queue_capacity(
        self, connection: sqlite3.Connection, max_queued: int, project_id: str, organization: str
    ) -> None:
        count = connection.execute("SELECT COUNT(*) FROM jobs WHERE status='queued'").fetchone()[0]
        if count >= max_queued:
            raise QueueFullError("作业队列已满。")
        if self.max_active_jobs_per_project is not None:
            project_count = connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE project_id=? AND status IN "
                "('queued','starting','running','cancelling') AND organization=?",
                (project_id, organization),
            ).fetchone()[0]
            if project_count >= self.max_active_jobs_per_project:
                raise QueueFullError("项目作业配额已满。")

    @staticmethod
    def _pin_input_upload(connection: sqlite3.Connection, digest: str) -> str:
        now = time.time()
        upload_id = uuid4().hex
        connection.execute("DELETE FROM input_uploads WHERE expires_at<=?", (now,))
        connection.execute(
            "INSERT INTO input_uploads(upload_id,digest,expires_at) VALUES (?,?,?)",
            (upload_id, digest, now + _INPUT_UPLOAD_LEASE_SECONDS),
        )
        return upload_id

    def _release_input_upload(self, upload_id: str) -> None:
        with self.transaction() as connection:
            connection.execute("DELETE FROM input_uploads WHERE upload_id=?", (upload_id,))

    def storage_usage_bytes(self) -> int:
        """返回本地 Studio 工作目录内不跟随符号链接的文件总大小。"""

        total = 0
        roots = [self.database.parent]
        artifact_root = getattr(self.artifacts, "root", None)
        if isinstance(artifact_root, Path):
            resolved_artifact_root = artifact_root.resolve()
            if not resolved_artifact_root.is_relative_to(self.database.parent.resolve()):
                roots.append(resolved_artifact_root)
        for root in roots:
            for path in root.rglob("*"):
                if path.is_symlink() or not path.is_file():
                    continue
                total += path.stat().st_size
        return total

    def _ensure_storage_quota(self, projected_bytes: int = 0) -> None:
        if self.max_storage_bytes is None:
            return
        usage = self.storage_usage_bytes()
        if usage + projected_bytes > self.max_storage_bytes:
            raise StorageQuotaError(
                f"Studio 工作目录超过存储配额 {self.max_storage_bytes} 字节"
                f"（当前 {usage} 字节，预计再需 {projected_bytes} 字节）。"
            )

    def get(self, job_id: str) -> dict[str, Any]:
        with self.connect() as connection:
            row = connection.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        return dict(row)

    def list_jobs(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        owner: str | None = None,
        project_id: str | None = None,
        organization: str | None = None,
    ) -> list[dict[str, Any]]:
        """按稳定的创建时间和作业 ID 顺序读取作业。"""

        page = self.list_jobs_page(
            limit=limit,
            offset=offset,
            owner=owner,
            project_id=project_id,
            organization=organization,
        )
        return cast(list[dict[str, Any]], page["items"])

    def list_jobs_page(
        self,
        *,
        limit: int = 50,
        offset: int | None = None,
        cursor: str | None = None,
        owner: str | None = None,
        project_id: str | None = None,
        organization: str | None = None,
    ) -> dict[str, Any]:
        """读取一页作业并返回下一页游标。

        游标以最后一条记录的 ``created_at`` 和 ``job_id`` 定位，后续写入记录不会
        改变已经读取页面的边界。``offset`` 仅用于兼容旧客户端，不能与游标同时使用。
        """

        if not 1 <= limit <= 100:
            raise ValueError("作业查询 limit 必须位于 1 到 100。")
        if offset is not None and offset < 0:
            raise ValueError("作业查询 offset 不能为负数。")
        if offset is not None and cursor is not None:
            raise PageCursorError("offset 和 cursor 不能同时使用。")
        with self.connect() as connection:
            clauses: list[str] = []
            values: list[Any] = []
            if owner is not None:
                clauses.append("owner=?")
                values.append(owner)
            if project_id is not None:
                clauses.append("project_id=?")
                values.append(project_id)
            if organization is not None:
                clauses.append("organization=?")
                values.append(organization)
            if cursor is not None:
                decoded = _decode_page_cursor(cursor, "jobs")
                created_at = decoded.get("created_at")
                job_id = decoded.get("job_id")
                if (
                    not isinstance(created_at, (float, int))
                    or isinstance(created_at, bool)
                    or not math.isfinite(float(created_at))
                    or not isinstance(job_id, str)
                    or not job_id
                ):
                    raise PageCursorError("分页游标无效。")
                if any(
                    decoded.get(key) != value
                    for key, value in {
                        "owner": owner,
                        "project_id": project_id,
                        "organization": organization,
                    }.items()
                ):
                    raise PageCursorError("分页游标与查询范围不一致。")
                clauses.append("(created_at < ? OR (created_at = ? AND job_id > ?))")
                values.extend([float(created_at), float(created_at), job_id])
            where = " WHERE " + " AND ".join(clauses) if clauses else ""
            page_values = [*values, limit + 1]
            if offset is not None:
                page_values.append(offset)
                query = (
                    "SELECT * FROM jobs"
                    + where
                    + " ORDER BY created_at DESC,job_id LIMIT ? OFFSET ?"
                )
            else:
                query = "SELECT * FROM jobs" + where + " ORDER BY created_at DESC,job_id LIMIT ?"
            rows = connection.execute(query, page_values).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        items = [dict(row) for row in rows]
        next_cursor = None
        if has_more and rows:
            last = rows[-1]
            next_cursor = _encode_page_cursor(
                "jobs",
                {
                    "created_at": float(last["created_at"]),
                    "job_id": str(last["job_id"]),
                    "owner": owner,
                    "project_id": project_id,
                    "organization": organization,
                },
            )
        return {"items": items, "next_cursor": next_cursor, "has_more": has_more}

    def authenticate_identity(self, token: str | None) -> Principal:
        """Authenticate a managed identity without storing or returning its token."""

        if token is None or not token.strip():
            raise ValueError("需要有效的 Bearer API key。")
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = time.time()
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM identities WHERE active=1 AND api_key_sha256=? "
                "AND (expires_at IS NULL OR expires_at>?)",
                (digest, now),
            ).fetchone()
        if row is None or not hmac.compare_digest(str(row["api_key_sha256"]), digest):
            raise ValueError("API key 无效。")
        return Principal(
            subject=str(row["subject"]),
            organization=str(row["organization"]),
            roles=frozenset(json.loads(str(row["roles"]))),
            project_ids=frozenset(json.loads(str(row["projects"]))),
        )

    def list_identities(self, *, organization: str | None = None) -> list[dict[str, Any]]:
        """List managed identities without exposing API key digests."""

        with self.connect() as connection:
            if organization is None:
                rows = connection.execute(
                    "SELECT * FROM identities ORDER BY organization,subject"
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM identities WHERE organization=? ORDER BY subject",
                    (organization,),
                ).fetchall()
        return [self._identity_public(row) for row in rows]

    def get_identity(self, subject: str) -> dict[str, Any]:
        return self._identity_public(self._identity_row(subject))

    def create_identity(
        self,
        *,
        subject: str,
        organization: str,
        roles: list[str] | tuple[str, ...],
        projects: list[str] | tuple[str, ...],
        expires_at: float | None = None,
        api_key: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        normalized_subject, normalized_org, normalized_roles, normalized_projects = (
            normalize_identity_fields(
                subject=subject, organization=organization, roles=roles, projects=projects
            )
        )
        secret = api_key.strip() if api_key is not None else "mech_" + secrets.token_urlsafe(32)
        if len(secret) < 16 or any(char.isspace() for char in secret):
            raise ValueError("API key 必须至少包含 16 个非空白字符。")
        expires_at = _validate_identity_expiry(expires_at)
        digest = hashlib.sha256(secret.encode("utf-8")).hexdigest()
        now = time.time()
        with self.transaction() as connection:
            try:
                connection.execute(
                    """INSERT INTO identities
                    (subject,organization,roles,projects,api_key_sha256,active,created_at,updated_at,expires_at)
                    VALUES (?,?,?,?,?,1,?,?,?)""",
                    (
                        normalized_subject,
                        normalized_org,
                        json.dumps(sorted(normalized_roles)),
                        json.dumps(sorted(normalized_projects)),
                        digest,
                        now,
                        now,
                        expires_at,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("主体标识或 API key 已存在。") from exc
            row = connection.execute(
                "SELECT * FROM identities WHERE subject=?", (normalized_subject,)
            ).fetchone()
        if row is None:
            raise RuntimeError("主体创建后无法读取。")
        return self._identity_public(row), secret

    def update_identity(
        self,
        subject: str,
        *,
        organization: str,
        roles: list[str] | tuple[str, ...] | None = None,
        projects: list[str] | tuple[str, ...] | None = None,
        active: bool | None = None,
        expires_at: float | None = None,
        preserve_expires_at: bool = False,
    ) -> dict[str, Any]:
        current = self._identity_row(subject)
        next_roles = roles if roles is not None else tuple(json.loads(str(current["roles"])))
        next_projects = (
            projects if projects is not None else tuple(json.loads(str(current["projects"])))
        )
        _, normalized_org, normalized_roles, normalized_projects = normalize_identity_fields(
            subject=subject,
            organization=organization,
            roles=next_roles,
            projects=next_projects,
        )
        next_active = int(bool(current["active"])) if active is None else int(active)
        next_expires_at = (
            float(current["expires_at"])
            if preserve_expires_at and current["expires_at"] is not None
            else _validate_identity_expiry(expires_at)
        )
        with self.transaction() as connection:
            connection.execute(
                """UPDATE identities SET organization=?,roles=?,projects=?,active=?,
                    updated_at=?,expires_at=? WHERE subject=?""",
                (
                    normalized_org,
                    json.dumps(sorted(normalized_roles)),
                    json.dumps(sorted(normalized_projects)),
                    next_active,
                    time.time(),
                    next_expires_at,
                    subject,
                ),
            )
            row = connection.execute(
                "SELECT * FROM identities WHERE subject=?", (subject,)
            ).fetchone()
        if row is None:
            raise RuntimeError("主体更新后无法读取。")
        return self._identity_public(row)

    def rotate_identity(self, subject: str) -> tuple[dict[str, Any], str]:
        self._identity_row(subject)
        secret = "mech_" + secrets.token_urlsafe(32)
        digest = hashlib.sha256(secret.encode("utf-8")).hexdigest()
        with self.transaction() as connection:
            connection.execute(
                "UPDATE identities SET api_key_sha256=?,updated_at=? WHERE subject=?",
                (digest, time.time(), subject),
            )
            row = connection.execute(
                "SELECT * FROM identities WHERE subject=?", (subject,)
            ).fetchone()
        if row is None:
            raise RuntimeError("主体轮换后无法读取。")
        return self._identity_public(row), secret

    def disable_identity(self, subject: str) -> dict[str, Any]:
        with self.transaction() as connection:
            cursor = connection.execute(
                "UPDATE identities SET active=0,updated_at=? WHERE subject=?",
                (time.time(), subject),
            )
            if cursor.rowcount != 1:
                raise KeyError(subject)
            row = connection.execute(
                "SELECT * FROM identities WHERE subject=?", (subject,)
            ).fetchone()
        if row is None:
            raise RuntimeError("主体停用后无法读取。")
        return self._identity_public(row)

    def _identity_row(self, subject: str) -> sqlite3.Row:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM identities WHERE subject=?", (subject,)
            ).fetchone()
        if row is None:
            raise KeyError(subject)
        return cast(sqlite3.Row, row)

    @staticmethod
    def _identity_public(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "subject": str(row["subject"]),
            "organization": str(row["organization"]),
            "roles": sorted(json.loads(str(row["roles"]))),
            "projects": sorted(json.loads(str(row["projects"]))),
            "active": bool(row["active"]),
            "created_at": iso_time(float(row["created_at"])),
            "updated_at": iso_time(float(row["updated_at"])),
            "expires_at": iso_time(float(row["expires_at"])) if row["expires_at"] else None,
        }

    def active(self) -> list[dict[str, Any]]:
        with self.connect() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM jobs WHERE status IN ('starting','running','cancelling')"
                )
            ]

    def claim(self, max_workers: int) -> dict[str, Any] | None:
        with self.transaction() as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE status IN ('starting','running','cancelling')"
            ).fetchone()[0]
            if count >= max_workers:
                return None
            row = connection.execute(
                "SELECT job_id FROM jobs WHERE status='queued' ORDER BY created_at,job_id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            job_id = str(row[0])
            connection.execute(
                "UPDATE jobs SET status='starting',token=?,started_at=?,heartbeat=? WHERE job_id=?",
                (uuid4().hex, time.time(), time.time(), job_id),
            )
        return self.get(job_id)

    def register(self, job_id: str, token: str, pid: int, created: float) -> bool:
        with self.transaction() as connection:
            cursor = connection.execute(
                """UPDATE jobs SET pid=?,process_created=?,heartbeat=?,
                status=CASE WHEN status='starting' THEN 'running' ELSE status END
                WHERE job_id=? AND token=?
                AND status IN ('starting','cancelling') AND pid IS NULL""",
                (pid, created, time.time(), job_id, token),
            )
            return cursor.rowcount == 1

    def heartbeat(self, job_id: str, token: str) -> None:
        with self.connect() as connection:
            cursor = connection.execute(
                "UPDATE jobs SET heartbeat=? WHERE job_id=? AND token=? AND status='running'",
                (time.time(), job_id, token),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("作业已停止接受 worker 心跳。")

    def event(self, job_id: str, token: str, payload: dict[str, Any]) -> None:
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT status,token FROM jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            if row is None or row["token"] != token or row["status"] != "running":
                raise RuntimeError("作业已停止接受进度事件。")
            connection.execute(
                "INSERT INTO events (job_id,payload) VALUES (?,?)",
                (job_id, json.dumps(payload, ensure_ascii=False)),
            )
            connection.execute(
                """DELETE FROM events WHERE job_id=? AND sequence NOT IN (
                SELECT sequence FROM events WHERE job_id=? ORDER BY sequence DESC LIMIT 256)""",
                (job_id, job_id),
            )

    def audit(
        self,
        *,
        subject: str,
        action: str,
        project_id: str,
        outcome: str,
        organization: str = "local",
        job_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        """记录不含凭据和原始请求的主体操作审计事件。"""

        if not subject or not action or not project_id or not organization or not outcome:
            raise ValueError("审计事件主体、动作、项目、组织和结果不能为空。")
        payload = json.dumps(details or {}, ensure_ascii=False, sort_keys=True)
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO audit_events
                (created_at,subject,action,project_id,organization,job_id,outcome,details)
                VALUES (?,?,?,?,?,?,?,?)""",
                (time.time(), subject, action, project_id, organization, job_id, outcome, payload),
            )

    def list_audit_events(
        self,
        *,
        limit: int = 100,
        project_id: str | None = None,
        organization: str | None = None,
    ) -> list[dict[str, Any]]:
        """按递减序列号读取审计事件。"""

        page = self.list_audit_events_page(
            limit=limit, project_id=project_id, organization=organization
        )
        return cast(list[dict[str, Any]], page["items"])

    def list_audit_events_page(
        self,
        *,
        limit: int = 100,
        cursor: str | None = None,
        project_id: str | None = None,
        organization: str | None = None,
    ) -> dict[str, Any]:
        """按递减序列号读取审计事件并返回下一页游标。"""

        if not 1 <= limit <= 1000:
            raise ValueError("审计查询 limit 必须位于 1 到 1000。")
        with self.connect() as connection:
            clauses: list[str] = []
            values: list[Any] = []
            if project_id is not None:
                clauses.append("project_id=?")
                values.append(project_id)
            if organization is not None:
                clauses.append("organization=?")
                values.append(organization)
            if cursor is not None:
                decoded = _decode_page_cursor(cursor, "audit")
                sequence = decoded.get("sequence")
                if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 1:
                    raise PageCursorError("分页游标无效。")
                if any(
                    decoded.get(key) != value
                    for key, value in {
                        "project_id": project_id,
                        "organization": organization,
                    }.items()
                ):
                    raise PageCursorError("分页游标与查询范围不一致。")
                clauses.append("sequence < ?")
                values.append(sequence)
            where = " WHERE " + " AND ".join(clauses) if clauses else ""
            rows = connection.execute(
                "SELECT * FROM audit_events" + where + " ORDER BY sequence DESC LIMIT ?",
                (*values, limit + 1),
            ).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        items = [
            {
                **dict(row),
                "details": json.loads(str(row["details"])),
                "created_at": iso_time(float(row["created_at"])),
            }
            for row in rows
        ]
        next_cursor = None
        if has_more and rows:
            next_cursor = _encode_page_cursor(
                "audit",
                {
                    "sequence": int(rows[-1]["sequence"]),
                    "project_id": project_id,
                    "organization": organization,
                },
            )
        return {"items": items, "next_cursor": next_cursor, "has_more": has_more}

    def cancel(self, job_id: str) -> bool:
        """登记取消；返回此调用是否直接取消了排队中的作业。"""

        with self.transaction() as connection:
            row = connection.execute("SELECT status FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            if row[0] == "queued":
                connection.execute(
                    "UPDATE jobs SET status='cancelled',finished_at=? WHERE job_id=?",
                    (time.time(), job_id),
                )
                return True
            if row[0] in ACTIVE:
                connection.execute("UPDATE jobs SET status='cancelling' WHERE job_id=?", (job_id,))
            return False

    def prune_artifacts(self, *, older_than: float, apply: bool = False) -> list[str]:
        """列出或回收早于阈值且没有作业或上传引用的对象。"""

        return prune_studio_artifacts(
            self.database, self.artifacts, older_than=older_than, apply=apply
        )

    @staticmethod
    def _input_records(connection: sqlite3.Connection, job_id: str) -> dict[str, str]:
        return {
            str(row[0]): str(row[1])
            for row in connection.execute(
                "SELECT path,digest FROM job_artifacts WHERE job_id=? AND path GLOB ?",
                (job_id, _INPUT_PREFIX + "*"),
            )
        }

    def write_job_manifest(self, job_id: str, status: str, details: dict[str, Any]) -> Path:
        """将不可变输入与工作产物纳入同一清单，包括未启动即取消的作业。"""

        with self.connect() as connection:
            inputs = self._input_records(connection, job_id)
        for relative in inputs:
            self.materialize_artifact(job_id, relative)
        return write_manifest(self.directory(job_id), status=status, details=details)

    def _archive_job_artifacts(self, job_id: str) -> list[tuple[str, str, int, str]]:
        """校验归档文件，返回可在终态事务中登记的路径、摘要、大小和媒体类型。"""

        directory = self.directory(job_id)
        directory.mkdir(parents=True, exist_ok=True)
        records = artifact_records(directory)
        manifest = directory / "manifest.json"
        if manifest.is_file():
            records.append(
                {
                    "path": "manifest.json",
                    "size": manifest.stat().st_size,
                    "sha256": sha256(manifest),
                }
            )
        records = [item for item in records if not str(item["path"]).endswith((".tmp", ".log"))]
        with self.connect() as connection:
            inputs = self._input_records(connection, job_id)
        archived: list[tuple[str, str, int, str]] = []
        for item in records:
            relative = _normalize_artifact_path(str(item["path"]))
            if relative.startswith(_INPUT_PREFIX):
                if inputs.get(relative) != item["sha256"]:
                    raise ValueError(f"工作副本与作业输入摘要不一致：{relative}")
                continue
            path = directory.joinpath(*relative.split("/"))
            if path.is_symlink() or not path.is_file():
                continue
            digest = self.artifacts.put_file(path)
            expected = str(item["sha256"])
            if digest != expected or path.stat().st_size != int(item["size"]):
                raise ValueError(f"作业对象摘要不一致：{relative}")
            media_type = mimetypes.guess_type(relative)[0] or "application/octet-stream"
            archived.append((relative, digest, int(item["size"]), media_type))
        return archived

    @staticmethod
    def _register_job_artifacts(
        connection: sqlite3.Connection,
        job_id: str,
        archived: list[tuple[str, str, int, str]],
    ) -> None:
        # 更新终态产物时保留已经入队并可独立校验的输入引用。
        connection.execute(
            "DELETE FROM job_artifacts WHERE job_id=? AND path NOT GLOB ?",
            (job_id, _INPUT_PREFIX + "*"),
        )
        created_at = time.time()
        connection.executemany(
            """INSERT INTO job_artifacts (job_id,path,digest,size,media_type,created_at)
            VALUES (?,?,?,?,?,?)""",
            [(job_id, *record, created_at) for record in archived],
        )

    def list_artifacts(self, job_id: str) -> list[dict[str, Any]]:
        """返回作业对象的安全相对路径、摘要、大小和媒体类型。"""

        job = self.get(job_id)
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT path,digest,size,media_type,created_at FROM job_artifacts "
                "WHERE job_id=? ORDER BY path",
                (job_id,),
            ).fetchall()
        if not rows and job.get("result_hash"):
            # 迁移前的历史作业只有 result_hash；保留兼容读取，不伪造其他对象。
            return [
                {
                    "path": "result.json",
                    "sha256": str(job["result_hash"]),
                    "size": int(job.get("result_bytes") or 0),
                    "media_type": "application/json",
                    "created_at": iso_time(float(job.get("finished_at") or job["created_at"])),
                }
            ]
        return [
            {
                "path": str(row["path"]),
                "sha256": str(row["digest"]),
                "size": int(row["size"]),
                "media_type": str(row["media_type"]),
                "created_at": iso_time(float(row["created_at"])),
            }
            for row in rows
        ]

    def index_artifacts(self, job_id: str) -> None:
        """为已结束作业刷新对象索引。"""

        with self.transaction() as connection:
            row = connection.execute("SELECT status FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            if str(row["status"]) not in TERMINAL:
                raise ValueError("只有终态作业可以登记对象。")
            self._register_job_artifacts(connection, job_id, self._archive_job_artifacts(job_id))

    def materialize_artifact(self, job_id: str, relative_path: str) -> Path:
        """校验并恢复一个作业对象到其受控工作目录。"""

        normalized = _normalize_artifact_path(relative_path)
        self.get(job_id)
        records = {item["path"]: item for item in self.list_artifacts(job_id)}
        record = records.get(normalized)
        if record is None:
            raise KeyError(relative_path)
        digest = str(record["sha256"])
        directory = self.directory(job_id)
        destination = directory.joinpath(*normalized.split("/"))
        try:
            destination.resolve(strict=False).relative_to(directory.resolve())
        except ValueError as exc:
            raise ValueError("对象路径越界。") from exc
        current = directory
        for part in normalized.split("/"):
            current = current / part
            if current.is_symlink() and current != destination:
                raise ValueError("对象路径包含符号链接。")
        if destination.is_file() and sha256(destination) == digest:
            return destination
        self.artifacts.get_file(digest, destination)
        if not destination.is_file() or sha256(destination) != digest:
            raise ValueError("对象恢复后完整性校验失败。")
        return destination

    @staticmethod
    def _may_finish(
        connection: sqlite3.Connection,
        job_id: str,
        token: str,
        status: str,
        require_unregistered: bool,
    ) -> bool:
        row = connection.execute(
            "SELECT token,status,pid FROM jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        if row is None or row["token"] != token or row["status"] not in ACTIVE:
            return False
        if require_unregistered and row["pid"] is not None:
            return False
        # 取消请求先进入数据库时，只有调度器能提交取消终态。
        return row["status"] != "cancelling" or status == "cancelled"

    def finish(
        self,
        job_id: str,
        token: str,
        status: str,
        *,
        error: str | None = None,
        error_code: str | None = None,
        result: dict[str, Any] | None = None,
        resources: dict[str, float | int] | None = None,
        worker_exit_code: int | None = None,
        require_unregistered: bool = False,
        record_evidence: bool = False,
    ) -> bool:
        """准备结果和证据；在同一短事务登记对象引用并提交终态。"""

        if status not in TERMINAL:
            raise ValueError(status)
        with self.connect() as connection:
            if not self._may_finish(connection, job_id, token, status, require_unregistered):
                return False
        resources = resources or {}
        cpu_user_seconds = _nonnegative_float(resources.get("cpu_user_seconds"))
        cpu_system_seconds = _nonnegative_float(resources.get("cpu_system_seconds"))
        peak_rss_bytes = _nonnegative_int(resources.get("peak_rss_bytes"))
        if worker_exit_code is not None and (
            isinstance(worker_exit_code, bool)
            or not isinstance(worker_exit_code, int)
            or not -(2**31) <= worker_exit_code <= 2**32 - 1
        ):
            raise ValueError("worker_exit_code 必须是带符号 32 位或 Windows 32 位退出码。")

        directory = self.directory(job_id)
        result_path = directory / "result.json"
        result_bytes = None
        if result is not None:
            atomic_json(result_path, result)
            result_bytes = result_path.stat().st_size
            if result_bytes > self.max_result_bytes:
                result_path.unlink()
                result_bytes = None
                status, error_code = "failed", "result_too_large"
                error = f"作业结果超过配置上限 {self.max_result_bytes} 字节。"
        if status == "succeeded" and self.max_storage_bytes is not None:
            usage = self.storage_usage_bytes()
            if usage > self.max_storage_bytes:
                if result_bytes is not None:
                    result_path.unlink()
                    result_bytes = None
                status, error_code = "failed", "storage_quota_exceeded"
                error = (
                    f"Studio 工作目录超过存储配额 {self.max_storage_bytes} 字节"
                    f"（当前 {usage} 字节）。"
                )

        details: dict[str, Any] = {"job_id": job_id, "error_code": error_code, "error": error}
        if worker_exit_code is not None:
            details["worker_exit_code"] = worker_exit_code
        result_hash = None
        # 归档期间不持有写锁，心跳和取消请求可以继续提交。
        try:
            if record_evidence:
                self.write_job_manifest(job_id, status, details)
            archived = self._archive_job_artifacts(job_id)
            if result_bytes is not None:
                result_hash = next(
                    (record[1] for record in archived if record[0] == "result.json"), None
                )
                if result_hash is None:
                    raise ValueError("结果文件未登记到作业对象清单。")
        except (ArtifactTransferError, OSError, ValueError) as exc:
            # 归档失败保留本地证据，数据库不引用未完整归档的对象。
            archived, result_hash, result_bytes = [], None, None
            archive_error = f"作业产物归档失败：{public_value(str(exc), sanitize_paths=True)}"
            status = "failed" if status == "succeeded" else status
            error_code = error_code or "artifact_archive_failed"
            error = f"{error}；{archive_error}" if error else archive_error
            if record_evidence:
                details.update(error_code=error_code, error=error, archive_error=archive_error)
                write_manifest(directory, status=status, details=details)

        with self.transaction() as connection:
            if not self._may_finish(connection, job_id, token, status, require_unregistered):
                return False
            self._register_job_artifacts(connection, job_id, archived)
            connection.execute(
                """UPDATE jobs SET status=?,finished_at=?,error=?,error_code=?,
                result_hash=?,result_bytes=?,cpu_user_seconds=?,cpu_system_seconds=?,
                peak_rss_bytes=?,worker_exit_code=? WHERE job_id=?""",
                (
                    status,
                    time.time(),
                    error,
                    error_code,
                    result_hash,
                    result_bytes,
                    cpu_user_seconds,
                    cpu_system_seconds,
                    peak_rss_bytes,
                    worker_exit_code,
                    job_id,
                ),
            )
            return True

    @staticmethod
    def _input_kind(case_input_json: str | None) -> Literal["text", "case", "cad"]:
        if case_input_json is None:
            return "text"
        # 旧结构化案例没有 kind；损坏的正文由 worker 或重试入口拒绝。
        try:
            document = json.loads(case_input_json)
        except json.JSONDecodeError:
            return "case"
        return "cad" if isinstance(document, dict) and document.get("kind") == "cad" else "case"

    def payload(self, job: dict[str, Any], *, include_result: bool = True) -> dict[str, Any]:
        result = None
        if include_result and job["result_hash"]:
            path = self.directory(job["job_id"]) / "result.json"
            digest = str(job["result_hash"])
            if path.is_file():
                if not self.artifacts.verify(digest):
                    raise ValueError("作业结果对象缺失或完整性校验失败。")
            else:
                # get_file 校验用于恢复的字节，不需要先完整下载一次做校验。
                self.artifacts.get_file(digest, path)
            try:
                content = path.read_bytes()
            except FileNotFoundError as exc:
                raise ValueError("作业结果文件缺失。") from exc
            if hashlib.sha256(content).hexdigest() != digest:
                raise ValueError("作业结果文件完整性校验失败。")
            result = json.loads(content)
        with self.connect() as connection:
            events = [
                json.loads(row[0])
                for row in connection.execute(
                    "SELECT payload FROM events WHERE job_id=? ORDER BY sequence", (job["job_id"],)
                )
            ]
        return {
            **{
                key: job[key]
                for key in (
                    "job_id",
                    "request",
                    "status",
                    "error",
                    "error_code",
                    "parent_job_id",
                    "worker_exit_code",
                )
            },
            "use_llm_agents": bool(job["use_llm_agents"]),
            "input_kind": self._input_kind(job.get("case_input_json")),
            "owner": job["owner"],
            "project_id": job["project_id"],
            "organization": job["organization"],
            **{key: iso_time(job[key]) for key in ("created_at", "started_at", "finished_at")},
            "duration_ms": int(((job["finished_at"] or time.time()) - job["started_at"]) * 1000)
            if job["started_at"]
            else None,
            "result_bytes": job.get("result_bytes"),
            "resources": {
                "cpu_user_seconds": job.get("cpu_user_seconds"),
                "cpu_system_seconds": job.get("cpu_system_seconds"),
                "peak_rss_bytes": job.get("peak_rss_bytes"),
            },
            "artifacts": self.list_artifacts(str(job["job_id"])),
            "result": result,
            "events": events,
        }

    def metrics(
        self,
        *,
        project_id: str | None = None,
        owner: str | None = None,
        organization: str | None = None,
    ) -> dict[str, Any]:
        """返回从持久化作业和证据状态计算的脱敏运行指标。

        指标只包含计数、时长、大小、错误码和 worker 资源用量，不返回请求文本、文件路径、
        主体凭据或原始诊断。所有时间均以秒为单位，统计范围由项目和主体过滤条件决定，
        因而在服务重启后仍保持一致的历史口径。
        """

        clauses: list[str] = []
        values: list[Any] = []
        if project_id is not None:
            clauses.append("project_id=?")
            values.append(project_id)
        if owner is not None:
            clauses.append("owner=?")
            values.append(owner)
        if organization is not None:
            clauses.append("organization=?")
            values.append(organization)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self.connect() as connection:
            status_rows = connection.execute(
                "SELECT status,COUNT(*) AS count FROM jobs" + where + " GROUP BY status",
                values,
            ).fetchall()
            aggregate = connection.execute(
                """SELECT COUNT(*) AS total,
                    AVG(CASE WHEN started_at IS NOT NULL THEN started_at-created_at END) AS wait,
                    AVG(CASE WHEN finished_at IS NOT NULL AND started_at IS NOT NULL
                        THEN finished_at-started_at END) AS execution,
                    COALESCE(SUM(result_bytes),0) AS result_bytes,
                    COUNT(result_hash) AS result_objects,
                    SUM(cpu_user_seconds) AS cpu_user,
                    SUM(cpu_system_seconds) AS cpu_system,
                    MAX(peak_rss_bytes) AS peak_rss,
                    COUNT(cpu_user_seconds) AS measured_resources
                    FROM jobs"""
                + where,
                values,
            ).fetchone()
            failure_rows = connection.execute(
                "SELECT COALESCE(error_code,'unknown') AS code,COUNT(*) AS count FROM jobs"
                + (where + " AND " if where else " WHERE ")
                + "status IN ('failed','interrupted') GROUP BY COALESCE(error_code,'unknown')"
                + " ORDER BY code",
                values,
            ).fetchall()
            queued = connection.execute(
                "SELECT COUNT(*) AS count,MIN(created_at) AS oldest FROM jobs"
                + (where + " AND " if where else " WHERE ")
                + "status='queued'",
                values,
            ).fetchone()
            evidence_rows = connection.execute(
                "SELECT job_id,status FROM jobs"
                + (where + " AND " if where else " WHERE ")
                + "status IN ('succeeded','failed','cancelled','interrupted')",
                values,
            ).fetchall()
        now = time.time()
        storage: dict[str, Any]
        try:
            workspace_bytes = self.storage_usage_bytes()
        except OSError:
            workspace_bytes = None
        try:
            disk = shutil.disk_usage(self.database.parent)
            storage = {
                "available": True,
                "filesystem_total_bytes": int(disk.total),
                "filesystem_used_bytes": int(disk.used),
                "filesystem_free_bytes": int(disk.free),
                "workspace_bytes": workspace_bytes,
                "quota_bytes": self.max_storage_bytes,
                "over_quota": (
                    workspace_bytes is not None
                    and self.max_storage_bytes is not None
                    and workspace_bytes > self.max_storage_bytes
                ),
                "result_bytes": int(aggregate["result_bytes"] or 0),
            }
        except OSError:
            storage = {
                "available": False,
                "filesystem_total_bytes": None,
                "filesystem_used_bytes": None,
                "filesystem_free_bytes": None,
                "workspace_bytes": workspace_bytes,
                "quota_bytes": self.max_storage_bytes,
                "over_quota": (
                    workspace_bytes is not None
                    and self.max_storage_bytes is not None
                    and workspace_bytes > self.max_storage_bytes
                ),
                "result_bytes": int(aggregate["result_bytes"] or 0),
            }
        evidence = {"checked": 0, "valid": 0, "invalid": 0, "missing": 0}
        for row in evidence_rows:
            evidence["checked"] += 1
            manifest = self.directory(str(row["job_id"])) / "manifest.json"
            if not manifest.is_file():
                evidence["missing"] += 1
            else:
                try:
                    invalid = verify_manifest(manifest)
                except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
                    invalid = ["invalid_manifest"]
                if invalid:
                    evidence["invalid"] += 1
                else:
                    evidence["valid"] += 1
        statuses = {str(row["status"]): int(row["count"]) for row in status_rows}
        return {
            "scope": {"organization": organization, "project_id": project_id, "owner": owner},
            "generated_at": iso_time(now),
            "jobs": {
                "total": int(aggregate["total"] or 0),
                "by_status": statuses,
                "queued": int(queued["count"] or 0),
                "oldest_queued_age_seconds": (
                    max(0.0, now - float(queued["oldest"]))
                    if queued["oldest"] is not None
                    else None
                ),
                "average_wait_seconds": (
                    max(0.0, float(aggregate["wait"])) if aggregate["wait"] is not None else None
                ),
                "average_execution_seconds": (
                    max(0.0, float(aggregate["execution"]))
                    if aggregate["execution"] is not None
                    else None
                ),
            },
            "failures_by_code": {str(row["code"]): int(row["count"]) for row in failure_rows},
            "results": {
                "object_count": int(aggregate["result_objects"] or 0),
                "bytes": int(aggregate["result_bytes"] or 0),
            },
            "storage": storage,
            "resources": {
                "measurement_scope": "worker_process_and_available_descendants",
                "measured_jobs": int(aggregate["measured_resources"] or 0),
                "cpu_user_seconds": float(aggregate["cpu_user"] or 0.0),
                "cpu_system_seconds": float(aggregate["cpu_system"] or 0.0),
                "peak_rss_bytes": (
                    int(aggregate["peak_rss"]) if aggregate["peak_rss"] is not None else None
                ),
            },
            "evidence": evidence,
        }
