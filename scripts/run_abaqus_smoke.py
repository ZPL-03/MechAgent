"""在独立目录验证本机 Abaqus 几何、网格和线弹性静力求解。"""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import tempfile
from argparse import ArgumentParser
from pathlib import Path
from typing import Any

from mechagent.evidence import atomic_json, verify_manifest, write_manifest
from mechagent.redaction import redact_sensitive_text

_JOB_NAME = "mechagent_abaqus_smoke"
_NATIVE_RESULT = "native-result.json"
_REQUIRED_OUTPUTS = (f"{_JOB_NAME}.inp", f"{_JOB_NAME}.odb", f"{_JOB_NAME}.sta", _NATIVE_RESULT)


def validate_result(result: dict[str, Any]) -> dict[str, Any]:
    """按位移、应力和几何参考值判定独立工具检查。"""
    errors: dict[str, float] = {}
    for quantity, reference, target in (
        ("end_ux_mm", "reference_ux_mm", 100.0 / 210000.0),
        ("mean_s11_mpa", "reference_s11_mpa", 1.0),
    ):
        value, reported_target = float(result[quantity]), float(result[reference])
        if not math.isfinite(value) or not math.isfinite(reported_target):
            raise ValueError(f"非有限结果或无效参考值: {quantity}")
        if not math.isclose(reported_target, target, rel_tol=1e-12):
            raise ValueError(f"参考值与固定模型不符: {reference}")
        errors[quantity] = abs(value - target) / abs(target)
    volume = float(result["volume_mm3"])
    if not math.isfinite(volume):
        raise ValueError("非有限几何体积")
    passed = (
        result["job_status"] == "COMPLETED"
        and int(result["node_count"]) > 0
        and int(result["element_count"]) > 0
        and abs(volume - 10000.0) < 0.01
        and all(error <= 0.01 for error in errors.values())
    )
    return {**result, "relative_errors": errors, "tolerance": 0.01, "passed": passed}


def _execute(launcher: str, script: Path, timeout: int) -> int:
    """在独立 Abaqus/CAE 解释器中运行模型并保留工具日志。"""

    with (script.parent / "abaqus.log").open("w", encoding="utf-8") as log:
        return subprocess.run(
            [launcher, "cae", f"noGUI={script}"],
            cwd=script.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        ).returncode


def _check_run(run_dir: Path, launcher: str, timeout: int) -> dict[str, Any]:
    """核对原生文件与参考结果；失败时关联日志和已写入的产物。"""

    template = Path(__file__).parent / "abaqus" / "linear_static_smoke.py.tmpl"
    script = run_dir / "smoke.py"
    try:
        shutil.copyfile(template, script)
        return_code = _execute(launcher, script, timeout)
    except subprocess.TimeoutExpired:
        return {"passed": False, "error_code": "tool_timeout", "error": "Abaqus CAE 执行超时。"}
    except OSError as exc:
        return {"passed": False, "error_code": "tool_start_failed", "error": str(exc)}
    if return_code != 0:
        return {
            "passed": False,
            "return_code": return_code,
            "error_code": "tool_exit_nonzero",
            "error": "Abaqus CAE 返回非零退出码。",
        }
    try:
        missing = [
            name
            for name in _REQUIRED_OUTPUTS
            if not (run_dir / name).is_file() or (run_dir / name).stat().st_size == 0
        ]
        if missing:
            return {"passed": False, "error_code": "native_output_missing", "missing": missing}
        raw = json.loads((run_dir / _NATIVE_RESULT).read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Abaqus CAE 结果须为 JSON 对象。")
        version = raw.get("solver_version")
        if not isinstance(version, str) or not version.strip():
            raise ValueError("ODB 未记录求解器版本。")
        # 拒绝非标准 JSON 数值，避免写入部分摘要后才发现结果无法序列化。
        json.dumps(raw, allow_nan=False)
        result = validate_result(raw)
        if not result["passed"]:
            result["error_code"] = "benchmark_failed"
        return result
    except (OSError, KeyError, OverflowError, TypeError, ValueError) as exc:
        return {"passed": False, "error_code": "native_output_invalid", "error": str(exc)}


def main(argv: list[str] | None = None) -> int:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--abaqus", default="abaqus", help="Abaqus 启动器路径或命令名")
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--output-dir", type=Path, default=Path("mechagent_output/abaqus_smoke"))
    args = parser.parse_args(argv)
    launcher = shutil.which(args.abaqus)
    if launcher is None:
        parser.error("Abaqus 启动器不可用。请使用 --abaqus 指定完整路径。")
    if args.timeout <= 0:
        parser.error("--timeout 必须为正整数")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="RUN_", dir=args.output_dir.resolve()))
    result = _check_run(run_dir, launcher, args.timeout)
    if "error" in result:
        result["error"] = redact_sensitive_text(result["error"])
    status = "passed" if result["passed"] else "failed"
    result.update(
        status=status,
        scope="standalone_tool_check",
        timeout_seconds=args.timeout,
        work_dir=str(run_dir),
    )
    atomic_json(run_dir / "result.json", result)
    version = result.get("solver_version", "unavailable")
    manifest = write_manifest(
        run_dir,
        status=status,
        details=result,
        tool_commands={"abaqus": launcher},
        tool_versions={"abaqus": version},
    )
    errors = verify_manifest(manifest, require_provenance=True)
    print(json.dumps({**result, "manifest": str(manifest), "manifest_errors": errors}, indent=2))
    return 0 if result["passed"] and not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
