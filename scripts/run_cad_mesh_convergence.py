"""运行 CAD 网格位移基准，或复核归档网格的共同点场量与原生应力。"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for source in (
    ROOT / "packages" / "mechagent-core" / "src",
    ROOT / "packages" / "mechagent" / "src",
):
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))

from mechagent.cad_archive import CADResultArchive, read_cad_result_archive  # noqa: E402
from mechagent.config import MechAgentConfig  # noqa: E402
from mechagent.core import (  # noqa: E402
    CADMeshConvergenceRun,
    evaluate_cad_mesh_convergence,
    local_size_field_digest,
    region_contract_digest,
)
from mechagent.core.adapters.calculix import CalculiXAdapter  # noqa: E402
from mechagent.core.adapters.gmsh_cad_mesh import GmshCADInpMesher  # noqa: E402
from mechagent.core.cad import GeometryCandidate  # noqa: E402
from mechagent.core.cad_convergence import evaluate_cad_sampled_convergence  # noqa: E402
from mechagent.core.cad_stress import (  # noqa: E402
    NATIVE_STRESS_COORDINATE_TOLERANCE_MM,
    evaluate_cylinder_native_stress,
)
from mechagent.core.compare import SampledElementTolerance  # noqa: E402
from mechagent.core.exceptions import SolverError  # noqa: E402
from mechagent.core.field_sampling import CommonPointPlan, mean_nodal_ux  # noqa: E402
from mechagent.core.mesher import MeshConfig  # noqa: E402
from mechagent.core.models import ElementType, SimulationCase  # noqa: E402
from mechagent.core.results import compute_cad_continuum_digest  # noqa: E402
from mechagent.core.solver import SolverConfig  # noqa: E402
from mechagent.evidence import (  # noqa: E402
    atomic_json,
    prepare_run_directory,
    sha256,
    write_manifest,
)
from mechagent.orchestrator.agents.geometry import GeometryAgent  # noqa: E402
from run_cad_topology_case import (  # noqa: E402
    _SECTOR_BORE_BAND_OUTER_RADIUS,
    _SECTOR_INNER_RADIUS,
    _SECTOR_OUTER_RADIUS,
    _SECTOR_PRESSURE,
    _SOLID_BOUNDS,
    _benchmark_load_steps,
    _parse_local_size_fields,
    _pressure_sector_case,
    _with_mesh_spec,
    _write_fixture_geometry,
)

_DEFAULT_SEEDS = {
    "box": (20.0, 10.0, 5.0),
    "hole-box": (12.0, 8.0, 5.0),
}


class CADMeshRunError(RuntimeError):
    """保留 CAD 收敛执行中已经完成的运行记录。"""

    def __init__(self, message: str, runs: list[CADMeshConvergenceRun], failed_seed: float) -> None:
        super().__init__(message)
        self.runs = runs
        self.failed_seed = failed_seed


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments[:1] == ["sampled"]:
        return _sampled_main(arguments[1:])
    if arguments[:1] == ["native-stress"]:
        return _native_stress_main(arguments[1:])
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="离线评价：sampled --help；native-stress --help。",
    )
    parser.add_argument("--cad", type=Path, help="输入 STEP/IGES/BREP 文件。")
    parser.add_argument("--generate-box", action="store_true")
    parser.add_argument("--generate-hole-box", action="store_true")
    parser.add_argument("--case-id")
    parser.add_argument("--calculix", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--completion", default="材料钢，左端固定，右端承受10MPa轴向拉伸")
    parser.add_argument("--seed-size", action="append", type=float)
    parser.add_argument("--stabilization-tolerance", type=float, default=0.01)
    parser.add_argument("--reference", type=float)
    parser.add_argument("--reference-tolerance", type=float)
    parser.add_argument("--quality-threshold", type=float, default=0.3)
    parser.add_argument(
        "--local-size-field",
        action="append",
        metavar="REGION:SIZE_MM:DISTANCE_MM",
        help="CAD 区域局部尺寸场，可重复指定。",
    )
    parser.add_argument("--timeout", type=int, default=3600)
    args = parser.parse_args(arguments)

    generator_count = int(args.generate_box) + int(args.generate_hole_box)
    if args.cad is None and generator_count != 1:
        parser.error("必须指定 --cad、--generate-box 或 --generate-hole-box 之一。")
    if args.cad is not None and generator_count:
        parser.error("--cad 不能与生成选项同时指定。")
    if args.reference is not None and args.reference_tolerance is None:
        parser.error("--reference 必须同时指定 --reference-tolerance。")
    if args.reference_tolerance is not None and args.reference is None:
        parser.error("--reference-tolerance 必须同时指定 --reference。")
    if args.output_dir.exists():
        parser.error(f"输出目录已存在，拒绝覆盖: {args.output_dir}")
    if not math.isfinite(args.stabilization_tolerance) or args.stabilization_tolerance <= 0:
        parser.error("--stabilization-tolerance 必须为有限正数。")
    if not 0 <= args.quality_threshold <= 1:
        parser.error("--quality-threshold 必须在 [0, 1] 内。")
    if args.reference is not None and not math.isfinite(args.reference):
        parser.error("--reference 必须为有限数值。")
    if args.reference_tolerance is not None and (
        not math.isfinite(args.reference_tolerance) or args.reference_tolerance < 0
    ):
        parser.error("--reference-tolerance 必须为有限非负数。")

    geometry_kind = "imported" if args.cad else ("hole-box" if args.generate_hole_box else "box")
    args.case_id = args.case_id or f"CAD-{geometry_kind.upper()}"
    seeds = tuple(args.seed_size or _DEFAULT_SEEDS["hole-box" if args.generate_hole_box else "box"])
    if len(seeds) < 2 or any(not math.isfinite(seed) or seed <= 0 for seed in seeds):
        parser.error("至少需要两个有限正数 --seed-size。")
    if any(left <= right for left, right in zip(seeds, seeds[1:], strict=False)):
        parser.error("--seed-size 必须按从粗到细严格递减。")
    args.output_dir.mkdir(parents=True)

    source: Path | None = None
    try:
        source = _source_path(args.cad, args.output_dir, args.generate_box, args.generate_hole_box)
        analysis, params, contract_digest, local_digest = _prepare_case(args, source)
        runs = _run_sizes(
            args,
            params=params,
            contract_digest=contract_digest,
            local_digest=local_digest,
            source=source,
            seeds=seeds,
        )
        report = evaluate_cad_mesh_convergence(
            case_id=args.case_id,
            quantity="end_face_mean_ux",
            unit="mm",
            solver="calculix",
            source_sha256=sha256(source),
            topology_digest=analysis.candidate.topology_digest,
            region_contract_digest=contract_digest,
            runs=runs,
            stabilization_tolerance=args.stabilization_tolerance,
            quality_threshold=args.quality_threshold,
            local_size_field_digest=local_digest,
            reference=args.reference,
            reference_tolerance=args.reference_tolerance,
        )
        details = {
            **report.model_dump(mode="json"),
            "geometry_kind": geometry_kind,
            "source": source.name,
            "solid_bounds_mm": list(_SOLID_BOUNDS) if geometry_kind == "box" else None,
        }
        _write_json(args.output_dir / "convergence.json", details)
        write_manifest(
            args.output_dir,
            status=report.status,
            details=details,
            tool_commands={"calculix": args.calculix},
        )
        _print_summary(details, args.output_dir / "manifest.json")
        return 0 if report.status == "passed" else 1
    except Exception as exc:  # noqa: BLE001 - 保留完整失败证据
        details = {
            "schema_version": 1,
            "status": "failed",
            "case_id": args.case_id,
            "geometry_kind": geometry_kind,
            "error": str(exc),
        }
        if source is not None:
            details["source"] = source.name
        if isinstance(exc, CADMeshRunError):
            details["completed_runs"] = [item.model_dump(mode="json") for item in exc.runs]
            details["failed_seed_size"] = exc.failed_seed
        _write_json(args.output_dir / "convergence.json", details)
        write_manifest(
            args.output_dir,
            status="failed",
            details=details,
            tool_commands={"calculix": args.calculix},
        )
        _print_summary(details, args.output_dir / "manifest.json")
        return 1


def _archive_series_parser(command: str, description: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=f"{Path(sys.argv[0]).name} {command}", description=description
    )
    parser.add_argument("--backend", choices=("calculix", "abaqus"), required=True)
    parser.add_argument(
        "--run-manifest",
        type=Path,
        action="append",
        required=True,
        help="CAD 算例清单，从粗到细依次指定。",
    )
    parser.add_argument("--quality-threshold", type=float, default=0.3)
    parser.add_argument("--output-dir", type=Path, required=True)
    return parser


def _prepare_archive_series(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if len(args.run_manifest) < 2:
        parser.error("至少需要两个 --run-manifest。")
    if not 0.0 < args.quality_threshold <= 1.0:
        parser.error("--quality-threshold 必须在 (0, 1] 内。")
    try:
        prepare_run_directory(args.output_dir)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


def _sampled_main(argv: list[str]) -> int:
    parser = _archive_series_parser("sampled", "比较同一求解器相邻四面体网格上的共同点单元场。")
    parser.add_argument("--points", type=Path, required=True, help="所有网格共用的点集 JSON。")
    parser.add_argument("--element-tolerances", type=Path, required=True)
    args = parser.parse_args(argv)
    _prepare_archive_series(parser, args)

    levels: list[dict[str, Any]] = []
    details: dict[str, Any] = {
        "kind": "cad_sampled_mesh_stability",
        "backend": args.backend,
        "quality_threshold": args.quality_threshold,
        "input_levels": levels,
    }
    try:
        sampling = CommonPointPlan.model_validate_json(args.points.read_bytes())
        tolerance = SampledElementTolerance.model_validate_json(
            args.element_tolerances.read_bytes()
        )
        atomic_json(args.output_dir / "points.json", sampling.model_dump(mode="json"))
        atomic_json(args.output_dir / "element-tolerances.json", tolerance.model_dump(mode="json"))
        report = evaluate_cad_sampled_convergence(
            backend=args.backend,
            results=_sampled_levels(args, levels),
            sampling=sampling,
            tolerance=tolerance,
        )
        atomic_json(args.output_dir / "convergence.json", report.model_dump(mode="json"))
        details.update(status=report.status, reason=report.reason, report="convergence.json")
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
        details.update(status="failed", error=str(exc))
    manifest = write_manifest(args.output_dir, status=details["status"], details=details)
    _print_summary(details, manifest)
    return 0 if details["status"] == "passed" else 1


def _sampled_levels(
    args: argparse.Namespace, levels: list[dict[str, Any]]
) -> Iterator[dict[str, Any]]:
    for archive in _archive_levels(args, levels):
        yield archive.result


def _archive_levels(
    args: argparse.Namespace, levels: list[dict[str, Any]]
) -> Iterator[CADResultArchive]:
    # 每次只读取下一档；只有共同点比较需要同时持有相邻两个网格的结果。
    for path in args.run_manifest:
        try:
            archive = read_cad_result_archive(path, args.backend, args.quality_threshold)
            record = archive.summary
            if levels and record["solver_version"] != levels[0]["solver_version"]:
                raise ValueError("各档必须使用同一求解器版本。")
        except (OSError, ValueError, KeyError, TypeError, SolverError, OverflowError) as exc:
            raise ValueError(f"无法读取第 {len(levels) + 1} 档清单 {path}: {exc}") from exc
        levels.append(record)
        yield archive
        del archive


def _native_stress_main(argv: list[str]) -> int:
    parser = _archive_series_parser(
        "native-stress", "在厚壁圆筒各档网格的全部原生积分点上复核 Lamé 应力。"
    )
    parser.add_argument(
        "--bore-band-outer-radius-mm", type=float, default=_SECTOR_BORE_BAND_OUTER_RADIUS
    )
    args = parser.parse_args(argv)
    radius = args.bore_band_outer_radius_mm
    if not _SECTOR_INNER_RADIUS < radius < _SECTOR_OUTER_RADIUS:
        parser.error("内壁带外缘必须在厚壁圆筒内外半径之间。")
    _prepare_archive_series(parser, args)

    levels: list[dict[str, Any]] = []
    report: dict[str, Any] = {
        "schema_version": 1,
        "kind": "cad_native_pressure_stress_reference",
        "reference": {
            "model": "lame_plane_strain",
            "inner_radius_mm": _SECTOR_INNER_RADIUS,
            "outer_radius_mm": _SECTOR_OUTER_RADIUS,
            "full_load_pressure_mpa": _SECTOR_PRESSURE,
        },
        "backend": args.backend,
        "quality_threshold": args.quality_threshold,
        "coordinate_tolerance_mm": NATIVE_STRESS_COORDINATE_TOLERANCE_MM,
        "bore_band_outer_radius_mm": radius,
        "levels": levels,
    }
    try:
        seen: set[str] = set()
        for archive in _archive_levels(args, levels):
            summary = archive.summary
            _require_pressure_sector_contract(archive.case)
            if summary["mesh_sha256"] in seen or (
                len(levels) > 1
                and (
                    summary["cad_continuum_digest"] != levels[0]["cad_continuum_digest"]
                    or summary["element_count"] <= levels[-2]["element_count"]
                )
            ):
                raise ValueError("各档使用同一连续模型和单元族，网格摘要不同且单元数递增。")
            seen.add(summary["mesh_sha256"])
            frames = evaluate_cylinder_native_stress(
                archive.case,
                archive.mesh,
                archive.result,
                inner_radius_mm=_SECTOR_INNER_RADIUS,
                outer_radius_mm=_SECTOR_OUTER_RADIUS,
                bore_band_outer_radius_mm=radius,
                pressure_mpa=_SECTOR_PRESSURE,
            )
            summary["frames"] = [frame.model_dump(mode="json") for frame in frames]
            del archive
        statuses = {frame["status"] for level in levels for frame in level["frames"]}
        if "failed" in statuses:
            report.update(status="failed", reason="native_stress_rms_exceeds_limit")
        elif "unverified" in statuses:
            report.update(status="unverified", reason="native_stress_coverage_incomplete")
        else:
            report.update(status="passed")
    except (OSError, ValueError, KeyError, TypeError, SolverError, OverflowError) as exc:
        report.update(status="failed", reason="invalid_archive_series", error=str(exc))
    atomic_json(args.output_dir / "convergence.json", report)
    details = {key: value for key, value in report.items() if key != "levels"}
    details.update(report="convergence.json", level_count=len(levels))
    manifest = write_manifest(args.output_dir, status=report["status"], details=details)
    _print_summary(details, manifest)
    return 0 if report["status"] == "passed" else 1


def _require_pressure_sector_contract(case: SimulationCase) -> None:
    # 与求解基准共用几何绑定、材料、压力、约束与三步载荷契约，避免按案例名套用解析解。
    candidate = GeometryCandidate.model_validate(
        {
            **case.model.metadata["cad_geometry"],
            "geometry_type": case.model.geometry.type,
            "dimensions": case.model.geometry.dimensions,
        }
    )
    expected = _pressure_sector_case(candidate, case.model.mesh.seed_size)
    expected = _with_mesh_spec(expected, case.model.mesh)
    expected = expected.model_copy(update={"load_steps": _benchmark_load_steps(expected)})
    digest = compute_cad_continuum_digest(case)
    if digest is None or digest != compute_cad_continuum_digest(expected):
        raise ValueError("归档的物理输入和分析步不符合厚壁圆筒参考算例。")


def _source_path(
    cad: Path | None,
    output_dir: Path,
    generate_box: bool,
    generate_hole_box: bool,
) -> Path:
    if cad is not None:
        # 几何分析与每档网格共用归档副本，后续复算只需读取该目录。
        source = output_dir / f"geometry{cad.suffix.lower()}"
        shutil.copyfile(cad, source)
    else:
        source = output_dir / ("hole_box.step" if generate_hole_box else "box.step")
        _write_fixture_geometry(source, "box" if generate_box else "hole_box")
    if not source.is_file():
        raise FileNotFoundError(f"CAD 文件不存在: {source}")
    return source


def _prepare_case(args: argparse.Namespace, source: Path) -> tuple[Any, Any, str, str]:
    geometry = GeometryAgent(MechAgentConfig(), args.output_dir / "cad-work")
    analysis = geometry.analyze(source)
    if not analysis.success or analysis.candidate is None:
        raise RuntimeError(analysis.error_message or "CAD 几何分析失败。")
    params = geometry.to_model_params(source, args.completion, analysis=analysis)
    local_fields = _parse_local_size_fields(args.local_size_field or [])
    params = params.model_copy(
        update={
            "mesh": params.mesh.model_copy(
                update={"element_type": ElementType.C3D4, "local_size_fields": local_fields}
            )
        }
    )
    case = params.to_simulation_case(
        raw_request=args.completion,
        parser="cad-import",
        provenance_confidence=1.0,
    )
    params = params.model_copy(update={"case_id": args.case_id})
    case = case.model_copy(update={"case_id": args.case_id, "model": params})
    contract = {
        name: region.model_dump(mode="json") for name, region in sorted(case.regions.items())
    }
    local_contract = {item.region: item.model_dump(mode="json") for item in local_fields}
    return (
        analysis,
        params,
        region_contract_digest(contract),
        local_size_field_digest(local_contract),
    )


def _run_sizes(
    args: argparse.Namespace,
    *,
    params: Any,
    contract_digest: str,
    local_digest: str,
    source: Path,
    seeds: tuple[float, ...],
) -> list[CADMeshConvergenceRun]:
    runs: list[CADMeshConvergenceRun] = []
    source_hash = sha256(source)
    for index, seed in enumerate(seeds, start=1):
        run_dir = args.output_dir / f"mesh_{index:02d}_{seed:g}"
        run_dir.mkdir()
        try:
            run_params = params.model_copy(
                update={"mesh": params.mesh.model_copy(update={"seed_size": seed})}
            )
            case = run_params.to_simulation_case(
                raw_request=args.completion,
                parser="cad-import",
                provenance_confidence=1.0,
            )
            mesh_params = case.attach_region_contract(run_params)
            mesh = GmshCADInpMesher(
                MeshConfig(
                    work_dir=run_dir / "mesh",
                    seed_size=seed,
                    min_quality=args.quality_threshold,
                )
            ).generate(mesh_params)
            if not mesh.success or mesh.mesh_file is None:
                raise RuntimeError(mesh.error_message or "CAD 直接网格失败。")
            solve_case = case.model_copy(
                update={
                    "case_id": args.case_id,
                    "model": run_params.model_copy(update={"mesh_file": mesh.mesh_file}),
                }
            )
            result = CalculiXAdapter(
                SolverConfig(
                    solver_path=args.calculix,
                    work_dir=run_dir / "solver",
                    timeout=args.timeout,
                )
            ).run_case(solve_case)
            if not result.get("success"):
                raise RuntimeError(str(result.get("error") or result.get("error_message")))
            _write_json(run_dir / "result.json", result)
            value = _end_face_mean_ux(result, mesh.metadata)
            mesh_hash = sha256(mesh.mesh_file)
            run_topology_digest = mesh.metadata.get("topology_digest")
            if not isinstance(run_topology_digest, str) or not run_topology_digest:
                raise ValueError("CAD 网格结果缺少 topology_digest。")
            region_node_sets = mesh.metadata.get("region_node_sets")
            if not isinstance(region_node_sets, dict) or not region_node_sets:
                raise ValueError("CAD 网格结果缺少 region_node_sets。")
            _write_json(
                run_dir / "run.json",
                {
                    "seed_size": seed,
                    "value": value,
                    "mesh": {
                        "file": str(mesh.mesh_file),
                        "sha256": mesh_hash,
                        "quality": mesh.quality,
                        "metadata": mesh.metadata,
                    },
                    "solver_success": result.get("success"),
                },
            )
            runs.append(
                CADMeshConvergenceRun(
                    seed_size=seed,
                    value=value,
                    node_count=int(mesh.metadata.get("node_count", 0)),
                    element_count=int(mesh.metadata.get("element_count", 0)),
                    quality_metric=mesh.metadata["quality_metric"],
                    min_quality=mesh.quality["min_sicn"],
                    quality_threshold=args.quality_threshold,
                    mesh_sha256=mesh_hash,
                    source_sha256=source_hash,
                    topology_digest=run_topology_digest,
                    region_contract_digest=contract_digest,
                    local_size_field_digest=local_digest,
                    region_node_counts={
                        name: len(values)
                        for name, values in region_node_sets.items()
                        if isinstance(values, list)
                    },
                    solver_success=bool(result.get("success")),
                )
            )
        except Exception as exc:  # noqa: BLE001 - 保留失败尺寸和已完成运行
            _write_json(run_dir / "failure.json", {"seed_size": seed, "error": str(exc)})
            raise CADMeshRunError(str(exc), runs, seed) from exc
    return runs


def _end_face_mean_ux(result: dict[str, Any], metadata: dict[str, Any]) -> float:
    fields = result.get("fields")
    displacement = fields.get("displacement") if isinstance(fields, dict) else None
    regions = metadata.get("region_node_sets")
    node_ids = regions.get("end_face") if isinstance(regions, dict) else None
    if not isinstance(node_ids, list):
        raise ValueError("CAD 收敛结果缺少 end_face 区域节点集合。")
    return mean_nodal_ux(displacement, node_ids)


def _write_json(path: Path, payload: object) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )


def _print_summary(details: dict[str, Any], manifest: Path) -> None:
    summary = {"status": details.get("status"), "manifest": str(manifest)}
    for key in ("reason", "error"):
        if details.get(key):
            summary[key] = details[key]
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    raise SystemExit(main())
