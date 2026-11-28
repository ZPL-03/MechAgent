"""结构化案例的输入边界与执行准备。"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from mechagent.config import DEFAULT_MESH_MIN_QUALITY, DEFAULT_STATIC_NODE_FRAME_LIMIT
from mechagent.core.factory import registered_meshers, registered_solvers
from mechagent.core.models import (
    GeometryType,
    LoadStepSpec,
    LoadType,
    SimulationCase,
)
from mechagent.core.models.case import (
    CoordinateSystem,
    SolverControl,
    UnitSystem,
    validate_load_step_order,
)
from mechagent.core.models.geometry import STRUCTURED_HEXAHEDRA
from mechagent.core.regions import normalize_region_name
from mechagent.core.results import compute_case_digest, compute_physical_case_digest
from mechagent.core.solver import validate_linear_static_schedule
from mechagent.core.structured_hex import (
    MAX_STRUCTURED_HEX_NODES,
    STRUCTURED_LAYOUT_FIELDS,
    StructuredHexNodeLimit,
    StructuredLayout,
    plan_structured_model,
)
from mechagent.orchestrator.capabilities import get_capability
from mechagent.orchestrator.models import TaskItem

_CASE_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
_RESERVED_STEMS = {
    "AUX",
    "CON",
    "NUL",
    "PRN",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_DIMENSIONS = ("length", "width", "height")
MAX_STATIC_LOAD_STEPS = 16
MAX_CASE_INPUT_BYTES = 256 * 1024


def read_case_json_bytes(path: Path) -> bytes:
    """限制案例文件的读取大小。"""

    with path.open("rb") as stream:
        raw = stream.read(MAX_CASE_INPUT_BYTES + 1)
    if len(raw) > MAX_CASE_INPUT_BYTES:
        raise ValueError("案例 JSON 超过 256 KiB。")
    return raw


class StructuredCaseInput(BaseModel):
    """用户提交的版本化参数及求解器注册名。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case: SimulationCase
    solver: Literal["calculix", "abaqus"] = "calculix"

    @classmethod
    def from_json_file(cls, path: Path) -> StructuredCaseInput:
        """读取案例对象或包含 case 和 solver 的 JSON 文件。"""

        payload = json.loads(read_case_json_bytes(path))
        if not isinstance(payload, dict):
            raise ValueError("案例文件必须包含 JSON 对象。")
        return cls.model_validate(payload if "case" in payload else {"case": payload})

    def canonical_json(self) -> str:
        """固定字段顺序，供历史重试和幂等比较使用。"""

        payload = self.model_dump(mode="json")
        # 未启用的划分参数不参与幂等序列，已有作业可按同一请求重试。
        mesh = payload["case"]["model"]["mesh"]
        for name in STRUCTURED_LAYOUT_FIELDS:
            if mesh[name] is None:
                del mesh[name]
        text = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        if len(text.encode("utf-8")) > MAX_CASE_INPUT_BYTES:
            raise ValueError("案例 JSON 超过 256 KiB。")
        return text


@dataclass(frozen=True)
class StaticOutputBudget:
    """以网格实体数与预计结果帧数的乘积约束文件案例。"""

    frame_count: int
    node_frame_limit: int
    element_frame_limit: int | None = None

    @property
    def max_nodes(self) -> int:
        return self.node_frame_limit // self.frame_count

    @property
    def max_elements(self) -> int | None:
        if self.element_frame_limit is None:
            return None
        return self.element_frame_limit // self.frame_count

    def inspection(self, node_count: int | None) -> dict[str, int | None]:
        return {
            "estimated_frames": self.frame_count,
            "node_frame_limit": self.node_frame_limit,
            "estimated_node_frames": node_count * self.frame_count
            if node_count is not None
            else None,
            **(
                {"element_frame_limit": self.element_frame_limit}
                if self.element_frame_limit is not None
                else {}
            ),
        }


