"""按 Studio 作业引用和保留时间回收对象。"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import time
from pathlib import Path
from typing import Any

from mechagent import MechAgent
from mechagent.config import StudioStorageSettings
from mechagent.evidence import public_value
from mechagent.runtime.artifacts import ArtifactPruneError, create_studio_artifact_store
from mechagent.runtime.store import prune_studio_artifacts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--config", type=Path, help="Studio 服务使用的配置文件。")
    source.add_argument("--database", type=Path, help="已有 Studio 作业数据库。")
    parser.add_argument("--older-than-days", type=float, required=True)
    parser.add_argument("--backend", choices=("filesystem", "s3"))
    parser.add_argument("--artifact-root", type=Path)
    parser.add_argument("--bucket")
    parser.add_argument("--prefix")
    parser.add_argument("--endpoint-url")
    parser.add_argument("--region")
    parser.add_argument("--apply", action="store_true", help="删除符合保留条件的对象。")
    args = parser.parse_args(argv)
    if not math.isfinite(args.older_than_days) or args.older_than_days <= 0:
        parser.error("--older-than-days 必须是有限正数。")
    if args.config is not None and any(
        getattr(args, name) is not None
        for name in ("backend", "artifact_root", "bucket", "prefix", "endpoint_url", "region")
    ):
        parser.error("--config 不能与对象存储参数一起使用。")
    if args.backend == "s3" and args.artifact_root is not None:
        parser.error("S3 后端不使用 --artifact-root。")
    if (
        args.config is None
        and args.backend != "s3"
        and any(
            getattr(args, name) is not None
            for name in ("bucket", "prefix", "endpoint_url", "region")
        )
    ):
        parser.error("桶、前缀、端点和区域参数要求 --backend s3。")

    report: dict[str, Any]
    try:
        settings = (
            MechAgent.from_config(args.config).config.studio
            if args.config is not None
            else StudioStorageSettings(
                database=args.database,
                artifact_root=args.artifact_root,
                artifact_backend=args.backend or "filesystem",
                artifact_s3_bucket=args.bucket or "",
                artifact_s3_prefix="mechagent" if args.prefix is None else args.prefix,
                artifact_s3_endpoint_url=args.endpoint_url or "",
                artifact_s3_region=args.region or "",
            )
        )
        candidates = prune_studio_artifacts(
            settings.database,
            create_studio_artifact_store(settings),
            older_than=time.time() - args.older_than_days * 86400.0,
            apply=args.apply,
        )
        report = {
            "status": "applied" if args.apply else "dry_run",
            "candidate_count": len(candidates),
            "candidates": candidates,
        }
    except ArtifactPruneError as exc:
        report = {
            "status": "failed",
            "error": str(exc),
            "deleted": list(exc.deleted),
            "failed_digest": exc.digest,
        }
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        report = {"status": "failed", "error": public_value(str(exc), sanitize_paths=True)}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if report["status"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
