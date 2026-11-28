"""编排层结构化数据模型。"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Literal, Optional, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator

from mechagent.core.compare import EquilibriumReport
from mechagent.core.mesher import MeshResult
from mechagent.core.models import ModelParams, SimulationCase
from mechagent.evidence import portable_public_path
from mechagent.orchestrator.intent import (
    RequestInputError,
    SimulationIntent,
    missing_fields_from_message,
)
from mechagent.orchestrator.llm_advisor import AgentLLMTrace
from mechagent.redaction import redact_sensitive_text

# 密集数据由求解产物和场量归档承载；编排摘要保留评价值、来源和诊断。
SOLVER_DETAIL_KEYS = frozenset(
    {
        "fields",
        "field_history",
        "steps",
        "step_results",
        "result_steps",
        "mapped_fields",
        "mapped_step_fields",
        "nodes",
        "mesh_nodes",
        "elements",
        "element_centroids",
        "element_types",
        "cad_element_parts",
        "requested_fields",
    }
)

ErrorCode = Literal[
    "empty_request",
    "validation_case_request",
    "unsupported_request",
    "ambiguous_request",
    "missing_required_inputs",
    "invalid_required_inputs",
    "execution_not_ready",
    "missing_intent",
    "design_failed",
    "mesh_failed",
    "solver_failed",
    "postproc_failed",
    "analysis_failed",
    "report_failed",
    "unknown_error",
]
VerificationStatus = Literal["passed", "failed", "unverified"]


class TaskItem(BaseModel):
    """Planner 输出的单条任务。

    Args:
        task_id: 会话内任务编号。
        case_id: 任务类别编号。
        capability_id: 能力注册表编号。
        title: 任务标题。
        analysis_type: 分析类型。
        intent: 标准化仿真意图。
        execution_confidence: Designer 通过结构化模型校验后用于执行门禁的置信度。
        planner_llm_trace: PlannerAgent LLM 审计记录。

    Returns:
        TaskItem: 结构化任务。

    Raises:
        pydantic.ValidationError: 当字段不满足 schema 时抛出。

    Example:
        >>> TaskItem(task_id="TASK_1", case_id="STATIC-STRUCTURAL", title="结构静力分析")
        TaskItem(...)
    """

    model_config = ConfigDict(extra="forbid")

    task_id: str
    case_id: str
    capability_id: str = ""
    title: str
    analysis_type: str = "static"
    intent: Optional[SimulationIntent] = None
    execution_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    planner_llm_trace: Optional[AgentLLMTrace] = None


class ErrorRecord(BaseModel):
    """编排层错误记录。

    Args:
        node: 出错节点名称。
        code: 机器可读错误码。
        message: 错误信息。
        missing_fields: 缺失的仿真输入字段。

    Returns:
        ErrorRecord: 错误记录。

    Raises:
        pydantic.ValidationError: 当字段不满足 schema 时抛出。

    Example:
        >>> ErrorRecord(node="solver", code="solver_failed", message="failed")
        ErrorRecord(node='solver', code='solver_failed', message='failed', missing_fields=[])
    """

    model_config = ConfigDict(extra="forbid")

    node: str
    code: ErrorCode = "unknown_error"
    message: str
    missing_fields: list[str] = Field(default_factory=list)

    @classmethod
    def from_exception(
        cls,
        node: str,
        exc: Exception,
        task: Optional[TaskItem] = None,  # noqa: ARG003 - 保留公开调用签名
    ) -> "ErrorRecord":
        """从 Agent 异常生成结构化错误记录。

        Args:
            node: 出错 Agent 节点。
            exc: 捕获到的异常。
            task: 关联任务；错误类别和缺参以异常为准。

        Returns:
            ErrorRecord: 结构化错误记录。

        Raises:
            pydantic.ValidationError: 当字段不满足 schema 时抛出。
        """

        message = _redact_error_message(str(exc))
        cause = exc if isinstance(exc, RequestInputError) else exc.__cause__
        if isinstance(cause, RequestInputError):
            return cls(
                node=node,
                code=cause.code,
                message=message,
                missing_fields=list(cause.missing_fields),
            )
        # 意图缺项不能覆盖适配器、网格器或求解器报告的根因。
        missing_fields = missing_fields_from_message(message) if node == "designer" else []
        return cls(
            node=node,
            code=_classify_error(node, message, missing_fields),
            message=message,
            missing_fields=missing_fields,
        )


class ReferenceEvaluation(BaseModel):
    """同一物理量的计算值、参考值、公差与判定。"""

    model_config = ConfigDict(extra="forbid")

    quantity: str = "result"
    unit: str = ""
    predicted: Optional[float] = None
    reference: Optional[float] = None
    relative_error: Optional[float] = None
    tolerance: Optional[float] = None
    # 零参考值使用与主结果相同单位的误差和公差，保留空的相对误差字段。
    absolute_error: Optional[float] = None
    absolute_tolerance: Optional[float] = None
    verification_status: VerificationStatus = "unverified"
    reference_reason: str | None = None


class StepEvaluation(ReferenceEvaluation):
    """结束解帧的身份、参考解检查和独立反力平衡。"""

    model_config = ConfigDict(allow_inf_nan=False)

    step_id: str = Field(min_length=1)
    sequence: int = Field(ge=1)
    increment: int = Field(ge=1)
    total_time: float | None = Field(gt=0)
    equilibrium: EquilibriumReport


class ResultSummary(ReferenceEvaluation):
    """求解和后处理共用的末步摘要。"""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    success: bool = False
    model_case_id: str = ""
    verification_step: Optional[str] = None
    passed: bool = False
    equilibrium: EquilibriumReport | None = None
    solver: str = ""


class SolverRunSummary(ResultSummary):
    """求解结果、分析步验收依据、输出文件及求解器诊断。"""

    task_title: str = ""
    output_files: list[Path] = Field(default_factory=list)
    mesh_file: Optional[Path] = None
    mesh_metadata: dict[str, Any] = Field(default_factory=dict)
    solver_llm_trace: Optional[AgentLLMTrace] = None
    values: dict[str, Any] = Field(default_factory=dict)
    step_evaluations: list[StepEvaluation] = Field(default_factory=list)
    case_verification_status: VerificationStatus | None = None

    @model_validator(mode="after")
    def _validate_case_evaluation(self) -> "SolverRunSummary":
        # 空列表对应无原生结束帧的摘要，不能推断整个载荷序列已校核。
        if not self.step_evaluations:
            if self.case_verification_status is not None:
                raise ValueError("案例评价必须有逐步证据。")
            return self
        if [step.sequence for step in self.step_evaluations] != list(
            range(1, len(self.step_evaluations) + 1)
        ) or len({step.step_id for step in self.step_evaluations}) != len(self.step_evaluations):
            raise ValueError("案例评价的分析步必须有连续序号和唯一名称。")
        if self.verification_step != self.step_evaluations[-1].step_id:
            raise ValueError("末步摘要的分析步与逐步评价不一致。")
        statuses = {
            status
            for step in self.step_evaluations
            for status in (step.verification_status, step.equilibrium.status)
        }
        status: VerificationStatus = (
            "failed"
            if not self.success or "failed" in statuses
            else "unverified"
            if "unverified" in statuses
            else "passed"
        )
        if self.case_verification_status not in (None, status):
            raise ValueError("案例评价与逐步判定不一致。")
        self.case_verification_status = status
        return self

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> "SolverRunSummary":
        """从求解器映射结果生成结构化摘要。

        Args:
            data: 求解器和评价阶段生成的字段。

        Returns:
            SolverRunSummary: 结构化求解摘要。

        Raises:
            pydantic.ValidationError: 当字段不满足 schema 时抛出。

        Example:
            >>> SolverRunSummary.from_mapping({"success": True, "passed": True}).passed
            True
        """

        trace = data.get("solver_llm_trace")
        parsed_trace = (
            trace
            if isinstance(trace, AgentLLMTrace)
            else AgentLLMTrace.model_validate(trace)
            if isinstance(trace, dict)
            else None
        )
        output_files = data.get("output_files", [])
        if not isinstance(output_files, list):
            output_files = []
        mesh_file = data.get("mesh_file")
        predicted = _predicted_value(data)
        success = _bool_value(data.get("success"), default=False)
        passed = _bool_value(data.get("passed"), default=False)
        verification_status = _verification_status(data)
        verification_step = data.get("verification_step")
        raw_equilibrium = data.get("equilibrium")
        equilibrium = (
            raw_equilibrium
            if isinstance(raw_equilibrium, EquilibriumReport)
            else EquilibriumReport.model_validate(raw_equilibrium)
            if isinstance(raw_equilibrium, dict)
            else None
        )
        if not success:
            passed = False
            verification_status = "failed"
            if equilibrium is not None and equilibrium.status == "passed":
                equilibrium = equilibrium.model_copy(
                    update={
                        "status": "failed",
                        "reason": "求解结果失败，不能进行反力平衡校核。",
                    }
                )
        return cls(
            success=success,
            model_case_id=str(data.get("model_case_id", "")),
            quantity=str(data.get("quantity", "result")),
            unit=str(data.get("unit", "")),
            predicted=predicted,
            reference=_optional_float(data.get("reference")),
            relative_error=_optional_float(data.get("relative_error")),
            tolerance=_optional_float(data.get("tolerance")),
            absolute_error=_optional_float(data.get("absolute_error")),
            absolute_tolerance=_optional_float(data.get("absolute_tolerance")),
            verification_step=verification_step if isinstance(verification_step, str) else None,
            passed=passed,
            verification_status=verification_status,
            reference_reason=data.get("reference_reason"),
            equilibrium=equilibrium,
            solver=str(data.get("solver", "")),
            task_title=str(data.get("task_title", "")),
            output_files=[Path(item) for item in output_files],
            mesh_file=Path(mesh_file) if mesh_file else None,
            mesh_metadata=_dict_value(data.get("mesh_metadata")),
            solver_llm_trace=parsed_trace,
            values={
                key: value
                for key, value in data.items()
                if key not in {"case_verification_status", "step_evaluations"}
            },
            step_evaluations=data.get("step_evaluations", []),
            case_verification_status=data.get("case_verification_status"),
        )

    def get(self, key: str, default: Any = None) -> Any:
        """按字段名读取摘要值。

        Args:
            key: 字段名。
            default: 未命中时返回的默认值。

        Returns:
            Any: 字段值。

        Raises:
            无。

        Example:
            >>> SolverRunSummary(predicted=2.0).get("predicted")
            2.0
        """

        if key in self.__class__.model_fields:
            return getattr(self, key)
        return self.values.get(key, default)

    def __getitem__(self, key: str) -> Any:
        value = self.get(key, None)
        if value is None and key not in self:
            raise KeyError(key)
        return value

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and (key in self.__class__.model_fields or key in self.values)

    def to_mapping(self, *, include_solver_fields: bool = True) -> dict[str, Any]:
        """导出兼容工具层的映射结果。

        Args:
            无。

        Returns:
            dict[str, Any]: JSON 友好的结果映射。

        Raises:
            无。

        Example:
            >>> SolverRunSummary(predicted=1.0).to_mapping()["predicted"]
            1.0
        """

        data = public_solver_values(self.values, include_solver_fields=include_solver_fields)
        data.update(self.model_dump(mode="json", exclude={"solver_llm_trace", "values"}))
        _sanitize_public_solver_paths(data)
        data["solver_llm_trace"] = _public_llm_trace(self.solver_llm_trace)
        return data


class PostProcessingSummary(ResultSummary):
    """后处理保留求解验收，并提供提取的结果标量和阶段记录。"""

    postproc_llm_trace: Optional[AgentLLMTrace] = None
    analyst_llm_trace: Optional[AgentLLMTrace] = None
    scalars: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_solver_summary(
        cls,
        solver_result: SolverRunSummary,
        postproc_llm_trace: AgentLLMTrace,
        scalars: Optional[dict[str, Any]] = None,
    ) -> "PostProcessingSummary":
        """从求解摘要生成后处理摘要。

        Args:
            solver_result: SolverAgent 输出。
            postproc_llm_trace: PostProcAgent LLM 审计记录。
            scalars: 后处理阶段生成的标量结果。

        Returns:
            PostProcessingSummary: 结构化后处理摘要。

        Raises:
            pydantic.ValidationError: 当字段不满足 schema 时抛出。

        Example:
            >>> trace = AgentLLMTrace(agent="PostProc", used=False)
            >>> summary = SolverRunSummary(predicted=1.0)
            >>> PostProcessingSummary.from_solver_summary(summary, trace).predicted
            1.0
        """

        return cls(
            postproc_llm_trace=postproc_llm_trace,
            scalars=_merged_scalars(solver_result, scalars),
            **solver_result.model_dump(include=set(ResultSummary.model_fields)),
        )

    def get(self, key: str, default: Any = None) -> Any:
        """按字段名读取后处理摘要值。"""

        if key in self.__class__.model_fields:
            return getattr(self, key)
        return self.scalars.get(key, default)

    def __getitem__(self, key: str) -> Any:
        value = self.get(key, None)
        if value is None and key not in self:
            raise KeyError(key)
        return value

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and (key in self.__class__.model_fields or key in self.scalars)

    def to_mapping(self) -> dict[str, Any]:
        """导出 JSON 友好的后处理摘要。"""

        data = public_solver_values(self.scalars)
        data.update(
            self.model_dump(
                mode="json",
                exclude={"postproc_llm_trace", "analyst_llm_trace", "scalars"},
            )
        )
        data["postproc_llm_trace"] = _public_llm_trace(self.postproc_llm_trace)
        data["analyst_llm_trace"] = _public_llm_trace(self.analyst_llm_trace)
        return data


class DesignAgentOutput(BaseModel):
    """DesignerAgent 输出。

    Args:
        model_params: 结构化仿真参数。
        simulation_case: 通过执行前来源门禁的版本化仿真案例。
        designer_llm_trace: DesignerAgent LLM 审计记录。

    Returns:
        DesignAgentOutput: Designer 节点输出。

    Raises:
        pydantic.ValidationError: 当字段不满足 schema 时抛出。
    """

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    model_params: ModelParams
    simulation_case: SimulationCase
    designer_llm_trace: AgentLLMTrace


class MeshAgentOutput(BaseModel):
    """MeshAgent 输出。

    Args:
        mesh_result: 网格生成结果。
        mesh_llm_trace: MeshAgent LLM 审计记录。

    Returns:
        MeshAgentOutput: Mesh 节点输出。

    Raises:
        pydantic.ValidationError: 当字段不满足 schema 时抛出。
    """

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    mesh_result: MeshResult
    mesh_llm_trace: AgentLLMTrace
    model_params: ModelParams | None = None


class TaskRunRecord(BaseModel):
    """单条任务运行记录。

    Args:
        task: 任务描述。
        model_params: 结构化仿真参数。
        simulation_case: 版本化仿真案例契约。
        mesh_result: 网格生成结果。
        solver_result: 求解摘要。
        analysis_text: 工程分析文本。
        designer_llm_trace: DesignerAgent LLM 审计记录。
        mesh_llm_trace: MeshAgent LLM 审计记录。
        error: 任务错误记录。

    Returns:
        TaskRunRecord: 单条任务运行记录。

    Raises:
        pydantic.ValidationError: 当字段不满足 schema 时抛出。

    Example:
        >>> TaskRunRecord(task=TaskItem(task_id="TASK_1", case_id="STATIC-STRUCTURAL", title="x"))
        TaskRunRecord(...)
    """

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    task: TaskItem
    model_params: Optional[ModelParams] = None
    simulation_case: Optional[SimulationCase] = None
    mesh_result: Optional[MeshResult] = None
    solver_result: SolverRunSummary = Field(default_factory=SolverRunSummary)
    post_summary: PostProcessingSummary = Field(default_factory=PostProcessingSummary)
    analysis_text: str = ""
    designer_llm_trace: Optional[AgentLLMTrace] = None
    mesh_llm_trace: Optional[AgentLLMTrace] = None
    figures: list[Path] = Field(default_factory=list)
    error: Optional[ErrorRecord] = None

    @model_validator(mode="after")
    def _derive_case_contract(self) -> "TaskRunRecord":
        if self.model_params is not None and self.simulation_case is None:
            raw_request = self.task.intent.raw_request if self.task.intent else None
            parser = self.task.intent.source if self.task.intent else "legacy"
            self.simulation_case = self.model_params.to_simulation_case(
                raw_request=raw_request,
                parser=parser,
                provenance_confidence=(
                    self.task.execution_confidence
                    if self.task.execution_confidence is not None
                    else self.task.intent.confidence
                    if self.task.intent
                    else None
                ),
            )
        return self


class WorkflowResult(BaseModel):
    """完整工作流结果。

    Args:
        success: 工作流是否成功。
        request: 用户请求文本。
        tasks: 任务运行记录。
        report: Markdown 报告。
        errors: 错误记录。
        reporter_llm_trace: ReporterAgent LLM 审计记录。

    Returns:
        WorkflowResult: 完整工作流结果。

    Raises:
        pydantic.ValidationError: 当字段不满足 schema 时抛出。

    Example:
        >>> WorkflowResult(success=True, request="结构静力分析")
        WorkflowResult(success=True, request='结构静力分析', ...)
    """

    model_config = ConfigDict(extra="forbid")

    success: bool
    request: str
    tasks: list[TaskRunRecord] = Field(default_factory=list)
    report: str = ""
    work_dir: Optional[Path] = None
    report_path: Optional[Path] = None
    errors: list[ErrorRecord] = Field(default_factory=list)
    reporter_llm_trace: Optional[AgentLLMTrace] = None

    def summary(self, *, include_solver_fields: bool = True) -> dict[str, Any]:
        """导出 SDK 摘要。

        Args:
            include_solver_fields: 是否在求解摘要中内嵌原始场、映射场和结果网格。

        Returns:
            dict[str, Any]: 结构化摘要。

        Raises:
            无。

        Example:
            >>> WorkflowResult(success=True, request="x").summary()["success"]
            True
        """

        return {
            "success": self.success,
            "work_dir": str(self.work_dir) if self.work_dir else None,
            "report_path": str(self.report_path) if self.report_path else None,
            "reporter_llm_trace": _public_llm_trace(self.reporter_llm_trace),
            "tasks": [
                {
                    "task_id": record.task.task_id,
                    "case_id": record.task.case_id,
                    "capability_id": record.task.capability_id,
                    "title": record.task.title,
                    "analysis_type": record.task.analysis_type,
                    "intent": record.task.intent.model_dump(mode="json")
                    if record.task.intent
                    else None,
                    "planner_llm_trace": _public_llm_trace(record.task.planner_llm_trace),
                    "designer_llm_trace": _public_llm_trace(record.designer_llm_trace),
                    "model_params": record.model_params.model_dump(mode="json")
                    if record.model_params
                    else None,
                    "simulation_case": record.simulation_case.model_dump(mode="json")
                    if record.simulation_case
                    else None,
                    "mesh_llm_trace": _public_llm_trace(record.mesh_llm_trace),
                    "mesh_result": record.mesh_result.model_dump(mode="json")
                    if record.mesh_result
                    else None,
                    "solver_result": _public_solver_summary(
                        record.solver_result, include_solver_fields=include_solver_fields
                    ),
                    "post_summary": _public_post_summary(record.post_summary),
                    "analysis_text": record.analysis_text,
                    "error": record.error.model_dump(mode="json") if record.error else None,
                }
                for record in self.tasks
            ],
            "errors": [error.model_dump() for error in self.errors],
        }


def _optional_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
        return number if math.isfinite(number) else None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    return None


def _bool_value(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            return default
        if value == 0:
            return False
        if value == 1:
            return True
        return default
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"true", "1", "yes", "y", "pass", "passed", "ok", "success"}:
            return True
        if text in {"false", "0", "no", "n", "fail", "failed", "error", "failure"}:
            return False
    return default


def _predicted_value(data: dict[str, Any]) -> Optional[float]:
    predicted = _optional_float(data.get("predicted"))
    if predicted is not None:
        return predicted
    quantity = data.get("quantity")
    if isinstance(quantity, str) and quantity:
        return _optional_float(data.get(quantity))
    return None


def _verification_status(data: dict[str, Any]) -> VerificationStatus:
    value = str(data.get("verification_status", "")).lower()
    if value in {"passed", "failed", "unverified"}:
        return cast(VerificationStatus, value)

    has_reference_check = _optional_float(data.get("reference")) is not None and any(
        all(_optional_float(data.get(key)) is not None for key in pair)
        for pair in (("relative_error", "tolerance"), ("absolute_error", "absolute_tolerance"))
    )
    if has_reference_check:
        return "passed" if _bool_value(data.get("passed"), default=False) else "failed"
    if _bool_value(data.get("success"), default=False):
        return "unverified"
    return "failed"


def _dict_value(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _public_llm_trace(trace: Optional[AgentLLMTrace]) -> dict[str, Any] | None:
    if trace is None:
        return None
    return {
        "agent": trace.agent,
        "used": trace.used,
        "error": redact_sensitive_text(trace.error) if trace.error is not None else None,
        "prompt_chars": len(trace.prompt),
        "response_chars": len(trace.response),
    }


def _public_solver_summary(
    summary: SolverRunSummary, *, include_solver_fields: bool
) -> dict[str, Any]:
    data = summary.model_dump(
        mode="json",
        exclude={"solver_llm_trace", "values"},
    )
    data["solver_llm_trace"] = _public_llm_trace(summary.solver_llm_trace)
    data["values"] = public_solver_values(
        summary.values, include_solver_fields=include_solver_fields
    )
    _sanitize_public_solver_paths(data)
    return data


def _public_post_summary(summary: PostProcessingSummary) -> dict[str, Any]:
    data = summary.model_dump(
        mode="json",
        exclude={"postproc_llm_trace", "analyst_llm_trace"},
    )
    data["postproc_llm_trace"] = _public_llm_trace(summary.postproc_llm_trace)
    data["analyst_llm_trace"] = _public_llm_trace(summary.analyst_llm_trace)
    data["scalars"] = public_solver_values(summary.scalars)
    return data


def public_solver_values(
    values: dict[str, Any], *, include_solver_fields: bool = True
) -> dict[str, Any]:
    """序列化公开求解数据，可在递归转换前排除密集字段。"""

    data = {
        str(key): _public_value(value)
        for key, value in values.items()
        if include_solver_fields or key not in SOLVER_DETAIL_KEYS
    }
    _sanitize_public_solver_paths(data)
    return data


def _sanitize_public_solver_paths(data: dict[str, Any]) -> None:
    """将求解器公开字段限制为相对路径或文件名。"""

    for key in ("output_files", "mesh_file", "field_json", "odb"):
        if key in data:
            data[key] = portable_public_path(data[key])


def _public_value(value: Any) -> Any:
    if isinstance(value, AgentLLMTrace):
        return _public_llm_trace(value)
    if isinstance(value, BaseModel):
        return _public_value(value.model_dump(mode="json"))
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        if _looks_like_trace_mapping(value):
            return _public_trace_mapping(value)
        return {str(key): _public_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_public_value(item) for item in value]
    return value


def _looks_like_trace_mapping(value: dict[Any, Any]) -> bool:
    keys = {str(key) for key in value}
    return {"agent", "used"}.issubset(keys) and bool({"prompt", "response"} & keys)


def _public_trace_mapping(value: dict[Any, Any]) -> dict[str, Any]:
    prompt = str(value.get("prompt", ""))
    response = str(value.get("response", ""))
    error = value.get("error")
    return {
        "agent": str(value.get("agent", "")),
        "used": _bool_value(value.get("used"), default=False),
        "error": redact_sensitive_text(str(error)) if error is not None else None,
        "prompt_chars": len(prompt),
        "response_chars": len(response),
    }


def _merged_scalars(
    solver_result: SolverRunSummary,
    postproc_scalars: Optional[dict[str, Any]],
) -> dict[str, Any]:
    scalars = solver_result.to_mapping(include_solver_fields=False)
    # 逐步判定通过求解摘要提供，后处理标量不再携带同一列表。
    scalars.pop("step_evaluations", None)
    if postproc_scalars:
        scalars.update(postproc_scalars)
    return scalars


def _redact_error_message(message: str) -> str:
    return redact_sensitive_text(message)


def _classify_error(node: str, message: str, missing_fields: list[str]) -> ErrorCode:
    if node == "planner":
        if "request 不能为空" in message:
            return "empty_request"
        if "标准验证算例属于独立测试入口" in message:
            return "validation_case_request"
        if "无法识别" in message:
            return "unsupported_request"

    if "多个几何类型" in message or "单个仿真任务" in message:
        return "ambiguous_request"

    if missing_fields:
        return "missing_required_inputs"

    if "执行前检查失败" in message:
        return "execution_not_ready"

    if node == "designer":
        if "TaskItem.intent" in message:
            return "missing_intent"
        return "design_failed"
    if node == "mesh":
        return "mesh_failed"
    if node == "solver":
        return "solver_failed"
    if node == "postproc":
        return "postproc_failed"
    if node == "analyst":
        return "analysis_failed"
    if node == "reporter":
        return "report_failed"
    return "unknown_error"
