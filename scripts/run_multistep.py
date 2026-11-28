"""运行 TC-01 双步线弹性静力案例，核对原生结果、参考解和跨后端映射场。"""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path
from typing import Any, Literal, TypeGuard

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
    compare_backend_step_fields,
    evaluate_reaction_balance,
)
from mechagent.core.models import (  # noqa: E402
    LoadStepSpec,
    ModelParams,
    ResultFieldSpec,
    SimulationCase,
)
from mechagent.core.results import (  # noqa: E402
    compute_case_digest,
    compute_physical_case_digest,
    global_internal_energy,
)
from mechagent.core.solver import MAX_FIXED_STATIC_INCREMENTS, SolverConfig  # noqa: E402
from mechagent.core.validation import (  # noqa: E402
    cantilever_root_bending_stress,
    evaluate_validation_case,
    tc01_model_params,
)
from mechagent.evidence import (  # noqa: E402
    atomic_json,
    prepare_run_directory,
    runtime_provenance,
    stable_artifact_records,
)
from mechagent.redaction import redact_sensitive_text  # noqa: E402

Backend = Literal["abaqus", "calculix"]
ResultLocation = Literal["node", "element", "integration_point", "global"]
StepSource = Literal["mapped_fields", "requested_fields"]
BACKENDS: tuple[Backend, ...] = ("abaqus", "calculix")
# 同一物理量在 ODB 和 FRD/DAT 中的原生位置由案例选择器明确声明。
_FIELDS: tuple[tuple[str, str, ResultLocation, ResultLocation, str], ...] = (
    ("displacement", "U", "node", "node", "mm"),
    ("stress_sxx", "S", "integration_point", "node", "MPa"),
    ("strain", "E", "integration_point", "node", ""),
    ("volume", "EVOL", "element", "element", "mm^3"),
    ("strain_energy_density", "SENER", "integration_point", "node", "N/mm^2"),
    ("reaction_force", "RF", "node", "node", "N"),
    ("energy", "ENER", "global", "global", "N*mm"),
)
_REQUIRED_RAW = {"stress" if name == "stress_sxx" else name for name, *_ in _FIELDS}
_RAW_ALIASES = {
    quantity: "stress" if name == "stress_sxx" else name for name, quantity, *_ in _FIELDS
}
_ABAQUS_HISTORY = {"ALLIE", "ALLSE", "ALLWK", "ALLPD"}
_MAPPED_TOLERANCE = ComparisonTolerance(relative=0.10, absolute=0.005)
_REFERENCE_TOLERANCE = 0.01
_DISPLACEMENT_TOLERANCE = ComparisonTolerance(relative=0.01, absolute=0.005)


def multistep_case(
    backend: Backend, *, increments: int = 1, output_interval: int = 1
) -> SimulationCase:
    """生成固定载荷为 100% 和 50% 的双步悬臂梁案例。"""

    params = tc01_model_params()
    fields = [
        ResultFieldSpec(
            name=name,
            quantity=quantity,
            location=abaqus if backend == "abaqus" else calculix,
            component="sxx" if quantity == "S" else None,
            invariant="magnitude" if quantity == "U" else None,
            unit=unit,
        )
        for name, quantity, abaqus, calculix, unit in _FIELDS
    ]
    return SimulationCase.from_model_params(params, provenance_confidence=1.0).model_copy(
        update={
            "result_fields": fields,
            "load_steps": [
                LoadStepSpec(
                    step_id=f"step-{sequence}",
                    sequence=sequence,
                    load_scale=scale,
                    increments=increments,
                    output_interval=output_interval,
                    result_fields=[field.name for field in fields],
                )
                for sequence, scale in enumerate((1.0, 0.5), start=1)
            ],
        },
    )


