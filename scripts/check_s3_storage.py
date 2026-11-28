"""检查 S3 对象读写权限或归档前缀的过期规则。"""

from __future__ import annotations

import argparse
import hashlib
import json
import secrets
import tempfile
from pathlib import Path
from typing import Any

from mechagent.evidence import atomic_json, verify_manifest, write_manifest
from mechagent.runtime.artifacts import ArtifactTransferError, S3ArtifactStore, _s3_error_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bucket", required=True, help="S3 bucket 名称。")
    parser.add_argument("--prefix", help="对象前缀；读写探针默认使用 mechagent-probe。")
    parser.add_argument("--endpoint-url", help="S3 兼容服务端点；AWS S3 可省略。")
    parser.add_argument("--region", help="AWS 区域。")
    parser.add_argument(
        "--require-lifecycle-id",
        help="要求桶存在指定 ID 且状态为 Enabled 的生命周期规则。",
    )
    parser.add_argument(
        "--keep-object",
        action="store_true",
        help="保留探针对象；默认删除以避免留下临时对象。",
    )
    parser.add_argument(
        "--check-expiration",
        action="store_true",
        help="只读检查归档前缀是否受当前对象过期规则覆盖。",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        help="可选证据目录；写入 probe.json 和可校验的 manifest.json。",
    )
    args = parser.parse_args(argv)
    if args.check_expiration and (
        args.prefix is None or args.keep_object or args.require_lifecycle_id is not None
    ):
        parser.error("--check-expiration 需要显式 --prefix，且不能与读写探针选项合用。")
    prefix = "mechagent-probe" if args.prefix is None else args.prefix
    try:
        import boto3
    except ImportError as exc:
        raise RuntimeError('真实 S3 探针需要安装 "mechagent[s3]"。') from exc

    client_kwargs: dict[str, Any] = {}
    if args.endpoint_url:
        client_kwargs["endpoint_url"] = args.endpoint_url
    if args.region:
        client_kwargs["region_name"] = args.region
    try:
        client = boto3.client("s3", **client_kwargs)
        store = S3ArtifactStore(args.bucket, prefix, client=client)
    except Exception as exc:  # boto3/provider errors must return a stable CLI failure
        result = {
            "status": "failed",
            "bucket": args.bucket,
            "prefix": prefix.strip("/"),
            "checks": {},
            "errors": [f"无法创建 S3 客户端：{_safe_error(exc)}"],
            "keep_object": args.keep_object,
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1

    if args.check_expiration:
        result = check_expiration_scope(client, store)
    else:
        result = run_probe(
            client,
            store,
            require_lifecycle_id=args.require_lifecycle_id,
            keep_object=args.keep_object,
        )
    if args.output_dir:
        manifest = write_probe_evidence(result, args.output_dir)
        result["manifest"] = str(manifest)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "passed" else 1


def run_probe(
    client: Any,
    store: S3ArtifactStore,
    *,
    require_lifecycle_id: str | None,
    keep_object: bool,
) -> dict[str, Any]:
    """执行探针并返回不含凭据的结果；客户端由调用方注入以便隔离测试。"""

    content = secrets.token_bytes(128)
    digest = hashlib.sha256(content).hexdigest()
    key = store._key(digest)
    checks = {"put": False, "get_sha256": False, "list": False}
    errors: list[str] = []
    try:
        checks["put"] = store.put_bytes(content) == digest
        if not checks["put"]:
            raise ValueError("探针上传摘要不匹配。")
        with tempfile.TemporaryDirectory(prefix="mechagent-s3-probe-") as temporary:
            destination = Path(temporary) / "roundtrip.bin"
            store.get_file(digest, destination)
            checks["get_sha256"] = destination.read_bytes() == content
        checks["list"] = any(item["Key"] == key for item in store.iter_objects())
        if not checks["get_sha256"]:
            errors.append("对象下载后的内容摘要不一致。")
        if not checks["list"]:
            errors.append("对象列表未包含已写入的对象。")
        _check_lifecycle(client, store.bucket, require_lifecycle_id, checks, errors)
    except Exception as exc:
        phase = "对象读回或列表检查" if checks["put"] else "对象写入"
        errors.append(f"{phase}失败：{_safe_error(exc)}")
    finally:
        # 写入请求报错时，服务端可能已保存探针对象；仍核对随机生成的精确键。
        if not keep_object:
            try:
                client.delete_object(Bucket=store.bucket, Key=key)
                checks["delete"] = store.check_integrity(digest) == "missing"
                if not checks["delete"]:
                    errors.append("删除后仍可读取探针对象。")
            except Exception as exc:
                checks["delete"] = False
                errors.append(f"探针对象删除检查失败：{_safe_error(exc)}")
    return {
        "status": "passed" if not errors and all(checks.values()) else "failed",
        "bucket": store.bucket,
        "prefix": store.prefix,
        "object_key": key,
        "checks": checks,
        "errors": errors,
        "keep_object": keep_object,
        "lifecycle_rule_id": require_lifecycle_id,
    }


def check_expiration_scope(client: Any, store: S3ArtifactStore) -> dict[str, Any]:
    """检查当前对象过期规则是否覆盖归档范围，不读取或写入对象。"""
    conflicts: list[dict[str, Any]] = []
    errors: list[str] = []
    prefix = store._object_prefix
    try:
        response = client.get_bucket_lifecycle_configuration(Bucket=store.bucket)
    except Exception as exc:
        if _s3_error_code(exc) != "NoSuchLifecycleConfiguration":
            errors.append(f"无法读取桶生命周期配置：{_safe_error(exc)}")
        rules: Any = []
    else:
        rules = response.get("Rules") if isinstance(response, dict) else None
    if not isinstance(rules, list):
        errors.append("桶生命周期配置缺少规则列表。")
    else:
        for index, rule in enumerate(rules, start=1):
            try:
                scope = _expiration_prefix(rule)
            except ValueError as exc:
                errors.append(f"生命周期规则 {index} 无法判定：{exc}")
                continue
            if scope is not None and (prefix.startswith(scope) or scope.startswith(prefix)):
                conflicts.append({"index": index, "rule_id": rule.get("ID"), "prefix": scope})
        if conflicts:
            errors.append("归档前缀受当前对象过期规则覆盖。")
    return {
        "status": "failed" if errors else "passed",
        "bucket": store.bucket,
        "prefix": store.prefix,
        "object_prefix": prefix,
        "checks": {"archive_expiration_scope": not errors},
        "conflicting_rules": conflicts,
        "errors": errors,
    }


def _expiration_prefix(rule: Any) -> str | None:
    if not isinstance(rule, dict) or rule.get("Status") not in ("Enabled", "Disabled"):
        raise ValueError("缺少有效的规则状态。")
    if rule["Status"] == "Disabled" or "Expiration" not in rule:
        return None
    expiry = rule["Expiration"]
    if not isinstance(expiry, dict):
        raise ValueError("过期条件无效。")
    if "Days" not in expiry and "Date" not in expiry:
        if set(expiry) == {"ExpiredObjectDeleteMarker"} and isinstance(
            expiry["ExpiredObjectDeleteMarker"], bool
        ):
            # 删除过期标记不删除可读取的当前对象。
            return None
        raise ValueError("过期时间条件无法识别。")
    if "Filter" not in rule:
        prefix = rule.get("Prefix", "")
    else:
        criteria = rule["Filter"]
        if not isinstance(criteria, dict):
            raise ValueError("过滤条件无效。")
        conditions = criteria.get("And", criteria)
        if not isinstance(conditions, dict):
            raise ValueError("组合过滤条件无效。")
        # 分析归档范围时，标签和对象大小可能满足匹配条件，不能据此排除过期。
        prefix = conditions.get("Prefix", "")
    if not isinstance(prefix, str):
        raise ValueError("前缀过滤条件无效。")
    return prefix


def write_probe_evidence(result: dict[str, Any], output_dir: Path) -> Path:
    """把探针结果写入标准证据目录并校验目录完整性。"""

    output_dir = output_dir.resolve()
    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError(f"S3 探针证据目录必须为空：{output_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)
    atomic_json(output_dir / "probe.json", result)
    manifest = write_manifest(output_dir, status=str(result["status"]), details=result)
    errors = verify_manifest(manifest)
    if errors:
        raise RuntimeError("S3 探针证据清单校验失败：" + "; ".join(errors))
    return manifest


def _safe_error(exc: Exception) -> str:
    if isinstance(exc, ArtifactTransferError):
        if not isinstance(exc.__cause__, Exception):
            return str(exc)
        exc = exc.__cause__
    code = _s3_error_code(exc)
    return f"{type(exc).__name__}({code})" if code else type(exc).__name__


def _check_lifecycle(
    client: Any,
    bucket: str,
    required_id: str | None,
    checks: dict[str, bool],
    errors: list[str],
) -> None:
    if not required_id:
        return
    try:
        response = client.get_bucket_lifecycle_configuration(Bucket=bucket)
    except Exception as exc:  # boto3 provider-specific missing-policy error
        checks["lifecycle_policy"] = False
        errors.append(f"无法读取桶生命周期配置：{_safe_error(exc)}")
        return
    rules = response.get("Rules", []) if isinstance(response, dict) else []
    matched = any(
        isinstance(rule, dict)
        and str(rule.get("ID", "")) == required_id
        and str(rule.get("Status", "")) == "Enabled"
        for rule in rules
    )
    checks["lifecycle_policy"] = matched
    if not matched:
        errors.append(f"桶缺少已启用的生命周期规则：{required_id}")


if __name__ == "__main__":
    raise SystemExit(main())
