"""内容寻址对象存储及完整性校验。"""

from __future__ import annotations

import hashlib
import io
import math
import os
import shutil
import stat
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, Literal

from mechagent.core.paths import atomic_output_path, is_link_stat
from mechagent.evidence import sha256

if TYPE_CHECKING:
    from mechagent.config import StudioStorageSettings

ArtifactIntegrity = Literal["valid", "missing", "invalid"]
_HEX_DIGITS = frozenset("0123456789abcdef")


class ArtifactTransferError(RuntimeError):
    """对象存储未能完成访问或传输。"""


class ArtifactPruneError(ArtifactTransferError):
    """删除被中断，记录后端已确认的对象摘要。"""

    def __init__(self, digest: str, deleted: list[str]) -> None:
        self.digest = digest
        self.deleted = tuple(deleted)
        super().__init__(f"对象回收中断：{digest}；已删除 {len(deleted)} 个对象。")


class ArtifactStore:
    """以 SHA-256 为对象身份的不可变本地存储。

    对象路径只由摘要生成，输入路径不会参与目标路径拼接，因此不会把
    作业产物写出存储根目录。重复对象只保留一份内容。
    """

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.objects = self.root / "objects"

    def put_file(self, source: Path) -> str:
        if not source.is_file():
            raise FileNotFoundError(source)
        digest = sha256(source)
        destination = self.path_for(digest)
        if destination.is_file() and sha256(destination) == digest:
            return digest
        with atomic_output_path(destination) as temporary:
            shutil.copyfile(source, temporary)
            if sha256(temporary) != digest:
                raise ValueError("对象写入后完整性校验失败。")
        return digest

    def put_bytes(self, content: bytes) -> str:
        digest = hashlib.sha256(content).hexdigest()
        destination = self.path_for(digest)
        if destination.is_file() and sha256(destination) == digest:
            return digest
        with atomic_output_path(destination) as temporary:
            temporary.write_bytes(content)
            if sha256(temporary) != digest:
                raise ValueError("对象写入后完整性校验失败。")
        return digest

    def path_for(self, digest: str) -> Path:
        _validate_digest(digest)
        return self.objects / digest[:2] / digest[2:]

    def get_file(self, digest: str, destination: Path) -> Path:
        source = self.path_for(digest)
        if not source.is_file() or sha256(source) != digest:
            raise ValueError("对象缺失或完整性校验失败。")
        destination = destination.resolve()
        if destination == source:
            # 对象存储是不可变的；目标已经是对象本身时不能执行移动。
            return source
        with atomic_output_path(destination) as temporary:
            shutil.copyfile(source, temporary)
            if sha256(temporary) != digest:
                raise ValueError("对象恢复后完整性校验失败。")
        return destination

    def check_integrity(self, digest: str) -> ArtifactIntegrity:
        """区分摘要匹配、对象缺失和内容不匹配。"""

        path = self.path_for(digest)
        if not path.is_file():
            return "missing"
        try:
            return "valid" if sha256(path) == digest else "invalid"
        except FileNotFoundError:
            return "missing"

    def verify(self, digest: str) -> bool:
        return self.check_integrity(digest) == "valid"

    def prune_unreferenced(
        self,
        referenced: set[str],
        *,
        older_than: float,
        apply: bool = False,
        required_references: set[str] | None = None,
    ) -> list[str]:
        """列出或删除早于阈值且没有数据库引用的对象。

        ``apply=False`` 只返回候选摘要；调用方必须显式传入 ``apply=True`` 才会删除。
        无法解析为摘要的临时文件会被保留并交由独立清理流程处理。
        """

        cutoff = _validate_prune_time(older_than)
        missing = _normalized_references(required_references or set())
        protected = _normalized_references(referenced) | missing
        candidates: dict[str, tuple[Path, os.stat_result]] = {}
        shards = self.objects.iterdir() if _retention_directory(self.objects) else ()
        for shard in shards:
            if len(shard.name) != 2 or not set(shard.name) <= _HEX_DIGITS:
                continue
            if not _retention_directory(shard):
                continue
            for path in shard.iterdir():
                digest = _sharded_digest(f"{shard.name}/{path.name}")
                if digest is None or (digest in protected and digest not in missing):
                    continue
                info = path.lstat()
                if is_link_stat(info) or not stat.S_ISREG(info.st_mode):
                    continue
                if digest in missing:
                    missing.remove(digest)
                elif info.st_mtime < cutoff:
                    candidates[digest] = path, info
        _require_complete_inventory(missing)
        ordered = sorted(candidates)
        if not apply:
            return ordered

        deleted: list[str] = []
        for digest in ordered:
            path, scanned = candidates[digest]
            try:
                if not _retention_directory(self.objects) or not _retention_directory(path.parent):
                    raise ValueError("回收目录已变化。")
                current = path.lstat()
                # 并发读取可改变访问时间；只比较文件身份、长度和修改时间。
                if (
                    is_link_stat(current)
                    or not stat.S_ISREG(current.st_mode)
                    or not os.path.samestat(scanned, current)
                    or (scanned.st_mtime_ns, scanned.st_size)
                    != (current.st_mtime_ns, current.st_size)
                ):
                    raise ValueError("待回收对象已变化。")
                path.unlink()
            except (OSError, ValueError) as exc:
                raise ArtifactPruneError(digest, deleted) from exc
            deleted.append(digest)
        return deleted


