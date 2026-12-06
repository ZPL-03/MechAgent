"""清理仓库内可再生成产物。默认保留正式运行证据和 Studio 作业数据。"""

from __future__ import annotations

import fnmatch
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from argparse import ArgumentParser
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def main(argv: list[str] | None = None) -> int:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--include-runs", action="store_true", help="同时删除运行证据与 FEM 产物")
    parser.add_argument(
        "--include-studio-runtime",
        action="store_true",
        help="删除 mechagent_output/.studio 运行时数据库和作业目录",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只列出待删除路径，不修改文件系统",
    )
    args = parser.parse_args(argv)
    tracked = _tracked_paths()
    evidence_root = REPO_ROOT / "mechagent_output"
    studio_runtime = evidence_root / ".studio"
    protected_roots = {REPO_ROOT / name for name in (".git", "knowledge/raw", "knowledge/sources")}
    if not args.include_runs:
        protected_roots.add(evidence_root)
        protected_roots.update(
            evidence
            for name in (
                "studio-browser-evidence",
                "studio-browser-auth-evidence",
                "studio-http-evidence",
            )
            if (evidence := REPO_ROOT / "dist" / name).exists()
        )
    if not args.include_studio_runtime and os.path.lexists(studio_runtime):
        protected_roots.add(studio_runtime)
    directory_patterns = [
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".backup.*",
        ".restore.*",
        "*.egg-info",
        "build",
        "dist",
        ".cache",
        ".tox",
        ".nox",
        "htmlcov",
        "coverage",
    ]
    file_patterns = [
        ".coverage",
        ".coverage.*",
        "coverage.xml",
        ".eslintcache",
        ".stylelintcache",
        "*.tsbuildinfo",
        "*.pyc",
        "*.pyo",
        ".DS_Store",
        "Thumbs.db",
        "npm-debug.log*",
        "yarn-debug.log*",
        "yarn-error.log*",
        "pnpm-debug.log*",
        ".upload.*.tmp",
        ".tmp.*",
        "*.swp",
        "*.swo",
    ]
    targets = list(_cache_targets(protected_roots, directory_patterns, file_patterns))
    targets.extend(
        REPO_ROOT / name
        for name in (
            ".tmp",
            ".playwright-cli",
            ".playwright-mcp",
            "output/playwright",
            "apps/mechagent-studio/node_modules",
            "apps/mechagent-studio/.vite",
            "apps/mechagent-studio/coverage",
            "knowledge/external",
            "knowledge/index.jsonl",
            "site",
            ".coverage",
            "coverage.xml",
        )
    )
    if args.include_runs or args.include_studio_runtime:
        for database in _iter_repo_paths("*.sqlite3"):
            try:
                with closing(
                    sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)
                ) as connection:
                    has_jobs = connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'"
                    ).fetchone()
                    if (
                        has_jobs
                        and connection.execute(
                            "SELECT 1 FROM jobs WHERE status IS NULL OR status NOT IN "
                            "('succeeded','failed','cancelled','interrupted') LIMIT 1"
                        ).fetchone()
                    ):
                        raise RuntimeError(
                            f"作业数据库存在非终态任务，拒绝删除运行证据: {database}"
                        )
            except sqlite3.DatabaseError as exc:
                raise RuntimeError(f"无法读取作业数据库，拒绝删除相关运行目录: {database}") from exc
        locks = list(_iter_repo_paths("*.lck"))
        if locks:
            raise RuntimeError(f"存在求解锁，请核实作业状态后处理锁文件: {locks[0]}")
    if args.include_studio_runtime:
        targets.append(studio_runtime)
    if args.include_runs:
        if studio_runtime in protected_roots:
            # 作业库与求解证据共用父目录，按子项清理才能保留数据库及其对象。
            targets.extend(path for path in evidence_root.iterdir() if path != studio_runtime)
        else:
            targets.append(evidence_root)
        targets.extend(
            path
            for pattern in ("*.frd", "*.dat", "*.sta", "*.msg")
            for path in _iter_repo_paths(pattern)
            if path.is_file()
        )
    # 在任何删除发生前验证全部目标，避免部分清理后才发现越界。
    removable: set[Path] = set()
    for path in targets:
        # 删除构建目录时也要检查其子目录，避免连同独立门禁证据一起删除。
        crosses_protected_root = any(
            path.is_relative_to(root) or root.is_relative_to(path) for root in protected_roots
        )
        if crosses_protected_root and not (args.include_studio_runtime and path == studio_runtime):
            continue
        _ensure_inside_repo(path)
        if not path.exists():
            continue
        if any(item == path or path in item.parents for item in tracked):
            continue
        if path.is_dir() and next(path.rglob("*.lck"), None) is not None:
            raise RuntimeError(f"清理目标内存在求解锁: {path}")
        removable.add(path)
    ordered = sorted(path for path in removable if removable.isdisjoint(path.parents))
    empty_parents: list[Path] = []
    for name in ("knowledge", "output"):
        path = REPO_ROOT / name
        if (
            path not in tracked
            and path.is_dir()
            and not path.is_symlink()
            and all(child in removable for child in path.iterdir())
        ):
            _ensure_inside_repo(path)
            empty_parents.append(path)
    if args.dry_run:
        for path in [*ordered, *empty_parents]:
            print(path)
    else:
        deleted_count = 0
        for path in [*ordered, *empty_parents]:
            empty_only = path in empty_parents
            try:
                if empty_only:
                    # 仅删除空目录。预览后若有其他进程写入，保留其文件。
                    if not path.is_dir() or any(path.iterdir()):
                        continue
                    path.rmdir()
                else:
                    _remove_path(path)
            except OSError as exc:
                print(
                    f"清理失败：{path}\n"
                    f"已删除目标数量：{deleted_count}\n"
                    f"错误：{exc}\n"
                    f"可执行命令：{_powershell_remove_command(path, empty_only=empty_only)}",
                    file=sys.stderr,
                )
                return 1
            deleted_count += 1
    return 0


