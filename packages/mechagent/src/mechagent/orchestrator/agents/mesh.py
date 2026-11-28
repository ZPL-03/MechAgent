"""MeshAgent。"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from mechagent.config import MechAgentConfig
from mechagent.core.cad_mesh import is_cad_solid_model
from mechagent.core.factory import create_mesher
from mechagent.core.mesher import (
    MeshConfig,
    MeshCurvePairMapping,
    MeshLocalSizeProvenance,
    MeshProvenance,
    MeshQualityGate,
    MeshResult,
)
from mechagent.core.models import ElementType, MeshSpec, ModelParams
from mechagent.core.models.geometry import CAD_TETRAHEDRA, STRUCTURED_HEXAHEDRA
from mechagent.evidence import sha256
from mechagent.orchestrator.capabilities import get_capability
from mechagent.orchestrator.llm_advisor import AgentLLMAdvisor, AgentLLMTrace
from mechagent.orchestrator.llm_payload import advisory_payload
from mechagent.orchestrator.models import MeshAgentOutput, TaskItem


class MeshAgent:
    """生成网格并记录网格质量。

    Args:
        config: 全局配置。
        work_dir: 运行目录。

    Returns:
        MeshAgent: Mesh 节点实例。

    Raises:
        OSError: 当运行目录无法创建时抛出。

    Example:
        >>> MeshAgent(MechAgentConfig(), Path("mechagent_output")).generate(tc01_model_params())
        MeshResult(...)
    """

    def __init__(self, config: MechAgentConfig, work_dir: Path) -> None:
        self.config = config
        self.advisor = AgentLLMAdvisor(config)
        self.work_dir = work_dir
        self.work_dir.mkdir(parents=True, exist_ok=True)

    def generate(self, model_params: ModelParams, task: TaskItem | None = None) -> MeshResult:
        """生成网格。

        Args:
            model_params: 结构化仿真参数。
            task: Planner 输出任务，用于能力级工具选择。

        Returns:
            MeshResult: 网格生成结果。

        Raises:
            无。

        Example:
            >>> agent.generate(model_params)
            MeshResult(success=True, ...)
        """

        return self.generate_with_trace(model_params, task).mesh_result

    def generate_with_trace(
        self,
        model_params: ModelParams,
        task: TaskItem | None = None,
        *,
        mesher_name: str | None = None,
    ) -> MeshAgentOutput:
        """生成网格和 Mesh LLM 审计记录。

        Args:
            model_params: 结构化仿真参数。
            task: Planner 输出任务，用于能力级工具选择。

        Returns:
            MeshAgentOutput: 网格结果和审计记录。

        Raises:
            无。
        """

        mesher_name = mesher_name or self._mesher_name(model_params, task)
        model_for_mesh = model_params
        if mesher_name == "gmsh-cad-inp" and model_params.mesh.element_type not in CAD_TETRAHEDRA:
            # 以网格器实际支持的单元生成建议上下文，兼容只声明实体类型的案例。
            model_for_mesh = model_params.model_copy(
                update={
                    "mesh": model_params.mesh.model_copy(update={"element_type": ElementType.C3D4})
                }
            )
        trace = self.advisor.complete(
            "MeshAgent",
            "根据结构化有限元模型生成网格策略建议",
            lambda: advisory_payload(_mesh_strategy_context(model_for_mesh, task, mesher_name)),
            (
                "只输出 JSON 对象，字段包括 seed_size、element_type、rationale。"
                "seed_size 单位为 mm，必须是正数；element_type 必须匹配几何和网格器。"
                "局部尺寸、CAD 边配对和材料分区沿用案例声明。"
            ),
        )
        model_for_mesh, trace = _apply_llm_mesh_strategy(model_for_mesh, trace, mesher_name)
        mesher = create_mesher(
            mesher_name,
            MeshConfig(
                work_dir=self.work_dir,
                seed_size=model_for_mesh.mesh.seed_size,
                min_quality=self.config.mesher.min_quality,
                healing=self.config.cad.healing,
                cad_volume_optimization=self.config.mesher.cad_volume_optimization,
            ),
        )
        result = mesher.generate(model_for_mesh)
        result = _apply_quality_gate(result, self.config.mesher.min_quality)
        result = _attach_provenance(result, model_for_mesh, mesher_name)
        if (
            result.success
            and model_for_mesh.mesh.seed_size != model_params.mesh.seed_size
            and result.metadata.get("mesh_strategy_source") is None
        ):
            result = result.model_copy(
                update={"metadata": {**result.metadata, "mesh_strategy_source": "llm"}}
            )
        return MeshAgentOutput(
            mesh_result=result,
            mesh_llm_trace=trace,
            model_params=model_for_mesh,
        )

    def _mesher_name(self, model_params: ModelParams, task: TaskItem | None) -> str:
        if task is not None and task.capability_id:
            capability = get_capability(task.capability_id)
            if capability.mesher_name:
                return capability.mesher_name
        if self.config.mesher.default == "calculix-inp" and is_cad_solid_model(model_params):
            return "gmsh-cad-inp"
        return self.config.mesher.default


def _apply_quality_gate(result: MeshResult, min_quality: float) -> MeshResult:
    if not result.success:
        if result.quality:
            return result.model_copy(
                update={
                    "metadata": {
                        **result.metadata,
                        "quality_gate": _quality_gate(result.quality, min_quality, "failed"),
                    }
                }
            )
        return result
    if result.mesh_file is None:
        return result.model_copy(
            update={
                "success": False,
                "error_message": "网格结果缺少 mesh_file，求解阶段无法继续。",
            }
        )
    if not result.mesh_file.is_file():
        return result.model_copy(
            update={
                "success": False,
                "error_message": f"网格结果文件不存在: {result.mesh_file}",
            }
        )
    mesh_sha256 = sha256(result.mesh_file)
    declared_sha256 = result.metadata.get("mesh_sha256")
    if declared_sha256 is not None and declared_sha256 != mesh_sha256:
        return result.model_copy(
            update={
                "success": False,
                "error_message": "网格文件 SHA-256 与结果元数据不一致。",
            }
        )
    result = result.model_copy(update={"metadata": {**result.metadata, "mesh_sha256": mesh_sha256}})
    invalid = [name for name, value in result.quality.items() if not math.isfinite(value)]
    if invalid:
        details = "、".join(f"{name}={result.quality[name]}" for name in invalid)
        return result.model_copy(
            update={
                "success": False,
                "error_message": f"网格质量指标不是有限数值: {details}。",
                "metadata": {
                    **result.metadata,
                    "quality_gate": _quality_gate(result.quality, min_quality, "failed"),
                },
            }
        )
    failed = [
        name
        for name, value in result.quality.items()
        if name.startswith("min_") and value < min_quality
    ]
    if not failed:
        return result.model_copy(
            update={
                "metadata": {
                    **result.metadata,
                    "quality_gate": _quality_gate(result.quality, min_quality, "passed"),
                }
            }
        )
    details = "、".join(f"{name}={result.quality[name]:.6g}" for name in failed)
    return result.model_copy(
        update={
            "success": False,
            "error_message": f"网格质量低于阈值 {min_quality:.6g}: {details}。",
            "metadata": {
                **result.metadata,
                "quality_gate": _quality_gate(result.quality, min_quality, "failed"),
            },
        }
    )


def _attach_provenance(
    result: MeshResult,
    model_params: ModelParams,
    mesher_name: str,
) -> MeshResult:
    """为成功网格生成类型化来源摘要。"""

    if not result.success:
        return result
    gate_payload = result.metadata.get("quality_gate")
    mesh_sha256 = result.metadata.get("mesh_sha256")
    if not isinstance(gate_payload, dict):
        return result.model_copy(
            update={
                "success": False,
                "error_message": "网格结果缺少可验证的 quality_gate，无法生成来源摘要。",
            }
        )
    if not isinstance(mesh_sha256, str):
        return result.model_copy(
            update={
                "success": False,
                "error_message": "网格结果缺少可验证的 mesh_sha256，无法生成来源摘要。",
            }
        )
    region_names: set[str] = set()
    for key in ("region_node_sets", "case_regions"):
        value = result.metadata.get(key)
        if isinstance(value, dict):
            region_names.update(str(name) for name in value if str(name).strip())
    try:
        curve_pairs = [
            MeshCurvePairMapping.model_validate(item)
            for item in result.metadata.get("translated_curve_pairs", [])
        ]
        if [item.spec for item in curve_pairs] != model_params.mesh.translated_curve_pairs:
            raise ValueError("网格结果的 CAD 边配对与案例声明不一致。")
        provenance = MeshProvenance(
            case_id=model_params.case_id,
            geometry_type=model_params.geometry.type.value,
            mesher=mesher_name,
            seed_size_mm=model_params.mesh.seed_size,
            element_type=model_params.mesh.element_type.value,
            mesh_sha256=mesh_sha256,
            quality_metrics=dict(result.quality),
            quality_gate=MeshQualityGate.model_validate(gate_payload),
            region_names=sorted(region_names),
            cad_source_sha256=_optional_digest(result.metadata.get("source_sha256")),
            topology_digest=_optional_text(result.metadata.get("topology_digest")),
            solid_count=_solid_count(result.metadata),
            part_ids=_part_ids(result.metadata),
            connection_semantics=result.metadata.get("connection_semantics", "single_part"),
            shared_face_ids=result.metadata.get("shared_face_ids", []),
            translated_curve_pairs=curve_pairs,
            local_size_fields=[
                MeshLocalSizeProvenance.model_validate(item)
                for item in result.metadata.get("local_size_fields", [])
            ],
        )
    except (TypeError, ValueError) as exc:
        return result.model_copy(
            update={
                "success": False,
                "error_message": f"网格来源摘要无效: {exc}",
            }
        )
    return result.model_copy(update={"provenance": provenance})


def _optional_digest(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value):
        return value
    return None


def _optional_text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value
    return None


def _solid_count(metadata: dict[str, Any]) -> int:
    value = metadata.get("solid_count")
    return value if isinstance(value, int) and value >= 1 else 1


def _part_ids(metadata: dict[str, Any]) -> list[str]:
    value = metadata.get("part_ids")
    if not isinstance(value, list):
        return []
    return sorted({item for item in value if isinstance(item, str) and item.strip()})


def _quality_gate(
    quality: dict[str, float],
    threshold: float,
    status: str,
) -> dict[str, Any]:
    return {
        "threshold": threshold,
        "lower_bound_metrics": sorted(name for name in quality if name.startswith("min_")),
        "status": status,
    }


def _mesh_strategy_context(
    model_params: ModelParams, task: TaskItem | None, mesher_name: str
) -> dict[str, Any]:
    return {
        "mesher": mesher_name,
        "task": task.model_dump(mode="json", exclude={"planner_llm_trace"}) if task else None,
        "model_params": model_params.model_dump(mode="json"),
        "current_mesh": model_params.mesh.model_dump(mode="json"),
        "strategy_rules": [
            "保持与几何兼容的单元类型。",
            "网格尺寸需要兼顾计算成本、几何特征和载荷边界区域。",
            "开孔板应考虑孔径附近网格加密。",
        ],
    }


def _apply_llm_mesh_strategy(
    model_params: ModelParams,
    trace: AgentLLMTrace,
    mesher_name: str,
) -> tuple[ModelParams, AgentLLMTrace]:
    if not trace.used or trace.error or not trace.response.strip():
        return model_params, trace

    payload = _parse_json_object(trace.response)
    if not payload:
        return model_params, trace.model_copy(
            update={"error": "LLM 网格策略不是可解析的 JSON 对象。"}
        )

    try:
        seed_size = _strategy_seed_size(payload)
        element_type = _strategy_element_type(payload)
    except ValueError as exc:
        return model_params, trace.model_copy(update={"error": str(exc)})

    errors: list[str] = []
    mesh_updates: dict[str, Any] = {}

    if seed_size is not None:
        seed_error = _validate_seed_size(seed_size, model_params.mesh.seed_size)
        if seed_error:
            errors.append(seed_error)
        else:
            mesh_updates["seed_size"] = seed_size

    if element_type is not None:
        element_error = _validate_element_type(element_type, model_params, mesher_name)
        if element_error:
            errors.append(element_error)
        else:
            mesh_updates["element_type"] = ElementType(element_type)

    if errors:
        return model_params, trace.model_copy(update={"error": "；".join(errors)})
    if not mesh_updates:
        return model_params, trace

    try:
        # 全局尺寸的候选值必须与显式局部场兼容，继续校验 CAD 与单元类型的组合。
        next_mesh = MeshSpec.model_validate(dict(model_params.mesh) | mesh_updates)
        updated = ModelParams.model_validate(dict(model_params) | {"mesh": next_mesh})
    except ValidationError as exc:
        validation_errors = exc.errors(
            include_url=False, include_context=False, include_input=False
        )
        detail = "；".join(
            error["msg"].removeprefix("Value error, ") for error in validation_errors
        )
        return model_params, trace.model_copy(
            update={"error": f"LLM 网格策略不满足案例约束：{detail}"}
        )
    return updated, trace


def _parse_json_object(response: str) -> dict[str, Any]:
    text = response.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if match is None:
            return {}
        try:
            parsed = json.loads(match.group(0))
        except json.JSONDecodeError:
            return {}
    return parsed if isinstance(parsed, dict) else {}


def _strategy_seed_size(payload: dict[str, Any]) -> float | None:
    for key in ("seed_size", "seed_size_mm", "mesh_seed", "mesh_seed_mm", "element_size"):
        value = payload.get(key)
        if value is None:
            continue
        if isinstance(value, bool):
            raise ValueError("LLM 网格尺寸必须是数值。")
        try:
            return float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("LLM 网格尺寸必须是数值。") from exc
    mesh = payload.get("mesh")
    if isinstance(mesh, dict):
        return _strategy_seed_size(mesh)
    return None


def _strategy_element_type(payload: dict[str, Any]) -> str | None:
    for key in ("element_type", "element"):
        value = payload.get(key)
        if value is not None:
            if not isinstance(value, str) or not value.strip():
                raise ValueError("LLM 单元类型必须是非空字符串。")
            return value.strip().upper()
    mesh = payload.get("mesh")
    if isinstance(mesh, dict):
        return _strategy_element_type(mesh)
    return None


def _validate_seed_size(seed_size: float, current_seed_size: float) -> str:
    if not math.isfinite(seed_size) or seed_size <= 0:
        return "LLM 网格尺寸必须是有限正数。"
    lower = max(current_seed_size / 5.0, 0.1)
    upper = current_seed_size * 5.0
    if seed_size < lower or seed_size > upper:
        return f"LLM 网格尺寸 {seed_size:.6g} mm 超出允许范围 [{lower:.6g}, {upper:.6g}] mm。"
    return ""


def _validate_element_type(element_type: str, model_params: ModelParams, mesher_name: str) -> str:
    try:
        parsed = ElementType(element_type)
    except ValueError:
        return f"LLM 单元类型 {element_type} 不在支持集合内。"
    if mesher_name == "gmsh-cad-inp":
        return "" if parsed in CAD_TETRAHEDRA else "网格器 gmsh-cad-inp 接受 C3D4 或 C3D10。"
    allowed = _allowed_element_types(model_params.geometry.type)
    if parsed not in allowed:
        allowed_text = "、".join(
            item.value for item in sorted(allowed, key=lambda item: item.value)
        )
        return (
            f"LLM 单元类型 {parsed.value} 与几何 {model_params.geometry.type.value} "
            f"不兼容，允许 {allowed_text}。"
        )
    return ""


def _allowed_element_types(geometry_type: object) -> frozenset[ElementType]:
    mapping = {
        "beam": frozenset({ElementType.B31}),
        "plate": frozenset({ElementType.S4}),
        "solid": STRUCTURED_HEXAHEDRA,
    }
    return mapping.get(str(getattr(geometry_type, "value", geometry_type)), frozenset(ElementType))