def _validate_digest(value: str) -> None:
    if not _is_digest(value):
        raise ValueError("对象摘要必须是 64 位小写 SHA-256。")


def _is_digest(value: str) -> bool:
    return len(value) == 64 and set(value) <= _HEX_DIGITS


def _normalized_references(referenced: set[str]) -> set[str]:
    normalized = {str(value).strip().lower() for value in referenced}
    invalid = sorted(value for value in normalized if not _is_digest(value))
    if invalid:
        raise ValueError("对象引用包含无效 SHA-256: " + ", ".join(invalid[:3]))
    return normalized


def _require_complete_inventory(missing: set[str]) -> None:
    if missing:
        raise ArtifactTransferError(
            f"对象存储缺少 {len(missing)} 个作业引用对象，拒绝回收；缺失示例：{min(missing)}。"
        )


def _validate_prune_time(value: float) -> float:
    cutoff = float(value)
    if not math.isfinite(cutoff) or cutoff < 0:
        raise ValueError("对象保留时间阈值必须是非负有限 Unix 时间戳。")
    return cutoff


def _sharded_digest(relative: str) -> str | None:
    """只识别当前对象存储的两级 SHA-256 路径。"""

    shard, _, suffix = relative.partition("/")
    digest = shard + suffix
    return digest if len(shard) == 2 and len(suffix) == 62 and _is_digest(digest) else None


def _retention_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if is_link_stat(info):
        raise ValueError(f"对象回收目录包含符号链接或重解析点：{path}")
    return stat.S_ISDIR(info.st_mode)


def _s3_last_modified(value: object) -> float:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ArtifactTransferError("S3 对象清单缺少有效的 LastModified。")
    return value.timestamp()


