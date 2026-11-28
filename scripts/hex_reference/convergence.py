"""矩形实体细化网格在公共支承面上的反力校核。"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import asdict
from itertools import pairwise, permutations
from typing import Any, Literal

import numpy as np
from scripts.hex_reference.archive import NativeBlock
from scripts.hex_reference.basis import (
    FaceAxes,
    SupportBasis,
    build_basis,
    checked_transfer,
    force_balance,
)
from scripts.hex_reference.evaluation import (
    SupportGrid,
    combined_status,
    compare_engineering,
    engineering_difference,
    native_reactions,
    reference_stability,
)

from mechagent.core.compare import support_reaction_values
from mechagent.core.models import ElementType

MeshStudyAxis = Literal["section", "axial", "combined"]


def mesh_study(
    cases: Sequence[NativeBlock], divisions: tuple[int, ...], axis: MeshStudyAxis
) -> dict[str, Any]:
    """比较同一单元随网格细化的公共面反力。"""

    return evaluate_mesh_study(cases, divisions, axis)[1]


def evaluate_mesh_study(
    cases: Sequence[NativeBlock],
    divisions: tuple[int, ...],
    axis: MeshStudyAxis,
    basis: SupportBasis | None = None,
) -> tuple[SupportBasis, dict[str, Any]]:
    """核对归档后，计算或复用同一公共面的逐档参考分量。"""

    _validate_series(cases, axis)
    return _evaluate_mesh_study(cases, divisions, axis, basis)


def compare_element_studies(
    cases: Sequence[NativeBlock],
    divisions: tuple[int, ...],
    axis: MeshStudyAxis,
    basis: SupportBasis | None = None,
) -> tuple[SupportBasis, tuple[dict[str, Any], dict[str, Any]], dict[str, Any]]:
    """两种单元共用参考，以同档执行网格对比同一后端的原生反力。"""

    first = [case for case in cases if case.element_type == ElementType.C3D8.value]
    second = [case for case in cases if case.element_type == ElementType.C3D8R.value]
    if len(first) != len(second) or len(first) + len(second) != len(cases) or len(first) < 3:
        raise ValueError("单元对照需要按由疏到密各提供至少三档 C3D8 和 C3D8R 归档，档数相同。")
    _validate_series(first, axis)
    _validate_series(second, axis)
    for left, right in zip(first, second, strict=True):
        if (
            left.block != right.block
            or left.steps != right.steps
            or _backend_versions(left) != _backend_versions(right)
        ):
            raise ValueError("同档 C3D8 和 C3D8R 的连续模型、分析步及求解器版本必须一致。")
        if (
            left.grid_digest != right.grid_digest
            or left.axes != right.axes
            or left.labels != right.labels
        ):
            raise ValueError("同档 C3D8 和 C3D8R 的 INP 节点与单元连接必须一致。")
    basis, left_report = _evaluate_mesh_study(first, divisions, axis, basis)
    _, right_report = _evaluate_mesh_study(second, divisions, axis, basis)
    mesh_pairs = [_element_pair(left, right) for left, right in zip(first, second, strict=True)]
    comparison = {
        "status": combined_status(*(row["status"] for row in mesh_pairs)),
        "left_element_type": ElementType.C3D8.value,
        "right_element_type": ElementType.C3D8R.value,
        "mesh_pairs": mesh_pairs,
    }
    return basis, (left_report, right_report), comparison


def _evaluate_mesh_study(
    cases: Sequence[NativeBlock],
    divisions: tuple[int, ...],
    axis: MeshStudyAxis,
    basis: SupportBasis | None,
) -> tuple[SupportBasis, dict[str, Any]]:
    base = cases[0]
    target = _face_axes(base)
    common = SupportGrid.from_case(base)
    breakpoints = (base.axes[1], base.axes[2])
    basis = basis if basis is not None else build_basis(base.block, breakpoints, divisions)
    projections, references = basis.readings(base.block, breakpoints, divisions)
    reference_status = combined_status(
        *(row[key]["status"] for row in references for key in ("transfer", "balance"))
    )
    frames: list[dict[str, Any]] = []
    for index, step in enumerate(base.steps):
        force = step.load_scale * base.block.force_n
        fields = [common.field(value, step.load_scale) for value in projections]
        stability = reference_stability(common, fields, divisions)
        if reference_status != "passed":
            stability.update(status="unverified", reason="reference_transfer_or_balance_failed")
        results = [
            {
                backend: _assess_frame(case, backend, index, common, target, fields[-1], stability)
                for backend in base.backends
            }
            for case in cases
        ]
        adjacent = {}
        criteria = [stability["status"], reference_status]
        for backend in base.backends:
            samples = [row[backend] for row in results]
            changes = [
                {
                    "from_mesh_sha256": left.mesh_digest,
                    "to_mesh_sha256": right.mesh_digest,
                    **engineering_difference(
                        common, a.get("projected_reactions"), b.get("projected_reactions")
                    ),
                }
                for (left, right), (a, b) in zip(pairwise(cases), pairwise(samples), strict=True)
            ]
            adjacent[backend] = {"status": changes[-1]["status"], "changes": changes}
            criteria.extend(
                [
                    changes[-1]["status"],
                    samples[-1]["engineering"]["status"],
                    *(row[key]["status"] for row in samples for key in ("transfer", "balance")),
                ]
            )
        frames.append(
            {
                "status": combined_status(*criteria),
                "step_id": step.step_id,
                "sequence": step.sequence,
                "total_time": base.backends["calculix"][1][index].total_time,
                "force_n": force,
                "reference_stability": stability,
                "projected_reference": fields[-1],
                "observations": results,
                "adjacent_mesh": adjacent,
            }
        )
    return basis, {
        "status": combined_status(*(frame["status"] for frame in frames)),
        "mesh_study": axis,
        "model": asdict(base.block),
        "element_type": base.element_type,
        "backend_versions": _backend_versions(base),
        "common_support": {
            "x_mm": base.axes[0][0],
            "y_mm": target[0].tolist(),
            "z_mm": target[1].tolist(),
            "dofs": len(common.dofs),
        },
        "reference_levels": references,
        "cases": [
            _mesh_level(
                case,
                combined_status(
                    *(
                        observation[key]["status"]
                        for frame in frames
                        for observation in frame["observations"][index].values()
                        for key in ("transfer", "balance", "engineering")
                    )
                ),
            )
            for index, case in enumerate(cases)
        ],
        "frames": frames,
    }


def _backend_versions(case: NativeBlock) -> dict[str, str]:
    return {name: version for name, (version, _) in case.backends.items()}


def _element_pair(left: NativeBlock, right: NativeBlock) -> dict[str, Any]:
    grid = SupportGrid.from_case(left)
    frames: list[dict[str, Any]] = []
    for i, step in enumerate(left.steps):
        comparisons = {}
        for backend in left.backends:
            full, reduced = (case.backends[backend][1][i] for case in (left, right))
            # 两端分别核对过结束解帧；单元对照不把粗公共面的投影当成原生节点值。
            comparisons[backend] = engineering_difference(
                grid, native_reactions(backend, full), native_reactions(backend, reduced)
            )
        frames.append(
            {
                "status": combined_status(*(row["status"] for row in comparisons.values())),
                "step_id": step.step_id,
                "sequence": step.sequence,
                "total_time": left.backends["calculix"][1][i].total_time,
                "comparisons": comparisons,
            }
        )
    return {
        "status": combined_status(*(frame["status"] for frame in frames)),
        "grid_sha256": left.grid_digest,
        "divisions": dict(zip("xyz", (len(axis) - 1 for axis in left.axes), strict=True)),
        "source_manifest_sha256": {
            case.element_type: case.manifest_sha256 for case in (left, right)
        },
        "frames": frames,
    }


def _validate_series(cases: Sequence[NativeBlock], axis: MeshStudyAxis) -> None:
    if len(cases) < 3 or len({case.mesh_digest for case in cases}) != len(cases):
        raise ValueError("网格对照需要至少三档不同网格，按由疏到密提交。")
    base = cases[0]
    versions = _backend_versions(base)
    for case in cases[1:]:
        if (
            case.block != base.block
            or case.element_type != base.element_type
            or case.steps != base.steps
            or _backend_versions(case) != versions
        ):
            raise ValueError("网格对照的物理模型、单元类型、载荷历史和求解器版本必须一致。")
    for left, right in pairwise(cases):
        section = tuple(zip(left.axes[1:], right.axes[1:], strict=True))
        section_refined = any(len(old) < len(new) for old, new in section) and all(
            _keeps_axis_resolution(old, new) for old, new in section
        )
        if axis == "section":
            if left.axes[0] != right.axes[0] or not section_refined:
                raise ValueError("截面对照须固定 X 向断点，增加 Y/Z 划分且各位置层厚不得增大。")
            continue
        if axis == "axial":
            section_valid = left.axes[1:] == right.axes[1:]
            condition = "轴向对照须固定 Y/Z 断点"
        else:
            section_valid = section_refined
            condition = "联合对照须增加 Y/Z 划分且各位置层厚不得增大"
        before, after = left.axes[0], right.axes[0]
        if (
            not section_valid
            or len(after) <= len(before)
            or not _keeps_axis_resolution(before, after)
        ):
            raise ValueError(f"{condition}；X 向层数须增加且各位置层厚不得增大。")


def _keeps_axis_resolution(before: tuple[float, ...], after: tuple[float, ...]) -> bool:
    """核对同一轴线范围及重叠区间的层厚。"""

    # INP 以 12 位有效数字记录坐标；略去由坐标舍入引起的窄交叠。
    tolerance = 1e-11 * (before[-1] - before[0])
    if (
        len(after) < len(before)
        or abs(before[0] - after[0]) > tolerance
        or abs(before[-1] - after[-1]) > tolerance
    ):
        return False
    i = j = 0
    while i < len(before) - 1 and j < len(after) - 1:
        a0, a1 = before[i], before[i + 1]
        b0, b1 = after[j], after[j + 1]
        if min(a1, b1) - max(a0, b0) > tolerance and b1 - b0 > a1 - a0 + tolerance:
            return False
        i += int(a1 <= b1 + tolerance)
        j += int(b1 <= a1 + tolerance)
    return True


def _face_axes(case: NativeBlock) -> FaceAxes:
    return np.asarray(case.axes[1]), np.asarray(case.axes[2])


def _assess_frame(
    case: NativeBlock,
    backend: str,
    index: int,
    common: SupportGrid,
    target: FaceAxes,
    reference: dict[str, Any],
    stability: dict[str, Any],
) -> dict[str, Any]:
    native = SupportGrid.from_case(case)
    frame = case.backends[backend][1][index]
    values, issue = support_reaction_values(native_reactions(backend, frame), native.dofs)
    coverage = len(values) / len(native.dofs)
    if issue is not None:
        return {
            "transfer": {"status": "unverified", "reason": issue, "coverage": coverage},
            "balance": {"status": "unverified", "reason": issue},
            "engineering": compare_engineering(common, None, reference, stability),
        }
    source = _face_axes(case)
    reaction = np.asarray(
        [[values[node, dof] for dof in range(1, 4)] for node in native.nodes], dtype=np.float64
    ).reshape(len(source[0]), len(source[1]), 3)
    projected, transfer = checked_transfer(source, reaction, target)
    applied = case.block.force_n * frame.step.load_scale
    field = common.field(projected, 1.0) if transfer["status"] == "passed" else None
    return {
        "transfer": {**transfer, "coverage": coverage},
        "balance": force_balance(transfer["source_resultant_n"], applied),
        "engineering": compare_engineering(common, field, reference, stability),
        **({"projected_reactions": field} if field is not None else {}),
    }


def _mesh_level(case: NativeBlock, status: str) -> dict[str, Any]:
    counts = tuple(len(axis) - 1 for axis in case.axes)
    widths = [np.diff(axis) for axis in case.axes]
    return {
        "status": status,
        "source": case.manifest.parent.name,
        "source_manifest_sha256": case.manifest_sha256,
        "physical_case_digest": case.physical_case_digest,
        "mesh_sha256": case.mesh_digest,
        "grid_sha256": case.grid_digest,
        "divisions": dict(zip("xyz", counts, strict=True)),
        "node_count": math.prod(map(len, case.axes)),
        "element_count": math.prod(counts),
        "min_edge_ratio": min(float(a.min() / b.max()) for a, b in permutations(widths, 2)),
        **case.mesh_layout,
    }
