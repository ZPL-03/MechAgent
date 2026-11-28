"""SolverAgent 评价逻辑测试。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from mechagent.config import MechAgentConfig, SolverSettings
from mechagent.core import (
    AbstractSolver,
    MeshProvenance,
    MeshQualityGate,
    MeshResult,
    SolverResult,
    register_solver,
    unregister_solver,
)
from mechagent.core.models import (
    AnalysisSpec,
    AnalysisType,
    BCSpec,
    BCType,
    ElementType,
    GeometrySpec,
    GeometryType,
    LoadSpec,
    LoadStepSpec,
    LoadType,
    MaterialSpec,
    MeshSpec,
    ModelParams,
    SimulationCase,
)
from mechagent.core.validation import (
    cantilever_tip_deflection,
    tc01_model_params,
    tc05_model_params,
)
from mechagent.evidence import sha256
from mechagent.orchestrator.agents.reporter import ReporterAgent
from mechagent.orchestrator.agents.solver import SolverAgent
from mechagent.orchestrator.capabilities import (
    SimulationCapability,
    register_capability,
    unregister_capability,
)
from mechagent.orchestrator.evaluation import (
    ResultEvaluationContext,
    evaluate_structural_static_result,
)
from mechagent.orchestrator.models import SolverRunSummary, TaskItem, TaskRunRecord


def test_solver_evaluation_rejects_unverified_geometry_type() -> None:
    params = ModelParams(
        geometry=GeometrySpec(
            type=GeometryType.SHELL,
            dimensions={"length": 100.0, "width": 100.0, "thickness": 1.0},
        ),
        material=MaterialSpec(E=210000.0, nu=0.3, rho=7.85e-9),
        loads=[
            LoadSpec(
                type=LoadType.PRESSURE,
                magnitude=1.0,
                region="top_surface",
                direction=(0.0, 0.0, -1.0),
            )
        ],
        bcs=[
            BCSpec(
                type=BCType.SIMPLE_SUPPORT,
                region="all_edges",
                dofs=["uz"],
                values=[0.0],
            )
        ],
        mesh=MeshSpec(element_type=ElementType.S4, seed_size=10.0),
        analysis=AnalysisSpec(type=AnalysisType.STATIC),
    )
    with pytest.raises(ValueError, match="shell"):
        evaluate_structural_static_result(
            ResultEvaluationContext(
                model_params=params,
                solver_result={"success": True, "max_displacement_mm": 1.0},
                solver_name="calculix",
                task_case_id="STATIC-STRUCTURAL",
                task_title="结构静力分析",
            )
        )


def test_solver_evaluation_marks_unreferenced_result_as_unverified() -> None:
    params = tc01_model_params().model_copy(update={"load_case": "custom_static_beam"})

    result = evaluate_structural_static_result(
        ResultEvaluationContext(
            model_params=params,
            solver_result={"success": True, "tip_deflection_mm": 12.0},
            solver_name="calculix",
            task_case_id="STATIC-STRUCTURAL",
            task_title="结构静力分析",
        )
    )

    assert result["success"] is True
    assert result["passed"] is False
    assert result["verification_status"] == "unverified"
    assert "reference" not in result
    assert result["equilibrium"]["status"] == "unverified"


def test_solver_evaluation_records_reaction_balance() -> None:
    params = tc01_model_params()
    result = evaluate_structural_static_result(
        ResultEvaluationContext(
            model_params=params,
            solver_result={
                "success": True,
                "tip_deflection_mm": _tc01_tip_reference(params),
                "nodes": {"1": [0.0, 0.0, 0.0], "2": [1000.0, 0.0, 0.0]},
                "fields": {"reaction_force": {"values": {"1": [0.0, 1000.0, 0.0]}}},
            },
            solver_name="calculix",
            task_case_id="TC-01",
            task_title="悬臂梁端部集中力",
        )
    )

    assert result["equilibrium"]["status"] == "passed"
    assert result["equilibrium"]["applied_resultant"] == [0.0, -1000.0, 0.0]


def test_solver_evaluation_marks_failed_reference_result_as_failed() -> None:
    params = tc01_model_params()
    reference = _tc01_tip_reference(params)

    result = evaluate_structural_static_result(
        ResultEvaluationContext(
            model_params=params,
            solver_result={"success": False, "tip_deflection_mm": reference},
            solver_name="calculix",
            task_case_id="STATIC-STRUCTURAL",
            task_title="结构静力分析",
        )
    )

    assert result["success"] is False
    assert result["passed"] is False
    assert result["verification_status"] == "failed"
    assert result["relative_error"] == pytest.approx(0.0)


def test_solver_evaluation_marks_failed_unreferenced_result_as_failed() -> None:
    params = tc01_model_params().model_copy(update={"load_case": "custom_static_beam"})

    result = evaluate_structural_static_result(
        ResultEvaluationContext(
            model_params=params,
            solver_result={"success": "failed", "tip_deflection_mm": 12.0},
            solver_name="calculix",
            task_case_id="STATIC-STRUCTURAL",
            task_title="结构静力分析",
        )
    )

    assert result["success"] == "failed"
    assert result["passed"] is False
    assert result["verification_status"] == "failed"
    assert "reference" not in result


@pytest.mark.parametrize(
    ("solved", "displacement", "reaction", "verification_status", "equilibrium_status"),
    [
        (True, 1e-9, 1e-6, "passed", "passed"),
        (True, 2e-9, 0.0, "failed", "passed"),
        (True, 0.0, 0.01, "passed", "failed"),
        (False, 0.0, 0.0, "failed", "failed"),
    ],
)
def test_unloaded_solid_uses_absolute_error_and_independent_equilibrium(
    solved: bool,
    displacement: float,
    reaction: float,
    verification_status: str,
    equilibrium_status: str,
) -> None:
    loaded = tc05_model_params()
    model = loaded.model_copy(
        update={"loads": [loaded.loads[0].model_copy(update={"magnitude": 0})]}
    )
    values = {
        "success": solved,
        "nodes": {"1": [0.0, 0.0, 0.0], "2": [200.0, 0.0, 0.0]},
        "fields": {
            "displacement": {"location": "node", "values": {"2": [displacement, 0.0, 0.0]}},
            "reaction_force": {"location": "node", "values": {"1": [reaction, 0.0, 0.0]}},
        },
    }
    result = SolverRunSummary.from_mapping(
        evaluate_structural_static_result(
            ResultEvaluationContext(
                model_params=model,
                solver_result=values,
                solver_name="abaqus",
                task_case_id="TC-05",
                task_title="零载荷杆件",
            )
        )
    )

    assert result.reference == 0
    assert result.relative_error is None and result.tolerance is None
    assert result.absolute_error == displacement and result.absolute_tolerance == 1e-9
    assert result.verification_status == verification_status
    assert result.passed == (verification_status == "passed")
    assert result.equilibrium is not None and result.equilibrium.status == equilibrium_status


@pytest.mark.parametrize(
    ("fault", "reference_status", "equilibrium_status", "case_status"),
    [
        ("displacement_error", "failed", "passed", "failed"),
        ("reaction_error", "passed", "failed", "failed"),
        ("missing_reaction", "passed", "unverified", "unverified"),
        ("missing_support_coordinate", "passed", "unverified", "unverified"),
        ("missing_end_node", "unverified", "passed", "unverified"),
        ("none", "passed", "passed", "passed"),
    ],
)
def test_evaluate_solids_by_native_end_frame(
    fault: str, reference_status: str, equilibrium_status: str, case_status: str
) -> None:
    base = SimulationCase.from_model_params(tc05_model_params())
    model = base.model
    dimensions = model.geometry.dimensions
    length, width, height = (dimensions[name] for name in ("length", "width", "height"))
    force = model.loads[0].magnitude
    displacement = force * length / (width * height * model.material.E)
    steps = [
        LoadStepSpec(step_id="load", sequence=1, duration=0.25),
        LoadStepSpec(step_id="unload", sequence=2, duration=0.5, load_scale=0),
        LoadStepSpec(step_id="reload", sequence=3, duration=0.75, load_scale=0.5),
    ]
    case = base.model_copy(update={"load_steps": steps})
    mesh = {"1": [0, 0, 0], "2": [0, width, height], "3": [length, 0, 0]}
    mesh["4"] = [length, width, height]

    def frame(sequence: int, time: float, axial: float, applied: float) -> dict[str, Any]:
        return {
            "step_index": sequence,
            "frame_index": 1,
            "frame_role": "solution",
            "total_time": time,
            "displacement": {
                "location": "node",
                "values": {
                    "1": [0, 0, 0],
                    "2": [0, 0, 0],
                    "3": [axial, 0, 0],
                    "4": [axial, 0, 0],
                },
            },
            "reaction_force": {
                "location": "node",
                "values": {
                    "1": [-applied / 2, 0, 0],
                    "2": [-applied / 2, 0, 0],
                },
            },
        }

    first = frame(1, 0.25, displacement, force)
    if fault == "displacement_error":
        first["displacement"]["values"]["4"][0] *= 2
    elif fault == "reaction_error":
        first["reaction_force"]["values"]["2"][0] = 0
    elif fault == "missing_reaction":
        # 剩余反力的和恰好正确，支撑覆盖仍不完整。
        first["reaction_force"]["values"] = {"1": [-force, 0, 0]}
    elif fault == "missing_end_node":
        first["displacement"]["values"].pop("4")
    initial = {"step_name": "load", "frame_index": 0, "frame_role": "initial", "total_time": 0}
    second = frame(2, 0.75, 1e-11, 0)
    final = frame(3, 1.5, 0.5 * displacement, 0.5 * force)
    native = dict(mesh)
    if fault == "missing_support_coordinate":
        native.pop("2")
    # 归档顺序、请求场投影和旧末步标量不能影响帧身份或参考计算。
    result = evaluate_structural_static_result(
        ResultEvaluationContext(
            model_params=case.to_step_model_params("reload"),
            solver_result={
                "success": True,
                "nodes": native,
                "mesh_nodes": mesh,
                "field_history": [final, initial, second, first],
                "step_results": [{"step_id": "load", "fields": {}}],
                "axial_displacement_mm": 999,
            },
            solver_name="calculix",
            task_case_id="TC-05",
            task_title="实体轴向载荷",
            simulation_case=case,
        )
    )
    summary = SolverRunSummary.from_mapping(result)
    assert summary.success and summary.verification_status == "passed"
    assert summary.verification_step == "reload"
    assert summary.case_verification_status == case_status
    assert [step.step_id for step in summary.step_evaluations] == ["load", "unload", "reload"]
    load, unload, reload = summary.step_evaluations
    assert (load.increment, load.total_time) == (1, 0.25)
    assert load.verification_status == reference_status
    assert load.equilibrium.status == equilibrium_status
    assert load.equilibrium.applied_resultant == (force, 0, 0)
    assert unload.absolute_error == 1e-11 and unload.absolute_tolerance == 1e-9
    assert unload.reference == 0 and unload.relative_error is None
    assert unload.equilibrium.status == (
        "unverified" if fault == "missing_support_coordinate" else "passed"
    )
    assert reload.reference == pytest.approx(0.5 * displacement)
    assert summary.predicted == reload.predicted and summary.equilibrium == reload.equilibrium
    assert "step_evaluations" not in summary.values
    assert SolverRunSummary.model_validate_json(summary.model_dump_json()) == summary

    report = ReporterAgent().render(
        [
            TaskRunRecord(
                task=TaskItem(task_id="TASK_1", case_id="TC-05", title="实体轴向载荷"),
                solver_result=summary,
            )
        ]
    )
    assert "| 1. `load` | 1 | 0.25 |" in report
    if fault == "reaction_error":
        assert any(line.endswith("| 完成 | 未通过 |") for line in report.splitlines())


def test_solver_agent_uses_capability_evaluator(tmp_path: Path) -> None:
    register_solver("unit-eval-solver", _EvalDummySolver)
    register_capability(
        SimulationCapability(
            capability_id="unit_eval_capability",
            task_case_id="UNIT-EVAL",
            title="单元评价能力",
            analysis_type="static",
            physics_domain="structural",
            parser=_unit_eval_parser,
            matcher=lambda _request: False,
            geometry_detector=lambda _request: "beam",
            evaluator=_unit_eval_evaluator,
        )
    )
    try:
        config = MechAgentConfig(solver=SolverSettings(default="unit-eval-solver"))
        task = TaskItem(
            task_id="TASK_1",
            case_id="UNIT-EVAL",
            capability_id="unit_eval_capability",
            title="单元评价能力",
        )

        summary = SolverAgent(config, tmp_path).solve(task, tc01_model_params())

        assert summary.model_case_id == "EVALUATED-BY-CAPABILITY"
        assert summary.quantity == "custom_quantity"
        assert summary.predicted == 42.0
        assert summary.passed
        assert summary.solver == "unit-eval-solver"
    finally:
        unregister_capability("unit_eval_capability")
        unregister_solver("unit-eval-solver")


def test_solver_agent_uses_capability_solver_over_global_default(tmp_path: Path) -> None:
    register_solver("unit-capability-solver", _EvalDummySolver)
    register_capability(
        SimulationCapability(
            capability_id="unit_solver_tool_capability",
            task_case_id="UNIT-SOLVER-TOOL",
            title="单元求解工具能力",
            analysis_type="static",
            physics_domain="structural",
            parser=_unit_eval_parser,
            matcher=lambda _request: False,
            geometry_detector=lambda _request: "beam",
            evaluator=_unit_eval_evaluator,
            solver_name="unit-capability-solver",
        )
    )
    try:
        task = TaskItem(
            task_id="TASK_1",
            case_id="UNIT-SOLVER-TOOL",
            capability_id="unit_solver_tool_capability",
            title="单元求解工具能力",
        )

        summary = SolverAgent(MechAgentConfig(), tmp_path).solve(task, tc01_model_params())

        assert summary.solver == "unit-capability-solver"
        assert summary.model_case_id == "EVALUATED-BY-CAPABILITY"
    finally:
        unregister_capability("unit_solver_tool_capability")
        unregister_solver("unit-capability-solver")


def test_solver_agent_carries_mesh_provenance_into_summary(tmp_path: Path) -> None:
    register_solver("unit-provenance-solver", _EvalDummySolver)
    register_capability(
        SimulationCapability(
            capability_id="unit_provenance_capability",
            task_case_id="UNIT-PROVENANCE",
            title="网格来源能力",
            analysis_type="static",
            physics_domain="structural",
            parser=_unit_eval_parser,
            matcher=lambda _request: False,
            geometry_detector=lambda _request: "beam",
            evaluator=_unit_eval_evaluator,
            solver_name="unit-provenance-solver",
        )
    )
    mesh_file = tmp_path / "mesh.inp"
    mesh_file.write_text("*NODE\n1, 0, 0, 0\n", encoding="utf-8")
    digest = sha256(mesh_file)
    provenance = MeshProvenance(
        case_id="TC-01",
        geometry_type="beam",
        mesher="unit-provenance-mesher",
        seed_size_mm=10.0,
        element_type="B31",
        mesh_sha256=digest,
        quality_metrics={"min_jacobian": 1.0},
        quality_gate=MeshQualityGate(
            threshold=0.3,
            lower_bound_metrics=["min_jacobian"],
            status="passed",
        ),
    )
    try:
        summary = SolverAgent(MechAgentConfig(), tmp_path / "solver").solve(
            TaskItem(
                task_id="TASK_1",
                case_id="UNIT-PROVENANCE",
                capability_id="unit_provenance_capability",
                title="网格来源能力",
            ),
            tc01_model_params(),
            MeshResult(
                success=True,
                mesh_file=mesh_file,
                metadata={"mesh_sha256": digest},
                provenance=provenance,
            ),
        )
    finally:
        unregister_capability("unit_provenance_capability")
        unregister_solver("unit-provenance-solver")

    assert summary.get("mesh_provenance") == provenance.model_dump(mode="json")


def test_solver_agent_revalidates_mesh_file_hash(tmp_path: Path) -> None:
    register_solver("unit-integrity-solver", _EvalDummySolver)
    register_capability(
        SimulationCapability(
            capability_id="unit_mesh_integrity_capability",
            task_case_id="UNIT-MESH-INTEGRITY",
            title="网格完整性能力",
            analysis_type="static",
            physics_domain="structural",
            parser=_unit_eval_parser,
            matcher=lambda _request: False,
            geometry_detector=lambda _request: "beam",
            evaluator=_unit_eval_evaluator,
            solver_name="unit-integrity-solver",
        )
    )
    mesh_file = tmp_path / "mesh.inp"
    mesh_file.write_text("*NODE\n1, 0, 0, 0\n", encoding="utf-8")
    mesh_sha256 = sha256(mesh_file)
    mesh_file.write_text("*NODE\n1, 1, 0, 0\n", encoding="utf-8")
    try:
        with pytest.raises(ValueError, match="SHA-256"):
            SolverAgent(MechAgentConfig(), tmp_path / "solver").solve(
                TaskItem(
                    task_id="TASK_1",
                    case_id="UNIT-MESH-INTEGRITY",
                    capability_id="unit_mesh_integrity_capability",
                    title="网格完整性能力",
                ),
                tc01_model_params(),
                MeshResult(
                    success=True,
                    mesh_file=mesh_file,
                    metadata={"mesh_sha256": mesh_sha256},
                ),
            )
    finally:
        unregister_capability("unit_mesh_integrity_capability")
        unregister_solver("unit-integrity-solver")


class _EvalDummySolver(AbstractSolver):
    def generate_input(self, _model_params: ModelParams) -> Path:
        input_file = self.config.work_dir / "unit_eval.inp"
        input_file.write_text("*HEADING\n", encoding="utf-8")
        return input_file

    def solve(self, _input_file: Path) -> SolverResult:
        return SolverResult(success=True, wall_time=0.0)

    def extract_results(self, _result: SolverResult) -> dict[str, Any]:
        return {"success": True}


def _unit_eval_parser(_request: str) -> ModelParams:
    return tc01_model_params()


def _tc01_tip_reference(params: ModelParams) -> float:
    dimensions = params.geometry.dimensions
    return cantilever_tip_deflection(
        abs(params.loads[0].magnitude),
        dimensions["length"],
        params.material.E,
        dimensions["width"],
        dimensions["height"],
    )


def _unit_eval_evaluator(context: ResultEvaluationContext) -> dict[str, Any]:
    return {
        **context.solver_result,
        "model_case_id": "EVALUATED-BY-CAPABILITY",
        "predicted": 42.0,
        "passed": True,
        "quantity": "custom_quantity",
        "unit": "unit",
        "solver": context.solver_name,
        "task_title": context.task_title,
    }