@dataclass(frozen=True)
class PreparedStructuredCase:
    """经预检的执行案例；模型数值使用 N-mm-MPa 基线。"""

    case: SimulationCase
    task: TaskItem
    solver: str
    mesher: str
    node_count: int | None
    element_count: int | None
    output_budget: StaticOutputBudget
    mesh_layout: StructuredLayout = field(default_factory=dict)
    mesh_quality: dict[str, float] = field(default_factory=dict)

    def inspection(self) -> dict[str, Any]:
        return {
            "ready": True,
            "case_id": self.case.case_id,
            "schema_version": self.case.schema_version,
            "solver": self.solver,
            "mesher": self.mesher,
            "input_physical_case_digest": compute_physical_case_digest(self.case),
            "input_case_digest": compute_case_digest(self.case),
            "mesh": {
                "element_type": self.case.model.mesh.element_type.value,
                "node_count": self.node_count,
                "element_count": self.element_count,
                **self.mesh_layout,
                **({"quality": self.mesh_quality} if self.mesh_quality else {}),
                **({"max_nodes": self.output_budget.max_nodes} if self.node_count is None else {}),
                **(
                    {"max_elements": self.output_budget.max_elements}
                    if self.output_budget.max_elements is not None
                    else {}
                ),
            },
            "output_budget": self.output_budget.inspection(self.node_count),
            "steps": [step.model_dump(mode="json") for step in self.case.load_steps],
            "errors": [],
        }


def validate_case_id(identifier: str) -> str:
    """案例 ID 用作生成文件的名称，排除 Windows 保留名。"""

    if not _CASE_ID.fullmatch(identifier) or identifier.upper() in _RESERVED_STEMS:
        raise ValueError("case_id 必须为可用的文件名，使用字母开头及字母、数字、下划线或连字符。")
    return identifier


def validate_static_load_steps(
    steps: Sequence[LoadStepSpec], *, solver: str, load_case: str, load_magnitudes: Sequence[float]
) -> list[LoadStepSpec]:
    """核对文件作业的步序、固定载荷类型及求解增量。"""

    if not 1 <= len(steps) <= MAX_STATIC_LOAD_STEPS:
        raise ValueError(f"静力作业必须包含 1 至 {MAX_STATIC_LOAD_STEPS} 个分析步。")
    validate_load_step_order(steps)
    if len({step.step_id.casefold() for step in steps}) != len(steps):
        raise ValueError("静力分析步名称不区分大小写，必须唯一。")
    ordered = sorted(steps, key=lambda step: step.sequence)
    validate_linear_static_schedule(ordered, supports_fixed_increments=solver == "abaqus")
    for step in ordered:
        if step.load_case and step.load_case != load_case:
            raise ValueError("各分析步继承模型载荷类型，只通过 load_scale 改变幅值。")
        if any(not math.isfinite(magnitude * step.load_scale) for magnitude in load_magnitudes):
            raise ValueError("按分析步比例缩放后的载荷必须是有限数值。")
    return ordered


def static_output_frame_count(steps: Sequence[LoadStepSpec], *, solver: str) -> int:
    """估计作业内存与归档所需的帧数；Abaqus 每步有一个初始帧。"""

    return sum(step.output_count for step in steps) + (len(steps) if solver == "abaqus" else 0)


