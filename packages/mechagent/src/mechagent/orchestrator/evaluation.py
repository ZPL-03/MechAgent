"""仿真结果评价器。"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import replace as with_context
from typing import Any, TypeGuard

from mechagent.core.cad_mesh import is_cad_solid_model, native_node_matches
from mechagent.core.compare import ComparisonTolerance, evaluate_reaction_balance
from mechagent.core.integration_points import finite_value
from mechagent.core.models import GeometryType, LoadType, ModelParams, SimulationCase
from mechagent.core.regions import axial_end_nodes
from mechagent.core.results import case_end_frames
from mechagent.core.validation import (
    axial_bar_end_displacement,
    cantilever_tip_deflection,
    cantilever_uniform_load_tip_deflection,
    simply_supported_plate_center_deflection,
    solver_result_succeeded,
)
from mechagent.orchestrator.models import StepEvaluation


@dataclass(frozen=True)
class ResultEvaluationContext:
    """求解输出、兼容末步模型及当前执行案例。"""

    model_params: ModelParams
    solver_result: dict[str, Any]
    solver_name: str
    task_case_id: str
    task_title: str
    simulation_case: SimulationCase | None = None


ResultEvaluator = Callable[[ResultEvaluationContext], dict[str, Any]]

# 零载时位移参考值为零，固定绝对公差用于区分浮点残差和实际位移。
_AXIAL_UNLOAD_TOLERANCE_MM = 1e-9


def evaluate_structural_static_result(context: ResultEvaluationContext) -> dict[str, Any]:
    """按结束解帧校核参考解和反力，末步投影供单值接口读取。"""

    result = context.solver_result
    step_evaluations = _evaluate_case_history(context)
    if step_evaluations:
        final = step_evaluations[-1]
        checks = final.model_dump(
            mode="json", exclude={"step_id", "sequence", "increment", "total_time"}
        )
        checks["verification_step"] = final.step_id
        checks["step_evaluations"] = step_evaluations
    else:
        checks = _evaluate_static_projection(context, native_frame=False)
    return {
        **result,
        **checks,
        "passed": checks["verification_status"] == "passed",
        "model_case_id": context.model_params.case_id or context.task_case_id,
        "solver": context.solver_name,
        "task_title": context.task_title,
    }


def _evaluate_case_history(context: ResultEvaluationContext) -> list[StepEvaluation]:
    case = context.simulation_case
    result = context.solver_result
    if case is None or result.get("success") is not True:
        return []
    evaluations = []
    # 帧只共享网格和执行状态。末步标量、原始场及选择字段均不参与其他步的计算。
    mesh: dict[str, Any] = {
        key: result[key] for key in ("nodes", "mesh_nodes", "cad_mesh_sha256") if key in result
    }
    for frame in case_end_frames(case, result.get("field_history")):
        step_context = with_context(
            context,
            model_params=case.to_step_model_params(frame.step.step_id),
            solver_result={**mesh, "success": True, "fields": frame.fields},
        )
        evaluations.append(
            StepEvaluation(
                step_id=frame.step.step_id,
                sequence=frame.step.sequence,
                increment=frame.increment,
                total_time=frame.total_time,
                **_evaluate_static_projection(step_context, native_frame=True),
            )
        )
    return evaluations


def _evaluate_static_projection(
    context: ResultEvaluationContext, *, native_frame: bool
) -> dict[str, Any]:
    model_params = context.model_params
    if model_params.geometry.type is GeometryType.BEAM:
        evaluated = _evaluate_static_beam_case(context, native_frame=native_frame)
    elif model_params.geometry.type is GeometryType.PLATE:
        evaluated = _evaluate_static_plate_case(context, native_frame=native_frame)
    elif model_params.geometry.type is GeometryType.SOLID:
        evaluated = _evaluate_static_solid_case(context, native_frame=native_frame)
    else:
        msg = f"结构静力结果评价不支持几何类型: {model_params.geometry.type.value}。"
        raise ValueError(msg)
    evaluated["equilibrium"] = evaluate_reaction_balance(
        context.solver_result,
        model_params,
        tolerance=ComparisonTolerance(relative=0.01, absolute=0.005),
    ).model_dump(mode="json")
    return evaluated


def _evaluate_static_beam_case(
    context: ResultEvaluationContext, *, native_frame: bool
) -> dict[str, Any]:
    model_params = context.model_params
    solver_result = context.solver_result
    dimensions = model_params.geometry.dimensions
    predicted = (
        _native_displacement_metric(solver_result, "tip_deflection")
        if native_frame
        else float(solver_result["tip_deflection_mm"])
    )
    if predicted is None:
        return _missing_displacement(context, "tip_deflection")
    if not _has_nonzero_load(model_params):
        return _unreferenced_result(
            context, predicted=predicted, quantity="tip_deflection", unit="mm"
        )
    if model_params.load_case == "cantilever_uniform_line_load":
        reference = cantilever_uniform_load_tip_deflection(
            _first_load_magnitude(model_params, LoadType.LINE_LOAD),
            dimensions["length"],
            model_params.material.E,
            dimensions["width"],
            dimensions["height"],
        )
        tolerance = 0.02
    elif model_params.load_case == "cantilever_tip_force":
        reference = cantilever_tip_deflection(
            _first_load_magnitude(model_params, LoadType.FORCE),
            dimensions["length"],
            model_params.material.E,
            dimensions["width"],
            dimensions["height"],
        )
        tolerance = 0.01
    else:
        return _unreferenced_result(
            context,
            predicted=predicted,
            quantity="tip_deflection",
            unit="mm",
        )

    return _referenced_result(
        context,
        predicted=predicted,
        reference=reference,
        tolerance=tolerance,
        quantity="tip_deflection",
        unit="mm",
    )


def _evaluate_static_plate_case(
    context: ResultEvaluationContext, *, native_frame: bool
) -> dict[str, Any]:
    model_params = context.model_params
    solver_result = context.solver_result
    dimensions = model_params.geometry.dimensions
    if model_params.load_case == "perforated_plate_pressure":
        predicted = (
            _native_displacement_metric(solver_result, "max_component")
            if native_frame
            else float(
                solver_result.get("max_displacement_mm", solver_result["center_deflection_mm"])
            )
        )
        if predicted is None:
            return _missing_displacement(context, "max_displacement")
        return _unreferenced_result(
            context,
            predicted=predicted,
            quantity="max_displacement",
            unit="mm",
        )

    predicted = (
        _native_displacement_metric(solver_result, "center_deflection")
        if native_frame
        else float(solver_result["center_deflection_mm"])
    )
    if predicted is None:
        return _missing_displacement(context, "center_deflection")
    if model_params.load_case != "simply_supported_pressure" or not _has_nonzero_load(model_params):
        return _unreferenced_result(
            context,
            predicted=predicted,
            quantity="center_deflection",
            unit="mm",
        )

    reference = simply_supported_plate_center_deflection(
        _first_load_magnitude(model_params, LoadType.PRESSURE),
        dimensions["length"],
        dimensions["width"],
        dimensions["thickness"],
        model_params.material.E,
        model_params.material.nu,
        terms=151,
    )
    return _referenced_result(
        context,
        predicted=predicted,
        reference=reference,
        tolerance=0.02,
        quantity="center_deflection",
        unit="mm",
    )


def _evaluate_static_solid_case(
    context: ResultEvaluationContext, *, native_frame: bool
) -> dict[str, Any]:
    model_params = context.model_params
    solver_result = context.solver_result
    if is_cad_solid_model(model_params):
        predicted = _native_displacement_metric(solver_result, "max_displacement")
        if predicted is None:
            return _missing_displacement(context, "max_displacement")
        return _unreferenced_result(
            context, predicted=predicted, quantity="max_displacement", unit="mm"
        )
    axial = None if native_frame else solver_result.get("axial_displacement_mm")
    predicted = (
        _native_displacement_metric(solver_result, "axial_displacement")
        if axial is None
        else float(axial)
    )
    if predicted is None:
        return _missing_displacement(context, "axial_displacement")
    if model_params.load_case not in {
        "fixed_solid_axial_pressure",
        "fixed_solid_axial_force",
    }:
        return _unreferenced_result(
            context,
            predicted=predicted,
            quantity="axial_displacement",
            unit="mm",
        )

    dimensions = model_params.geometry.dimensions
    axial_load = _solid_axial_load(model_params)
    reference = axial_bar_end_displacement(
        axial_load,
        dimensions["length"],
        dimensions["width"] * dimensions["height"],
        model_params.material.E,
    )
    return _referenced_result(
        context,
        predicted=predicted,
        reference=reference,
        tolerance=0.08,
        zero_reference_tolerance=_AXIAL_UNLOAD_TOLERANCE_MM if axial_load == 0 else None,
        quantity="axial_displacement",
        unit="mm",
    )


def _native_displacement_metric(result: dict[str, Any], quantity: str) -> float | None:
    """根据完整节点坐标定位取值区域，再确认该区域的三分量位移覆盖。"""

    raw_nodes = result.get("nodes", result.get("mesh_nodes"))
    fields = result.get("fields")
    field = fields.get("displacement") if isinstance(fields, Mapping) else None
    if not isinstance(field, Mapping) or field.get("location") != "node":
        return None
    nodes = _complete_coordinates(raw_nodes)
    values = field.get("values")
    if not nodes or not isinstance(values, Mapping):
        return None
    vectors = {str(label): vector for label, vector in values.items()}
    if quantity == "axial_displacement":
        # 实体输出与输入标签一致；端面由求解输入网格决定。
        mesh = result.get("mesh_nodes")
        coordinates = nodes if mesh is None else _complete_coordinates(mesh)
        labels = axial_end_nodes(coordinates, upper=True)
        if any(
            label not in nodes or not native_node_matches(coordinates[label], nodes[label])
            for label in labels
        ):
            return None
        component = 0
    elif quantity == "tip_deflection":
        labels = axial_end_nodes(nodes, upper=True)
        component = 1
    elif quantity == "center_deflection":
        # 薄板中心值取平面坐标距包围盒中心最近的节点。
        x, y, _ = zip(*nodes.values(), strict=True)
        mid_x, mid_y = (min(x) + max(x)) / 2, (min(y) + max(y)) / 2
        labels = [
            min(
                nodes,
                key=lambda label: (nodes[label][0] - mid_x) ** 2 + (nodes[label][1] - mid_y) ** 2,
            )
        ]
        component = 2
    else:
        labels = list(nodes)
        component = None
    selected: list[Sequence[float]] = []
    for label in labels:
        vector = vectors.get(label)
        if not _finite_vector(vector):
            return None
        selected.append(vector)
    if not selected:
        return None
    if component is not None:
        return max(abs(float(vector[component])) for vector in selected)
    if quantity == "max_component":
        return max(abs(float(value)) for vector in selected for value in vector)
    return max(math.hypot(*vector) for vector in selected)


def _complete_coordinates(raw: Any) -> dict[str, tuple[float, float, float]]:
    if not isinstance(raw, Mapping):
        return {}
    coordinates: dict[str, tuple[float, float, float]] = {}
    for label, point in raw.items():
        if not _finite_vector(point):
            return {}
        coordinates[str(label)] = (float(point[0]), float(point[1]), float(point[2]))
    return coordinates if len(coordinates) == len(raw) else {}


def _finite_vector(value: Any) -> TypeGuard[Sequence[float]]:
    return isinstance(value, (list, tuple)) and len(value) == 3 and all(map(finite_value, value))


def _missing_displacement(context: ResultEvaluationContext, quantity: str) -> dict[str, Any]:
    return _unreferenced_result(
        context,
        predicted=None,
        quantity=quantity,
        unit="mm",
        reason="结果缺少计算区域内完整的节点位移场。",
    )


def _referenced_result(
    context: ResultEvaluationContext,
    *,
    predicted: float,
    reference: float,
    tolerance: float,
    quantity: str,
    unit: str,
    zero_reference_tolerance: float | None = None,
) -> dict[str, Any]:
    difference = abs(predicted - reference)
    if reference != 0:
        relative_error = difference / abs(reference)
        check = {"relative_error": relative_error, "tolerance": tolerance}
        within_tolerance = relative_error <= tolerance
    elif zero_reference_tolerance is not None:
        check = {"absolute_error": difference, "absolute_tolerance": zero_reference_tolerance}
        within_tolerance = difference <= zero_reference_tolerance
    else:
        return _unreferenced_result(context, predicted=predicted, quantity=quantity, unit=unit)
    passed = solver_result_succeeded(context.solver_result) and within_tolerance
    return {
        "reference": reference,
        "predicted": predicted,
        **check,
        "verification_status": "passed" if passed else "failed",
        "quantity": quantity,
        "unit": unit,
    }


def _unreferenced_result(
    context: ResultEvaluationContext,
    *,
    predicted: float | None,
    quantity: str,
    unit: str,
    reason: str = "没有适用的参考解或阈值。",
) -> dict[str, Any]:
    verification_status = (
        "unverified" if solver_result_succeeded(context.solver_result) else "failed"
    )
    return {
        "predicted": predicted,
        "verification_status": verification_status,
        "reference_reason": reason,
        "quantity": quantity,
        "unit": unit,
    }


def _has_nonzero_load(model_params: ModelParams) -> bool:
    """无外载时保留计算结果，避免为零参考值计算相对误差。"""

    return any(load.magnitude != 0 for load in model_params.loads)


def _first_load_magnitude(model_params: ModelParams, load_type: LoadType) -> float:
    for load in model_params.loads:
        if load.type is load_type:
            return abs(load.magnitude)
    msg = f"模型缺少 {load_type.value} 载荷。"
    raise ValueError(msg)


def _solid_axial_load(model_params: ModelParams) -> float:
    dimensions = model_params.geometry.dimensions
    area = dimensions["width"] * dimensions["height"]
    for load in model_params.loads:
        if load.type is LoadType.PRESSURE:
            return abs(load.magnitude) * area
        if load.type is LoadType.FORCE:
            return abs(load.magnitude)
    msg = "实体轴向位移参考解需要 pressure 或 force 载荷。"
    raise ValueError(msg)