def _remove_path(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _powershell_remove_command(path: Path, *, empty_only: bool = False) -> str:
    literal = str(path).replace("'", "''")
    suffix = " -Force -Recurse" if not empty_only and path.is_dir() else " -Force"
    return f"Remove-Item -LiteralPath '{literal}'{suffix}"


def _tracked_paths() -> set[Path]:
    if not (REPO_ROOT / ".git").exists():
        return set()
    result = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-z"], capture_output=True, check=True
    )
    return {REPO_ROOT / name for name in result.stdout.decode("utf-8").split("\0") if name}


def _cache_targets(
    protected: set[Path], directory_patterns: list[str], file_patterns: list[str]
) -> Iterator[Path]:
    """单次遍历开发目录，跳过受保护数据及链接指向的目录。"""

    def on_error(exc: OSError) -> None:
        if not isinstance(exc, FileNotFoundError):
            raise exc

    for root, names, files in os.walk(REPO_ROOT, onerror=on_error):
        directory = Path(root)
        # 虚拟环境的 dist、元数据和数据文件属于已安装软件，连同环境的父目录一起保护。
        if "pyvenv.cfg" in files or (
            "conda-meta" in names and (directory / "conda-meta/history").is_file()
        ):
            protected.add(directory)
            names.clear()
            continue
        descend = []
        for name in names:
            path = directory / name
            if path in protected:
                continue
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if (
                stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                continue
            descend.append(name)
            if any(fnmatch.fnmatch(name, pattern) for pattern in directory_patterns):
                yield path
        names[:] = descend
        for name in files:
            if any(fnmatch.fnmatch(name, pattern) for pattern in file_patterns):
                path = directory / name
                if path.is_file() and not path.is_symlink():
                    yield path


def _iter_repo_paths(pattern: str) -> Iterator[Path]:
    paths = REPO_ROOT.rglob(pattern)
    while True:
        try:
            yield next(paths)
        except (StopIteration, FileNotFoundError):
            return


def _ensure_inside_repo(path: Path) -> None:
    resolved_root = REPO_ROOT.resolve()
    resolved_path = path.resolve()
    if resolved_path == resolved_root or not resolved_path.is_relative_to(resolved_root):
        raise ValueError(f"清理路径不在仓库子目录内: {resolved_path}")


if __name__ == "__main__":
    raise SystemExit(main())