def prepare_structured_case(
    submission: StructuredCaseInput,
    *,
    node_frame_limit: int = DEFAULT_STATIC_NODE_FRAME_LIMIT,
    min_mesh_quality: float = DEFAULT_MESH_MIN_QUALITY,
) -> PreparedStructuredCase:
    """校验参数化矩形实体的区域、网格、分析步和字段请求。

    预检仅读取案例和注册表。进程、许可证和场量覆盖由执行阶段确认。
    """

    case = submission.case
    model = case.model
    identifier = validate_case_id(case.case_id or model.case_id)
    if model.mesh_file is not None or model.metadata or model.cad_partition is not None:
        raise ValueError(
            "结构化作业只接收几何参数；mesh_file、metadata 和 cad_partition 必须为空。"
        )
    if model.mesh.local_size_fields or model.mesh.translated_curve_pairs:
        raise ValueError("矩形实体规则网格不接受 CAD 局部尺寸场或 CAD 边配对。")
    if case.coordinate_system != CoordinateSystem():
        raise ValueError("结构化作业使用原点为零的全局 XYZ 坐标系。")
    if case.solver_control != SolverControl():
        raise ValueError("线性静力作业使用固定求解控制；solver_control 必须为空。")
    if (
        model.geometry.type is not GeometryType.SOLID
        or set(model.geometry.dimensions) != set(_DIMENSIONS)
        or model.mesh.element_type not in STRUCTURED_HEXAHEDRA
    ):
        raise ValueError(
            "结构化作业支持由 length、width、height 定义的矩形实体及 C3D8/C3D8R 网格。"
        )
    if len(model.bcs) != 1:
        raise ValueError("矩形实体需要一个根端固定边界。")
    bc = model.bcs[0]
    if sorted(dof.strip().lower() for dof in bc.dofs) != ["ux", "uy", "uz"] or any(bc.values):
        raise ValueError("根端固定边界需要 ux、uy、uz 三个自由度，值均为零。")
    referenced = {item.region for item in model.loads} | {item.region for item in model.bcs}
    if set(case.regions) != referenced or any(
        region.kind != "named" or region.topology_ids or region.part_ids
        for region in case.regions.values()
    ):
        raise ValueError("regions 必须对应载荷和边界使用的命名区域。")
    case.ensure_execution_ready()
    capability = get_capability("structural_static")
    assert capability.execution_validator is not None
    canonical = case.units.to_canonical_model(model)
    # 在规则验证前将大小写和连字符转换为编译器使用的名称。
    canonical = canonical.model_copy(
        update={
            "case_id": identifier,
            "loads": [
                item.model_copy(update={"region": normalize_region_name(item.region)})
                for item in canonical.loads
            ],
            "bcs": [
                item.model_copy(update={"region": normalize_region_name(item.region)})
                for item in canonical.bcs
            ],
        }
    )
    capability.execution_validator(canonical)
    load_case = "fixed_solid_axial_" + (
        "pressure" if canonical.loads[0].type is LoadType.PRESSURE else "force"
    )
    if canonical.load_case and canonical.load_case != load_case:
        raise ValueError("model.load_case 必须与端面合力或端面压力的载荷类型一致。")
    steps = validate_static_load_steps(
        case.load_steps,
        solver=submission.solver,
        load_case=load_case,
        load_magnitudes=(canonical.loads[0].magnitude,),
    )
    for result_field in case.result_fields:
        if (
            result_field.quantity.strip().upper() not in {"U", "DISPLACEMENT"}
            or result_field.location != "node"
            or result_field.unit not in ("", "mm")
            or result_field.invariant not in (None, "magnitude")
            or (
                result_field.component is not None
                and result_field.component.lower()
                not in {"u1", "u2", "u3", "ux", "uy", "uz", "x", "y", "z"}
            )
        ):
            raise ValueError("结构化作业的字段选择支持 mm 单位的节点位移向量、分量和模长。")
    canonical = canonical.model_copy(update={"load_case": load_case})
    # 区域名也随模型参数归一化，保留每项来源及置信度。
    regions = {
        normalize_region_name(name): region.model_copy(update={"name": normalize_region_name(name)})
        for name, region in case.regions.items()
    }
    if len(regions) != len(case.regions):
        raise ValueError("区域名称归一化后存在重名。")
    normalized = case.model_copy(
        update={
            "case_id": identifier,
            "model": canonical,
            "regions": regions,
            "units": UnitSystem(),
            "load_steps": steps,
        }
    )
    budget = StaticOutputBudget(
        static_output_frame_count(steps, solver=submission.solver), node_frame_limit
    )
    try:
        plan = plan_structured_model(
            canonical, max_nodes=min(budget.max_nodes, MAX_STRUCTURED_HEX_NODES)
        )
    except StructuredHexNodeLimit as exc:
        if budget.max_nodes > MAX_STRUCTURED_HEX_NODES:
            raise
        raise ValueError(
            f"预计结果帧数为 {budget.frame_count}，节点帧上限为 {budget.node_frame_limit}：{exc}"
        ) from exc
    ratio = plan.min_edge_ratio()
    if not math.isfinite(ratio) or ratio <= 0:
        raise ValueError("规划的六面体网格包含无效边长。")
    if ratio < min_mesh_quality:
        raise ValueError(f"网格质量低于阈值 {min_mesh_quality:.6g}: min_edge_ratio={ratio:.6g}。")
    if (
        submission.solver not in registered_solvers()
        or capability.mesher_name not in registered_meshers()
    ):
        raise ValueError("结构化作业所需的求解器或网格器未注册。")
    # 在进入任务队列前检查序列化边界，与 worker 读取的格式一致。
    submission.canonical_json()
    return PreparedStructuredCase(
        case=normalized,
        task=TaskItem(
            task_id="TASK_1",
            case_id=capability.task_case_id,
            title=identifier,
            capability_id=capability.capability_id,
            analysis_type=capability.analysis_type,
        ),
        solver=submission.solver,
        mesher=capability.mesher_name,
        node_count=plan.node_count,
        element_count=plan.element_count,
        output_budget=budget,
        mesh_layout=plan.layout_metadata(),
        mesh_quality={"min_edge_ratio": ratio, "threshold": min_mesh_quality},
    )
