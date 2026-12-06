"""验证 CAD 拓扑、实体网格、边界映射与真实求解。"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import sys
from collections.abc import Iterator
from itertools import product
from pathlib import Path
from typing import Any, Literal, get_args

import gmsh
from pydantic import TypeAdapter

ROOT = Path(__file__).resolve().parents[1]
for source in (
    ROOT / "packages" / "mechagent-core" / "src",
    ROOT / "packages" / "mechagent" / "src",
):
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))

from mechagent.config import MechAgentConfig  # noqa: E402
from mechagent.core.adapters.abaqus import AbaqusAdapter  # noqa: E402
from mechagent.core.adapters.calculix import (  # noqa: E402
    CalculiXAdapter,
    read_frd_tetrahedra,
)
from mechagent.core.adapters.gmsh_cad_mesh import GmshCADInpMesher  # noqa: E402
from mechagent.core.adapters.static_inp import case_cload_steps, iter_inp_cards  # noqa: E402
from mechagent.core.cad import GeometryCandidate  # noqa: E402
from mechagent.core.cad_mesh import (  # noqa: E402
    Tetrahedron,
    Vec3,
    cad_shared_faces,
    native_node_matches,
    prepare_cad_static,
)
from mechagent.core.cad_stress import (  # noqa: E402
    PRESSURE_STRESS_RMS_RELATIVE,
    LamePlaneStrain,
    evaluate_cylinder_native_stress,
)
from mechagent.core.compare import (  # noqa: E402
    BackendStepComparison,
    ComparisonTolerance,
    FieldErrorTolerance,
    SampledElementTolerance,
    compare_backend_step_fields,
    evaluate_reaction_balance,
)
from mechagent.core.exceptions import SolverError  # noqa: E402
from mechagent.core.field_sampling import (  # noqa: E402
    CommonPoint,
    CommonPointPlan,
    SampledFieldError,
    sampled_element_error,
)
from mechagent.core.integration_points import (  # noqa: E402
    POINT_FIELD_UNITS,
    canonical_point_tensor,
    integration_point_field,
)
from mechagent.core.materials import match_builtin_material  # noqa: E402
from mechagent.core.mesher import CADVolumeOptimization, MeshConfig, MeshResult  # noqa: E402
from mechagent.core.models import (  # noqa: E402
    AnalysisSpec,
    AnalysisType,
    BCSpec,
    BCType,
    CADCurvePairSpec,
    CADPartitionSpec,
    ElementType,
    GeometrySpec,
    GeometryType,
    LoadSpec,
    LoadStepSpec,
    LoadType,
    MaterialSpec,
    MeshSizeFieldSpec,
    MeshSpec,
    ModelParams,
    Provenance,
    RegionSpec,
    SimulationCase,
)
from mechagent.core.results import case_end_frames, global_internal_energy  # noqa: E402
from mechagent.core.solver import AbstractSolver, SolverConfig  # noqa: E402
from mechagent.evidence import (  # noqa: E402
    atomic_json,
    prepare_run_directory,
    public_value,
    runtime_provenance,
    sha256,
    stable_artifact_records,
)
from mechagent.orchestrator.agents.geometry import GeometryAgent, GeometryAnalysis  # noqa: E402

_HOLE_CENTER = (50.0, 20.0)
_HOLE_RADIUS = 8.0
_SOLID_BOUNDS = (100.0, 40.0, 30.0)
_SECTOR_INNER_RADIUS = 15.0
_SECTOR_OUTER_RADIUS = 30.0
_SECTOR_BORE_BAND_OUTER_RADIUS = 18.0
_SECTOR_HEIGHT = 12.0
_SECTOR_PRESSURE = 10.0
_SECTOR_ANGLE = math.pi / 2.0
_SECTOR_SEED_SIZE = 1.75
_DEFAULT_COMPLETION = "材料钢，左端固定，右端承受10MPa轴向拉伸"
_PARTITION_LENGTHS = (12.0, 8.0)
_PARTITION_SIDE = 5.0
_PARTITION_TRACTION = 10.0
_PARTITION_MATERIALS = (
    MaterialSpec(E=210000.0, nu=0.0, rho=7.85e-9),
    MaterialSpec(E=70000.0, nu=0.0, rho=2.7e-9),
)
_PARTITION_SEED_SIZE = 1.8
_Benchmark = Literal["biaxial", "perforated", "pressure_sector", "material_partition"]
_EQUILIBRIUM_TOLERANCE = ComparisonTolerance(relative=0.001, absolute=0.005)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sources = parser.add_mutually_exclusive_group(required=True)
    sources.add_argument("--cad", type=Path, help="输入 STEP/IGES/BREP 文件。")
    sources.add_argument(
        "--pressure-sector-cad", type=Path, help="复用厚壁圆筒参考案例的 CAD 源文件。"
    )
    sources.add_argument(
        "--generate-box",
        action="store_true",
        help="在输出目录生成确定性的实体 STEP 作为本机验证输入。",
    )
    sources.add_argument(
        "--generate-hole-box",
        action="store_true",
        help="生成带贯穿圆孔的实体 STEP，验证非包围盒拓扑。",
    )
    sources.add_argument(
        "--generate-pressure-sector",
        action="store_true",
        help="生成四分之一厚壁圆筒 STEP，按平面应变解验证内壁法向压力。",
    )
    sources.add_argument(
        "--generate-material-partition",
        action="store_true",
        help="生成两段异材共节点的 BREP 实体，验证材料分区与轴向参考解。",
    )
    parser.add_argument(
        "--output-dir", type=Path, default=Path("mechagent_output/cad-topology-evidence")
    )
    parser.add_argument(
        "--calculix",
        required=True,
        help="CalculiX 可执行文件路径或命令名。",
    )
    parser.add_argument("--abaqus", help="Abaqus 启动命令，默认与 CalculiX 共用网格。")
    parser.add_argument(
        "--abaqus-seed-size",
        type=float,
        help="对圆筒或材料分区案例生成独立 Abaqus 网格，在共同点比较位移、应力、应变和应变能密度。",
    )
    parser.add_argument(
        "--abaqus-element-type",
        type=ElementType,
        choices=(ElementType.C3D4, ElementType.C3D10),
        metavar="{C3D4,C3D10}",
        help="圆筒或材料分区案例的独立 Abaqus 单元族；默认采用 --element-type。",
    )
    parser.add_argument(
        "--verify-face-boundaries",
        action="store_true",
        help="在生成的 STEP 上验证多区域约束、位移与应力解析解、受载面积和卸载。",
    )
    parser.add_argument(
        "--completion",
        help="CAD 材料、载荷和边界补全文本；厚壁圆筒和材料分区案例使用固定参数。",
    )
    parser.add_argument(
        "--seed-size",
        type=float,
        default=None,
        help=(
            f"Gmsh 初始网格尺寸；实体块 15 mm，贯穿孔实体 8 mm，"
            f"厚壁圆筒 {_SECTOR_SEED_SIZE} mm，材料分区 {_PARTITION_SEED_SIZE} mm。"
        ),
    )
    parser.add_argument(
        "--element-type",
        type=ElementType,
        choices=(ElementType.C3D4, ElementType.C3D10),
        default=ElementType.C3D4,
        metavar="{C3D4,C3D10}",
        help="CAD 体网格单元族。",
    )
    parser.add_argument(
        "--local-size-field",
        action="append",
        default=[],
        metavar="REGION:SIZE_MM:DISTANCE_MM",
        help="主网格的局部尺寸场，可重复指定。",
    )
    parser.add_argument(
        "--abaqus-local-size-field",
        action="append",
        default=[],
        metavar="REGION:SIZE_MM:DISTANCE_MM",
        help="独立 Abaqus 网格的局部尺寸场，可重复指定。",
    )
    parser.add_argument(
        "--curve-pairs", type=Path, help="两侧网格使用的 CAD 边配对 JSON 数组，长度单位为 mm。"
    )
    parser.add_argument(
        "--cad-volume-optimization",
        choices=get_args(CADVolumeOptimization),
        default="none",
        help="在导出前对所有 CAD 网格应用指定的体单元优化。",
    )
    parser.add_argument(
        "--separate-results",
        action="store_true",
        help="将后端结果另存为 JSON 证据文件。",
    )
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args(argv)
    benchmark: _Benchmark | None = None
    if args.generate_material_partition:
        if args.completion is not None or args.verify_face_boundaries:
            parser.error("--generate-material-partition 使用固定案例，不接受边界选项。")
        benchmark = "material_partition"
    elif args.generate_pressure_sector or args.pressure_sector_cad is not None:
        if args.completion is not None or args.verify_face_boundaries:
            parser.error("厚壁圆筒使用固定参考案例，不接受边界选项。")
        benchmark = "pressure_sector"
    elif args.verify_face_boundaries:
        if args.cad is not None:
            parser.error("--verify-face-boundaries 需要生成的实体或贯穿孔 STEP。")
        benchmark = "perforated" if args.generate_hole_box else "biaxial"
    if args.abaqus and benchmark is None:
        parser.error("--abaqus 需要面边界、厚壁圆筒或材料分区参考案例。")
    default_seed = (
        _PARTITION_SEED_SIZE
        if args.generate_material_partition
        else _SECTOR_SEED_SIZE
        if benchmark == "pressure_sector"
        else 8.0
        if args.generate_hole_box
        else 15.0
    )
    completion = _DEFAULT_COMPLETION if args.completion is None else args.completion
    seed_size = args.seed_size if args.seed_size is not None else default_seed
    if not math.isfinite(seed_size) or seed_size <= 0:
        parser.error("--seed-size 必须为正数。")
    abaqus_seed = args.abaqus_seed_size
    if abaqus_seed is not None or args.abaqus_element_type is not None:
        if not args.abaqus or benchmark not in {"pressure_sector", "material_partition"}:
            parser.error("独立 Abaqus 网格需要 Abaqus 和圆筒或材料分区参考案例。")
        if abaqus_seed is None:
            abaqus_seed = seed_size
        if not math.isfinite(abaqus_seed) or abaqus_seed <= 0.0:
            parser.error("--abaqus-seed-size 必须为正数。")
    elif args.abaqus_local_size_field:
        parser.error("--abaqus-local-size-field 需要 --abaqus-seed-size 或 --abaqus-element-type。")
    try:
        curve_pairs = (
            TypeAdapter(list[CADCurvePairSpec]).validate_json(args.curve_pairs.read_bytes())
            if args.curve_pairs is not None
            else []
        )
        mesh_spec = MeshSpec(
            element_type=args.element_type,
            seed_size=seed_size,
            local_size_fields=_parse_local_size_fields(args.local_size_field),
            translated_curve_pairs=curve_pairs,
        )
        abaqus_mesh_spec = (
            MeshSpec(
                element_type=args.abaqus_element_type or args.element_type,
                seed_size=abaqus_seed,
                local_size_fields=_parse_local_size_fields(
                    args.abaqus_local_size_field, option="--abaqus-local-size-field"
                ),
                translated_curve_pairs=curve_pairs,
            )
            if abaqus_seed is not None
            else None
        )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if abaqus_mesh_spec == mesh_spec:
        parser.error("独立网格的单元族、全局尺寸或局部尺寸场至少一项必须不同。")
    optimizer: CADVolumeOptimization = args.cad_volume_optimization

    try:
        prepare_run_directory(args.output_dir)
        if curve_pairs:
            atomic_json(
                args.output_dir / "curve-pairs.json",
                [pair.model_dump(mode="json") for pair in curve_pairs],
            )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    input_cad = args.cad or args.pressure_sector_cad
    if input_cad is not None:
        original = input_cad.resolve()
        if not original.is_file():
            parser.error(f"CAD 文件不存在: {original}")
        stem = "pressure_sector" if benchmark == "pressure_sector" else "geometry"
        source = args.output_dir / f"{stem}{original.suffix.lower()}"
        try:
            shutil.copyfile(original, source)
        except OSError as exc:
            parser.error(f"无法归档 CAD 源文件: {exc}")
    else:
        fixture = (
            "material_partition"
            if args.generate_material_partition
            else "pressure_sector"
            if args.generate_pressure_sector
            else "hole_box"
            if args.generate_hole_box
            else "box"
        )
        extension = "brep" if args.generate_material_partition else "step"
        source = args.output_dir / f"{fixture}.{extension}"
        _write_fixture_geometry(source, fixture)

    tool_commands = {"calculix": args.calculix, **({"abaqus": args.abaqus} if args.abaqus else {})}
    config = MechAgentConfig()
    geometry = GeometryAgent(config, args.output_dir / "cad-work")
    analysis = geometry.analyze(source)
    manifest: dict[str, object]
    if not analysis.success or analysis.candidate is None:
        manifest = {
            "schema_version": 1,
            "status": "failed",
            "stage": "cad_import",
            "error": analysis.error_message,
            "seed_size": seed_size,
            "provenance": runtime_provenance(tool_commands=tool_commands),
        }
        manifest["artifacts"] = stable_artifact_records(args.output_dir)
        atomic_json(args.output_dir / "manifest.json", public_value(manifest, sanitize_paths=True))
        _print_summary(manifest, args.output_dir / "manifest.json")
        return 1

    result_artifacts: dict[str, str] = {}
    versions: dict[str, str] = {}
    try:
        if benchmark == "pressure_sector":
            case = _pressure_sector_case(analysis.candidate, seed_size)
        elif benchmark == "material_partition":
            case = _material_partition_case(analysis.candidate, seed_size)
        else:
            params = geometry.to_model_params(source, completion, analysis=analysis)
            params = params.model_copy(update={"mesh": mesh_spec})
            if benchmark is not None:
                params = _face_benchmark_params(params, perforated=benchmark == "perforated")
            case = params.to_simulation_case(
                raw_request=completion if benchmark is None else None,
                parser="cad-import",
                provenance_confidence=1.0,
            )
        if benchmark is not None:
            case = case.model_copy(
                update={
                    "load_steps": _benchmark_load_steps(case),
                }
            )
        case = _with_mesh_spec(case, mesh_spec)
        case, mesh = _generate_case_mesh(case, args.output_dir / "mesh", optimizer)
        abaqus_discretization = None
        if abaqus_mesh_spec is not None:
            abaqus_discretization = _generate_case_mesh(
                _with_mesh_spec(case, abaqus_mesh_spec), args.output_dir / "abaqus-mesh", optimizer
            )
        solver_types: dict[str, type[AbstractSolver]] = {
            "calculix": CalculiXAdapter,
            "abaqus": AbaqusAdapter,
        }
        runs: dict[str, dict[str, Any]] = {}
        checks = _mesh_checks(analysis, case, mesh, require_through_hole=args.generate_hole_box)
        mesh_record = _mesh_record(mesh)
        abaqus_mesh_record = None
        if abaqus_discretization is not None:
            abaqus_case, abaqus_mesh = abaqus_discretization
            checks.update(
                {
                    f"abaqus_{name}": passed
                    for name, passed in _mesh_checks(
                        analysis, abaqus_case, abaqus_mesh, require_through_hole=False
                    ).items()
                }
            )
            abaqus_mesh_record = _mesh_record(abaqus_mesh)
            checks["distinct_cad_meshes"] = abaqus_mesh_record["sha256"] != mesh_record["sha256"]
        sampling = None
        if (
            args.abaqus
            and (benchmark == "pressure_sector" or benchmark == "material_partition")
            and (abaqus_discretization is not None or args.element_type is ElementType.C3D10)
        ):
            sampling = _sampling_case(analysis.candidate, benchmark)
            plan, displacement_tol, element_tol = sampling
            atomic_json(args.output_dir / "points.json", plan.model_dump(mode="json"))
            atomic_json(
                args.output_dir / "displacement-tolerances.json",
                displacement_tol.model_dump(mode="json"),
            )
            atomic_json(
                args.output_dir / "element-tolerances.json", element_tol.model_dump(mode="json")
            )
        for name, command in tool_commands.items():
            solver_case, solver_mesh = (
                abaqus_discretization
                if name == "abaqus" and abaqus_discretization is not None
                else (case, mesh)
            )
            solver = solver_types[name](
                SolverConfig(
                    solver_path=command,
                    work_dir=args.output_dir / (name if benchmark is not None else "solver"),
                    timeout=args.timeout,
                )
            )
            runs[name] = _run_backend(
                solver,
                solver_case,
                solver_mesh,
                benchmark=benchmark,
                backend=name,
            )
            checks[f"{name}_acceptance"] = runs[name]["status"] == "passed"
            if version := runs[name]["result"].get("solver_version"):
                versions[name] = version
            if args.separate_results:
                relative = f"results/{name}.json"
                atomic_json(
                    args.output_dir / relative,
                    public_value(runs[name]["result"], sanitize_paths=True),
                    compact=True,
                )
                result_artifacts[name] = relative
        comparison: dict[str, Any] | None = None
        point_comparison: dict[str, Any] | None = None
        sampled_comparison: dict[str, Any] | None = None
        sampled_element_comparison: dict[str, Any] | None = None
        sampled_element_reference: dict[str, Any] | None = None
        solved = "abaqus" in runs and all(run["result"].get("success") for run in runs.values())
        if sampling is not None:
            assert benchmark == "pressure_sector" or benchmark == "material_partition"
            if solved:
                plan, tolerance, element_tolerance = sampling
                sampled_comparison = compare_backend_step_fields(
                    runs["calculix"]["result"],
                    runs["abaqus"]["result"],
                    left_backend="calculix",
                    right_backend="abaqus",
                    field_source="sampled_displacement",
                    sampling=plan,
                    tolerance=tolerance,
                ).model_dump(mode="json")
                elements = compare_backend_step_fields(
                    runs["calculix"]["result"],
                    runs["abaqus"]["result"],
                    left_backend="calculix",
                    right_backend="abaqus",
                    field_source="sampled_element_fields",
                    sampling=plan,
                    tolerance=element_tolerance,
                )
                sampled_element_comparison = elements.model_dump(mode="json")
                sampled_element_reference = _evaluate_sampled_reference(
                    elements, case, benchmark, element_tolerance
                )
            checks["common_point_comparison"] = bool(
                sampled_comparison and sampled_comparison["status"] == "passed"
            )
            checks["common_point_element_comparison"] = bool(
                sampled_element_comparison and sampled_element_comparison["status"] == "passed"
            )
            checks["common_point_element_reference"] = bool(
                sampled_element_reference and sampled_element_reference["status"] == "passed"
            )
        if solved and abaqus_discretization is None:
            comparison = compare_backend_step_fields(
                runs["calculix"]["result"],
                runs["abaqus"]["result"],
                left_backend="calculix",
                right_backend="abaqus",
                field_source="requested_fields",
                tolerance=ComparisonTolerance(relative=0.0005, absolute=2.0e-8, coordinate=2.0e-4),
            ).model_dump(mode="json")
            checks["requested_step_comparison"] = comparison["status"] == "passed"
            point_comparison = compare_backend_step_fields(
                runs["calculix"]["result"],
                runs["abaqus"]["result"],
                left_backend="calculix",
                right_backend="abaqus",
                field_source="integration_point_fields",
                tolerance=ComparisonTolerance(relative=5.0e-5, absolute=2.0e-7, coordinate=1.0e-4),
            ).model_dump(mode="json")
            checks["integration_point_comparison"] = point_comparison["status"] == "passed"
        if args.separate_results:
            for run in runs.values():
                run.pop("result")
        passed = all(checks.values())
        manifest = {
            "schema_version": 1,
            "status": "passed" if passed else "failed",
            "source": str(source),
            "source_sha256": sha256(source),
            "seed_size": seed_size,
            "artifact": analysis.artifact.model_dump(mode="json")
            if analysis.artifact is not None
            else None,
            "geometry_validation": analysis.validation.model_dump(mode="json")
            if analysis.validation is not None
            else None,
            "region_bindings": [item.model_dump(mode="json") for item in analysis.region_bindings],
            "candidate": analysis.candidate.model_dump(mode="json"),
            "case": case.model_dump(mode="json"),
            "mesh": mesh_record,
            **(
                {
                    "abaqus_discretization": {
                        "case": abaqus_discretization[0].model_dump(mode="json"),
                        "mesh": abaqus_mesh_record,
                    },
                }
                if abaqus_discretization is not None
                else {}
            ),
            **(
                {
                    "common_point_comparison": sampled_comparison,
                    "common_point_element_comparison": sampled_element_comparison,
                    "common_point_element_reference": sampled_element_reference,
                }
                if sampling is not None
                else {}
            ),
            **(
                {
                    "backends": runs,
                    "requested_step_comparison": comparison,
                    "integration_point_comparison": point_comparison,
                }
                if benchmark is not None
                else {
                    **({"solver": runs["calculix"]["result"]} if not args.separate_results else {}),
                    "equilibrium": runs["calculix"].get("equilibrium"),
                }
            ),
            "checks": checks,
            "provenance": runtime_provenance(tool_commands=tool_commands, tool_versions=versions),
        }
    except Exception as exc:  # noqa: BLE001 - 证据清单必须保留失败原因
        manifest = {
            "schema_version": 1,
            "status": "failed",
            "source": str(source),
            "source_sha256": analysis.candidate.source_sha256,
            "error": str(exc),
            "provenance": runtime_provenance(tool_commands=tool_commands, tool_versions=versions),
        }
        if isinstance(exc, _CaseMeshError):
            manifest["stage"] = "cad_meshing"
            manifest["mesh_failure"] = exc.details

    if result_artifacts:
        manifest["result_artifacts"] = result_artifacts
    manifest["artifacts"] = stable_artifact_records(args.output_dir)
    atomic_json(args.output_dir / "manifest.json", public_value(manifest, sanitize_paths=True))
    _print_summary(manifest, args.output_dir / "manifest.json")
    return 0 if manifest["status"] == "passed" else 1


def _parse_local_size_fields(
    values: list[str], *, option: str = "--local-size-field"
) -> list[MeshSizeFieldSpec]:
    fields: list[MeshSizeFieldSpec] = []
    for value in values:
        parts = value.split(":")
        if len(parts) != 3:
            raise ValueError(f"{option} 必须使用 REGION:SIZE_MM:DISTANCE_MM 格式。")
        region, raw_size, raw_distance = (item.strip() for item in parts)
        try:
            size = float(raw_size)
            distance = float(raw_distance)
        except ValueError as exc:
            raise ValueError(f"{option} 数值无效: {value}。") from exc
        fields.append(MeshSizeFieldSpec(region=region, size=size, distance=distance))
    return fields


class _CaseMeshError(RuntimeError):
    """保留网格门槛阻断时的输入参数和已取得的指标。"""

    def __init__(self, mesh: MeshResult, config: MeshConfig, spec: MeshSpec):
        super().__init__(mesh.error_message or "CAD 直接网格失败。")
        self.details = {
            "name": config.work_dir.name,
            "mesh": spec.model_dump(mode="json"),
            "cad_volume_optimization": config.cad_volume_optimization,
            "quality_threshold": config.min_quality,
            "quality": mesh.quality,
            "metadata": mesh.metadata,
        }


def _with_mesh_spec(case: SimulationCase, spec: MeshSpec) -> SimulationCase:
    return case.model_copy(
        update={"model": case.model.model_copy(update={"mesh": spec, "mesh_file": None})}
    )


def _generate_case_mesh(
    case: SimulationCase, work_dir: Path, optimizer: CADVolumeOptimization
) -> tuple[SimulationCase, MeshResult]:
    """为同一 CAD 案例生成并绑定指定尺寸的网格。"""

    case.ensure_execution_ready()
    config = MeshConfig(
        work_dir=work_dir,
        seed_size=case.model.mesh.seed_size,
        cad_volume_optimization=optimizer,
    )
    mesh = GmshCADInpMesher(config).generate(case.attach_region_contract())
    if not mesh.success or mesh.mesh_file is None:
        raise _CaseMeshError(mesh, config, case.model.mesh)
    return case.model_copy(
        update={"model": case.model.model_copy(update={"mesh_file": mesh.mesh_file})}
    ), mesh


def _mesh_record(mesh: MeshResult) -> dict[str, Any]:
    assert mesh.mesh_file is not None
    return {
        "file": str(mesh.mesh_file),
        "sha256": sha256(mesh.mesh_file),
        "quality": mesh.quality,
        "metadata": mesh.metadata,
    }


def _sampling_case(
    candidate: GeometryCandidate, benchmark: Literal["pressure_sector", "material_partition"]
) -> tuple[CommonPointPlan, ComparisonTolerance, SampledElementTolerance]:
    """在解析参考域内部布点，位置与两端网格无关。"""

    parts = sorted(
        (entity for entity in candidate.topology_entities if entity.dimension == 3),
        key=lambda part: part.stable_id,
    )
    coordinates: list[tuple[str, Vec3]] = []
    fractions = (0.2, 0.5, 0.8)
    if benchmark == "pressure_sector":
        if len(parts) != 1:
            raise ValueError("厚壁圆筒参考案例应包含一个 CAD 实体。")
        for fraction in fractions:
            radius = _SECTOR_INNER_RADIUS + fraction * (_SECTOR_OUTER_RADIUS - _SECTOR_INNER_RADIUS)
            for index in range(1, 6):
                angle = index * _SECTOR_ANGLE / 6.0
                coordinates.extend(
                    (
                        parts[0].stable_id,
                        (radius * math.cos(angle), radius * math.sin(angle), h * _SECTOR_HEIGHT),
                    )
                    for h in fractions
                )
        tolerance = ComparisonTolerance(absolute=3.0e-6, relative=0.03)
        # 区分有量纲的误差下限与局部场量的相对误差。
        element_tolerance = SampledElementTolerance(
            coordinate=1.0e-4,
            stress=FieldErrorTolerance(absolute=0.3, relative=0.12),
            strain=FieldErrorTolerance(absolute=2.0e-6, relative=0.12),
            strain_energy_density=FieldErrorTolerance(absolute=8.0e-6, relative=0.22),
        )
    else:
        if len(parts) != 2:
            raise ValueError("材料分区参考案例应包含两个 CAD 实体。")
        # 分轴取不对称的坐标比例，固定物理点集不依赖两侧网格的节点或单元。
        axes = ((0.17, 0.43, 0.79), (0.23, 0.53, 0.81), (0.27, 0.59, 0.87))
        for part in parts:
            for location in product(*axes):
                x, y, z = (
                    low + t * (high - low)
                    for low, high, t in zip(part.bbox_min, part.bbox_max, location, strict=True)
                )
                coordinates.append((part.stable_id, (x, y, z)))
        tolerance = ComparisonTolerance(absolute=2.0e-8, relative=1.0e-4)
        element_tolerance = SampledElementTolerance(
            coordinate=1.0e-4,
            stress=FieldErrorTolerance(absolute=2.0e-3, relative=2.0e-4),
            strain=FieldErrorTolerance(absolute=2.0e-8, relative=2.0e-4),
            strain_energy_density=FieldErrorTolerance(absolute=2.0e-7, relative=4.0e-4),
        )
    plan = CommonPointPlan(
        points=tuple(
            CommonPoint(point_id=f"p{index:02}", part_id=part, xyz=xyz)
            for index, (part, xyz) in enumerate(coordinates, 1)
        )
    )
    return plan, tolerance, element_tolerance


def _evaluate_sampled_reference(
    report: BackendStepComparison,
    case: SimulationCase,
    benchmark: Literal["pressure_sector", "material_partition"],
    tolerance: SampledElementTolerance,
) -> dict[str, Any]:
    """分别用解析解评价各求解器在同一物理点的场量。"""

    scales = {step.step_id: step.load_scale for step in case.load_steps}
    steps: dict[str, Any] = {}
    statuses: set[str] = set()
    for frame in report.steps:
        samples = frame.comparison.element_samples
        if samples is None or frame.step_id is None or frame.step_id not in scales:
            continue
        scale = scales[frame.step_id]
        references = [
            _reference_element_fields(sample.point.xyz, case.model.material, benchmark, scale)
            for sample in samples.samples
        ]
        backends: dict[str, Any] = {}
        for side, backend in (("left", report.left_backend), ("right", report.right_backend)):
            results: dict[str, Any] = {}
            for name, unit in POINT_FIELD_UNITS.items():
                threshold = tolerance.for_field(name)
                errors: list[SampledFieldError] = []
                outside_tolerance: list[str] = []
                for sample, expected in zip(samples.samples, references, strict=True):
                    observed = (sample.left if side == "left" else sample.right).values
                    if name not in observed:
                        continue
                    error = sampled_element_error(observed[name], expected[name])
                    errors.append(error)
                    if not threshold.accepts(error):
                        outside_tolerance.append(sample.point.point_id)
                status = (
                    "failed"
                    if outside_tolerance
                    else "passed"
                    if len(errors) == len(references)
                    else "unverified"
                )
                statuses.add(status)
                results[name] = {
                    "status": status,
                    "unit": unit,
                    "compared_count": len(errors),
                    "max_absolute_error": max((error.absolute for error in errors), default=None),
                    "max_relative_error": max((error.relative for error in errors), default=None),
                    "out_of_tolerance_points": outside_tolerance,
                }
            backends[backend] = results
        steps[frame.step_id] = {"load_scale": scale, "backends": backends}
    return {
        "status": "failed"
        if "failed" in statuses
        else "passed"
        if statuses == {"passed"} and steps.keys() == scales.keys()
        else "unverified",
        "reference": (
            "Lamé thick-walled cylinder, plane strain"
            if benchmark == "pressure_sector"
            else "axial traction, two linear elastic solids in series"
        ),
        "evaluation_location": "common_point",
        "steps": steps,
    }


def _pressure_reference(pressure: float, poisson: float) -> LamePlaneStrain:
    return LamePlaneStrain.from_pressure(
        _SECTOR_INNER_RADIUS, _SECTOR_OUTER_RADIUS, pressure, poisson
    )


def _reference_element_fields(
    xyz: Vec3,
    material: MaterialSpec,
    benchmark: Literal["pressure_sector", "material_partition"],
    scale: float,
) -> dict[str, float | tuple[float, ...]]:
    x, y, _ = xyz
    if benchmark == "pressure_sector":
        stress = _pressure_reference(_SECTOR_PRESSURE * scale, material.nu).stress(x, y)
    else:
        material = _PARTITION_MATERIALS[0 if x < _PARTITION_LENGTHS[0] else 1]
        stress = (_PARTITION_TRACTION * scale, 0.0, 0.0, 0.0, 0.0, 0.0)
    # 由三维各向同性 Hooke 定律计算张量应变和单位体积弹性能。
    trace = math.fsum(stress[:3])
    strain = tuple(
        ((1.0 + material.nu) * value - (material.nu * trace if i < 3 else 0.0)) / material.E
        for i, value in enumerate(stress)
    )
    density = 0.5 * math.fsum(
        stress_value * strain_value * (1.0 if i < 3 else 2.0)
        for i, (stress_value, strain_value) in enumerate(zip(stress, strain, strict=True))
    )
    return {"stress": stress, "strain": strain, "strain_energy_density": density}


def _mesh_checks(
    analysis: GeometryAnalysis,
    case: SimulationCase,
    mesh: MeshResult,
    *,
    require_through_hole: bool,
) -> dict[str, bool]:
    candidate = analysis.candidate
    validation = analysis.validation
    return {
        "cad_topology_entities": bool(candidate and candidate.topology_entities),
        "cad_artifact": analysis.artifact is not None,
        "geometry_validation": validation is not None
        and validation.status == "passed"
        and validation.execution_ready,
        "through_hole_topology": not require_through_hole
        or bool(candidate and _has_generated_through_hole(candidate)),
        "case_topology_regions": all(region.kind == "topology" for region in case.regions.values()),
        "direct_cad_mesh": mesh.metadata.get("direct_cad") is True
        and mesh.metadata.get("element_type") == case.model.mesh.element_type.value,
        "cad_face_map": bool(mesh.metadata.get("face_areas")),
    }


def _run_backend(
    solver: AbstractSolver,
    case: SimulationCase,
    mesh: MeshResult,
    *,
    benchmark: _Benchmark | None,
    backend: str,
) -> dict[str, Any]:
    try:
        result = solver.run_case(case)
    except (SolverError, RuntimeError, ValueError, OSError) as exc:
        return {"status": "failed", "result": {"success": False, "error": str(exc)}}
    try:
        if result.get("success") is not True:
            return {"status": "failed", "result": result}
        if benchmark == "pressure_sector":
            evaluation = _evaluate_pressure_sector(result, case, mesh, backend)
        elif benchmark == "material_partition":
            evaluation = _evaluate_material_partition(result, case, mesh, backend)
        elif benchmark is not None:
            evaluation = _evaluate_face_benchmark(
                result, case, mesh, backend, perforated=benchmark == "perforated"
            )
        else:
            model = case.to_step_model_params(case.load_steps[0].step_id)
            balance = evaluate_reaction_balance(result, model, tolerance=_EQUILIBRIUM_TOLERANCE)
            fields = result.get("fields", {})
            evaluation = {
                "status": "passed"
                if balance.status == "passed"
                and all(
                    field in fields
                    for field in ("displacement", "stress", "reaction_force", "energy")
                )
                else "failed",
                "equilibrium": balance.model_dump(mode="json"),
            }
    except (SolverError, RuntimeError, ValueError, OSError, ArithmeticError, KeyError) as exc:
        return {"status": "failed", "error": str(exc), "result": result}
    return {**evaluation, "result": result}


def _face_benchmark_params(params: ModelParams, *, perforated: bool) -> ModelParams:
    bcs = [
        BCSpec(type=BCType.SYMMETRY, region=f"{axis}_min", dofs=[f"u{axis}"], values=[0.0])
        for axis in ("x", "y", "z")
    ]
    if perforated:
        loads = [
            LoadSpec(
                type=LoadType.PRESSURE, magnitude=10.0, region="z_max", direction=(0.0, 0.0, 1.0)
            )
        ]
    else:
        length, _, height = _SOLID_BOUNDS
        loads = [
            LoadSpec(
                type=LoadType.PRESSURE, magnitude=10.0, region="x_max", direction=(1.0, 0.0, 0.0)
            ),
            LoadSpec(
                type=LoadType.FORCE,
                magnitude=5.0 * length * height,
                region="y_max",
                direction=(0.0, 1.0, 0.0),
            ),
        ]
    return params.model_copy(
        update={"bcs": bcs, "loads": loads, "load_case": "cad_surface_traction"}
    )


def _evaluate_face_benchmark(
    result: dict[str, Any],
    case: SimulationCase,
    mesh: MeshResult,
    backend: str,
    *,
    perforated: bool,
) -> dict[str, Any]:
    """用均匀应力解检查位移、载荷合力和反力，面积独立于网格计算。"""

    length, width, height = _SOLID_BOUNDS
    hole_area = math.pi * _HOLE_RADIUS**2 if perforated else 0.0
    volume = (length * width - hole_area) * height
    nominal_stress = (0.0, 0.0, 10.0) if perforated else (10.0, 5.0, 0.0)
    reference_areas = (
        {"z_max": length * width - hole_area}
        if perforated
        else {
            "x_max": width * height,
            "y_max": length * height,
        }
    )
    nominal_force = (
        (0.0, 0.0, 10.0 * reference_areas["z_max"])
        if perforated
        else (
            10.0 * reference_areas["x_max"],
            5.0 * reference_areas["y_max"],
            0.0,
        )
    )
    area_tolerance = 0.01 if perforated else 1.0e-8
    field_tolerance = 0.02 if perforated else 0.001
    area_checks = _area_checks(case, mesh, reference_areas, area_tolerance)
    step_checks: dict[str, dict[str, Any]] = {}
    for step, frame, actual_force in _step_samples(result, case, backend):
        model = case.to_step_model_params(step.step_id)
        balance = evaluate_reaction_balance(
            {**result, "fields": frame}, model, tolerance=_EQUILIBRIUM_TOLERANCE
        )
        reference_force = tuple(force * step.load_scale for force in nominal_force)
        load_error = max(
            abs(actual - target)
            for actual, target in zip(actual_force, reference_force, strict=True)
        )
        stress = tuple(component * step.load_scale for component in nominal_stress)
        strain = tuple(
            ((1 + model.material.nu) * item - model.material.nu * sum(stress)) / model.material.E
            for item in stress
        )
        energy_target = (
            0.5 * volume * sum(sigma * eps for sigma, eps in zip(stress, strain, strict=True))
        )
        displacement = frame.get("displacement", {}).get("values", {})
        points = result.get("nodes", {})
        if not points or points.keys() != displacement.keys():
            step_checks[step.step_id] = {"passed": False, "reason": "位移缺少完整节点覆盖。"}
            continue
        max_displacement_error = max(
            abs(value - strain[axis] * points[label][axis])
            for label, vector in displacement.items()
            for axis, value in enumerate(vector[:3])
        )
        stress_vectors = frame.get("stress", {}).get("values", {})
        stress_errors = [
            (value - expected) ** 2
            for vector in stress_vectors.values()
            for value, expected in zip(vector, (*stress, 0.0, 0.0, 0.0), strict=True)
        ]
        rms_stress_error = (
            math.sqrt(math.fsum(stress_errors) / len(stress_errors)) if stress_errors else None
        )
        energy = global_internal_energy(frame)
        peak_reference_displacement = max(
            abs(value * span) for value, span in zip(strain, _SOLID_BOUNDS, strict=True)
        )
        step_checks[step.step_id] = {
            "load_scale": step.load_scale,
            "reference_force_n": reference_force,
            "input_force_n": actual_force,
            "input_force_max_error_n": load_error,
            "reference_stress_mpa": stress,
            "reference_peak_displacement_mm": peak_reference_displacement,
            "max_displacement_error_mm": max_displacement_error,
            "rms_stress_error_mpa": rms_stress_error,
            "reference_internal_energy_n_mm": energy_target,
            "internal_energy_n_mm": energy,
            "equilibrium": balance.model_dump(mode="json"),
            "passed": balance.status == "passed"
            and load_error <= max(0.005, max(map(abs, reference_force)) * area_tolerance)
            and max_displacement_error <= max(1.0e-8, peak_reference_displacement * field_tolerance)
            and rms_stress_error is not None
            and rms_stress_error <= max(1.0e-5, max(map(abs, stress)) * field_tolerance)
            and energy is not None
            and abs(energy - energy_target) <= max(1.0e-7, energy_target * field_tolerance),
        }
    passed = all(check["passed"] for check in [*area_checks.values(), *step_checks.values()])
    return {
        "status": "passed" if passed else "failed",
        "area_relative_tolerance": area_tolerance,
        "reference_relative_tolerance": field_tolerance,
        "areas": area_checks,
        "steps": step_checks,
    }


def _area_checks(
    case: SimulationCase, mesh: MeshResult, reference_areas: dict[str, float], area_tolerance: float
) -> dict[str, dict[str, Any]]:
    """分别核对精确 CAD 面积和离散受载面积。"""

    area_checks: dict[str, dict[str, Any]] = {}
    mesh_areas = mesh.metadata["face_areas"]
    for region, expected in reference_areas.items():
        face_ids = case.regions[region].topology_ids
        cad_area = math.fsum(mesh_areas[face]["cad_area_mm2"] for face in face_ids)
        mesh_area = math.fsum(mesh_areas[face]["mesh_area_mm2"] for face in face_ids)
        area_checks[region] = {
            "reference_mm2": expected,
            "cad_mm2": cad_area,
            "mesh_mm2": mesh_area,
            "cad_relative_error": abs(cad_area - expected) / expected,
            "mesh_relative_error": abs(mesh_area - expected) / expected,
            "passed": math.isclose(cad_area, expected, rel_tol=1.0e-8)
            and math.isclose(mesh_area, expected, rel_tol=area_tolerance),
        }
    return area_checks


def _step_samples(
    result: dict[str, Any], case: SimulationCase, backend: str
) -> Iterator[tuple[LoadStepSpec, dict[str, Any], Vec3]]:
    """从原始求解帧和 INP 读取每步工程评价所需的数据。"""

    decks = [
        Path(value) for value in result["output_files"] if Path(value).suffix.lower() == ".inp"
    ]
    if len(decks) != 1:
        raise ValueError("分析必须保留唯一的求解输入 INP。")
    cards = list(iter_inp_cards(decks[0].read_text(encoding="utf-8").splitlines()))
    compiled_loads = case_cload_steps(cards, case.load_steps, backend)
    for frame in case_end_frames(
        case, result.get("field_history"), output_schedule_time_rtol=5.1e-6
    ):
        loads = compiled_loads[frame.step.sequence - 1].values()
        fx, fy, fz = (math.fsum(force[axis] for force in loads) for axis in range(3))
        yield frame.step, frame.fields, (fx, fy, fz)


def _benchmark_load_steps(case: SimulationCase) -> list[LoadStepSpec]:
    return [
        LoadStepSpec(
            step_id=name,
            sequence=index,
            load_scale=scale,
            result_fields=[field.name for field in case.result_fields],
        )
        for index, (name, scale) in enumerate(
            (("full", 1.0), ("half", 0.5), ("unload", 0.0)), start=1
        )
    ]


def _pressure_sector_case(candidate: GeometryCandidate, seed_size: float) -> SimulationCase:
    """将内壁明确绑定到正压力，径向切面与两个端面施加零法向位移。"""

    if len(candidate.parts) != 1:
        raise ValueError("厚壁圆筒验证需要单实体。")
    part = candidate.parts[0]
    bore_area = _SECTOR_ANGLE * _SECTOR_INNER_RADIUS * _SECTOR_HEIGHT
    volume = (
        _SECTOR_ANGLE / 2.0 * (_SECTOR_OUTER_RADIUS**2 - _SECTOR_INNER_RADIUS**2) * _SECTOR_HEIGHT
    )
    if not math.isclose(part.volume, volume, rel_tol=1.0e-8):
        raise ValueError("厚壁圆筒的 CAD 体积与参考模型不一致。")
    bore_ids = [
        face.stable_id
        for face in candidate.topology_entities
        if face.dimension == 2
        and math.isclose(face.measure, bore_area, rel_tol=1.0e-8)
        and all(abs(value) <= 1.0e-6 for value in face.bbox_min)
        and all(
            abs(value - limit) <= 1.0e-6
            for value, limit in zip(
                face.bbox_max,
                (_SECTOR_INNER_RADIUS, _SECTOR_INNER_RADIUS, _SECTOR_HEIGHT),
                strict=True,
            )
        )
    ]
    if len(bore_ids) != 1:
        raise ValueError("厚壁圆筒没有唯一的内壁拓扑面。")
    material = match_builtin_material("steel")
    if material is None:
        raise ValueError("厚壁圆筒需要材料目录中的钢材参数。")
    model = ModelParams(
        case_id="CAD-PRESSURE-SECTOR",
        load_case="cylinder_inner_pressure",
        geometry=GeometrySpec(type=GeometryType.SOLID, dimensions=candidate.dimensions),
        material=material,
        loads=[LoadSpec(type=LoadType.NORMAL_PRESSURE, region="bore", magnitude=_SECTOR_PRESSURE)],
        bcs=[
            BCSpec(type=BCType.SYMMETRY, region=region, dofs=[dof], values=[0.0])
            for region, dof in (("x_min", "ux"), ("y_min", "uy"), ("z_min", "uz"), ("z_max", "uz"))
        ],
        mesh=MeshSpec(element_type=ElementType.C3D4, seed_size=seed_size),
        analysis=AnalysisSpec(type=AnalysisType.STATIC),
        metadata=candidate.to_model_metadata(),
    )
    case = model.to_simulation_case(provenance_confidence=1.0)
    bore = RegionSpec(
        name="bore",
        kind="topology",
        stable_id=bore_ids[0],
        topology_ids=bore_ids,
        part_ids=[part.part_id],
        provenance=Provenance(
            source="file", reference="pressure_sector.step:inner wall", confidence=1.0
        ),
    )
    return case.model_copy(update={"regions": {**case.regions, bore.name: bore}})


def _evaluate_pressure_sector(
    result: dict[str, Any], case: SimulationCase, mesh: MeshResult, backend: str
) -> dict[str, Any]:
    """用 Lamé 平面应变解核对曲面压力的位移、应力、总内能和输入合力。"""

    inner, outer, height = _SECTOR_INNER_RADIUS, _SECTOR_OUTER_RADIUS, _SECTOR_HEIGHT
    area = _SECTOR_ANGLE * inner * height
    area_tolerance = 0.01
    displacement_tolerance = 0.04
    energy_tolerance = 0.05
    area_checks = _area_checks(case, mesh, {"bore": area}, area_tolerance)
    nodes = result["nodes"]
    if not nodes:
        raise ValueError("厚壁圆筒缺少节点坐标。")
    elastic, poisson = case.model.material.E, case.model.material.nu
    reference = _pressure_reference(_SECTOR_PRESSURE, poisson)
    bound = prepare_cad_static(case.to_step_model_params(case.load_steps[0].step_id))
    native = {
        frame.step: frame
        for frame in evaluate_cylinder_native_stress(
            case,
            bound,
            result,
            inner_radius_mm=inner,
            outer_radius_mm=outer,
            bore_band_outer_radius_mm=_SECTOR_BORE_BAND_OUTER_RADIUS,
            pressure_mpa=_SECTOR_PRESSURE,
        )
    }

    def radial_displacement(radius: float) -> float:
        return (
            (1.0 + poisson)
            / elastic
            * ((1.0 - 2.0 * poisson) * reference.a * radius + reference.b / radius)
        )

    steps: dict[str, dict[str, Any]] = {}
    for step, frame, actual_force in _step_samples(result, case, backend):
        scale = step.load_scale
        pressure = _SECTOR_PRESSURE * scale
        displacement = frame["displacement"]["values"]
        if nodes.keys() != displacement.keys():
            raise ValueError(f"分析步 {step.step_id} 的位移缺少完整节点覆盖。")
        errors: list[float] = []
        for label, (x, y, _) in nodes.items():
            radius = math.hypot(x, y)
            radial = scale * radial_displacement(radius)
            target = (radial * x / radius, radial * y / radius, 0.0)
            errors.append(math.dist(displacement[label], target))
        displacement_error = max(errors)
        stress_report = native[step.step_id]
        rms_point_stress = stress_report.whole.component_rms_mpa if stress_report.whole else None
        rms_stress = (
            _pressure_sector_nodal_stress_rms(frame["stress"], nodes, reference.scaled(scale))
            if frame["stress"]["location"] == "node"
            else rms_point_stress
        )
        bore_displacement = scale * radial_displacement(inner)
        reference_energy = 0.5 * pressure * area * bore_displacement
        energy = global_internal_energy(frame)
        reference_force = (pressure * inner * height, pressure * inner * height, 0.0)
        force_error = max(
            abs(value - target) for value, target in zip(actual_force, reference_force, strict=True)
        )
        balance = evaluate_reaction_balance(
            {**result, "fields": frame},
            case.to_step_model_params(step.step_id),
            tolerance=_EQUILIBRIUM_TOLERANCE,
        )
        steps[step.step_id] = {
            "load_scale": step.load_scale,
            "reference_bore_displacement_mm": bore_displacement,
            "max_displacement_error_mm": displacement_error,
            "stress_location": frame["stress"]["location"],
            "rms_stress_error_mpa": rms_stress,
            "rms_integration_point_stress_error_mpa": rms_point_stress,
            "native_stress_reference_status": stress_report.status,
            "native_stress_expected_points": stress_report.expected_points,
            "native_stress_verified_points": stress_report.verified_points,
            "native_stress_issues": stress_report.issues,
            "reference_internal_energy_n_mm": reference_energy,
            "internal_energy_n_mm": energy,
            "reference_force_n": reference_force,
            "input_force_n": actual_force,
            "input_force_max_error_n": force_error,
            "equilibrium": balance.model_dump(mode="json"),
            "passed": balance.status == "passed"
            and displacement_error <= max(1.0e-8, bore_displacement * displacement_tolerance)
            and stress_report.status == "passed"
            and rms_stress is not None
            and rms_stress <= stress_report.rms_limit_mpa
            and energy is not None
            and abs(energy - reference_energy) <= max(1.0e-7, reference_energy * energy_tolerance)
            and force_error <= max(0.005, pressure * inner * height * 1.0e-6),
        }
    passed = all(check["passed"] for check in [*area_checks.values(), *steps.values()])
    return {
        "status": "passed" if passed else "failed",
        "reference": "Lamé thick-walled cylinder, plane strain",
        "reference_geometry_mm": {"inner_radius": inner, "outer_radius": outer, "height": height},
        "area_relative_tolerance": area_tolerance,
        "displacement_relative_tolerance": displacement_tolerance,
        "stress_rms_over_pressure_tolerance": PRESSURE_STRESS_RMS_RELATIVE,
        "energy_relative_tolerance": energy_tolerance,
        "areas": area_checks,
        "steps": steps,
    }


def _native_stress(frame: dict[str, Any]) -> dict[str, Any]:
    raw = integration_point_field(frame, "stress")
    stress = canonical_point_tensor(raw, "stress") if raw is not None else None
    if stress is None:
        raise ValueError("参考解校核需要带全局分量标签的原生积分点应力。")
    return stress


def _pressure_sector_nodal_stress_rms(
    stress: dict[str, Any], points: dict[str, Any], reference: LamePlaneStrain
) -> float:
    """按节点坐标计算节点应力分量对 Lamé 解的 RMS 误差。"""

    values = stress["values"]
    if not points or points.keys() != values.keys() or stress.get("unit") != "MPa":
        raise ValueError("厚壁圆筒应力场的覆盖或单位与参考位置不一致。")
    errors: list[float] = []
    for label, (x, y, _) in points.items():
        target = reference.stress(x, y)
        errors.extend(
            (value - expected) ** 2 for value, expected in zip(values[label], target, strict=True)
        )
    return math.sqrt(math.fsum(errors) / len(errors))


def _material_partition_case(candidate: GeometryCandidate, seed_size: float) -> SimulationCase:
    """绑定两个串联体、共享面及三个零法向位移平面。"""

    parts = sorted(candidate.parts, key=lambda part: part.bbox_min[0])
    area = _PARTITION_SIDE**2
    if len(parts) != 2 or any(
        not math.isclose(part.volume, length * area, rel_tol=1.0e-8)
        for part, length in zip(parts, _PARTITION_LENGTHS, strict=True)
    ):
        raise ValueError("材料分区参考模型需要两个体积匹配的串联实体。")
    topology = {entity.stable_id: entity for entity in candidate.topology_entities}
    interfaces = cad_shared_faces(topology)
    if len(interfaces) != 1 or not math.isclose(
        topology[next(iter(interfaces))].measure, area, rel_tol=1.0e-8
    ):
        raise ValueError("材料分区参考模型需要唯一的共享 CAD 端面。")
    first, second = _PARTITION_MATERIALS
    model = ModelParams(
        case_id="CAD-MATERIAL-PARTITION",
        geometry=GeometrySpec(type=GeometryType.SOLID, dimensions=candidate.dimensions),
        material=first,
        cad_partition=CADPartitionSpec(
            materials={parts[0].part_id: None, parts[1].part_id: second},
            shared_face_ids=list(interfaces),
        ),
        loads=[
            LoadSpec(
                type=LoadType.PRESSURE,
                region="x_max",
                magnitude=_PARTITION_TRACTION,
                direction=(1.0, 0.0, 0.0),
            )
        ],
        bcs=[
            BCSpec(type=BCType.SYMMETRY, region=f"{axis}_min", dofs=[f"u{axis}"], values=[0.0])
            for axis in ("x", "y", "z")
        ],
        mesh=MeshSpec(element_type=ElementType.C3D4, seed_size=seed_size),
        analysis=AnalysisSpec(type=AnalysisType.STATIC),
        metadata=candidate.to_model_metadata(),
    )
    case = model.to_simulation_case(provenance_confidence=1.0)
    regions: dict[str, RegionSpec] = {}
    for region, axis, location in (
        ("x_min", 0, 0.0),
        ("x_max", 0, sum(_PARTITION_LENGTHS)),
        ("y_min", 1, 0.0),
        ("z_min", 2, 0.0),
    ):
        face_ids = sorted(
            face.stable_id
            for face in candidate.topology_entities
            if face.dimension == 2
            and face.stable_id not in interfaces
            and abs(face.bbox_min[axis] - location) < 1.0e-6
            and abs(face.bbox_max[axis] - location) < 1.0e-6
        )
        if len(face_ids) != (1 if axis == 0 else 2):
            raise ValueError(f"材料分区的外部区域 {region} 缺少完整的 CAD 面。")
        regions[region] = RegionSpec(
            name=region,
            kind="topology",
            stable_id=face_ids[0] if len(face_ids) == 1 else region,
            topology_ids=face_ids,
            part_ids=sorted(part.part_id for part in parts if set(face_ids) & set(part.face_ids)),
            provenance=Provenance(
                source="file", reference="material_partition.brep", confidence=1.0
            ),
        )
    return case.model_copy(update={"regions": regions})


def _evaluate_material_partition(
    result: dict[str, Any], case: SimulationCase, mesh: MeshResult, backend: str
) -> dict[str, Any]:
    """按各段轴向应变和共节点位移解析解核对每步结果。"""

    first_step = case.to_step_model_params(case.load_steps[0].step_id)
    boundary = prepare_cad_static(first_step)
    assembly = boundary.assembly
    if assembly is None or result.get("cad_mesh_sha256") != boundary.mesh_sha256:
        raise ValueError("结果缺少与材料分区案例一致的网格指纹。")
    _check_partition_result_elements(
        result, boundary.element_type, boundary.elements, assembly.element_ids_by_part
    )
    point_count = 4 if boundary.element_type is ElementType.C3D10 else 1
    coordinates = {str(node): point for node, point in boundary.nodes.items()}
    if result["nodes"].keys() != coordinates.keys() or not all(
        native_node_matches(point, tuple(result["nodes"][node]))
        for node, point in coordinates.items()
    ):
        raise ValueError("结果节点标签或坐标与材料分区网格不一致。")
    interface = {
        str(node)
        for triangles in assembly.interfaces.values()
        for face in triangles
        for node in face
    }
    end_x = sum(_PARTITION_LENGTHS)
    end = {node for node, point in coordinates.items() if abs(point[0] - end_x) < 1.0e-7}
    if not end or not interface:
        raise ValueError("材料分区网格缺少端面或界面节点。")
    part_nodes = {
        part: {str(node) for label in labels for node in boundary.elements[label]} - interface
        for part, labels in assembly.element_ids_by_part.items()
    }
    area = _PARTITION_SIDE**2
    area_checks = _area_checks(case, mesh, {"x_max": area}, 1.0e-8)
    first, second = (material.E for material in _PARTITION_MATERIALS)
    length, right = _PARTITION_LENGTHS
    full_end = _PARTITION_TRACTION * (length / first + right / second)
    full_force = _PARTITION_TRACTION * area
    limits = {"displacement_mm": 2.0e-8, "stress_mpa": 2.0e-3, "energy_n_mm": 2.0e-6}
    steps: dict[str, dict[str, Any]] = {}
    for step, frame, input_force in _step_samples(result, case, backend):
        scale = step.load_scale
        force = full_force * scale
        expected_stress = _PARTITION_TRACTION * scale
        displacement = frame["displacement"]["values"]
        if displacement.keys() != coordinates.keys() or frame["displacement"].get("unit") != "mm":
            raise ValueError(f"分析步 {step.step_id} 的位移覆盖或单位不一致。")
        errors = [
            math.dist(
                displacement[node],
                (
                    expected_stress * (min(x, length) / first + max(x - length, 0.0) / second),
                    0.0,
                    0.0,
                ),
            )
            for node, (x, _, _) in coordinates.items()
        ]
        if not all(map(math.isfinite, errors)):
            raise ValueError(f"分析步 {step.step_id} 包含非有限位移。")
        max_u_error = max(errors)
        stress = frame["stress"]
        native_stress = _native_stress(frame)
        point_samples = _partition_stress_samples(
            native_stress,
            assembly.element_ids_by_part,
            part_nodes,
            expected_stress,
            point_count=point_count,
        )
        samples = (
            _partition_stress_samples(
                stress, assembly.element_ids_by_part, part_nodes, expected_stress
            )
            if stress["location"] == "node"
            else point_samples
        )
        energy = global_internal_energy(frame)
        expected_energy = 0.5 * force * (full_end * scale)
        reaction = evaluate_reaction_balance(
            {**result, "fields": frame},
            case.to_step_model_params(step.step_id),
            tolerance=_EQUILIBRIUM_TOLERANCE,
        )
        checks = {
            "displacement": max_u_error <= limits["displacement_mm"],
            "stress_by_part": all(
                row["max_stress_error_mpa"] <= limits["stress_mpa"]
                for row in (*samples.values(), *point_samples.values())
            ),
            "energy": energy is not None and abs(energy - expected_energy) <= limits["energy_n_mm"],
            "input_force": math.dist(input_force, (force, 0.0, 0.0)) <= 1.0e-6,
            "reaction_balance": reaction.status == "passed",
        }
        steps[step.step_id] = {
            "checks": checks,
            "reference_end_ux_mm": full_end * scale,
            "end_ux_mm": math.fsum(displacement[node][0] for node in end) / len(end),
            "reference_interface_ux_mm": expected_stress * length / first,
            "interface_ux_mm": math.fsum(displacement[node][0] for node in interface)
            / len(interface),
            "max_displacement_error_mm": max_u_error,
            "stress_location": stress["location"],
            "stress_by_part": samples,
            "integration_point_stress_by_part": point_samples,
            "reference_internal_energy_n_mm": expected_energy,
            "internal_energy_n_mm": energy,
            "reaction_balance": reaction.model_dump(mode="json"),
        }
    passed = all(row["passed"] for row in area_checks.values()) and all(
        all(row["checks"].values()) for row in steps.values()
    )
    return {
        "status": "passed" if passed else "failed",
        "limits": limits,
        "areas": area_checks,
        "interface_node_count": len(interface),
        "steps": steps,
    }


def _check_partition_result_elements(
    result: dict[str, Any],
    element_type: ElementType,
    mesh_elements: dict[int, Tetrahedron],
    parts: dict[str, list[int]],
) -> None:
    frd = [Path(file) for file in result["output_files"] if Path(file).suffix.lower() == ".frd"]
    if frd:
        if len(frd) != 1:
            raise ValueError("材料分区需要唯一的 CalculiX FRD 文件。")
        elements, material_ids = read_frd_tetrahedra(frd[0], element_type)
        expected_ids = {
            label: index
            for index, part in enumerate(sorted(parts), start=1)
            for label in parts[part]
        }
        if material_ids != expected_ids:
            raise ValueError("FRD 的单元材料编号与 INP 分区定义不一致。")
    else:
        # Abaqus 从 ODB 实例读取求解节点和单元，不引用 INP 中的副本。
        elements = {
            int(label): tuple(map(int, nodes)) for label, nodes in result["elements"].items()
        }
    if elements != mesh_elements:
        raise ValueError("原生结果的单元标签或节点连接与材料分区网格不一致。")


def _partition_stress_samples(
    stress: dict[str, Any],
    part_elements: dict[str, list[int]],
    part_nodes: dict[str, set[str]],
    expected: float,
    *,
    point_count: int = 1,
) -> dict[str, dict[str, float | int]]:
    if stress.get("unit") != "MPa":
        raise ValueError("材料分区参考解要求 MPa 应力场。")
    target = (expected, 0.0, 0.0, 0.0, 0.0, 0.0)
    values = stress["values"]
    samples: dict[str, dict[str, float | int]] = {}
    for part, labels in part_elements.items():
        if stress.get("location") == "node":
            # 节点外推不区分共享面两侧，分区比较只取本体独有节点。
            keys = part_nodes[part]
        elif stress.get("location") == "integration_point":
            keys = {f"{label}@ip{index}" for label in labels for index in range(1, point_count + 1)}
        else:
            raise ValueError("材料分区应力场需要节点值或原生积分点值。")
        if not keys or not keys.issubset(values):
            raise ValueError(f"实体 {part} 的应力样本缺失。")
        errors = [math.dist(values[key], target) for key in keys]
        if not all(map(math.isfinite, errors)):
            raise ValueError(f"实体 {part} 的应力包含非有限值。")
        samples[part] = {"sample_count": len(keys), "max_stress_error_mpa": max(errors)}
    return samples


def _has_generated_through_hole(candidate: GeometryCandidate) -> bool:
    """确认生成案例中的贯穿圆孔面仍作为独立 CAD 面存在。"""

    bbox_min = candidate.bbox_min
    bbox_max = candidate.bbox_max
    expected_area = 2.0 * math.pi * _HOLE_RADIUS * _SOLID_BOUNDS[2]
    tolerance = 1.0e-5
    for entity in candidate.topology_entities:
        if entity.dimension != 2:
            continue
        entity_min = entity.bbox_min
        entity_max = entity.bbox_max
        spans_height = (
            abs(entity_min[2] - bbox_min[2]) <= tolerance
            and abs(entity_max[2] - bbox_max[2]) <= tolerance
        )
        interior_xy = (
            entity_min[0] > bbox_min[0] + 1.0
            and entity_max[0] < bbox_max[0] - 1.0
            and entity_min[1] > bbox_min[1] + 1.0
            and entity_max[1] < bbox_max[1] - 1.0
        )
        if (
            spans_height
            and interior_xy
            and math.isclose(entity.measure, expected_area, rel_tol=1.0e-6, abs_tol=1.0e-4)
        ):
            expected_half_width = _HOLE_RADIUS
            center_x, center_y = _HOLE_CENTER
            if (
                abs((entity_min[0] + entity_max[0]) / 2.0 - center_x) > tolerance
                or abs((entity_min[1] + entity_max[1]) / 2.0 - center_y) > tolerance
                or abs((entity_max[0] - entity_min[0]) / 2.0 - expected_half_width) > tolerance
                or abs((entity_max[1] - entity_min[1]) / 2.0 - expected_half_width) > tolerance
            ):
                continue
            return True
    return False


def _write_fixture_geometry(path: Path, fixture: str) -> None:
    """写入验证几何，供 CAD 内核从源文件重新读取。"""

    gmsh.initialize(interruptible=False)
    try:
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.model.add(f"mechagent_{fixture}")
        occ = gmsh.model.occ
        if fixture == "material_partition":
            left, right = _PARTITION_LENGTHS
            first = occ.addBox(0.0, 0.0, 0.0, left, _PARTITION_SIDE, _PARTITION_SIDE)
            second = occ.addBox(left, 0.0, 0.0, right, _PARTITION_SIDE, _PARTITION_SIDE)
            occ.fragment([(3, first)], [(3, second)])
        elif fixture == "pressure_sector":
            outer = occ.addCylinder(
                0.0,
                0.0,
                0.0,
                0.0,
                0.0,
                _SECTOR_HEIGHT,
                _SECTOR_OUTER_RADIUS,
                angle=_SECTOR_ANGLE,
            )
            bore = occ.addCylinder(0.0, 0.0, 0.0, 0.0, 0.0, _SECTOR_HEIGHT, _SECTOR_INNER_RADIUS)
            occ.cut([(3, outer)], [(3, bore)], removeObject=True, removeTool=True)
        else:
            box = occ.addBox(0.0, 0.0, 0.0, *_SOLID_BOUNDS)
            if fixture == "hole_box":
                hole = occ.addCylinder(
                    _HOLE_CENTER[0], _HOLE_CENTER[1], 0.0, 0.0, 0.0, _SOLID_BOUNDS[2], _HOLE_RADIUS
                )
                occ.cut([(3, box)], [(3, hole)], removeObject=True, removeTool=True)
        occ.synchronize()
        gmsh.write(str(path))
    finally:
        gmsh.finalize()


def _print_summary(manifest: dict[str, object], manifest_path: Path) -> None:
    """输出可供终端和 CI 读取的短摘要；完整清单保存在 manifest_path。"""

    summary: dict[str, object] = {
        "status": manifest.get("status"),
        "manifest": str(manifest_path),
    }
    checks = manifest.get("checks")
    if isinstance(checks, dict):
        summary["checks"] = checks
    if manifest.get("error"):
        summary["error"] = manifest["error"]
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    raise SystemExit(main())
