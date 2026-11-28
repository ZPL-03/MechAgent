"""矩形实体公共支承面的独立参考数据与投影检查。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, PositiveInt
from scripts.hex_reference.elasticity import (
    ElasticBlock,
    FloatArray,
    refined_support,
    residual_limit_n,
    transfer_support,
)

from mechagent.core.compare import SUPPORT_REACTION_TOLERANCE
from mechagent.evidence import sha256, verify_manifest

FaceAxes = tuple[FloatArray, FloatArray]
FaceBreakpoints = tuple[tuple[float, ...], tuple[float, ...]]
Vector = tuple[FiniteFloat, FiniteFloat, FiniteFloat]
BASIS_FILE = "hex-support-basis.json"
_TRANSFER_RTOL = 1e-10


class SourceTrace(BaseModel):
    """名义载荷下，细网格反力的合力、绝对值之和和试位移虚功。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    resultant_n: Vector
    absolute_sum_n: Vector
    trial_work_n_mm: Vector


class BasisLevel(BaseModel):
    """一档独立参考网格在公共面上的全部反力分量。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    divisions: PositiveInt
    quarter_elements: tuple[PositiveInt, PositiveInt, PositiveInt]
    free_residual_n: Annotated[FiniteFloat, Field(ge=0)]
    source_trace: SourceTrace
    projected_reactions_n: tuple[tuple[Vector, ...], ...]


class SupportBasis(BaseModel):
    """按 Y/Z 坐标而非求解网格节点编号保存的独立参考。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schema_version: Literal[1] = 1
    block: ElasticBlock
    breakpoints_mm: FaceBreakpoints
    packages: dict[str, str]
    method_sha256: dict[str, str]
    levels: tuple[BasisLevel, ...]

    def readings(
        self, block: ElasticBlock, axes: FaceBreakpoints, divisions: tuple[int, ...]
    ) -> tuple[list[FloatArray], list[dict[str, Any]]]:
        """以当前案例的公共面复核参考分量、合力及虚功。"""

        if self.block != block or self.breakpoints_mm != axes:
            raise ValueError("参考数据的连续模型或公共支承面断点不一致。")
        if tuple(level.divisions for level in self.levels) != divisions:
            raise ValueError("参考数据的细分序列不一致。")
        if self.packages != _packages() or self.method_sha256 != _methods():
            raise ValueError("参考数据的计算方法或 NumPy/SciPy 版本不一致。")
        target = np.asarray(axes[0]), np.asarray(axes[1])
        shape = (len(axes[0]), len(axes[1]), 3)
        projections = []
        summaries = []
        for level in self.levels:
            projected = np.asarray(level.projected_reactions_n, dtype=np.float64)
            if projected.shape != shape:
                raise ValueError("参考数据未覆盖公共支承面的全部节点和三个分量。")
            residual = abs(level.source_trace.resultant_n[0] + block.force_n)
            limit = residual_limit_n(block.force_n)
            # 自由残差来自四分之一域，完整端面的轴向残差由四个子域相加。
            if level.free_residual_n > limit or residual > 4 * limit:
                raise ValueError("参考数据的自由自由度残差或轴向合力超过数值阈值。")
            projections.append(projected)
            summaries.append(
                {
                    "divisions": level.divisions,
                    "quarter_elements": level.quarter_elements,
                    "free_residual_n": level.free_residual_n,
                    "support_resultant_n": list(level.source_trace.resultant_n),
                    "transfer": _projection_diagnostics(level.source_trace, projected, target),
                    "balance": force_balance(level.source_trace.resultant_n, block.force_n),
                }
            )
        return projections, summaries


def build_basis(
    block: ElasticBlock, axes: FaceBreakpoints, divisions: tuple[int, ...]
) -> SupportBasis:
    """求解各档二次参考，只保留公共面的等效节点力和来源校核量。"""

    target = np.asarray(axes[0]), np.asarray(axes[1])
    rows = []
    for level in divisions:
        reference = refined_support(block, *axes, level)
        source_trace = _source_trace(reference.axes, reference.reaction_n, target)
        projected = transfer_support(reference.axes, reference.reaction_n, target)
        rows.append(
            BasisLevel(
                divisions=level,
                quarter_elements=reference.elements,
                free_residual_n=reference.free_residual_n,
                source_trace=source_trace,
                projected_reactions_n=tuple(
                    tuple(_vector(row) for row in slab) for slab in projected
                ),
            )
        )
    return SupportBasis(
        block=block,
        breakpoints_mm=axes,
        packages=_packages(),
        method_sha256=_methods(),
        levels=tuple(rows),
    )


