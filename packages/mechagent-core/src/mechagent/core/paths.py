"""文件路径辅助函数。"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_SAFE_STEM_PATTERN = re.compile(r"[^A-Za-z0-9_.-]+")


def is_link_stat(info: os.stat_result) -> bool:
    """用 lstat 的结果识别符号链接和 Windows 重解析点。"""

    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


@contextmanager
def atomic_output_path(path: Path) -> Iterator[Path]:
    """提供同目录临时文件；调用方完成写入与校验后原子替换目标。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    # 临时名称的长度与目标文件名无关，避免额外占用 Windows 路径预算。
    descriptor, name = tempfile.mkstemp(prefix=".tmp.", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        os.close(descriptor)
        yield temporary
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def file_sha256(path: Path) -> str:
    """分块读取文件并计算 SHA-256。"""

    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_file_stem(value: str, fallback: str) -> str:
    """生成安全的文件名主干。

    Args:
        value: 原始名称。
        fallback: 原始名称为空或不可用时的名称。

    Returns:
        str: 不包含路径分隔符的文件名主干。

    Raises:
        ValueError: 当 fallback 为空时抛出。

    Example:
        >>> safe_file_stem("../STATIC CASE", "run")
        'STATIC_CASE'
    """

    if not fallback.strip():
        msg = "fallback 不能为空。"
        raise ValueError(msg)
    normalized = value.strip().replace("\\", "_").replace("/", "_")
    stem = _SAFE_STEM_PATTERN.sub("_", normalized).strip("._-")
    if not stem:
        return _fallback_stem(fallback)
    return stem[:120]


def _fallback_stem(fallback: str) -> str:
    normalized = fallback.strip().replace("\\", "_").replace("/", "_")
    stem = _SAFE_STEM_PATTERN.sub("_", normalized).strip("._-")
    if not stem:
        msg = "fallback 必须包含可用于文件名的字符。"
        raise ValueError(msg)
    return stem[:120]
