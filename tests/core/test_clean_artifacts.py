"""清理脚本边界测试。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
from pytest import MonkeyPatch
from scripts import clean_artifacts

from mechagent.runtime.store import JobStore


def test_cleanup_refuses_nonterminal_persistent_jobs(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setattr(clean_artifacts, "REPO_ROOT", tmp_path)
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    store = JobStore(tmp_path / "mechagent_output/.studio/jobs.sqlite3")
    store.submit("求解请求", False, config, max_queued=1)
    with pytest.raises(RuntimeError, match="非终态"):
        clean_artifacts.main(["--include-runs"])
    assert store.database.exists()


def test_clean_artifacts_uses_repository_root(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    (repo / "build").mkdir()
    (repo / "build" / "artifact.txt").write_text("x", encoding="utf-8")
    (repo / "case.frd").write_text("x", encoding="utf-8")
    (repo / ".playwright-cli").mkdir()
    (repo / ".playwright-cli" / "session.json").write_text("x", encoding="utf-8")
    (repo / ".playwright-mcp").mkdir()
    (repo / ".playwright-mcp" / "snapshot.yml").write_text("x", encoding="utf-8")
    (repo / "output" / "playwright").mkdir(parents=True)
    (repo / "output" / "playwright" / "screenshot.png").write_text("x", encoding="utf-8")
    (repo / "mechagent_output").mkdir()
    (repo / "mechagent_output" / "report.md").write_text("x", encoding="utf-8")
    (repo / "apps" / "mechagent-studio" / "node_modules").mkdir(parents=True)
    (repo / "apps" / "mechagent-studio" / "node_modules" / "cache.txt").write_text(
        "x",
        encoding="utf-8",
    )
    (repo / ".cache").mkdir()
    (repo / ".cache" / "tool.bin").write_bytes(b"x")
    (repo / ".coverage").write_text("x", encoding="utf-8")
    (repo / "apps" / "mechagent-studio" / ".vite").mkdir(parents=True)
    (repo / "apps" / "mechagent-studio" / ".vite" / "cache").write_text("x", encoding="utf-8")
    (repo / "knowledge" / "sources").mkdir(parents=True)
    (repo / "knowledge" / "sources" / "seed.md").write_text("x", encoding="utf-8")
    (repo / "knowledge" / "external").mkdir()
    (repo / "knowledge" / "external" / "generated.md").write_text("x", encoding="utf-8")
    (repo / "knowledge" / "index.jsonl").write_text("x", encoding="utf-8")
    (unrelated / "build").mkdir()
    (unrelated / "build" / "keep.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(clean_artifacts, "REPO_ROOT", repo)
    monkeypatch.chdir(unrelated)

    result = clean_artifacts.main(["--include-runs"])

    assert result == 0
    assert not (repo / "build").exists()
    assert not (repo / "case.frd").exists()
    assert not (repo / ".playwright-cli").exists()
    assert not (repo / ".playwright-mcp").exists()
    assert not (repo / "output").exists()
    assert not (repo / "mechagent_output").exists()
    assert not (repo / "apps" / "mechagent-studio" / "node_modules").exists()
    assert not (repo / ".cache").exists()
    assert not (repo / ".coverage").exists()
    assert not (repo / "apps" / "mechagent-studio" / ".vite").exists()
    assert not (repo / "knowledge" / "external").exists()
    assert not (repo / "knowledge" / "index.jsonl").exists()
    assert (repo / "knowledge" / "sources" / "seed.md").exists()
    assert (unrelated / "build" / "keep.txt").exists()


def test_clean_artifacts_rejects_paths_outside_repository(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    with pytest.raises(ValueError, match="不在仓库子目录内"):
        clean_artifacts._ensure_inside_repo(outside)


def test_clean_artifacts_scan_tolerates_vanished_paths(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    cache = repo / ".pytest_cache"
    cache.mkdir()

    class VanishingRoot:
        def rglob(self, _pattern: str) -> Iterator[Path]:
            yield cache
            raise FileNotFoundError("vanished")

    monkeypatch.setattr(clean_artifacts, "REPO_ROOT", VanishingRoot())

    assert list(clean_artifacts._iter_repo_paths(".pytest_cache")) == [cache]


def test_default_cleanup_preserves_runs_and_knowledge_sources(
    tmp_path: Path, monkeypatch: MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(clean_artifacts, "REPO_ROOT", tmp_path)
    preserved = (
        tmp_path / "mechagent_output" / "evidence.dat",
        tmp_path / "mechagent_output" / "release" / "dist" / "package.whl",
        tmp_path / "mechagent_output" / ".studio" / "jobs" / "run" / "build" / "mesh.inp",
        tmp_path / "knowledge" / "sources" / "build" / "handbook.md",
    )
    for path in preserved:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("evidence", encoding="utf-8")
    workspace_dist = tmp_path / "dist"
    workspace_dist.mkdir()
    (workspace_dist / "package.whl").write_bytes(b"build")

    assert clean_artifacts.main(["--dry-run"]) == 0
    assert capsys.readouterr().out.splitlines() == [str(workspace_dist)]
    assert clean_artifacts.main([]) == 0
    assert all(path.read_text(encoding="utf-8") == "evidence" for path in preserved)
    assert not workspace_dist.exists()


def test_cleanup_removes_common_cache_files_and_dry_run_is_non_destructive(
    tmp_path: Path, monkeypatch: MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(clean_artifacts, "REPO_ROOT", tmp_path)
    cache_file = tmp_path / ".eslintcache"
    cache_file.write_text("cache", encoding="utf-8")
    pyc_file = tmp_path / "module.pyc"
    pyc_file.write_bytes(b"cache")
    coverage_fragment = tmp_path / ".coverage.12345"
    coverage_fragment.write_text("cache", encoding="utf-8")
    upload_fragment = tmp_path / ".upload.12345.tmp"
    upload_fragment.write_bytes(b"cache")

    assert clean_artifacts.main(["--dry-run"]) == 0
    assert cache_file.exists()
    assert pyc_file.exists()
    output = capsys.readouterr().out
    assert str(cache_file) in output
    assert str(pyc_file) in output
    assert str(tmp_path / "site") not in output

    assert clean_artifacts.main([]) == 0
    assert not cache_file.exists()
    assert not pyc_file.exists()
    assert not coverage_fragment.exists()
    assert not upload_fragment.exists()


def test_preview_includes_empty_output_and_preserves_raw_knowledge(
    tmp_path: Path, monkeypatch: MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(clean_artifacts, "REPO_ROOT", tmp_path)
    raw = tmp_path / "knowledge/raw"
    raw.mkdir(parents=True)
    output = tmp_path / "output"
    browser = output / "playwright"
    browser.mkdir(parents=True)
    assert clean_artifacts.main(["--dry-run"]) == 0
    assert capsys.readouterr().out.splitlines() == [str(browser), str(output)]
    assert browser.is_dir()
    assert clean_artifacts.main([]) == 0
    assert raw.is_dir() and not output.exists()


@pytest.mark.parametrize("marker", ["pyvenv.cfg", "conda-meta/history"])
def test_cleanup_keeps_installed_environment_in_a_build_directory(
    tmp_path: Path, monkeypatch: MonkeyPatch, marker: str
) -> None:
    monkeypatch.setattr(clean_artifacts, "REPO_ROOT", tmp_path)
    environment = tmp_path / "build/python-env"
    metadata = environment / marker
    metadata.parent.mkdir(parents=True)
    metadata.touch()
    packaged = environment / "Lib/site-packages/example/dist/reference.dat"
    packaged.parent.mkdir(parents=True)
    packaged.write_bytes(b"package data")
    cache = tmp_path / "build/.pytest_cache"
    cache.mkdir()
    assert clean_artifacts.main(["--include-runs"]) == 0
    assert packaged.read_bytes() == b"package data" and metadata.exists()
    assert not cache.exists()


def test_cleanup_reports_failed_target_and_deleted_count(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(clean_artifacts, "REPO_ROOT", tmp_path)
    first = tmp_path / ".cache"
    second = tmp_path / ".pytest_cache"
    first.mkdir()
    second.mkdir()
    calls: list[Path] = []

    def fail_on_second(path: Path) -> None:
        calls.append(path)
        if len(calls) == 2:
            raise PermissionError("locked")

    monkeypatch.setattr(clean_artifacts, "_remove_path", fail_on_second)

    assert clean_artifacts.main([]) == 1
    assert len(calls) == 2
    output = capsys.readouterr().err
    assert f"清理失败：{calls[1]}" in output
    assert "已删除目标数量：1" in output
    assert f"Remove-Item -LiteralPath '{calls[1]}' -Force -Recurse" in output


def test_explicit_studio_runtime_cleanup_preserves_formal_evidence(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setattr(clean_artifacts, "REPO_ROOT", tmp_path)
    runtime = tmp_path / "mechagent_output" / ".studio"
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    store = JobStore(runtime / "jobs.sqlite3")
    job = store.submit("finished", False, config, max_queued=1)
    store.cancel(job["job_id"])
    formal = tmp_path / "mechagent_output" / "benchmarks" / "manifest.json"
    formal.parent.mkdir(parents=True)
    formal.write_text('{"status":"passed"}', encoding="utf-8")

    assert clean_artifacts.main(["--include-studio-runtime"]) == 0

    assert not runtime.exists()
    assert formal.is_file()


def test_studio_runtime_cleanup_refuses_active_jobs(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setattr(clean_artifacts, "REPO_ROOT", tmp_path)
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    store = JobStore(tmp_path / "mechagent_output/.studio/jobs.sqlite3")
    store.submit("active", False, config, max_queued=1)

    with pytest.raises(RuntimeError, match="非终态"):
        clean_artifacts.main(["--include-studio-runtime"])

    assert store.database.exists()


def test_studio_runtime_cleanup_refuses_corrupt_database(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setattr(clean_artifacts, "REPO_ROOT", tmp_path)
    runtime = tmp_path / "mechagent_output" / ".studio"
    runtime.mkdir(parents=True)
    database = runtime / "jobs.sqlite3"
    database.write_bytes(b"corrupt")

    with pytest.raises(RuntimeError, match="无法读取作业数据库"):
        clean_artifacts.main(["--include-studio-runtime"])

    assert database.exists()


def test_default_cleanup_preserves_studio_evidence_under_dist(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setattr(clean_artifacts, "REPO_ROOT", tmp_path)
    dist = tmp_path / "dist"
    manifests = [
        dist / name / "manifest.json"
        for name in (
            "studio-browser-evidence",
            "studio-browser-auth-evidence",
            "studio-http-evidence",
        )
    ]
    for path in manifests:
        path.parent.mkdir(parents=True)
        path.write_text('{"status":"passed"}', encoding="utf-8")
    cache = dist / ".cache"
    cache.mkdir()

    assert clean_artifacts.main([]) == 0
    assert all(path.is_file() for path in manifests)
    assert not cache.exists()

    assert clean_artifacts.main(["--include-runs"]) == 0
    assert not dist.exists()


def test_runs_cleanup_preserves_terminal_studio_database_and_objects(
    tmp_path: Path, monkeypatch: MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(clean_artifacts, "REPO_ROOT", tmp_path)
    output = tmp_path / "mechagent_output"
    runtime = output / ".studio"
    config = tmp_path / "studio.json"
    config.write_text("{}", encoding="utf-8")
    store = JobStore(runtime / "jobs.sqlite3")
    job_id = store.submit("finished", False, config, max_queued=1)["job_id"]
    store.cancel(job_id)
    result = runtime / "objects" / "result.dat"
    result.parent.mkdir(exist_ok=True)
    result.write_bytes(b"stored result")
    history = output / "archived-run"
    history.mkdir()
    (history / "result.dat").write_bytes(b"run result")
    assert clean_artifacts.main(["--include-runs", "--dry-run"]) == 0
    assert capsys.readouterr().out.splitlines() == [str(history)]
    assert clean_artifacts.main(["--include-runs"]) == 0
    assert not history.exists()
    assert store.get(job_id)["status"] == "cancelled"
    assert result.read_bytes() == b"stored result"
    assert clean_artifacts.main(["--include-runs", "--include-studio-runtime"]) == 0
    assert not output.exists()


@pytest.mark.parametrize("status", [None, "unknown"])
def test_explicit_cleanup_requires_a_known_terminal_state(
    tmp_path: Path, monkeypatch: MonkeyPatch, status: str | None
) -> None:
    monkeypatch.setattr(clean_artifacts, "REPO_ROOT", tmp_path)
    runtime = tmp_path / "mechagent_output" / ".studio"
    runtime.mkdir(parents=True)
    database = runtime / "jobs.sqlite3"
    with closing(sqlite3.connect(database)) as db:
        db.execute("CREATE TABLE jobs(status TEXT)")
        db.execute("INSERT INTO jobs VALUES (?)", (status,))
        db.commit()
    with pytest.raises(RuntimeError, match="非终态"):
        clean_artifacts.main(["--include-studio-runtime"])
    assert database.is_file()


def test_cleanup_preserves_tracked_files(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(clean_artifacts, "REPO_ROOT", tmp_path)
    build = tmp_path / "build"
    build.mkdir()
    formal = build / "formal.dat"
    formal.write_text("keep")
    monkeypatch.setattr(clean_artifacts, "_tracked_paths", lambda: {formal})
    assert clean_artifacts.main(["--include-runs"]) == 0
    assert formal.exists()


def test_cleanup_rejects_locked_runs_before_deleting(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setattr(clean_artifacts, "REPO_ROOT", tmp_path)
    (tmp_path / "build").mkdir()
    (tmp_path / "job.lck").touch()
    with pytest.raises(RuntimeError, match="求解锁"):
        clean_artifacts.main(["--include-runs"])
    assert (tmp_path / "build").exists()
