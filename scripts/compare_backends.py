"""比较原生场、工程摘要、共同点场量或 CAD 网格传递。"""

from __future__ import annotations

import argparse
import json
import math
import sys
from contextlib import nullcontext
from pathlib import Path
from typing import Any, cast, get_args

from pydantic import ValidationError

from mechagent.cad_archive import read_cad_result_archive
from mechagent.core.compare import (
    SAMPLED_FIELD_SOURCES,
    BackendComparison,
    BackendStepComparison,
    ComparisonFieldSource,
    ComparisonTolerance,
    FieldErrorTolerance,
    SampledElementTolerance,
    compare_backend_results,
    compare_backend_step_fields,
)
from mechagent.core.exceptions import SolverError
from mechagent.core.field_sampling import CommonPointPlan
from mechagent.core.mesh_transfer import MeshTransferSample, compare_backend_mesh_fields
from mechagent.evidence import atomic_json, atomic_text, prepare_run_directory, write_manifest


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments[:1] == ["transfer"]:
        return _transfer_main(arguments[1:])
    parser = argparse.ArgumentParser(description=__doc__, epilog="整网格场传递：transfer --help")
    parser.add_argument("--left", type=Path, required=True)
    parser.add_argument("--right", type=Path, required=True)
    parser.add_argument("--left-backend", required=True)
    parser.add_argument("--right-backend", required=True)
    parser.add_argument("--relative", type=float, help="通用相对容差，默认 0.001。")
    parser.add_argument("--absolute", type=float, help="通用绝对容差，默认 1e-9。")
    parser.add_argument("--coordinate", type=float, help="通用坐标距离容差（mm），默认 1e-7。")
    parser.add_argument(
        "--field-source",
        choices=get_args(ComparisonFieldSource),
        default="requested_fields",
        help="选择请求场、原始场、映射场、工程摘要、原生积分点场或共同点场量。",
    )
    parser.add_argument(
        "--steps",
        action="store_true",
        help="按分析步和输出帧比较逐步结果；需要结果包含 step_results 或 mapped_step_fields。",
    )
    parser.add_argument("--points", type=Path, help="共同点场源使用的点集 JSON。")
    parser.add_argument(
        "--element-tolerances",
        type=Path,
        help="sampled_element_fields 使用的坐标和各场量容差 JSON。",
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(arguments)
    left = json.loads(args.left.read_text(encoding="utf-8"))
    right = json.loads(args.right.read_text(encoding="utf-8"))
    field_source = cast(ComparisonFieldSource, args.field_source)
    if (field_source in SAMPLED_FIELD_SOURCES) != (args.points is not None):
        parser.error("共同点场源必须指定 --points，其他场源不接受该参数。")
    if (field_source == "sampled_element_fields") != (args.element_tolerances is not None):
        parser.error("--element-tolerances 必须与 --field-source sampled_element_fields 一同使用。")
    sampling = None
    if args.points is not None:
        try:
            sampling = CommonPointPlan.model_validate_json(args.points.read_bytes())
        except (OSError, ValidationError) as exc:
            parser.error(f"无法读取采样点：{exc}")
    tolerance: ComparisonTolerance | SampledElementTolerance
    generic = {
        name: value
        for name in ("relative", "absolute", "coordinate")
        if (value := getattr(args, name)) is not None
    }
    if args.element_tolerances is not None and generic:
        parser.error("共同点单元场的容差全部由 --element-tolerances 指定。")
    try:
        tolerance = (
            SampledElementTolerance.model_validate_json(args.element_tolerances.read_bytes())
            if args.element_tolerances is not None
            else ComparisonTolerance.model_validate(generic)
        )
    except (OSError, ValidationError) as exc:
        parser.error(f"无法读取比较容差：{exc}")
    comparison: BackendComparison | BackendStepComparison
    if args.steps:
        comparison = compare_backend_step_fields(
            left,
            right,
            left_backend=args.left_backend,
            right_backend=args.right_backend,
            tolerance=tolerance,
            field_source=field_source,
            sampling=sampling,
        )
    else:
        comparison = compare_backend_results(
            left,
            right,
            left_backend=args.left_backend,
            right_backend=args.right_backend,
            tolerance=tolerance,
            field_source=field_source,
            sampling=sampling,
        )
    content = json.dumps(comparison.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        try:
            with args.output.open("x", encoding="utf-8") as stream:
                stream.write(content)
        except FileExistsError:
            parser.error(f"输出文件已存在：{args.output}")
    else:
        print(content, end="")
    return 0 if comparison.status == "passed" else 1


def _transfer_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog=f"{Path(sys.argv[0]).name} transfer",
        description="在每个目标节点和积分点对照来自源网格的场量。",
    )
    for side in ("source", "target"):
        parser.add_argument(f"--{side}-manifest", type=Path, required=True)
        parser.add_argument(f"--{side}-backend", choices=("calculix", "abaqus"), required=True)
    parser.add_argument("--displacement-tolerances", type=Path, required=True)
    parser.add_argument("--element-tolerances", type=Path, required=True)
    parser.add_argument(
        "--energy-tolerance",
        type=float,
        nargs=2,
        metavar=("ABS_N_MM", "REL"),
        help="逐分区校核源场在两套网格上的应变能积分，给出绝对容差（N·mm）和相对容差。",
    )
    parser.add_argument("--quality-threshold", type=float, default=0.3)
    parser.add_argument(
        "--summary-only", action="store_true", help="只保存汇总报告和清单，省略逐点文件。"
    )
    parser.add_argument(
        "--boundary-distance-mm",
        type=float,
        help="单列源域外节点的 CAD 表面位移对应，限制两离散位置的距离（mm）。",
    )
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    if not 0.0 < args.quality_threshold <= 1.0:
        parser.error("--quality-threshold 必须在 (0, 1] 内。")
    if args.boundary_distance_mm is not None and not 0.0 < args.boundary_distance_mm < math.inf:
        parser.error("--boundary-distance-mm 必须为有限正数。")
    energy = None
    if args.energy_tolerance is not None:
        try:
            absolute, relative = args.energy_tolerance
            energy = FieldErrorTolerance(absolute=absolute, relative=relative)
        except ValidationError:
            parser.error("--energy-tolerance 的绝对和相对容差必须是有限非负数。")
    try:
        prepare_run_directory(args.output_dir)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    details: dict[str, Any] = {
        "kind": "cad_mesh_field_transfer",
        "quality_threshold": args.quality_threshold,
        "boundary_distance_mm": args.boundary_distance_mm,
    }
    samples = 0
    try:
        u = ComparisonTolerance.model_validate_json(args.displacement_tolerances.read_bytes())
        displacement = FieldErrorTolerance(relative=u.relative, absolute=u.absolute)
        element = SampledElementTolerance.model_validate_json(args.element_tolerances.read_bytes())
        source = read_cad_result_archive(
            args.source_manifest, args.source_backend, args.quality_threshold
        )
        details["source"] = source.summary
        target = read_cad_result_archive(
            args.target_manifest, args.target_backend, args.quality_threshold
        )
        details["target"] = target.summary
        with (
            nullcontext(None)
            if args.summary_only
            else atomic_text(args.output_dir / "samples.jsonl")
        ) as stream:

            def emit(sample: MeshTransferSample) -> None:
                nonlocal samples
                assert stream is not None
                stream.write(
                    json.dumps(sample, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                )
                stream.write("\n")
                samples += 1

            report = compare_backend_mesh_fields(
                source.result,
                target.result,
                displacement_tolerance=displacement,
                element_tolerance=element,
                source_mesh=source.mesh,
                target_mesh=target.mesh,
                boundary_distance_mm=args.boundary_distance_mm,
                energy_tolerance=energy,
                emit=None if args.summary_only else emit,
            )
        atomic_json(args.output_dir / "transfer.json", report.model_dump(mode="json"))
        status = report.status
        details["report"] = "transfer.json"
        if not args.summary_only:
            details.update(samples="samples.jsonl", sample_count=samples)
    except (OSError, ValueError, TypeError, KeyError, SolverError, ArithmeticError) as exc:
        status = "failed"
        details["error"] = str(exc)
    manifest = write_manifest(args.output_dir, status=status, details=details)
    print(f"{status}: {manifest}")
    if "error" in details:
        print(details["error"], file=sys.stderr)
    return 0 if status == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
