"""校核结构化实体的同网格离散解、细化参考及跨网格支承反力。"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Iterable
from importlib.metadata import version
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archives", type=Path, nargs="+", help="Studio 结构化双后端归档根目录。")
    parser.add_argument("--output-dir", type=Path, required=True, help="不存在的独立输出目录。")
    parser.add_argument(
        "--divisions",
        action="append",
        type=int,
        help="每个截面分段的细分数，至少给出三档并逐档翻倍；默认为 8、16、32。",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--mesh-study",
        choices=("section", "axial", "combined"),
        help="按由疏到密的归档比较截面、轴向或联合细化。首档支承面作为公共基网格。",
    )
    mode.add_argument(
        "--same-mesh-only",
        action="store_true",
        help="只比较原网格上的位移和支承反力，不计算细化参考。",
    )
    parser.add_argument(
        "--reference-manifest",
        type=Path,
        help="复用同一连续模型、公共面及细分序列的参考数据清单。",
    )
    parser.add_argument(
        "--compare-elements",
        action="store_true",
        help="对照同网格的 C3D8 与 C3D8R；各单元的归档均按由疏到密排列。",
    )
    args = parser.parse_args(argv)
    if args.compare_elements and (args.mesh_study is None or len(args.archives) < 6):
        parser.error("单元对照需要 --mesh-study 和至少六档归档。")
    if args.reference_manifest is not None and args.mesh_study is None:
        parser.error("参考数据清单只用于 --mesh-study。")
    if args.mesh_study and len(args.archives) < 3:
        parser.error("网格对照需要至少三档归档。")
    if args.same_mesh_only and args.divisions is not None:
        parser.error("同网格复现不使用 --divisions。")
    levels = tuple(args.divisions or (8, 16, 32))
    if (
        len(levels) < 3
        or levels[0] < 1
        or any(a * 2 != b for a, b in zip(levels, levels[1:], strict=False))
    ):
        parser.error("至少需要三档正整数细分数，相邻两档须逐档翻倍。")
    try:
        sources = [source.resolve(strict=True) for source in args.archives]
        reference_manifest = (
            args.reference_manifest.resolve(strict=True) if args.reference_manifest else None
        )
        output = args.output_dir.resolve()
        if len(set(sources)) != len(sources):
            parser.error("归档目录不得重复。")
        if output in sources or any(source in output.parents for source in sources):
            parser.error("输出目录必须位于源归档之外。")
        if reference_manifest and reference_manifest.parent in (output, *output.parents):
            parser.error("输出目录必须位于参考数据归档之外。")
        output.mkdir(parents=True, exist_ok=False)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))

    if __name__ == "__main__":
        # 在导入 NumPy/SciPy 前为本地参考计算设置 BLAS 线程默认值。
        for key in (
            "MKL_NUM_THREADS",
            "OPENBLAS_NUM_THREADS",
            "BLIS_NUM_THREADS",
            "OMP_NUM_THREADS",
        ):
            os.environ.setdefault(key, "1")
    from scripts.hex_reference.archive import read_studio_block
    from scripts.hex_reference.basis import BASIS_FILE, load_basis
    from scripts.hex_reference.convergence import compare_element_studies, evaluate_mesh_study
    from scripts.hex_reference.evaluation import combined_status, criteria, evidence_groups

    from mechagent.core.exceptions import SolverError
    from mechagent.evidence import atomic_json, public_value, sha256, write_manifest

    source_files = (
        Path(__file__).resolve(),
        *sorted((ROOT / "scripts/hex_reference").glob("*.py")),
    )
    groups: list[dict[str, Any]] = []
    checks = criteria()
    report: dict[str, Any] = {
        "schema_version": 1,
        "criteria": (
            {"same_discretization": checks["same_discretization"]}
            if args.same_mesh_only
            else checks
        ),
        "numerics": {
            "packages": {name: version(name) for name in ("numpy", "scipy")},
            "method_sha256": {
                source.relative_to(ROOT).as_posix(): sha256(source) for source in source_files
            },
        },
        "reference_groups": groups,
    }
    if args.same_mesh_only:
        report["mode"] = "same_mesh"
    try:
        cases = [read_studio_block(source) for source in sources]
        assessed: Iterable[dict[str, Any]]
        if args.mesh_study:
            basis, basis_digest = (
                load_basis(reference_manifest) if reference_manifest else (None, None)
            )
            if args.compare_elements:
                basis, assessed, comparison = compare_element_studies(
                    cases, levels, args.mesh_study, basis
                )
                report["element_comparison"] = comparison
            else:
                basis, group = evaluate_mesh_study(cases, levels, args.mesh_study, basis)
                assessed = (group,)
            if basis_digest is None:
                atomic_json(output / BASIS_FILE, basis.model_dump(mode="json"))
                report["reference_basis"] = BASIS_FILE
            else:
                report["reference_source_manifest_sha256"] = basis_digest
        else:
            assessed = evidence_groups(cases, None if args.same_mesh_only else levels)
        for group in assessed:
            groups.append(group)
            for case in group["cases"]:
                print(f"{case['source']}: {case['status']}", flush=True)
        statuses = [group["status"] for group in groups]
        if args.compare_elements:
            statuses.append(report["element_comparison"]["status"])
        status = combined_status(*statuses)
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, SolverError) as exc:
        status = "failed"
        report["diagnostic"] = public_value(
            {"type": type(exc).__name__, "message": str(exc)}, sanitize_paths=True
        )
        print(f"参考校核失败：{report['diagnostic']['message']}", file=sys.stderr, flush=True)
    report["status"] = status
    atomic_json(output / "hex-support-reference.json", report)
    manifest = write_manifest(
        output,
        status=status,
        details={
            "report": "hex-support-reference.json",
            **{
                field: report[field]
                for field in ("reference_basis", "reference_source_manifest_sha256")
                if field in report
            },
            "archives": [
                {key: case[key] for key in ("source", "source_manifest_sha256", "status")}
                for group in groups
                for case in group["cases"]
            ],
        },
    )
    print(manifest, flush=True)
    return 0 if status == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