class S3ArtifactStore:
    """S3 兼容对象存储实现，保持与 ``ArtifactStore`` 相同的最小契约。

    对象键由前缀和摘要组成。一次 GetObject 响应提供元数据和待校验的内容；
    恢复时将同一字节流写入暂存文件，通过校验后原子发布。生产客户端使用
    ``mechagent[s3]`` 和 boto3 标准凭据链。
    """

    def __init__(
        self,
        bucket: str,
        prefix: str = "mechagent/",
        *,
        client: Any = None,
        endpoint_url: str = "",
        region_name: str = "",
    ) -> None:
        if not bucket.strip():
            raise ValueError("S3 bucket 不能为空。")
        self.bucket = bucket.strip()
        self.prefix = prefix.strip("/")
        self.endpoint_url = endpoint_url.strip()
        self.region_name = region_name.strip()
        if client is None:
            try:
                import boto3
            except ImportError as exc:
                raise RuntimeError("S3 对象存储需要安装 mechagent[s3]。") from exc
            client_kwargs: dict[str, str] = {}
            if self.endpoint_url:
                client_kwargs["endpoint_url"] = self.endpoint_url
            if self.region_name:
                client_kwargs["region_name"] = self.region_name
            client = boto3.client("s3", **client_kwargs)
        self.client = client

    @property
    def _object_prefix(self) -> str:
        return f"{self.prefix}/objects/" if self.prefix else "objects/"

    def _key(self, digest: str) -> str:
        _validate_digest(digest)
        return f"{self._object_prefix}{digest[:2]}/{digest[2:]}"

    def path_for(self, digest: str) -> str:
        return f"s3://{self.bucket}/{self._key(digest)}"

    def put_file(self, source: Path) -> str:
        if not source.is_file():
            raise FileNotFoundError(source)
        return self._put(sha256(source), source)

    def put_bytes(self, content: bytes) -> str:
        return self._put(hashlib.sha256(content).hexdigest(), content)

    def _put(self, digest: str, source: Path | bytes) -> str:
        key = self._key(digest)
        if self._read_object(digest, confirm_missing_for_write=True) == "valid":
            return digest
        options = {"Metadata": {"sha256": digest}}
        try:
            if isinstance(source, Path):
                self.client.upload_file(str(source), self.bucket, key, ExtraArgs=options)
            else:
                self.client.upload_fileobj(io.BytesIO(source), self.bucket, key, ExtraArgs=options)
        except Exception as exc:
            raise ArtifactTransferError("S3 对象写入请求失败。") from exc
        if not self.verify(digest):
            raise ValueError("S3 对象写入后内容校验失败。")
        return digest

    def _read_object(
        self,
        digest: str,
        output: IO[bytes] | None = None,
        *,
        confirm_missing_for_write: bool = False,
    ) -> ArtifactIntegrity:
        """读取对象、校验响应内容，并在提供输出流时写入同一批字节。"""

        key = self._key(digest)
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=key)
        except Exception as exc:
            code = _s3_error_code(exc)
            if code in {"404", "NoSuchKey"} or (
                confirm_missing_for_write and code == "AccessDenied" and self._empty_key_prefix(key)
            ):
                return "missing"
            raise ArtifactTransferError("S3 对象读取请求失败。") from exc
        checksum = hashlib.sha256()
        total = 0
        with closing(response["Body"]) as stream:
            metadata = response.get("Metadata", {})
            length = response.get("ContentLength")
            if metadata.get("sha256") != digest or type(length) is not int or length < 0:
                return "invalid"
            while True:
                try:
                    chunk = stream.read(1024 * 1024)
                except Exception as exc:
                    raise ArtifactTransferError("S3 对象数据传输中断。") from exc
                if not chunk:
                    break
                total += len(chunk)
                if total > length:
                    return "invalid"
                checksum.update(chunk)
                if output is not None:
                    output.write(chunk)
        return "valid" if total == length and checksum.hexdigest() == digest else "invalid"

    def _empty_key_prefix(self, key: str) -> bool:
        """用已授权的精确前缀列举区分写入前的缺失键与拒绝访问。"""

        # 缺少无条件 ListBucket 权限时，S3 可用同一个 AccessDenied 表示这两种情况。
        try:
            page = self.client.list_objects_v2(Bucket=self.bucket, Prefix=key, MaxKeys=1)
        except Exception as exc:
            raise ArtifactTransferError("S3 无法确认待写对象不存在：精确键列举失败。") from exc
        if not isinstance(page, dict):
            return False
        count = page.get("KeyCount", 0)
        return (
            page.get("Prefix") == key
            and page.get("IsTruncated") is False
            and not page.get("NextContinuationToken")
            and type(count) is int
            and count == 0
            and page.get("Contents", []) == []
            and page.get("CommonPrefixes", []) == []
        )

    def check_integrity(self, digest: str) -> ArtifactIntegrity:
        """区分摘要匹配、对象缺失和内容不匹配；访问故障以异常报告。"""

        return self._read_object(digest)

    def verify(self, digest: str) -> bool:
        return self.check_integrity(digest) == "valid"

    def get_file(self, digest: str, destination: Path) -> Path:
        _validate_digest(digest)
        destination = destination.resolve()
        with atomic_output_path(destination) as temporary:
            with temporary.open("wb") as output:
                integrity = self._read_object(digest, output)
            if integrity == "missing":
                raise ValueError("S3 对象缺失。")
            if integrity != "valid":
                raise ValueError("S3 对象完整性校验失败。")
        return destination

    def iter_objects(self) -> Iterator[dict[str, Any]]:
        """按页读取本对象范围，拒绝缺失或重复的分页令牌。"""

        object_prefix = self._object_prefix
        continuation: str | None = None
        seen: set[str] = set()
        while True:
            kwargs: dict[str, Any] = {"Bucket": self.bucket, "Prefix": object_prefix}
            if continuation is not None:
                kwargs["ContinuationToken"] = continuation
            try:
                page = self.client.list_objects_v2(**kwargs)
            except Exception as exc:
                raise ArtifactTransferError("S3 对象清单读取失败。") from exc
            if not isinstance(page, dict) or type(page.get("IsTruncated")) is not bool:
                raise ArtifactTransferError("S3 对象清单缺少有效的分页状态。")
            contents = page.get("Contents", [])
            if not isinstance(contents, list):
                raise ArtifactTransferError("S3 对象清单的内容格式无效。")
            for item in contents:
                if not isinstance(item, dict) or not isinstance(item.get("Key"), str):
                    raise ArtifactTransferError("S3 对象清单缺少有效的对象键。")
                if item["Key"].startswith(object_prefix):
                    yield item
            if not page.get("IsTruncated"):
                break
            token = page.get("NextContinuationToken")
            if not isinstance(token, str) or not token or token in seen:
                raise ArtifactTransferError("S3 对象清单的分页令牌缺失或重复。")
            seen.add(token)
            continuation = token

    def prune_unreferenced(
        self,
        referenced: set[str],
        *,
        older_than: float,
        apply: bool = False,
        required_references: set[str] | None = None,
    ) -> list[str]:
        """列出或删除早于阈值且没有数据库引用的 S3 对象。

        该操作需要对象前缀的 list 权限；应用删除时还需要 delete 权限。默认只返回候选，
        不会改变桶内容。
        """

        cutoff = _validate_prune_time(older_than)
        missing = _normalized_references(required_references or set())
        protected = _normalized_references(referenced) | missing
        prefix_length = len(self._object_prefix)
        candidates: set[str] = set()
        # 列表遍历和候选校验必须全部结束，才能开始删除。
        for item in self.iter_objects():
            digest = _sharded_digest(item["Key"][prefix_length:])
            if digest is None:
                continue
            missing.discard(digest)
            if digest not in protected and _s3_last_modified(item.get("LastModified")) < cutoff:
                candidates.add(digest)

        _require_complete_inventory(missing)
        ordered = sorted(candidates)
        if not apply:
            return ordered
        deleted: list[str] = []
        for digest in ordered:
            try:
                self.client.delete_object(Bucket=self.bucket, Key=self._key(digest))
            except Exception as exc:
                raise ArtifactPruneError(digest, deleted) from exc
            deleted.append(digest)
        return deleted