def main(argv: list[str] | None = None, *, backend: Backend | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    selected = (backend,) if backend is not None else BACKENDS
    for name in selected:
        parser.add_argument(f"--{name}", required=True, help=f"{name} 可执行文件路径或命令名。")
    default_dir = f"{backend}-multistep" if backend is not None else "multistep"
    parser.add_argument("--output-dir", type=Path, default=Path("mechagent_output") / default_dir)
    parser.add_argument("--timeout", type=int, default=3600)
    if backend == "abaqus":
        parser.add_argument("--increments", type=int, default=1, help="每步固定求解增量数。")
        parser.add_argument("--output-interval", type=int, default=1, help="解帧输出间隔。")
    args = parser.parse_args(argv)
    increments, interval = getattr(args, "increments", 1), getattr(args, "output_interval", 1)
    if not 1 <= interval <= increments <= MAX_FIXED_STATIC_INCREMENTS:
        parser.error(
            f"参数须满足 1 ≤ output_interval ≤ increments ≤ {MAX_FIXED_STATIC_INCREMENTS}。"
        )
    if args.timeout < 1:
        parser.error("求解超时必须为正整数秒。")
    try:
        prepare_run_directory(args.output_dir)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if backend is not None:
        case = multistep_case(backend, increments=increments, output_interval=interval)
        _, manifest = _run(backend, getattr(args, backend), args.output_dir, args.timeout, case)
    else:
        results: dict[Backend, dict[str, Any]] = {}
        manifests: dict[Backend, dict[str, Any]] = {}
        for name in BACKENDS:
            directory = args.output_dir / name
            directory.mkdir()
            results[name], manifests[name] = _run(
                name, getattr(args, name), directory, args.timeout, multistep_case(name)
            )
        comparisons = {}
        channels: tuple[tuple[str, StepSource, frozenset[str] | None, ComparisonTolerance], ...] = (
            ("mapped", "mapped_fields", None, _MAPPED_TOLERANCE),
            (
                "displacement",
                "requested_fields",
                frozenset({"displacement"}),
                _DISPLACEMENT_TOLERANCE,
            ),
        )
        for channel, source, names, tolerance in channels:
            comparison = compare_backend_step_fields(
                results["abaqus"],
                results["calculix"],
                left_backend="abaqus",
                right_backend="calculix",
                tolerance=tolerance,
                field_source=source,
                field_names=names,
            )
            filename = f"{channel}-step-comparison.json"
            atomic_json(args.output_dir / filename, comparison.model_dump(mode="json"))
            comparisons[channel] = {"file": filename, "status": comparison.status}
        manifest = {
            "schema_version": 1,
            "status": "passed"
            if all(comparison["status"] == "passed" for comparison in comparisons.values())
            and all(m["status"] == "passed" for m in manifests.values())
            else "failed",
            "physical_case_digest": manifests["abaqus"].get("physical_case_digest"),
            "backend_manifests": {name: f"{name}/manifest.json" for name in BACKENDS},
            "comparisons": comparisons,
            "provenance": runtime_provenance(
                tool_commands={name: getattr(args, name) for name in BACKENDS},
                tool_versions={
                    name: result["solver_version"]
                    for name, result in results.items()
                    if isinstance(result.get("solver_version"), str)
                },
            ),
        }
        _write_manifest(args.output_dir, manifest)
    print(f"{manifest['status']}: {args.output_dir / 'manifest.json'}")
    return 0 if manifest["status"] == "passed" else 1


def _run(
    backend: Backend, command: str, output_dir: Path, timeout: int, case: SimulationCase
) -> tuple[dict[str, Any], dict[str, Any]]:
    # 独占创建案例文件，使并发运行不能复用同一个证据目录。
    with (output_dir / "case.json").open("x", encoding="utf-8") as stream:
        stream.write(case.model_dump_json(indent=2) + "\n")
    adapter_type = AbaqusAdapter if backend == "abaqus" else CalculiXAdapter
    try:
        adapter = adapter_type(
            SolverConfig(solver_path=command, work_dir=output_dir, timeout=timeout)
        )
        result = adapter.run_case(case)
    except Exception as exc:  # noqa: BLE001 - 运行入口保留求解器和提取异常
        result = {"success": False, "error": redact_sensitive_text(str(exc))}
    atomic_json(output_dir / "result.json", result)
    summary = summarize(result, case, backend)
    summary["case_json"] = "case.json"
    summary["result_json"] = "result.json"
    native_suffixes = (
        (".inp", ".odb", ".fields.json") if backend == "abaqus" else (".inp", ".frd", ".dat")
    )
    outputs = result.get("output_files")
    outputs = (
        {Path(item).name for item in outputs if isinstance(item, str)}
        if isinstance(outputs, list)
        else set()
    )
    summary["native_files"] = {
        suffix: name
        for suffix in native_suffixes
        for name in sorted(outputs)
        if name.endswith(suffix)
        and (output_dir / name).is_file()
        and (output_dir / name).stat().st_size > 0
    }
    if len(summary["native_files"]) != len(native_suffixes):
        summary["errors"].append("缺少非空的原生输入或结果文件。")
        summary["status"] = "failed"
    if "error" in result:
        summary["error"] = result["error"]
    solver_version = result.get("solver_version")
    summary["provenance"] = runtime_provenance(
        tool_commands={backend: command},
        tool_versions={backend: solver_version} if isinstance(solver_version, str) else {},
    )
    _write_manifest(output_dir, summary)
    return result, summary


def summarize(result: dict[str, Any], case: SimulationCase, backend: Backend) -> dict[str, Any]:
    """核对原生步、帧、字段和各输出增量的工程量。"""

    case_digest = compute_case_digest(case)
    physical_digest = compute_physical_case_digest(case)
    required = {field.name for field in case.result_fields if field.required}
    errors: list[str] = []
    if result.get("success") is not True:
        errors.append("求解或结果提取失败。")
    if (
        result.get("case_digest") != case_digest
        or result.get("physical_case_digest") != physical_digest
    ):
        errors.append("结果的案例指纹与输入不一致。")
    if not isinstance(result.get("solver_version"), str) or not result["solver_version"]:
        errors.append("原生输出没有可识别的求解器版本。")
    nodes = _dict(result.get("nodes"))
    if not nodes:
        errors.append("缺少节点坐标。")
    field_counts = _counts(result.get("fields"))
    selected_counts = _counts(result.get("requested_fields"))
    if not field_counts.keys() >= _REQUIRED_RAW or not required <= selected_counts.keys():
        errors.append("最终帧缺少原生场或请求字段。")
    native_steps = _objects(result.get("steps"))
    selected_steps = _objects(result.get("step_results"))
    history = _objects(result.get("field_history"))
    rows: list[dict[str, Any]] = []
    expected_count = len(case.load_steps)
    frame_count = sum(step.output_count for step in case.load_steps)
    if len(history) != frame_count + (expected_count if backend == "abaqus" else 0):
        errors.append("原生帧历史数目与案例不一致。")
    if len(native_steps) != expected_count or len(selected_steps) != expected_count:
        errors.append("原生步或请求结果步缺失。")
    else:
        prior_time, prior_scale = 0.0, 0.0
        for step, raw_step, selected_step in zip(
            case.load_steps, native_steps, selected_steps, strict=True
        ):
            start_time, start_scale = prior_time, prior_scale
            prior_time, prior_scale = start_time + step.duration, step.load_scale
            indices = step.output_increments()
            expected_indices = (0, *indices) if backend == "abaqus" else indices
            expected_times = tuple(
                start_time + step.duration * (increment / step.increments)
                for increment in expected_indices
            )
            raw_frames = _objects(raw_step.get("frames"))
            selected_frames = _objects(selected_step.get("frames"))
            identified = [
                frame
                for frame in history
                if (
                    frame.get("step_name") == step.step_id
                    if backend == "abaqus"
                    else frame.get("step_index") == step.sequence
                )
            ]
            if (
                raw_step.get("name") != step.step_id
                or selected_step.get("step_id") != step.step_id
                or selected_step.get("sequence") != step.sequence
                or any(
                    _frame_ids(frames) != expected_indices
                    for frames in (raw_frames, selected_frames, identified)
                )
            ):
                errors.append(f"{step.step_id} 的分析步或帧标识不完整。")
                continue
            step_history = _dict(raw_step.get("history"))
            if backend == "abaqus" and not all(
                isinstance(step_history.get(name), list) and len(step_history[name]) >= 2
                for name in _ABAQUS_HISTORY
            ):
                errors.append(f"{step.step_id} 缺少 ODB 能量历史。")
            for raw_frame, selected_frame, flat, expected_time in zip(
                raw_frames, selected_frames, identified, expected_times, strict=True
            ):
                index = flat["frame_index"]
                role = "initial" if index == 0 else "solution"
                raw_fields = {
                    _RAW_ALIASES.get(key, key): value
                    for key, value in _dict(raw_frame.get("fields")).items()
                }
                if (
                    flat.get("frame_role") != role
                    or raw_frame.get("frame_role") != role
                    or selected_frame.get("frame_role") != role
                    or any(
                        not _finite(value)
                        or not math.isclose(
                            value,
                            expected_time,
                            rel_tol=2e-7 if backend == "abaqus" else 5.1e-6,
                        )
                        for value in (
                            record.get("total_time") for record in (flat, raw_frame, selected_frame)
                        )
                    )
                    or not _counts(raw_fields).keys() >= _REQUIRED_RAW
                    or not required <= _counts(selected_frame.get("fields")).keys()
                    or any(flat.get(name) != raw_fields[name] for name in _REQUIRED_RAW)
                ):
                    errors.append(f"{step.step_id} 增量 {index} 的原生场或请求字段不完整。")
            if not required <= _counts(selected_step.get("fields")).keys():
                errors.append(f"{step.step_id} 缺少步级请求字段。")
            model = case.to_step_model_params(step.step_id)
            checks = []
            for frame in identified:
                increment = frame["frame_index"]
                if increment == 0:
                    continue
                fraction = increment / step.increments
                scale = start_scale + (step.load_scale - start_scale) * fraction
                load = model.loads[0].model_copy(
                    update={"magnitude": case.model.loads[0].magnitude * scale}
                )
                sampled_model = model.model_copy(update={"loads": [load]})
                engineering = _engineering_check(frame, nodes, sampled_model, backend)
                checks.append(
                    {"increment": increment, "load_scale": scale, "engineering": engineering}
                )
                if engineering["status"] != "passed":
                    errors.append(f"{step.step_id} 增量 {increment} 的工程参考校核未通过。")
            rows.append(
                {
                    "step_id": step.step_id,
                    "load_scale": step.load_scale,
                    "frame_indices": list(expected_indices),
                    "total_times": [frame.get("total_time") for frame in identified],
                    "field_counts": [_counts(frame) for frame in identified],
                    "engineering": checks[-1]["engineering"],
                    **({"intermediate_checks": checks[:-1]} if len(checks) > 1 else {}),
                }
            )
    return {
        "schema_version": 1,
        "backend": backend,
        "status": "failed" if errors else "passed",
        "case_digest": case_digest,
        "physical_case_digest": physical_digest,
        "node_count": len(nodes),
        "field_counts": field_counts,
        "requested_field_counts": selected_counts,
        "steps": rows,
        "errors": errors,
    }


def _engineering_check(
    frame: dict[str, Any], nodes: dict[str, Any], model: ModelParams, backend: Backend
) -> dict[str, Any]:
    """用端部位移、反力合力及线弹性应变能判断该加载步是否可信。"""

    dimensions = model.geometry.dimensions
    length = dimensions["length"]
    tip_labels = [
        label
        for label, point in nodes.items()
        if isinstance(point, (tuple, list))
        and len(point) == 3
        and all(_finite(value) for value in point)
        and abs(point[0] - length) <= 1.0e-6
    ]
    displacement = _dict(_dict(frame.get("displacement")).get("values"))
    tip_values = [
        vector[1]
        for label in tip_labels
        if isinstance(vector := displacement.get(label), (tuple, list))
        and len(vector) >= 2
        and _finite(vector[1])
    ]
    energy_value = global_internal_energy(frame)
    stresses = _dict(_dict(frame.get("stress")).get("values"))
    if (
        not tip_values
        or len(tip_values) != len(tip_labels)
        or not _finite(energy_value)
        or not stresses
        or not all(
            isinstance(value, (tuple, list)) and value and _finite(value[0])
            for value in stresses.values()
        )
    ):
        return {"status": "unverified", "reason": "缺少端部位移、轴向应力或总内能。"}
    tip = sum(tip_values) / len(tip_values)
    load = model.loads[0]
    verified = evaluate_validation_case(
        "TC-01", model, {"success": True, "tip_deflection_mm": abs(tip)}, backend
    )
    energy_reference = 0.5 * abs(load.magnitude) * verified["reference"]
    energy_error = abs(energy_value - energy_reference) / energy_reference
    # 梁截面拉压应力可能在质心平均时抵消；用原生轴向应力的包络核对根部解析解。
    peak_stress = max(abs(value[0]) for value in stresses.values())
    stress_reference = cantilever_root_bending_stress(
        load.magnitude, length, dimensions["width"], dimensions["height"]
    )
    stress_error = abs(peak_stress - stress_reference) / stress_reference
    equilibrium = evaluate_reaction_balance(
        {"success": True, "nodes": nodes, "fields": frame}, model
    )
    return {
        "status": "passed"
        if tip * load.direction[1] > 0.0
        and verified["passed"]
        and energy_error <= _REFERENCE_TOLERANCE
        and stress_error <= _REFERENCE_TOLERANCE
        and equilibrium.status == "passed"
        else "failed",
        "tip_displacement": {
            "value": tip,
            "reference": math.copysign(verified["reference"], load.direction[1]),
            "unit": "mm",
            "relative_error": verified["relative_error"],
            "tolerance": verified["tolerance"],
        },
        "internal_energy": {
            "value": energy_value,
            "reference": energy_reference,
            "unit": "N*mm",
            "relative_error": energy_error,
            "tolerance": _REFERENCE_TOLERANCE,
        },
        "peak_axial_stress": {
            "value": peak_stress,
            "reference": stress_reference,
            "unit": "MPa",
            "relative_error": stress_error,
            "tolerance": _REFERENCE_TOLERANCE,
        },
        "equilibrium": equilibrium.model_dump(mode="json"),
    }


def _finite(value: Any) -> TypeGuard[int | float]:
    return type(value) in (int, float) and math.isfinite(value)


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _objects(value: Any) -> list[dict[str, Any]]:
    return (
        value if isinstance(value, list) and all(isinstance(item, dict) for item in value) else []
    )


def _frame_ids(frames: list[dict[str, Any]]) -> tuple[int, ...]:
    return tuple(
        frame["frame_index"] if type(frame.get("frame_index")) is int else -1 for frame in frames
    )


def _counts(fields: Any) -> dict[str, int]:
    return {
        name: len(values)
        for name, field in _dict(fields).items()
        if (values := _dict(_dict(field).get("values")))
    }


def _write_manifest(directory: Path, manifest: dict[str, Any]) -> None:
    manifest["artifacts"] = stable_artifact_records(directory)
    atomic_json(directory / "manifest.json", manifest)


if __name__ == "__main__":
    raise SystemExit(main())
