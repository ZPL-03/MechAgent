"""Designer Agent。"""

from __future__ import annotations

from typing import Optional

from pydantic import ValidationError

from mechagent.config import MechAgentConfig
from mechagent.core.models import ModelParams, SimulationCase
from mechagent.core.rules import ensure_parameter_ranges
from mechagent.orchestrator.capabilities import SimulationCapability, get_capability
from mechagent.orchestrator.intent import RequestInputError
from mechagent.orchestrator.llm_advisor import AgentLLMAdvisor, AgentLLMTrace
from mechagent.orchestrator.llm_structured import (
    model_params_contract,
    model_params_payload,
    parse_llm_model_params,
)
from mechagent.orchestrator.models import DesignAgentOutput, TaskItem
from mechagent.redaction import redact_sensitive_text


class DesignerAgent:
    """将任务转换为结构化仿真参数。

    Args:
        无。

    Returns:
        DesignerAgent: Designer 节点实例。

    Raises:
        无。

    Example:
        >>> task = TaskItem(
        ...     task_id="TASK_1",
        ...     case_id="STATIC-STRUCTURAL",
        ...     title="结构静力分析",
        ...     capability_id="structural_static",
        ...     intent=SimulationIntent(
        ...         raw_request="长1000mm、截面20mmx40mm、材料钢的悬臂梁，一端固支，向下1000N",
        ...         capability_id="structural_static",
        ...     ),
        ... )
        >>> DesignerAgent().design(task).geometry.type.value
        'beam'
    """

    def __init__(self, config: Optional[MechAgentConfig] = None) -> None:
        self.advisor = AgentLLMAdvisor(config)

    def design(self, task: TaskItem) -> ModelParams:
        """生成 `ModelParams`。

        Args:
            task: Planner 输出任务。

        Returns:
            ModelParams: 结构化仿真参数。

        Raises:
            ValueError: 当任务类型不受支持或缺少必要参数时抛出。

        Example:
            >>> DesignerAgent().design(task)
            ModelParams(...)
        """

        return self.design_with_trace(task).model_params

    def design_with_trace(self, task: TaskItem) -> DesignAgentOutput:
        """生成仿真参数和 Designer LLM 审计记录。

        Args:
            task: Planner 输出任务。

        Returns:
            DesignAgentOutput: 结构化参数和审计记录。

        Raises:
            ValueError: 当任务类型不受支持或缺少必要参数时抛出。
        """

        capability, raw_request = _task_request(task)
        try:
            params, simulation_case = _validated_design(task, capability, raw_request)
        except ValueError as exc:
            trace = self._review(capability, raw_request)
            raise DesignerAgentError(str(exc), trace) from exc

        return DesignAgentOutput(
            model_params=params,
            simulation_case=simulation_case,
            designer_llm_trace=self._review(capability, raw_request, params),
        )

    def _review(
        self, capability: SimulationCapability, request: str, draft: ModelParams | None = None
    ) -> AgentLLMTrace:
        # 候选仅进入审计记录，不能替代请求给出的几何、材料、边界或载荷。
        trace = self.advisor.complete(
            "Designer",
            "从自然语言提取几何、材料、载荷、边界、网格和分析参数",
            model_params_payload(request, capability, draft),
            model_params_contract(capability),
        )
        candidate, trace = parse_llm_model_params(
            trace, request, normalizer=capability.model_normalizer
        )
        if candidate is not None:
            try:
                _ensure_declared_model_case(capability, candidate)
            except ValueError as exc:
                trace = trace.model_copy(update={"error": redact_sensitive_text(str(exc))})
        return trace


class DesignerAgentError(ValueError):
    """Designer 阶段错误，保留已产生的 LLM 审计记录。"""

    def __init__(self, message: str, llm_trace: AgentLLMTrace | None = None) -> None:
        super().__init__(message)
        self.llm_trace = llm_trace


def validate_task_design(task: TaskItem) -> tuple[ModelParams, SimulationCase]:
    """预检和执行使用同一解析规则、模型约束和置信度门槛。"""

    capability, raw_request = _task_request(task)
    return _validated_design(task, capability, raw_request)


def _task_request(task: TaskItem) -> tuple[SimulationCapability, str]:
    if not task.capability_id:
        raise ValueError(f"DesignerAgent 不支持任务类型: {task.case_id}")
    if task.intent is None:
        raise ValueError("DesignerAgent 需要 TaskItem.intent 提供标准化仿真意图。")
    return get_capability(task.capability_id), task.intent.raw_request


def _validated_design(
    task: TaskItem, capability: SimulationCapability, request: str
) -> tuple[ModelParams, SimulationCase]:
    assert task.intent is not None
    try:
        params = capability.parser(request)
    except ValidationError as exc:
        # Schema 消息只引用字段和规则，不重复打印用户提交的值。
        details = "; ".join(
            f"{'.'.join(map(str, issue['loc']))}: {issue['msg']}"
            for issue in exc.errors(include_url=False, include_input=False)
        )
        raise RequestInputError("invalid_required_inputs", details) from exc
    try:
        ensure_parameter_ranges(params)
    except ValueError as exc:
        raise RequestInputError("invalid_required_inputs", str(exc)) from exc
    _ensure_declared_model_case(capability, params)
    if capability.execution_validator is not None:
        capability.execution_validator(params)
    if task.intent.missing_fields:
        raise RequestInputError.missing(task.title, task.intent.missing_fields)
    simulation_case = params.to_simulation_case(
        raw_request=request,
        parser="deterministic",
        provenance_confidence=task.intent.confidence,
    )
    simulation_case.ensure_execution_ready()
    return params, simulation_case


def _ensure_declared_model_case(
    capability: SimulationCapability,
    params: ModelParams,
) -> None:
    if not capability.model_case_ids:
        return
    if params.case_id in capability.model_case_ids:
        return
    supported = "、".join(capability.model_case_ids)
    msg = (
        f"模型编号不在能力声明范围: {params.case_id or '<empty>'}。"
        f"{capability.capability_id} 支持的模型编号: {supported}。"
    )
    raise ValueError(msg)
