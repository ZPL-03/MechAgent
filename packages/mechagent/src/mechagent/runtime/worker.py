"""独立执行进程。任务仅从本地数据库读取，不接受任意命令。"""

from __future__ import annotations

import argparse
import os
import time
from pathlib import Path
from threading import Event, Thread
from typing import Any

import psutil
from pydantic import ValidationError

from mechagent.app import MechAgent
from mechagent.config import StudioStorageSettings
from mechagent.evidence import public_value, sha256
from mechagent.orchestrator.cad_case import STORED_CASE, CADCaseInput
from mechagent.orchestrator.models import WorkflowResult
from mechagent.orchestrator.progress import progress_sink
from mechagent.redaction import redact_sensitive_text
from mechagent.runtime.process import process_boundary
from mechagent.runtime.store import WORKER_STORE_SETTINGS_ENV, JobStore
from mechagent.ui.result_archive import archive_workflow_results
from mechagent.ui.visualization import Visualization


def _collect_process_resources() -> dict[str, float | int]:
    """采集 worker 及当前可见子进程的累计 CPU 时间和峰值常驻内存。"""

    process = psutil.Process()
    try:
        processes = [process, *process.children(recursive=True)]
    except psutil.Error:
        processes = [process]
    cpu_user = 0.0
    cpu_system = 0.0
    peak_rss = 0
    measured = False
    for candidate in processes:
        try:
            times = candidate.cpu_times()
            memory = candidate.memory_info()
        except psutil.Error:
            continue
        cpu_user += max(0.0, float(times.user))
        cpu_system += max(0.0, float(times.system))
        peak_rss = max(peak_rss, int(memory.rss))
        measured = True
    if not measured:
        return {}
    return {
        "cpu_user_seconds": cpu_user,
        "cpu_system_seconds": cpu_system,
        "peak_rss_bytes": peak_rss,
    }


def execute(store: JobStore, job_id: str, token: str) -> None:
    started = time.perf_counter()
    job = store.get(job_id)
    directory = store.directory(job_id)
    stop = Event()
    secrets: tuple[str, ...] = ()

    def heartbeat() -> None:
        try:
            while not stop.wait(1):
                store.heartbeat(job_id, token)
        except Exception:
            # 心跳无法持久化时禁止继续产生无法追踪的求解进程；Job Object 清理后代。
            os._exit(2)

    thread = Thread(target=heartbeat, name="job-heartbeat", daemon=True)
    thread.start()
    try:
        if not job["config_hash"]:
            raise ValueError("历史作业缺少配置文件哈希；请显式重新提交该作业。")
        if sha256(Path(job["config_path"])) != job["config_hash"]:
            raise ValueError("配置文件与提交时的哈希不一致；请使用当前配置显式重试。")
        # 只有 NULL 代表自然语言作业，其余存档输入须通过版本和内容校验。
        stored_case = job["case_input_json"]
        try:
            submission = STORED_CASE.validate_json(stored_case) if stored_case is not None else None
        except ValidationError as exc:
            raise ValueError("存档案例无法解析；请重新提交案例。") from exc
        agent = MechAgent.from_config(job["config_path"])
        secrets = (agent.config.llm.api_key,)
        agent.config.output.output_dir = directory / "runs"
        visualizations: list[Visualization] = []

        def publish_results(workflow: WorkflowResult, summary: dict[str, Any]) -> None:
            visualizations.extend(
                archive_workflow_results(workflow, summary, directory, secrets=secrets)
            )

        source = None
        if isinstance(submission, CADCaseInput):
            source = store.materialize_artifact(job_id, submission.source.artifact_path)
        with progress_sink(lambda event: store.event(job_id, token, public_value(event, secrets))):
            result = agent._run(
                job["request"],
                bool(job["use_llm_agents"]),
                publish_results=publish_results,
                submission=submission,
                cad_source=source,
            )
        response = public_value(
            {
                "success": bool(result.summary.get("success", False)),
                "report": result.report,
                "summary": result.summary,
                "visualizations": [item.to_dict() for item in visualizations],
                "metadata": {
                    "duration_ms": int((time.perf_counter() - started) * 1000),
                    "manifest_path": str(result.manifest_path),
                },
            },
            secrets,
            sanitize_paths=True,
        )
        status = "succeeded" if response["success"] else "failed"
        error = None if response["success"] else "工作流未通过；请检查报告与错误摘要。"
        code = None if response["success"] else "workflow_failed"
    except Exception as exc:
        status, code = "failed", "worker_error"
        error = redact_sensitive_text(str(exc), extra_secrets=secrets)
        response = {
            "success": False,
            "error": error,
            "summary": {
                "success": False,
                "errors": [{"node": "worker", "message": error}],
                "tasks": [],
            },
            "visualizations": [],
            "metadata": {"duration_ms": int((time.perf_counter() - started) * 1000)},
        }
    try:
        response = public_value(response, secrets, sanitize_paths=True)
        store.finish(
            job_id,
            token,
            status,
            error=error,
            error_code=code,
            result=response,
            resources=_collect_process_resources(),
            record_evidence=True,
        )
    finally:
        stop.set()
        thread.join(timeout=5)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--configured-store", action="store_true")
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--token", required=True)
    args = parser.parse_args()
    if args.configured_store:
        # 作业配置单独做摘要校验；归档使用 API 启动时持有的存储配置。
        raw_settings = os.environ.pop(WORKER_STORE_SETTINGS_ENV, None)
        if raw_settings is None:
            raise RuntimeError("缺少 worker 对象存储配置。")
        settings = StudioStorageSettings.model_validate_json(raw_settings)
        if settings.database != args.database.resolve():
            raise ValueError("worker 存储配置与作业数据库路径不一致。")
        store = JobStore.from_settings(settings)
    else:
        store = JobStore(args.database)
    with process_boundary():
        if not store.register(args.job_id, args.token, os.getpid(), psutil.Process().create_time()):
            return
        if store.get(args.job_id)["status"] == "running":
            execute(store, args.job_id, args.token)


if __name__ == "__main__":
    main()
