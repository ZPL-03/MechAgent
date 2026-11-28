"""清理仓库内可再生成产物。默认保留正式运行证据和 Studio 作业数据。"""

from __future__ import annotations

import shutil
import sqlite3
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
    patterns = [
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
    targets = [path for pattern in patterns for path in _iter_repo_paths(pattern) if path.is_dir()]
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
    targets.extend(
        path for pattern in file_patterns for path in _iter_repo_paths(pattern) if path.is_file()
    )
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
                            "SELECT 1 FROM jobs WHERE status IN "
                            "('queued','starting','running','cancelling') LIMIT 1"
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
    if args.dry_run:
        for path in ordered:
            print(path)
    else:
        deleted_count = 0
        for path in ordered:
            try:
                _remove_path(path)
            except OSError as exc:
                print(
                    f"清理失败：{path}\n"
                    f"已删除目标数量：{deleted_count}\n"
                    f"错误：{exc}\n"
                    f"可执行命令：{_powershell_remove_command(path)}",
                    file=sys.stderr,
                )
                return 1
            deleted_count += 1
        for name in ("knowledge/raw", "knowledge/external", "knowledge", "output"):
            path = REPO_ROOT / name
            if path.is_dir() and not any(path.iterdir()) and path not in tracked:
                _ensure_inside_repo(path)
                try:
                    path.rmdir()
                except OSError as exc:
                    print(
                        f"清理失败：{path}\n"
                        f"已删除目标数量：{deleted_count}\n"
                        f"错误：{exc}\n"
                        f"可执行命令：{_powershell_remove_command(path)}",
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


def _powershell_remove_command(path: Path) -> str:
    literal = str(path).replace("'", "''")
    suffix = " -Force -Recurse" if path.is_dir() else " -Force"
    return f"Remove-Item -LiteralPath '{literal}'{suffix}"


def _tracked_paths() -> set[Path]:
    if not (REPO_ROOT / ".git").exists():
        return set()
    result = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-z"], capture_output=True, check=True
    )
    return {REPO_ROOT / name for name in result.stdout.decode("utf-8").split("\0") if name}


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
