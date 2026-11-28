"""从受控工作目录导入 CAD，在独立进程中运行原生解析器。"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from mechagent.config import CADSettings
from mechagent.evidence import public_value
from mechagent.orchestrator.cad_case import (
    MAX_CAD_BYTES,
    CADFormat,
    CADPreview,
    CADSurfaceInspection,
    inspect_cad_source,
)

CAD_PREVIEW_TIMEOUT = 30


class CADPreviewUnavailable(RuntimeError):
    """CAD 导入进程未能返回可读取的摘要。"""


def inspect_upload(
    content: bytes,
    source_format: CADFormat,
    settings: CADSettings,
    *,
    include_surface: bool = False,
) -> CADPreview:
    """原生导入不占用服务进程；导入失败或超时不保留输入文件。"""

    if not 0 < len(content) <= MAX_CAD_BYTES:
        raise ValueError("CAD 文件必须为 1 字节至 8 MiB。")
    with TemporaryDirectory(prefix="mechagent-cad-") as directory:
        root = Path(directory)
        source = root / f"source.{source_format}"
        output = root / "preview.json"
        source.write_bytes(content)
        command = [sys.executable, "-m", "mechagent.runtime.cad_preview", str(source), str(output)]
        if include_surface:
            command.append("--surface")
        try:
            process = subprocess.run(
                command,
                input=settings.model_dump_json().encode("utf-8"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=CAD_PREVIEW_TIMEOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise CADPreviewUnavailable(f"CAD 导入超过 {CAD_PREVIEW_TIMEOUT} 秒。") from exc
        if process.returncode != 0 or not output.is_file():
            raise CADPreviewUnavailable("CAD 导入进程未返回几何摘要。")
        result = json.loads(output.read_bytes())
        if "error" in result:
            raise ValueError(result["error"])
        return (CADSurfaceInspection if include_surface else CADPreview).model_validate(result)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--surface", action="store_true")
    args = parser.parse_args()
    settings = CADSettings.model_validate_json(sys.stdin.buffer.read())
    try:
        summary = inspect_cad_source(args.source, settings, include_surface=args.surface)
        args.output.write_text(summary.model_dump_json(), encoding="utf-8")
    except (OSError, ValueError) as exc:
        error = public_value(str(exc), sanitize_paths=True)
        args.output.write_text(json.dumps({"error": error}), encoding="utf-8")


if __name__ == "__main__":
    main()