def _s3_error_code(error: Exception) -> str | None:
    """只读取结构化错误码；调用者不依赖服务端诊断文案。"""

    response = getattr(error, "response", None)
    details = response.get("Error") if isinstance(response, dict) else None
    code = details.get("Code") if isinstance(details, dict) else None
    return str(code) if code else None


def create_artifact_store(
    backend: str,
    *,
    root: Path | None = None,
    bucket: str = "",
    prefix: str = "mechagent",
    endpoint_url: str = "",
    region_name: str = "",
) -> ArtifactStore | S3ArtifactStore:
    """按显式配置创建对象存储，不在后端不可用时静默降级。"""

    if backend == "filesystem":
        if root is None:
            raise ValueError("filesystem 对象存储需要 artifact_root。")
        return ArtifactStore(root)
    if backend == "s3":
        return S3ArtifactStore(
            bucket,
            prefix,
            endpoint_url=endpoint_url,
            region_name=region_name,
        )
    raise ValueError(f"不支持的对象存储后端：{backend}")


def create_studio_artifact_store(
    settings: StudioStorageSettings,
) -> ArtifactStore | S3ArtifactStore:
    """按 Studio 配置打开作业引用所使用的对象存储。"""

    return create_artifact_store(
        settings.artifact_backend,
        root=settings.artifact_root or settings.database.resolve().parent / "objects",
        bucket=settings.artifact_s3_bucket,
        prefix=settings.artifact_s3_prefix,
        endpoint_url=settings.artifact_s3_endpoint_url,
        region_name=settings.artifact_s3_region,
    )
