"""校验并恢复 Studio 冷备份，输出可复核的恢复摘要。"""

from __future__ import annotations

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from mechagent.runtime.artifacts import create_artifact_store
from mechagent.runtime.backup import restore_studio, verify_backup


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument("--destination", type=Path)
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument("--expected-manifest-sha256", help="独立取得的源备份清单 SHA-256。")
    parser.add_argument("--artifact-backend", choices=("filesystem", "s3"), default="filesystem")
    parser.add_argument("--artifact-root", type=Path, help="恢复后的本地对象存储根目录。")
    parser.add_argument("--bucket", default="")
    parser.add_argument("--prefix", default="mechagent")
    parser.add_argument("--endpoint-url", default="")
    parser.add_argument("--region", default="")
    args = parser.parse_args(argv)
    if args.verify_only:
        errors = verify_backup(args.backup, expected_manifest_sha256=args.expected_manifest_sha256)
        if errors:
            return _failed(errors)
        print(
            json.dumps(
                {"status": "verified", "backup": str(args.backup.resolve())},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if args.destination is None:
        parser.error("恢复模式必须提供 --destination。")
    if args.artifact_backend == "s3" and args.artifact_root is not None:
        parser.error("S3 后端不使用 --artifact-root。")
    try:
        artifact_store = None
        if args.artifact_backend == "s3":
            artifact_store = create_artifact_store(
                "s3",
                bucket=args.bucket,
                prefix=args.prefix,
                endpoint_url=args.endpoint_url,
                region_name=args.region,
            )
        database = restore_studio(
            args.backup,
            args.destination,
            artifact_store=artifact_store,
            artifact_root=args.artifact_root,
            expected_manifest_sha256=args.expected_manifest_sha256,
        )
        # 恢复已在发布前校验数据库；这里只读取作业数用于摘要。
        with closing(
            sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)
        ) as connection:
            jobs = int(connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        return _failed([str(exc)])
    print(
        json.dumps(
            {
                "status": "restored",
                "database": str(database.resolve()),
                "jobs": jobs,
                "integrity": "ok",
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _failed(errors: list[str]) -> int:
    print(json.dumps({"status": "failed", "errors": errors}, ensure_ascii=False, indent=2))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