def load_basis(manifest: Path) -> tuple[SupportBasis, str]:
    """从来源清单读取参考数据；报告没有逐档分量时不能作为输入。"""

    manifest_data = manifest.read_bytes()
    manifest_digest = hashlib.sha256(manifest_data).hexdigest()
    if errors := verify_manifest(manifest, require_provenance=True):
        raise ValueError(f"参考数据清单校验失败：{'; '.join(errors)}")
    if sha256(manifest) != manifest_digest:
        raise ValueError("参考数据清单在校验期间发生变化。")
    payload = json.loads(manifest_data)
    if payload["details"].get("reference_basis") != BASIS_FILE:
        raise ValueError("参考数据清单没有逐档公共面分量。")
    records = {row["path"]: row["sha256"] for row in payload["artifacts"]}
    data = (manifest.parent / BASIS_FILE).read_bytes()
    if hashlib.sha256(data).hexdigest() != records.get(BASIS_FILE):
        raise ValueError("参考数据文件与清单的 SHA-256 不一致。")
    return SupportBasis.model_validate_json(data), manifest_digest


def force_balance(resultant: Sequence[float], applied: float) -> dict[str, Any]:
    residual = np.asarray(resultant) + [applied, 0, 0]
    tolerance = SUPPORT_REACTION_TOLERANCE
    limit = max(tolerance.absolute, tolerance.relative * abs(applied))
    return {
        "status": "passed" if np.max(np.abs(residual)) <= limit else "failed",
        "applied_force_n": applied,
        "residual_n": residual.tolist(),
        "limit_n": limit,
    }


def checked_transfer(
    source: FaceAxes, value: FloatArray, target: FaceAxes
) -> tuple[FloatArray, dict[str, Any]]:
    projected = transfer_support(source, value, target)
    measurements = _source_trace(source, value, target)
    return projected, _projection_diagnostics(measurements, projected, target)


def _packages() -> dict[str, str]:
    return {name: version(name) for name in ("numpy", "scipy")}


def _methods() -> dict[str, str]:
    return {
        name: sha256(Path(__file__).with_name(name))
        for name in ("basis.py", "elasticity.py", "tensor.py")
    }


def _vector(values: FloatArray) -> Vector:
    return float(values[0]), float(values[1]), float(values[2])


def _source_trace(source: FaceAxes, value: FloatArray, target: FaceAxes) -> SourceTrace:
    return SourceTrace(
        resultant_n=_vector(value.sum(axis=(0, 1))),
        absolute_sum_n=_vector(np.abs(value).sum(axis=(0, 1))),
        trial_work_n_mm=_vector(_trial_work(source, value, target)),
    )


def _projection_diagnostics(
    trace: SourceTrace, projected: FloatArray, target: FaceAxes
) -> dict[str, Any]:
    resultants = np.asarray(trace.resultant_n)
    magnitude = np.asarray(trace.absolute_sum_n)
    projected_resultants = projected.sum(axis=(0, 1))
    resultant_error = abs(projected_resultants - resultants)
    work_error = abs(_trial_work(target, projected, target) - trace.trial_work_n_mm)
    limit = _TRANSFER_RTOL * np.maximum(1, magnitude)
    if np.any(magnitude < 0) or np.any(abs(resultants) > magnitude + limit):
        raise ValueError("参考反力合力与分量绝对值之和不一致。")
    if not all(np.isfinite(row).all() for row in (resultant_error, work_error, limit)):
        raise ValueError("反力投影无法得到有限合力及虚功。")
    passed = np.all(resultant_error <= limit) and np.all(work_error <= limit * 4)
    return {
        "status": "passed" if passed else "failed",
        "source_resultant_n": resultants.tolist(),
        "projected_resultant_n": projected_resultants.tolist(),
        "resultant_error_n": resultant_error.tolist(),
        "resultant_limit_n": limit.tolist(),
        "virtual_work_error_n_mm": work_error.tolist(),
        "virtual_work_limit_n_mm": (limit * 4).tolist(),
    }


def _trial_work(axes: FaceAxes, force: FloatArray, basis: FaceAxes) -> FloatArray:
    y, z = axes[0][:, None], axes[1][None, :]
    ys, zs = basis
    a = (y - ys[0]) / (ys[-1] - ys[0])
    b = (z - zs[0]) / (zs[-1] - zs[0])
    # 含公共面内部折点的试位移可检测仅凭合力检查无法识别的误差。
    u = 1 + abs(y - ys[len(ys) // 2]) / (ys[-1] - ys[0])
    v = 1 + abs(z - zs[len(zs) // 2]) / (zs[-1] - zs[0])
    return np.asarray([(force[:, :, i] * w).sum() for i, w in enumerate((u * v, a * v, u * b))])
