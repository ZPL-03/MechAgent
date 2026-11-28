"""运行 Studio 浏览器检查并保存报告、截图和可校验证据。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from argparse import ArgumentParser
from pathlib import Path
from typing import Any

from mechagent.evidence import prepare_run_directory, public_value, write_manifest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "apps/mechagent-studio"
HARNESS = APP / "e2e/studio_browser_quality.mjs"
REPORT = "studio-browser.json"
REPORT_SCHEMA = "mechagent.studio-browser-evidence.v1"


def _read_checks(path: Path) -> tuple[list[dict[str, Any]], str]:
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict) or data.get("schema") != REPORT_SCHEMA:
        raise ValueError("浏览器测试报告格式不支持。")
    checks, version = data.get("checks"), data.get("chromium_version")
    if not isinstance(checks, list) or not isinstance(version, str) or not version:
        raise ValueError("浏览器测试报告缺少检查项或 Chromium 版本。")
    # 进程与报告均须通过，防止不完整报告被登记为有效证据。
    if (
        data.get("status") != "passed"
        or not checks
        or any(
            not isinstance(row, dict)
            or not isinstance(row.get("name"), str)
            or not row["name"].strip()
            or row.get("status") != "passed"
            for row in checks
        )
    ):
        raise ValueError("浏览器测试报告未通过。")
    if len({row["name"] for row in checks}) != len(checks):
        raise ValueError("浏览器测试报告中的检查项重复。")
    return checks, version


def main(argv: list[str] | None = None) -> int:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(
            os.environ.get("MECHAGENT_STUDIO_BROWSER_EVIDENCE")
            or ROOT / "dist/studio-browser-evidence"
        ),
        help="不存在或为空的独立输出目录。",
    )
    args = parser.parse_args(argv)
    try:
        prepare_run_directory(args.output_dir)
        output = args.output_dir.resolve(strict=True)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    status = "failed"
    details: dict[str, Any] = {}
    tools = {"chromium": "unavailable"}
    inputs = {
        "browser_checks": HARNESS,
        "browser_options": APP / "e2e/browser_options.mjs",
        "node_dependencies": APP / "package-lock.json",
        "preview_configuration": APP / "vite.config.ts",
    }
    env = dict(os.environ, MECHAGENT_STUDIO_BROWSER_EVIDENCE=str(output))
    try:
        if native := env.get("MECHAGENT_STUDIO_VIEWPORT_RESULT"):
            # 解析相对路径后再启动 Node，使报告和来源使用同一输入文件。
            path = Path(native).resolve(strict=True)
            if not path.is_file():
                raise ValueError("原生视口数据必须是 JSON 文件。")
            inputs["native_viewport"] = path
            env["MECHAGENT_STUDIO_VIEWPORT_RESULT"] = str(path)
        process = subprocess.run(["node", str(HARNESS)], cwd=APP, env=env, check=False)
        details["exit_code"] = process.returncode
        if process.returncode == 0:
            checks, tools["chromium"] = _read_checks(output / REPORT)
            details["check_count"] = len(checks)
            status = "passed"
        else:
            details["diagnostic"] = "浏览器测试进程未通过。"
    except (OSError, ValueError) as exc:
        details["diagnostic"] = public_value(str(exc), sanitize_paths=True)
    if (output / REPORT).is_file():
        details["report"] = REPORT
    manifest = write_manifest(
        output,
        status=status,
        details=details,
        config_paths=inputs,
        tool_commands={"node": "node"},
        tool_versions=tools,
    )
    if status == "failed":
        print(details["diagnostic"], file=sys.stderr, flush=True)
    print(manifest, flush=True)
    return 0 if status == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
