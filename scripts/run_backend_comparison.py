"""在同一个 SimulationCase 上运行选定适配器并生成跨工具比较证据。"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for source in (
    ROOT / "packages" / "mechagent-core" / "src",
    ROOT / "packages" / "mechagent" / "src",
):
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))

from mechagent.core.adapters.abaqus import AbaqusAdapter  # noqa: E402
from mechagent.core.adapters.calculix import CalculiXAdapter  # noqa: E402
from mechagent.core.compare import (  # noqa: E402
    ComparisonTolerance,
    compare_backend_results,
    compare_backend_step_fields,
    derive_comparison_fields,
    evaluate_reaction_balance,
)
from mechagent.core.models import ModelParams, SimulationCase  # noqa: E402
from mechagent.core.results import compute_case_digest, compute_physical_case_digest  # noqa: E402
from mechagent.core.solver import SolverConfig  # noqa: E402
from mechagent.core.validation import (  # noqa: E402
    tc01_model_params,
    tc02_model_params,
    tc03_model_params,
    tc04_model_params,
    tc05_model_params,
)
from mechagent.evidence import (  # noqa: E402
    atomic_json,
    prepare_run_directory,
    runtime_provenance,
    stable_artifact_records,
)
from mechagent.redaction import redact_sensitive_text  # noqa: E402

__all__ = ["ComparisonTolerance"]

_CASE_BUILDERS: dict[str, Callable[[], ModelParams]] = {
    "TC-01": tc01_model_params,
    "TC-02": tc02_model_params,
    "TC-03": tc03_model_params,
    "TC-04": tc04_model_params,
    "TC-05": tc05_model_params,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--case-id",
        action="append",
        choices=sorted(_CASE_BUILDERS),
        default=None,
        help="标准案例编号，可重复指定；默认 TC-01。",
    )
    parser.add_argument("--calculix", required=True, help="CalculiX 可执行文件路径或命令名。")
    parser.add_argument("--abaqus", required=True, help="Abaqus launcher 路径或命令名。")
    parser.add_argument(
        "--output-dir", type=Path, default=Path("mechagent_output/backend-comparison")
    )
    parser.add_argument("--timeout", type=int, default=3600)
    parser.add_argument(
        "--relative",
        type=float,
        default=3.0e-2,
        help="跨后端比较的相对误差阈值；默认 3%%，适用于当前标准案例的离散差异。",
    )
    parser.add_argument(
        "--absolute",
        type=float,
        default=5.0e-3,
        help="跨后端比较的绝对误差阈值；默认 0.005，适用于当前结果单位。",
    )
    parser.add_argument(
        "--mapped-relative",
        type=float,
        default=1.0e-1,
        help="统一单元质心场的相对误差阈值；默认 10%%，覆盖节点到质心投影误差。",
    )
    args = parser.parse_args(argv)
    if (
        not math.isfinite(args.relative)
        or not math.isfinite(args.absolute)
        or args.relative < 0.0
        or args.absolute < 0.0
        or not math.isfinite(args.mapped_relative)
        or args.mapped_relative < 0.0
    ):
        parser.error("误差阈值必须是非负数。")

    if args.timeout < 1:
        parser.error("求解超时必须为正整数秒。")
    try:
        prepare_run_directory(args.output_dir)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    case_ids = list(dict.fromkeys(args.case_id or ["TC-01"]))
    rows: list[dict[str, object]] = []
    for case_id in case_ids:
        rows.append(
            _run_case(
                case_id,
                calculix=args.calculix,
                abaqus=args.abaqus,
                output_dir=args.output_dir,
                timeout=args.timeout,
                tolerance=ComparisonTolerance(relative=args.relative, absolute=args.absolute),
                mapped_tolerance=ComparisonTolerance(
                    relative=args.mapped_relative, absolute=args.absolute
                ),
            )
        )
    output = args.output_dir / "comparison.json"
    atomic_json(output, {"cases": rows})
    versions: dict[str, set[str]] = {"calculix": set(), "abaqus": set()}
    for row in rows:
        observed = row.get("solver_versions")
        if isinstance(observed, dict):
            for name in versions:
                value = observed.get(name)
                if isinstance(value, str):
                    versions[name].add(value)
    status = "passed" if all(row["status"] == "passed" for row in rows) else "failed"
    if any(len(values) > 1 for values in versions.values()):
        status = "failed"
    manifest = {
        "schema_version": 1,
        "status": status,
        "solver_versions": {name: sorted(values) for name, values in versions.items()},
        "case_ids": case_ids,
        "comparison": output.name,
        "tolerance": {
            "relative": args.relative,
            "absolute": args.absolute,
            "mapped_relative": args.mapped_relative,
            "mapped_absolute": args.absolute,
        },
        "provenance": runtime_provenance(
            tool_commands={"calculix": args.calculix, "abaqus": args.abaqus},
            tool_versions={
                name: next(iter(values)) for name, values in versions.items() if len(values) == 1
            },
        ),
    }
    manifest["artifacts"] = stable_artifact_records(args.output_dir)
    atomic_json(args.output_dir / "manifest.json", manifest)
    print(
        json.dumps(
            {"status": status, "output": str(output), "case_ids": case_ids}, ensure_ascii=False
        )
    )
    return 0 if status == "passed" else 1


def _run_case(
    case_id: str,
    *,
    calculix: str,
    abaqus: str,
    output_dir: Path,
    timeout: int,
    tolerance: ComparisonTolerance,
    mapped_tolerance: ComparisonTolerance,
) -> dict[str, object]:
    case = SimulationCase.from_model_params(
        _CASE_BUILDERS[case_id](),
        raw_request=f"validation case {case_id}",
        provenance_confidence=1.0,
    )
    case_payload = case.model_dump(mode="json")
    case_digest = compute_case_digest(case)
    physical_case_digest = compute_physical_case_digest(case)
    case_dir = output_dir / case_id
    left_dir = case_dir / "calculix"
    right_dir = case_dir / "abaqus"
    left_dir.mkdir(parents=True)
    right_dir.mkdir()
    atomic_json(case_dir / "case.json", case_payload)
    left: dict[str, object]
    right: dict[str, object]
    try:
        left = CalculiXAdapter(
            SolverConfig(solver_path=calculix, work_dir=left_dir, timeout=timeout)
        ).run_case(case)
    except Exception as exc:  # noqa: BLE001 - 命令行证据必须保留后端失败原因
        left = {"success": False, "error": redact_sensitive_text(str(exc))}
    try:
        right = AbaqusAdapter(
            SolverConfig(solver_path=abaqus, work_dir=right_dir, timeout=timeout)
        ).run_case(case)
    except Exception as exc:  # noqa: BLE001 - 命令行证据必须保留后端失败原因
        right = {"success": False, "error": redact_sensitive_text(str(exc))}
    if not bool(left.get("success")) or not bool(right.get("success")):
        comparison: dict[str, object] = {
            "status": "failed",
            "error": "至少一个后端执行失败。",
            "left_error": left.get("error") or left.get("error_message"),
            "right_error": right.get("error") or right.get("error_message"),
        }
    else:
        requested_comparison = compare_backend_results(
            left,
            right,
            left_backend="calculix",
            right_backend="abaqus",
            tolerance=tolerance,
        )
        raw_comparison = compare_backend_results(
            left,
            right,
            left_backend="calculix",
            right_backend="abaqus",
            tolerance=tolerance,
            field_source="fields",
        )
        left_equilibrium = evaluate_reaction_balance(left, case.model, tolerance=tolerance)
        right_equilibrium = evaluate_reaction_balance(right, case.model, tolerance=tolerance)
        left["comparison_fields"] = derive_comparison_fields(
            left,
            elastic_modulus=case.model.material.E,
            poisson_ratio=case.model.material.nu,
        )
        right["comparison_fields"] = derive_comparison_fields(
            right,
            elastic_modulus=case.model.material.E,
            poisson_ratio=case.model.material.nu,
        )
        semantic_comparison = compare_backend_results(
            left,
            right,
            left_backend="calculix",
            right_backend="abaqus",
            tolerance=tolerance,
            field_source="comparison_fields",
        )
        mapped_comparison = compare_backend_results(
            left,
            right,
            left_backend="calculix",
            right_backend="abaqus",
            tolerance=mapped_tolerance,
            field_source="mapped_fields",
        )
        requested_step_comparison = None
        if "step_results" in left or "step_results" in right:
            requested_step_comparison = compare_backend_step_fields(
                left,
                right,
                left_backend="calculix",
                right_backend="abaqus",
                tolerance=tolerance,
                field_source="requested_fields",
            )
        mapped_step_comparison = None
        if "mapped_step_fields" in left or "mapped_step_fields" in right:
            mapped_step_comparison = compare_backend_step_fields(
                left,
                right,
                left_backend="calculix",
                right_backend="abaqus",
                tolerance=mapped_tolerance,
                field_source="mapped_fields",
            )
        comparison = {
            "status": _combined_status(
                requested_comparison.status,
                semantic_comparison.status,
                mapped_comparison.status,
                left_equilibrium.status,
                right_equilibrium.status,
                *(
                    [requested_step_comparison.status]
                    if requested_step_comparison is not None
                    else []
                ),
                *([mapped_step_comparison.status] if mapped_step_comparison is not None else []),
            ),
            "requested_fields": requested_comparison.model_dump(mode="json"),
            "raw_fields": raw_comparison.model_dump(mode="json"),
            "mapped_fields": mapped_comparison.model_dump(mode="json"),
            "comparison_fields": semantic_comparison.model_dump(mode="json"),
            "requested_step_fields": (
                requested_step_comparison.model_dump(mode="json")
                if requested_step_comparison is not None
                else None
            ),
            "mapped_step_fields": (
                mapped_step_comparison.model_dump(mode="json")
                if mapped_step_comparison is not None
                else None
            ),
            "equilibrium": {
                "status": _combined_status(left_equilibrium.status, right_equilibrium.status),
                "calculix": left_equilibrium.model_dump(mode="json"),
                "abaqus": right_equilibrium.model_dump(mode="json"),
            },
        }
    atomic_json(left_dir / "result.json", left)
    atomic_json(right_dir / "result.json", right)
    return {
        "case_id": case_id,
        "solver_versions": {
            "calculix": left.get("solver_version"),
            "abaqus": right.get("solver_version"),
        },
        "case_digest": case_digest,
        "physical_case_digest": physical_case_digest,
        "case": case_payload,
        "calculix_result": _portable_path(output_dir, left_dir / "result.json"),
        "abaqus_result": _portable_path(output_dir, right_dir / "result.json"),
        "comparison": comparison,
        "status": comparison["status"],
    }


def _combined_status(*statuses: str) -> str:
    if "failed" in statuses:
        return "failed"
    if "unverified" in statuses:
        return "unverified"
    return "passed"


def _portable_path(root: Path, path: Path) -> str:
    """返回证据根目录内的 POSIX 相对路径。"""

    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError as exc:
        raise ValueError(f"比较证据路径超出输出目录: {path}") from exc


if __name__ == "__main__":
    raise SystemExit(main())
