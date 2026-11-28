"""顺序工作流执行器。"""

from __future__ import annotations

from pathlib import Path

from mechagent.config import MechAgentConfig
from mechagent.core.structured_hex import STRUCTURED_LAYOUT_FIELDS
from mechagent.orchestrator.agents import (
    AnalystAgent,
    DesignerAgent,
    MeshAgent,
    PlannerAgent,
    PostProcAgent,
    ReporterAgent,
    SolverAgent,
)
from mechagent.orchestrator.agents.designer import DesignerAgentError
from mechagent.orchestrator.ids import new_run_id
from mechagent.orchestrator.models import ErrorRecord, TaskItem, TaskRunRecord, WorkflowResult
from mechagent.orchestrator.progress import StageName, emit_progress
from mechagent.orchestrator.structured_case import PreparedStructuredCase


class SequentialWorkflow:
    """自然语言到仿真报告的顺序工作流。

    Args:
        config: 全局配置。

    Returns:
        SequentialWorkflow: 工作流实例。

    Raises:
        OSError: 当输出目录无法创建时抛出。

    Example:
        >>> request = "长1000mm、截面20mmx40mm、材料钢的悬臂梁，一端固支，向下1000N"
        >>> SequentialWorkflow(MechAgentConfig()).run(request).success
        True
    """

    def __init__(self, config: MechAgentConfig) -> None:
        self.config = config

    def run(self, request: str, *, work_dir: Path | None = None) -> WorkflowResult:
        """执行完整工作流。

        Args:
            request: 用户自然语言请求。

        Returns:
            WorkflowResult: 完整运行结果。

        Raises:
            OSError: 当输出目录或报告文件无法写入时抛出。

        Example:
            >>> request = "长1000mm、截面20mmx40mm、材料钢的悬臂梁，一端固支，向下1000N"
            >>> workflow.run(request).success
            True
        """

        work_dir = work_dir or self.config.output.output_dir / new_run_id(request)
        work_dir.mkdir(parents=True, exist_ok=True)
        planner = PlannerAgent(self.config)
        emit_progress("planner", "running", _stage_message("planner", "running"))
        try:
            tasks = planner.plan(request)
        except Exception as exc:
            emit_progress("planner", "failed", _stage_message("planner", "failed"))
            error = ErrorRecord.from_exception("planner", exc)
            return self._report(request, work_dir, [_request_failure_record(error)], [error])
        emit_progress("planner", "complete", _stage_message("planner", "complete"))
        return self._execute_tasks(request, tasks, work_dir)

    def run_case(self, prepared: PreparedStructuredCase, *, work_dir: Path) -> WorkflowResult:
        """将已通过预检的案例交给共用的网格、求解和报告链路。"""

        emit_progress("planner", "complete", "已读取结构化案例。")
        return self._execute_tasks(prepared.case.case_id, [prepared.task], work_dir, prepared)

    def _execute_tasks(
        self,
        request: str,
        tasks: list[TaskItem],
        work_dir: Path,
        prepared: PreparedStructuredCase | None = None,
    ) -> WorkflowResult:
        designer = DesignerAgent(self.config) if prepared is None else None
        analyst = AnalystAgent(self.config)
        solver_name = prepared.solver if prepared else None
        records: list[TaskRunRecord] = []
        errors: list[ErrorRecord] = []
        for task in tasks:
            task_work_dir = work_dir / task.task_id
            task_work_dir.mkdir(parents=True, exist_ok=True)
            mesh_agent = MeshAgent(self.config, task_work_dir)
            solver_agent = SolverAgent(self.config, task_work_dir)
            post_agent = PostProcAgent(task_work_dir, self.config)
            record = TaskRunRecord(task=task)
            current_node = "designer"
            try:
                emit_progress("designer", "running", _stage_message("designer", "running"))
                if prepared is not None:
                    case = prepared.case
                    model_params = case.model
                else:
                    assert designer is not None
                    design_output = designer.design_with_trace(task)
                    case = design_output.simulation_case
                    model_params = design_output.model_params
                    record.designer_llm_trace = design_output.designer_llm_trace
                model_params = case.attach_region_contract(model_params)
                record.model_params = model_params
                record.simulation_case = case
                emit_progress("designer", "complete", _stage_message("designer", "complete"))
                current_node = "mesh"
                emit_progress("mesh", "running", _stage_message("mesh", "running"))
                mesh_output = mesh_agent.generate_with_trace(
                    model_params,
                    task,
                    mesher_name=prepared.mesher if prepared is not None else None,
                )
                mesh_result = mesh_output.mesh_result
                if mesh_output.model_params is not None:
                    model_params = mesh_output.model_params
                    record.model_params = model_params
                    if record.simulation_case is not None:
                        record.simulation_case = record.simulation_case.model_copy(
                            update={"model": model_params}
                        )
                record.mesh_result = mesh_result
                record.mesh_llm_trace = mesh_output.mesh_llm_trace
                if not mesh_result.success:
                    msg = mesh_result.error_message or "网格生成失败，求解阶段无法继续。"
                    raise ValueError(msg)
                if prepared is not None:
                    if prepared.node_count is not None and (
                        mesh_result.metadata.get("node_count") != prepared.node_count
                        or mesh_result.metadata.get("element_count") != prepared.element_count
                        or any(
                            mesh_result.metadata.get(key) != prepared.mesh_layout.get(key)
                            for key in STRUCTURED_LAYOUT_FIELDS
                        )
                    ):
                        raise ValueError("实际网格划分与案例预检不一致，不能启动求解。")
                    # CAD 的实际规模由网格器返回，超过边界的网格保留证据但不启动求解器。
                    if prepared.node_count is None:
                        for key, limit in (
                            ("node_count", prepared.output_budget.max_nodes),
                            ("element_count", prepared.output_budget.max_elements),
                        ):
                            if limit is not None:
                                count = mesh_result.metadata.get(key)
                                if type(count) is not int or not 0 < count <= limit:
                                    raise ValueError(
                                        f"网格 {key} 缺失或超过 {limit}，不能启动求解。"
                                    )
                emit_progress("mesh", "complete", _stage_message("mesh", "complete"))
                current_node = "solver"
                emit_progress("solver", "running", _stage_message("solver", "running"))
                solver_result = solver_agent.solve(
                    task,
                    model_params,
                    mesh_result,
                    record.simulation_case,
                    solver_name=solver_name,
                )
                record.solver_result = solver_result
                emit_progress("solver", "complete", _stage_message("solver", "complete"))
                current_node = "postproc"
                emit_progress("postproc", "running", _stage_message("postproc", "running"))
                post_summary = post_agent.summarize(solver_result)
                record.post_summary = post_summary
                emit_progress("postproc", "complete", _stage_message("postproc", "complete"))
                current_node = "analyst"
                emit_progress("analyst", "running", _stage_message("analyst", "running"))
                analysis_text = analyst.analyze(task, post_summary)
                record.analysis_text = analysis_text
                emit_progress("analyst", "complete", _stage_message("analyst", "complete"))
            except Exception as exc:
                emit_progress(
                    _stage_name(current_node),
                    "failed",
                    _stage_message(_stage_name(current_node), "failed"),
                )
                error = ErrorRecord.from_exception(current_node, exc, task)
                errors.append(error)
                if current_node == "designer" and isinstance(exc, DesignerAgentError):
                    record.designer_llm_trace = exc.llm_trace
                if current_node == "solver" and record.model_params is not None:
                    record.solver_result = solver_agent.failure_summary(
                        task,
                        record.model_params,
                        record.mesh_result,
                        solver_name=solver_name,
                    )
                record.error = error
            records.append(record)

        return self._report(request, work_dir, records, errors)

    def _report(
        self, request: str, work_dir: Path, records: list[TaskRunRecord], errors: list[ErrorRecord]
    ) -> WorkflowResult:
        success = (
            not errors and bool(records) and all(record.solver_result.success for record in records)
        )
        reporter = ReporterAgent(self.config)
        emit_progress("reporter", "running", _stage_message("reporter", "running"))
        report, reporter_trace = reporter.render_with_trace(records)
        report_path = work_dir / "report.md"
        report_path.write_text(report, encoding="utf-8")
        emit_progress("reporter", "complete", _stage_message("reporter", "complete"))
        return WorkflowResult(
            success=success,
            request=request,
            tasks=records,
            report=report,
            work_dir=work_dir,
            report_path=report_path,
            errors=errors,
            reporter_llm_trace=reporter_trace,
        )


def _request_failure_record(error: ErrorRecord) -> TaskRunRecord:
    task = TaskItem(
        task_id="REQUEST",
        case_id="REQUEST",
        title="请求解析",
    )
    return TaskRunRecord(task=task, error=error)


def _stage_name(value: str) -> StageName:
    if value == "planner":
        return "planner"
    if value == "designer":
        return "designer"
    if value == "mesh":
        return "mesh"
    if value == "solver":
        return "solver"
    if value == "postproc":
        return "postproc"
    if value == "analyst":
        return "analyst"
    return "reporter"


def _stage_message(stage: StageName, status: str) -> str:
    labels = {
        "planner": "任务识别",
        "designer": "参数建模",
        "mesh": "网格生成",
        "solver": "求解执行",
        "postproc": "结果提取",
        "analyst": "工程校核",
        "reporter": "报告输出",
    }
    status_labels = {
        "running": "开始",
        "complete": "完成",
        "failed": "失败",
    }
    return f"{labels[stage]}{status_labels[status]}"
