"""不同求解器结果的可复核差异比较。"""

from __future__ import annotations

import math
import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from mechagent.core.cad_mesh import (
    CADStaticBoundaries,
    DofKey,
    Vec3,
    is_cad_solid_model,
    native_node_matches,
    prepare_cad_static,
)
from mechagent.core.field_sampling import (
    CommonPoint,
    CommonPointPlan,
    CommonPointResult,
    ElementFieldSampler,
    ElementPointResult,
    LocatedPoint,
    SampledFieldError,
    locate_common_points,
    sampled_element_error,
)
from mechagent.core.integration_points import (
    GLOBAL_CARTESIAN,
    POINT_COORDINATES,
    POINT_FIELD_UNITS,
    canonical_point_tensor,
    finite_value,
    integration_point_field,
    point_coordinate_rows,
    tensor_axes,
)
from mechagent.core.models import (
    BCType,
    CoordinateSystem,
    ElementType,
    GeometryType,
    LoadType,
    ModelParams,
)
from mechagent.core.models.geometry import CAD_TETRAHEDRA
from mechagent.core.regions import axial_end_nodes, canonical_region_name
from mechagent.core.results import (
    canonical_result_quantity,
    compute_cad_sampling_digest,
    compute_mesh_digest,
)
from mechagent.core.tetrahedral import tetrahedron_integration_points, tetrahedron_point

ComparisonFieldSource = Literal[
    "requested_fields",
    "fields",
    "mapped_fields",
    "comparison_fields",
    "integration_point_fields",
    "sampled_displacement",
    "sampled_element_fields",
]
SAMPLED_FIELD_SOURCES = frozenset({"sampled_displacement", "sampled_element_fields"})
_NATIVE_FIELD_SOURCES = {"fields", "integration_point_fields", *SAMPLED_FIELD_SOURCES}
_GLOBAL_COORDINATE_SYSTEM = CoordinateSystem().model_dump(mode="json")


class FieldErrorTolerance(BaseModel):
    """场量误差满足绝对或相对阈值之一即通过。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    relative: float = Field(ge=0.0)
    absolute: float = Field(ge=0.0)

    def accepts(self, error: SampledFieldError) -> bool:
        return error.absolute <= self.absolute or error.relative <= self.relative


# 结构静力支承反力的工程对照阈值，机理复现另行使用数值精度阈值。
SUPPORT_REACTION_TOLERANCE = FieldErrorTolerance(absolute=0.005, relative=0.01)


class ComparisonTolerance(FieldErrorTolerance):
    """使用一组阈值的场量比较及坐标校验。"""

    relative: float = Field(default=1.0e-3, ge=0.0)
    absolute: float = Field(default=1.0e-9, ge=0.0)
    coordinate: float = Field(default=1.0e-7, gt=0.0)


class SampledElementTolerance(BaseModel):
    """单元场量的绝对阈值按各自单位指定，坐标阈值使用 mm。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    coordinate: float = Field(gt=0.0)
    stress: FieldErrorTolerance
    strain: FieldErrorTolerance
    strain_energy_density: FieldErrorTolerance

    def for_field(self, name: str) -> FieldErrorTolerance:
        return {
            "stress": self.stress,
            "strain": self.strain,
            "strain_energy_density": self.strain_energy_density,
        }[name]


class FieldComparison(BaseModel):
    """单个结果字段的比较状态和证据摘要。"""

    model_config = ConfigDict(extra="forbid")

    status: Literal["passed", "failed", "unverified", "missing"]
    alignment: str | None = None
    reason: str | None = None
    unit: str | None = None
    compared_count: int = Field(default=0, ge=0)
    mapping: str | None = None
    left_coverage: float | None = Field(default=None, ge=0.0, le=1.0)
    right_coverage: float | None = Field(default=None, ge=0.0, le=1.0)
    max_absolute_error: float | None = Field(default=None, ge=0.0)
    max_relative_error: float | None = Field(default=None, ge=0.0)


class _SamplingIdentity(BaseModel):
    """共同点所在的连续模型和两侧离散模型。"""

    model_config = ConfigDict(extra="forbid")

    cad_continuum_digest: str | None = None
    cad_physics_digest: str | None = None
    left_mesh_digest: str
    right_mesh_digest: str
    left_cad_mesh_sha256: str
    right_cad_mesh_sha256: str
    left_cad_sampling_digest: str | None = None
    right_cad_sampling_digest: str | None = None
    left_element_type: ElementType | None = None
    right_element_type: ElementType | None = None


class PointCoverage(BaseModel):
    """按分区和物理量统计计划点、两侧有效值和可计算误差的点数。"""

    model_config = ConfigDict(extra="forbid")

    planned: int = Field(ge=1)
    left_valid: int = Field(ge=0)
    right_valid: int = Field(ge=0)
    paired: int = Field(ge=0)


class _SamplingEvidence(_SamplingIdentity):
    left_method: str | None = None
    right_method: str | None = None
    coverage_by_field: dict[str, dict[str, PointCoverage]] = Field(default_factory=dict)


class CommonPointEvidence(_SamplingEvidence):
    """共同点的节点位移插值记录。"""

    samples: list[CommonPointResult]


class ElementSamplingEvidence(_SamplingEvidence):
    """共同点的容纳单元、各侧原生积分点坐标和场量记录。"""

    samples: list[ElementPointResult]


class BackendComparison(BaseModel):
    """两个适配器结果的差异比较。"""

    model_config = ConfigDict(extra="forbid")

    status: Literal["passed", "failed", "unverified"]
    left_backend: str
    right_backend: str
    field_source: ComparisonFieldSource = "requested_fields"
    compared_fields: list[str] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
    unverified_fields: list[str] = Field(default_factory=list)
    alignment: dict[str, str] = Field(default_factory=dict)
    field_results: dict[str, FieldComparison] = Field(default_factory=dict)
    max_absolute_error: float | None = Field(default=0.0, ge=0.0)
    max_relative_error: float | None = Field(default=0.0, ge=0.0)
    tolerance: ComparisonTolerance | SampledElementTolerance
    differences: list[dict[str, Any]] = Field(default_factory=list)
    common_points: CommonPointEvidence | None = None
    element_samples: ElementSamplingEvidence | None = None

    @model_validator(mode="after")
    def _validate_sampled_errors(self) -> BackendComparison:
        if self.field_source == "sampled_element_fields":
            self.max_absolute_error = self.max_relative_error = None
        return self


class StepFrameComparison(BaseModel):
    """单个分析步和输出帧的跨后端比较。"""

    model_config = ConfigDict(extra="forbid")

    step_key: str
    step_id: str | None = None
    sequence: int | None = None
    frame_index: int | None = None
    frame_role: str | None = None
    comparison: BackendComparison


class BackendStepComparison(BaseModel):
    """多步结果的逐步逐帧跨后端比较。

    ``unmatched_frames`` 记录只由一侧输出的初始基准帧；这类帧保留在结果
    证据中，但不作为求解帧的数值对应项。其他缺帧仍进入 ``missing_frames``；
    重复标识、未知帧语义和非对象字段记录进入 ``invalid_records`` 并使比较失败。
    """

    model_config = ConfigDict(extra="forbid")

    status: Literal["passed", "failed", "unverified"]
    left_backend: str
    right_backend: str
    field_source: ComparisonFieldSource
    steps: list[StepFrameComparison] = Field(default_factory=list)
    missing_steps: list[str] = Field(default_factory=list)
    missing_frames: list[str] = Field(default_factory=list)
    unmatched_frames: list[str] = Field(default_factory=list)
    invalid_records: list[str] = Field(default_factory=list)
    reason: str | None = None
    sampling_issues: list[dict[str, Any]] = Field(default_factory=list)


class SupportReactionDifference(BaseModel):
    """同一支承节点和自由度上的反力差。"""

    node: int
    position_mm: Vec3
    dof: int = Field(ge=1, le=3)
    left_n: float
    right_n: float
    absolute_error_n: float
    relative_error: float


class SupportReactionComparison(BaseModel):
    """支承反力比较的覆盖率、差值和判定。"""

    status: Literal["passed", "failed", "unverified"]
    unit: Literal["N"] = "N"
    expected_dofs: int
    compared_dofs: int
    left_coverage: float
    right_coverage: float
    exceeded_dofs: int = 0
    max_difference: SupportReactionDifference | None = None
    largest_violation: SupportReactionDifference | None = None
    reason: str | None = None
    left_issue: str | None = None
    right_issue: str | None = None


class EquilibriumReport(BaseModel):
    """外加载荷与支撑反力的合力平衡校核。"""

    model_config = ConfigDict(extra="forbid")

    status: Literal["passed", "failed", "unverified"]
    load_types: list[str] = Field(default_factory=list)
    applied_resultant: tuple[float, float, float] | None = None
    reaction_resultant: tuple[float, float, float] | None = None
    reference_force_n: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    residual: tuple[float, float, float] | None = None
    max_absolute_error: float = Field(default=0.0, ge=0.0)
    max_relative_error: float = Field(default=0.0, ge=0.0)
    tolerance: ComparisonTolerance
    source: str = "fields.reaction_force + mesh coordinates + model loads"
    reason: str | None = None

    @model_validator(mode="after")
    def _validate_finite_vectors(self) -> "EquilibriumReport":
        for value in (self.applied_resultant, self.reaction_resultant, self.residual):
            if value is not None and any(not math.isfinite(item) for item in value):
                raise ValueError("平衡校核向量必须包含有限数值。")
        if not math.isfinite(self.max_absolute_error) or not math.isfinite(self.max_relative_error):
            raise ValueError("平衡校核误差必须是有限数值。")
        return self


def compare_backend_results(
    left: dict[str, Any],
    right: dict[str, Any],
    *,
    left_backend: str,
    right_backend: str,
    tolerance: ComparisonTolerance | SampledElementTolerance | None = None,
    field_source: ComparisonFieldSource = "requested_fields",
    field_names: frozenset[str] | None = None,
    sampling: CommonPointPlan | None = None,
) -> BackendComparison:
    """比较两个适配器的声明字段或原始场，并保留缺失与误差明细。

    ``requested_fields`` 适合验证案例契约选择器；``fields`` 用于后端原始场的
    交叉检查。原始单元场可在两侧单元质心坐标完整且无歧义时建立坐标对应；
    其他无法证明离散对应关系的场标记为 ``unverified``，统一物理语义应通过
    ``comparison_fields`` 提供。
    """

    selected_tolerance = _comparison_tolerance(field_source, tolerance)
    _check_sampling_selection(field_source, sampling, field_names)
    if sampling is not None:
        sample_alignment, early = _prepare_point_sampling(
            left, right, sampling, require_interior=field_source == "sampled_element_fields"
        )
        result = _sampling_comparison(left_backend, right_backend, field_source, selected_tolerance)
        if sample_alignment is None:
            result.status, result.differences = early
            return result
        point_names = _sampled_field_names(field_source, field_names)
        return _compare_sampled_points(
            _final_sample_payload(left, point_names),
            _final_sample_payload(right, point_names),
            result,
            sample_alignment,
            point_names,
        )
    assert isinstance(selected_tolerance, ComparisonTolerance)
    left_digest = left.get("case_digest")
    right_digest = right.get("case_digest")
    left_physical_digest = left.get("physical_case_digest")
    right_physical_digest = right.get("physical_case_digest")
    if (
        isinstance(left_physical_digest, str)
        and isinstance(right_physical_digest, str)
        and left_physical_digest != right_physical_digest
    ):
        return BackendComparison(
            status="failed",
            left_backend=left_backend,
            right_backend=right_backend,
            field_source=field_source,
            tolerance=selected_tolerance,
            differences=[
                {
                    "reason": "physical_case_digest_mismatch",
                    "left_physical_case_digest": left_physical_digest,
                    "right_physical_case_digest": right_physical_digest,
                }
            ],
        )
    if left_digest is not None or right_digest is not None:
        if not isinstance(left_digest, str) or not isinstance(right_digest, str):
            return BackendComparison(
                status="failed",
                left_backend=left_backend,
                right_backend=right_backend,
                field_source=field_source,
                tolerance=selected_tolerance,
                differences=[
                    {
                        "reason": "case_digest_missing",
                        "left_case_digest": left_digest,
                        "right_case_digest": right_digest,
                    }
                ],
            )
        if left_digest != right_digest and not (
            isinstance(left_physical_digest, str)
            and isinstance(right_physical_digest, str)
            and left_physical_digest == right_physical_digest
        ):
            return BackendComparison(
                status="failed",
                left_backend=left_backend,
                right_backend=right_backend,
                field_source=field_source,
                tolerance=selected_tolerance,
                differences=[
                    {
                        "reason": "case_digest_mismatch",
                        "left_case_digest": left_digest,
                        "right_case_digest": right_digest,
                        "left_physical_case_digest": left_physical_digest,
                        "right_physical_case_digest": right_physical_digest,
                    }
                ],
            )
    contract_mismatches = _result_contract_mismatches(left, right)
    if contract_mismatches:
        return BackendComparison(
            status="failed",
            left_backend=left_backend,
            right_backend=right_backend,
            field_source=field_source,
            tolerance=selected_tolerance,
            differences=contract_mismatches,
        )
    left_fields = _fields_for_comparison(left, field_source)
    right_fields = _fields_for_comparison(right, field_source)
    if not isinstance(left_fields, dict) or not isinstance(right_fields, dict):
        return BackendComparison(
            status="unverified",
            left_backend=left_backend,
            right_backend=right_backend,
            field_source=field_source,
            tolerance=selected_tolerance,
            differences=[{"reason": f"{field_source} 缺失"}],
        )
    names = sorted(
        field_names if field_names is not None else left_fields.keys() | right_fields.keys()
    )
    point_alignment: tuple[dict[str, str], str | None] | None = None
    missing: list[str] = []
    unverified: list[str] = []
    compared: list[str] = []
    differences: list[dict[str, Any]] = []
    alignments: dict[str, str] = {}
    field_results: dict[str, FieldComparison] = {}
    max_abs = 0.0
    max_rel = 0.0

    def set_field_result(
        name: str,
        status: Literal["passed", "failed", "unverified", "missing"],
        *,
        alignment: str | None = None,
        reason: str | None = None,
        compared_count: int = 0,
        errors: tuple[float, float] | None = None,
        left_field: dict[str, Any] | None = None,
        right_field: dict[str, Any] | None = None,
    ) -> None:
        mapping = _field_mapping_name(left_field, right_field)
        field_results[name] = FieldComparison(
            status=status,
            alignment=alignment,
            reason=reason,
            compared_count=compared_count,
            mapping=mapping,
            left_coverage=_field_coverage(left_field),
            right_coverage=_field_coverage(right_field),
            max_absolute_error=errors[0] if errors else None,
            max_relative_error=errors[1] if errors else None,
        )

    for name in names:
        left_field = left_fields.get(name)
        right_field = right_fields.get(name)
        if not isinstance(left_field, dict) or not isinstance(right_field, dict):
            missing.append(name)
            set_field_result(
                name,
                "missing",
                reason="field_missing",
                left_field=left_field,
                right_field=right_field,
            )
            continue
        left_values = left_field.get("values")
        right_values = right_field.get("values")
        if not isinstance(left_values, dict) or not isinstance(right_values, dict):
            missing.append(name)
            set_field_result(
                name,
                "missing",
                reason="field_values_missing",
                left_field=left_field,
                right_field=right_field,
            )
            continue
        field_semantics = _field_semantics_mismatch(left_field, right_field)
        if field_semantics is not None:
            if field_source in _NATIVE_FIELD_SOURCES | {"mapped_fields"}:
                unverified.append(name)
                alignments[name] = "unverified"
                set_field_result(
                    name,
                    "unverified",
                    alignment="unverified",
                    reason=str(field_semantics["reason"]),
                    left_field=left_field,
                    right_field=right_field,
                )
            else:
                differences.append({"field": name, **field_semantics})
                alignments[name] = "contract-mismatch"
                set_field_result(
                    name,
                    "failed",
                    alignment="contract-mismatch",
                    reason=str(field_semantics["reason"]),
                    left_field=left_field,
                    right_field=right_field,
                )
            continue
        mapping_issue = _mapping_coverage_mismatch(left_field, right_field, field_source)
        if mapping_issue is not None:
            unverified.append(name)
            alignments[name] = "unverified"
            set_field_result(
                name,
                "unverified",
                alignment="unverified",
                reason=mapping_issue,
                left_field=left_field,
                right_field=right_field,
            )
            continue
        location = str(left_field.get("location", ""))
        if location == "integration_point":
            if point_alignment is None:
                point_alignment = _align_integration_points(
                    left, right, selected_tolerance.coordinate
                )
            pairs, point_issue = point_alignment
            if point_issue is None:
                quantity = canonical_result_quantity(
                    str(left_field.get("quantity", name.removesuffix("_ip")))
                )
                left_point = _point_values(left_field, quantity)
                right_point = _point_values(right_field, quantity)
                if left_point is None or right_point is None:
                    point_issue = "integration_point_field_semantics_unverified"
                elif set(left_point) != set(pairs) or set(right_point) != set(pairs.values()):
                    point_issue = "integration_point_field_coverage_incomplete"
                else:
                    alignment = "integration-point-coordinate"
                    aligned = _compare_aligned_values(
                        name,
                        left_point,
                        right_point,
                        pairs,
                        selected_tolerance,
                        alignment=alignment,
                    )
                    if aligned is None or len(aligned[0]) != len(pairs):
                        point_issue = "integration_point_field_shape_mismatch"
                    else:
                        compared.extend(aligned[0])
                        differences.extend(aligned[1])
                        max_abs = max(max_abs, aligned[2])
                        max_rel = max(max_rel, aligned[3])
                        alignments[name] = alignment
                        set_field_result(
                            name,
                            "failed" if aligned[1] else "passed",
                            alignment=alignment,
                            reason="value_difference" if aligned[1] else None,
                            compared_count=len(pairs),
                            errors=(aligned[2], aligned[3]),
                            left_field=left_field,
                            right_field=right_field,
                        )
                        continue
            unverified.append(name)
            alignments[name] = "unverified"
            set_field_result(name, "unverified", alignment="unverified", reason=point_issue)
            continue
        if location == "element" and left_field.get("location") == right_field.get("location"):
            centroid_pairs = _coordinate_pairs(
                left,
                right,
                selected_tolerance.coordinate,
                location="element_centroid",
            )
            if centroid_pairs and _pairs_cover_fields(centroid_pairs, left_values, right_values):
                aligned = _compare_aligned_values(
                    name,
                    left_values,
                    right_values,
                    centroid_pairs,
                    selected_tolerance,
                    alignment="element-centroid-coordinate",
                )
                if aligned is None:
                    missing.append(f"{name}[coordinate]")
                else:
                    compared.extend(aligned[0])
                    differences.extend(aligned[1])
                    max_abs = max(max_abs, aligned[2])
                    max_rel = max(max_rel, aligned[3])
                alignments[name] = "element-centroid-coordinate"
                field_failed = any(item.get("field") == name for item in differences)
                field_compared = _field_compared_count(name, compared)
                field_missing = any(item.startswith(f"{name}[") for item in missing)
                set_field_result(
                    name,
                    "failed"
                    if field_failed or field_missing
                    else "passed"
                    if field_compared
                    else "unverified",
                    alignment="element-centroid-coordinate",
                    reason=(
                        "value_difference"
                        if field_failed
                        else "field_values_missing"
                        if field_missing
                        else None
                    ),
                    compared_count=field_compared,
                    left_field=left_field,
                    right_field=right_field,
                )
                continue
            has_centroid_metadata = bool(
                _node_coordinates(left.get("element_centroids"))
                or _node_coordinates(right.get("element_centroids"))
            )
            if has_centroid_metadata:
                unverified.append(name)
                alignments[name] = "unverified"
                set_field_result(
                    name,
                    "unverified",
                    alignment="unverified",
                    reason=(
                        "coordinate_alignment_incomplete"
                        if centroid_pairs
                        else "coordinate_alignment_unavailable"
                    ),
                    left_field=left_field,
                    right_field=right_field,
                )
                continue
        if location == "element" and not _mesh_digests_match(left, right):
            if not (
                isinstance(left_field.get("summary"), dict)
                and isinstance(right_field.get("summary"), dict)
            ):
                unverified.append(name)
                alignments[name] = "unverified"
                set_field_result(
                    name,
                    "unverified",
                    alignment="unverified",
                    reason="mesh_digest_mismatch",
                    left_field=left_field,
                    right_field=right_field,
                )
                continue
        elif location == "element":
            labels = sorted(set(left_values) | set(right_values))
            exact_values = [
                (label, label, left_values[label], right_values[label])
                for label in labels
                if label in left_values and label in right_values
            ]
            exact_aligned = _compare_value_maps(
                name,
                exact_values,
                selected_tolerance,
                "element-key",
            )
            compared.extend(exact_aligned[0])
            differences.extend(exact_aligned[1])
            max_abs = max(max_abs, exact_aligned[2])
            max_rel = max(max_rel, exact_aligned[3])
            missing.extend(f"{name}[{label}]" for label in labels if label not in left_values)
            missing.extend(f"{name}[{label}]" for label in labels if label not in right_values)
            alignments[name] = "element-key"
            field_missing = any(item.startswith(f"{name}[") for item in missing)
            field_failed = any(item.get("field") == name for item in differences)
            set_field_result(
                name,
                "failed" if field_missing or field_failed else "passed",
                alignment=alignments[name],
                reason=(
                    "value_difference"
                    if field_failed
                    else "field_values_missing"
                    if field_missing
                    else None
                ),
                compared_count=_field_compared_count(name, compared),
                left_field=left_field,
                right_field=right_field,
            )
            continue
        labels = sorted(set(left_values) | set(right_values))
        coordinate_pairs = _coordinate_pairs(
            left,
            right,
            selected_tolerance.coordinate,
            location=str(left_field.get("location", "")),
        )
        if (
            coordinate_pairs
            and left_field.get("location") == right_field.get("location")
            and left_field.get("location") in {"node", "element_centroid"}
            and _pairs_cover_fields(coordinate_pairs, left_values, right_values)
        ):
            aligned = _compare_aligned_values(
                name,
                left_values,
                right_values,
                coordinate_pairs,
                selected_tolerance,
            )
            if aligned is None:
                missing.append(f"{name}[coordinate]")
            else:
                compared.extend(aligned[0])
                differences.extend(aligned[1])
                max_abs = max(max_abs, aligned[2])
                max_rel = max(max_rel, aligned[3])
            alignments[name] = (
                "element-centroid-coordinate"
                if left_field.get("location") == "element_centroid"
                else "node-coordinate"
            )
            field_failed = any(item.get("field") == name for item in differences)
            field_compared = _field_compared_count(name, compared)
            field_missing = any(item.startswith(f"{name}[") for item in missing)
            set_field_result(
                name,
                "failed"
                if field_failed or field_missing
                else "passed"
                if field_compared
                else "unverified",
                alignment=alignments[name],
                reason=(
                    "value_difference"
                    if field_failed
                    else "field_values_missing"
                    if field_missing
                    else None
                ),
                compared_count=field_compared,
                left_field=left_field,
                right_field=right_field,
            )
            continue
        line_aligned = _line_coordinate_values(
            left,
            right,
            left_values,
            right_values,
            left_field=left_field,
            right_field=right_field,
            field_name=name,
            coordinate_tolerance=selected_tolerance.coordinate,
        )
        if (
            line_aligned is not None
            and left_field.get("location") == right_field.get("location") == "node"
            and field_source not in {"fields", "mapped_fields"}
        ):
            line_values, line_alignment = line_aligned
            aligned = _compare_value_maps(name, line_values, selected_tolerance, line_alignment)
            compared.extend(aligned[0])
            differences.extend(aligned[1])
            max_abs = max(max_abs, aligned[2])
            max_rel = max(max_rel, aligned[3])
            alignments[name] = line_alignment
            field_failed = any(item.get("field") == name for item in differences)
            set_field_result(
                name,
                "failed" if field_failed else "passed",
                alignment=line_alignment,
                reason="value_difference" if field_failed else None,
                compared_count=_field_compared_count(name, compared),
                left_field=left_field,
                right_field=right_field,
            )
            continue
        if (
            left_field.get("location") == right_field.get("location")
            and left_field.get("location") in {"node", "element_centroid"}
            and (
                left.get("nodes" if left_field.get("location") == "node" else "element_centroids")
                or right.get(
                    "nodes" if right_field.get("location") == "node" else "element_centroids"
                )
            )
        ):
            # 坐标元数据存在但未覆盖全部场值时，不能退回后端本地标签直比。
            unverified.append(name)
            alignments[name] = "unverified"
            set_field_result(
                name,
                "unverified",
                alignment="unverified",
                reason=(
                    "coordinate_alignment_unavailable"
                    if not coordinate_pairs
                    else "coordinate_alignment_incomplete"
                ),
                left_field=left_field,
                right_field=right_field,
            )
            continue
        if isinstance(left_field.get("summary"), dict) and isinstance(
            right_field.get("summary"), dict
        ):
            summary_result = _compare_summaries(
                name,
                left_field.get("summary"),
                right_field.get("summary"),
                selected_tolerance,
            )
            if summary_result is None:
                missing.append(f"{name}[summary]")
            else:
                compared.extend(summary_result[0])
                differences.extend(summary_result[1])
                max_abs = max(max_abs, summary_result[2])
                max_rel = max(max_rel, summary_result[3])
                alignments[name] = "summary"
                field_failed = any(item.get("field") == name for item in differences)
                set_field_result(
                    name,
                    "failed" if field_failed else "passed",
                    alignment="summary",
                    reason="value_difference" if field_failed else None,
                    compared_count=_field_compared_count(name, compared),
                    left_field=left_field,
                    right_field=right_field,
                )
            if summary_result is None:
                set_field_result(
                    name,
                    "missing",
                    alignment="summary",
                    reason="summary_missing",
                    left_field=left_field,
                    right_field=right_field,
                )
            continue
        if field_source in {"fields", "mapped_fields"}:
            unverified.append(name)
            alignments[name] = "unverified"
            set_field_result(
                name,
                "unverified",
                alignment="unverified",
                reason="coordinate_alignment_unavailable",
                left_field=left_field,
                right_field=right_field,
            )
            continue
        direct_compared = False
        for label in labels:
            if label not in left_values or label not in right_values:
                missing.append(f"{name}[{label}]")
                continue
            left_value = _flatten(left_values[label])
            right_value = _flatten(right_values[label])
            if len(left_value) != len(right_value):
                missing.append(f"{name}[{label}]")
                continue
            compared.append(f"{name}[{label}]")
            direct_compared = True
            for index, (left_item, right_item) in enumerate(
                zip(left_value, right_value, strict=True)
            ):
                absolute = abs(left_item - right_item)
                scale = max(abs(left_item), abs(right_item), selected_tolerance.absolute)
                relative = absolute / scale if scale else 0.0
                max_abs = max(max_abs, absolute)
                max_rel = max(max_rel, relative)
                if (
                    absolute > selected_tolerance.absolute
                    and relative > selected_tolerance.relative
                ):
                    differences.append(
                        {
                            "field": name,
                            "label": label,
                            "component": index,
                            "left": left_item,
                            "right": right_item,
                            "absolute_error": absolute,
                            "relative_error": relative,
                        }
                    )
        if direct_compared:
            alignments[name] = "direct"
            field_failed = any(item.get("field") == name for item in differences)
            field_missing = any(item.startswith(f"{name}[") for item in missing)
            set_field_result(
                name,
                "failed" if field_failed or field_missing else "passed",
                alignment="direct",
                reason=(
                    "value_difference"
                    if field_failed
                    else "field_values_missing"
                    if field_missing
                    else None
                ),
                compared_count=_field_compared_count(name, compared),
                left_field=left_field,
                right_field=right_field,
            )
        else:
            set_field_result(
                name,
                "missing" if any(item.startswith(f"{name}[") for item in missing) else "unverified",
                alignment=alignments.get(name),
                reason="field_values_missing"
                if any(item.startswith(f"{name}[") for item in missing)
                else "no_comparable_values",
                left_field=left_field,
                right_field=right_field,
            )
    status: Literal["passed", "failed", "unverified"] = "passed"
    if missing or differences:
        status = "failed"
    elif not compared or unverified:
        status = "unverified"
    return BackendComparison(
        status=status,
        left_backend=left_backend,
        right_backend=right_backend,
        field_source=field_source,
        compared_fields=compared,
        missing_fields=sorted(set(missing)),
        unverified_fields=sorted(set(unverified)),
        alignment=alignments,
        field_results=field_results,
        max_absolute_error=max_abs,
        max_relative_error=max_rel,
        tolerance=selected_tolerance,
        differences=differences,
    )


def compare_backend_step_fields(
    left: dict[str, Any],
    right: dict[str, Any],
    *,
    left_backend: str,
    right_backend: str,
    tolerance: ComparisonTolerance | SampledElementTolerance | None = None,
    field_source: ComparisonFieldSource = "mapped_fields",
    field_names: frozenset[str] | None = None,
    sampling: CommonPointPlan | None = None,
) -> BackendStepComparison:
    """按分析步和输出帧比较两个结果的字段。

    ``mapped_fields`` 从 ``mapped_step_fields`` 读取逐帧单元质心场，其他场源从
    ``step_results`` 读取。步和求解帧按稳定标识配对；只由一侧输出且明确标记
    为 ``initial`` 的基准帧记录到 ``unmatched_frames``，其他缺少分析步或求解
    帧时比较状态为 ``failed``，避免只比较两侧最后一帧而掩盖不完整结果。
    """

    selected_tolerance = _comparison_tolerance(field_source, tolerance)
    _check_sampling_selection(field_source, sampling, field_names)
    if field_source == "comparison_fields":
        return BackendStepComparison(
            status="unverified",
            left_backend=left_backend,
            right_backend=right_backend,
            field_source=field_source,
            reason="comparison_fields 是运行级汇总，没有逐帧字段。",
        )

    left_steps, left_invalid = _step_records(left, field_source)
    right_steps, right_invalid = _step_records(right, field_source)
    if sampling is not None:
        left_invalid.extend(_sampling_schedule_issues(left, left_steps, side="left"))
        right_invalid.extend(_sampling_schedule_issues(right, right_steps, side="right"))
    if not left_steps or not right_steps:
        invalid_records = [*left_invalid, *right_invalid]
        return BackendStepComparison(
            status="failed" if invalid_records else "unverified",
            left_backend=left_backend,
            right_backend=right_backend,
            field_source=field_source,
            invalid_records=invalid_records,
            reason=("结果帧契约无效。" if invalid_records else "逐步结果缺失，不能进行逐帧比较。"),
        )

    alignment = None
    if sampling is not None:
        # 网格与点的位置不随分析步变化，所有求解帧复用一次定位结果。
        alignment, early = _prepare_point_sampling(
            left, right, sampling, require_interior=field_source == "sampled_element_fields"
        )
        if alignment is None:
            return BackendStepComparison(
                status="failed" if left_invalid or right_invalid else early[0],
                left_backend=left_backend,
                right_backend=right_backend,
                field_source=field_source,
                reason=early[1][0]["reason"],
                sampling_issues=early[1],
                invalid_records=[*left_invalid, *right_invalid],
            )
    left_by_key = {record["key"]: record for record in left_steps}
    right_by_key = {record["key"]: record for record in right_steps}
    step_keys = sorted(set(left_by_key) | set(right_by_key))
    missing_steps = sorted(set(left_by_key) ^ set(right_by_key))
    frame_results: list[StepFrameComparison] = []
    missing_frames: list[str] = []
    unmatched_frames: list[str] = []
    statuses: list[str] = []
    for step_key in step_keys:
        left_step = left_by_key.get(step_key)
        right_step = right_by_key.get(step_key)
        if left_step is None or right_step is None:
            continue
        left_frames = {frame["key"]: frame for frame in left_step["frames"]}
        right_frames = {frame["key"]: frame for frame in right_step["frames"]}
        for frame_key in sorted(set(left_frames) | set(right_frames)):
            left_frame = left_frames.get(frame_key)
            right_frame = right_frames.get(frame_key)
            frame_label = f"{step_key}[{frame_key}]"
            if left_frame is None or right_frame is None:
                present_frame = left_frame or right_frame
                if present_frame is not None and present_frame.get("frame_role") == "initial":
                    unmatched_frames.append(frame_label)
                else:
                    missing_frames.append(frame_label)
                continue
            if (
                alignment is not None
                and left_frame.get("frame_role") == right_frame.get("frame_role") == "initial"
            ):
                continue
            left_time = left_frame.get("total_time")
            right_time = right_frame.get("total_time")
            if (left_time is None) != (right_time is None):
                comparison = BackendComparison(
                    status="unverified",
                    left_backend=left_backend,
                    right_backend=right_backend,
                    field_source=field_source,
                    tolerance=selected_tolerance,
                    differences=[{"reason": "frame_time_missing"}],
                )
            elif left_time is not None and not _matching_solution_times(left_time, right_time):
                comparison = BackendComparison(
                    status="failed",
                    left_backend=left_backend,
                    right_backend=right_backend,
                    field_source=field_source,
                    tolerance=selected_tolerance,
                    differences=[
                        {"reason": "frame_time_mismatch", "left": left_time, "right": right_time}
                    ],
                )
            else:
                left_payload = _step_frame_payload(left, field_source, left_step, left_frame)
                right_payload = _step_frame_payload(right, field_source, right_step, right_frame)
                if alignment is not None:
                    comparison = _compare_sampled_points(
                        left_payload,
                        right_payload,
                        _sampling_comparison(
                            left_backend, right_backend, field_source, selected_tolerance
                        ),
                        alignment,
                        _sampled_field_names(field_source, field_names),
                    )
                else:
                    comparison = compare_backend_results(
                        left_payload,
                        right_payload,
                        left_backend=left_backend,
                        right_backend=right_backend,
                        tolerance=selected_tolerance,
                        field_source=field_source,
                        field_names=field_names,
                    )
            statuses.append(comparison.status)
            frame_results.append(
                StepFrameComparison(
                    step_key=step_key,
                    step_id=left_step.get("step_id") or right_step.get("step_id"),
                    sequence=left_step.get("sequence")
                    if left_step.get("sequence") is not None
                    else right_step.get("sequence"),
                    frame_index=left_frame.get("frame_index")
                    if left_frame.get("frame_index") is not None
                    else right_frame.get("frame_index"),
                    frame_role=left_frame.get("frame_role") or right_frame.get("frame_role"),
                    comparison=comparison,
                )
            )

    if missing_steps or missing_frames:
        status: Literal["passed", "failed", "unverified"] = "failed"
    elif left_invalid or right_invalid:
        status = "failed"
    elif not statuses:
        status = "unverified"
    elif "failed" in statuses:
        status = "failed"
    elif "unverified" in statuses:
        status = "unverified"
    else:
        status = "passed"
    return BackendStepComparison(
        status=status,
        left_backend=left_backend,
        right_backend=right_backend,
        field_source=field_source,
        steps=frame_results,
        missing_steps=missing_steps,
        missing_frames=missing_frames,
        unmatched_frames=unmatched_frames,
        invalid_records=[*left_invalid, *right_invalid],
        reason=("结果帧契约无效。" if left_invalid or right_invalid else None),
    )


def _step_records(
    result: dict[str, Any], field_source: str
) -> tuple[list[dict[str, Any]], list[str]]:
    key = "mapped_step_fields" if field_source == "mapped_fields" else "step_results"
    raw_steps = result.get(key)
    if not isinstance(raw_steps, list):
        return [], []
    native_frames = _native_frame_groups(result)
    records: list[dict[str, Any]] = []
    invalid: list[str] = []
    seen_step_keys: set[str] = set()
    for index, raw_step in enumerate(raw_steps):
        if not isinstance(raw_step, dict):
            invalid.append(f"step[{index}]:记录必须是对象")
            continue
        step_id = raw_step.get("step_id")
        sequence = raw_step.get("sequence")
        step_name = raw_step.get("step_name")
        if isinstance(step_id, str):
            step_key = f"id:{step_id}"
        elif isinstance(sequence, int):
            step_key = f"sequence:{sequence}"
        elif isinstance(step_name, str):
            step_key = f"name:{step_name}"
        else:
            step_key = f"index:{index}"
        if step_key in seen_step_keys:
            invalid.append(f"{step_key}:分析步标识重复")
            continue
        seen_step_keys.add(step_key)
        raw_frames = raw_step.get("frames")
        frames: list[dict[str, Any]] = []
        if "frames" in raw_step and not isinstance(raw_frames, list):
            invalid.append(f"{step_key}:frames 必须是数组")
            continue
        if isinstance(raw_frames, list):
            if not raw_frames:
                invalid.append(f"{step_key}:frames 不能为空")
                continue
            seen_frame_keys: set[str] = set()
            for frame_index, raw_frame in enumerate(raw_frames):
                if not isinstance(raw_frame, dict):
                    invalid.append(f"{step_key}[{frame_index}]:帧记录必须是对象")
                    continue
                frame_key_value = raw_frame.get("frame_index", frame_index)
                frame_role = raw_frame.get("frame_role")
                if frame_role is not None and frame_role not in ("initial", "solution"):
                    invalid.append(f"{step_key}[{frame_index}]:未知帧语义 {frame_role!r}")
                    continue
                if type(frame_key_value) is not int or frame_key_value < 0:
                    invalid.append(f"{step_key}[{frame_index}]:frame_index 必须是非负整数")
                    continue
                frame_key = "initial" if frame_role == "initial" else str(frame_key_value)
                if frame_key in seen_frame_keys:
                    invalid.append(f"{step_key}[{frame_key}]:帧标识重复")
                    continue
                seen_frame_keys.add(frame_key)
                # 梁中心线重建只能使用同一输出帧的位移向量。
                native_key = raw_step.get("step_name") or raw_step.get("step_index")
                if not isinstance(native_key, (str, int)) or isinstance(native_key, bool):
                    native_key = step_id if isinstance(step_id, str) else sequence
                keys = (native_key, step_id, sequence)
                candidates = _native_candidates(native_frames, keys, frame_key_value)
                if field_source in SAMPLED_FIELD_SOURCES:
                    # 名称和序号都是别名；同一个求解帧只能有一条原生记录。
                    unique = [row for group in candidates for row in group]
                    native = unique[0] if len(unique) == 1 else None
                else:
                    native = next((group[0] for group in candidates if len(group) == 1), None)
                time = raw_frame.get("total_time")
                if time is not None and (
                    type(time) not in (int, float) or not math.isfinite(time) or time < 0.0
                ):
                    invalid.append(f"{step_key}[{frame_key}]:total_time 必须是非负有限数")
                    continue
                if (
                    field_source in SAMPLED_FIELD_SOURCES
                    and frame_role == "solution"
                    and (
                        native is None
                        or native.get("total_time") != time
                        or native.get("frame_role") != frame_role
                    )
                ):
                    invalid.append(f"{step_key}[{frame_key}]:采样场的原生帧身份缺失或不一致")
                    continue
                fields_key = "mapped_fields" if field_source == "mapped_fields" else "fields"
                if field_source in _NATIVE_FIELD_SOURCES:
                    frame_fields = (
                        {name: field for name, field in native.items() if isinstance(field, dict)}
                        if native is not None
                        else None
                    )
                else:
                    frame_fields = raw_frame.get(fields_key)
                if not isinstance(frame_fields, dict):
                    reason = (
                        "原生场缺失"
                        if field_source in _NATIVE_FIELD_SOURCES
                        else "字段记录必须是对象"
                    )
                    invalid.append(f"{step_key}[{frame_key}]:{reason}")
                    continue
                frames.append(
                    {
                        "key": frame_key,
                        "frame_index": frame_key_value,
                        "frame_role": frame_role,
                        "fields": frame_fields,
                        "native_displacement": native.get("displacement") if native else None,
                        "point_coordinates": (
                            native.get(POINT_COORDINATES)
                            if native and native.get("total_time") == time
                            else None
                        ),
                        "total_time": time,
                    }
                )
        else:
            fields_key = "mapped_fields" if field_source == "mapped_fields" else "fields"
            # 只有单步兼容表示可以引用运行级最终场。
            final_fields = result.get("fields") if len(raw_steps) == 1 else None
            step_fields = (
                final_fields if field_source in _NATIVE_FIELD_SOURCES else raw_step.get(fields_key)
            )
            if not isinstance(step_fields, dict):
                invalid.append(f"{step_key}[final]:字段记录必须是对象")
                continue
            frames.append(
                {
                    "key": "final",
                    "frame_index": None,
                    "frame_role": "solution",
                    "fields": step_fields,
                    "native_displacement": final_fields.get("displacement")
                    if isinstance(final_fields, dict)
                    else None,
                }
            )
        records.append(
            {
                "key": step_key,
                "step_id": step_id if isinstance(step_id, str) else None,
                "sequence": sequence if isinstance(sequence, int) else None,
                "frames": frames,
            }
        )
    return records, invalid


def _native_frame_groups(
    result: dict[str, Any],
) -> dict[tuple[str | int, int], list[dict[str, Any]]]:
    frames = result.get("field_history")
    if not isinstance(frames, list):
        return {}
    indexed: dict[tuple[str | int, int], list[dict[str, Any]]] = {}
    for frame in frames:
        if not isinstance(frame, dict):
            continue
        step = frame.get("step_name") or frame.get("step_index")
        increment = frame.get("frame_index")
        if not isinstance(step, (str, int)) or isinstance(step, bool) or type(increment) is not int:
            continue
        indexed.setdefault((step, increment), []).append(frame)
    return indexed


def _native_candidates(
    frames: dict[tuple[str | int, int], list[dict[str, Any]]],
    step_keys: tuple[object, ...],
    increment: int,
) -> list[list[dict[str, Any]]]:
    keys = dict.fromkeys(
        key for key in step_keys if isinstance(key, (str, int)) and not isinstance(key, bool)
    )
    return [frames[(key, increment)] for key in keys if (key, increment) in frames]


def _native_frames(result: dict[str, Any]) -> dict[tuple[str | int, int], dict[str, Any]]:
    """索引可唯一定位的原生帧；歧义记录不能参与场对齐。"""

    return {key: rows[0] for key, rows in _native_frame_groups(result).items() if len(rows) == 1}


def _step_frame_payload(
    result: dict[str, Any],
    field_source: str,
    step: dict[str, Any],
    frame: dict[str, Any],
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        key: result[key]
        for key in (
            "case_digest",
            "physical_case_digest",
            "units",
            "coordinate_system",
            "mesh_digest",
            "nodes",
            "mesh_nodes",
            "elements",
            "element_types",
            "element_centroids",
            "cad_mesh_sha256",
        )
        if key in result
    }
    if field_source in _NATIVE_FIELD_SOURCES:
        # 点坐标和数值必须来自同一原生帧，帧时间不一致时不保留坐标证据。
        payload["fields"] = {
            key: value for key, value in frame["fields"].items() if key != POINT_COORDINATES
        }
    else:
        payload[field_source] = frame["fields"]
        payload["fields"] = {"displacement": frame.get("native_displacement")}
    if frame.get("point_coordinates") is not None:
        payload["fields"][POINT_COORDINATES] = frame["point_coordinates"]
    payload["step_results"] = [
        {"step_id": step["step_id"], "sequence": step["sequence"], "frames": [frame]}
    ]
    return payload


def _fields_for_comparison(result: dict[str, Any], source: str) -> Any:
    if source == "fields" and isinstance(result.get("fields"), dict):
        return {
            name: field for name, field in result["fields"].items() if name != POINT_COORDINATES
        }
    if source != "integration_point_fields":
        return result.get(source)
    fields = result.get("fields")
    if not isinstance(fields, dict):
        return None
    point_fields = {name: integration_point_field(fields, name) for name in POINT_FIELD_UNITS}
    return point_fields if POINT_COORDINATES in fields or any(point_fields.values()) else {}


def _matching_solution_times(left: float, right: float) -> bool:
    # 两侧帧时间使用各自的原生舍入精度，比较采用同一阈值。
    return math.isclose(left, right, rel_tol=1.0e-7, abs_tol=1.0e-12)


def _solution_frame_identity(result: dict[str, Any]) -> tuple[str, int, int, float] | None:
    steps = result.get("step_results")
    if not isinstance(steps, list) or not steps or not isinstance(steps[-1], dict):
        return None
    step = steps[-1]
    frames = step.get("frames")
    if not isinstance(frames, list) or not frames or not isinstance(frames[-1], dict):
        return None
    frame = frames[-1]
    name, sequence = step.get("step_id"), step.get("sequence")
    index, time = frame.get("frame_index"), frame.get("total_time")
    if (
        not isinstance(name, str)
        or not name
        or type(sequence) is not int
        or sequence < 1
        or type(index) is not int
        or index < 1
        or frame.get("frame_role") != "solution"
        or not finite_value(time)
        or time < 0.0
    ):
        return None
    return name, sequence, index, time


def _point_mesh(
    result: dict[str, Any],
) -> tuple[dict[str, tuple[float, float, float]], dict[str, tuple[str, ...]]] | None:
    """校验每侧网格指纹；求解器坐标输出精度不同，跨侧坐标单独比对。"""

    raw_nodes = result.get("nodes") or result.get("mesh_nodes")
    elements = result.get("elements")
    types = result.get("element_types")
    if not isinstance(raw_nodes, dict) or not isinstance(elements, dict) or not elements:
        return None
    nodes = _strict_xyz(raw_nodes)
    if nodes is None or not isinstance(types, dict) or set(types) != set(elements):
        return None
    cell_types = (
        set(types.values()) if all(isinstance(kind, str) for kind in types.values()) else set()
    )
    family = next((kind for kind in CAD_TETRAHEDRA if cell_types == {kind.value}), None)
    if family is None:
        return None
    arity = 10 if family.value == "C3D10" else 4
    connectivity: dict[str, tuple[str, ...]] = {}
    for label, row in elements.items():
        if not isinstance(label, str) or re.fullmatch(r"[1-9][0-9]*", label) is None:
            return None
        if not isinstance(row, (list, tuple)) or len(row) != arity:
            return None
        if any(type(node) not in (int, str) for node in row):
            return None
        ids = tuple(str(node) for node in row)
        if len(set(ids)) != arity or any(node not in nodes for node in ids):
            return None
        connectivity[label] = ids
    digest = compute_mesh_digest(result)
    return (nodes, connectivity) if digest and digest == result.get("mesh_digest") else None


@dataclass(frozen=True)
class _PointAlignment:
    plan: CommonPointPlan
    left: tuple[LocatedPoint, ...]
    right: tuple[LocatedPoint, ...]
    identity: _SamplingIdentity
    families: tuple[ElementType, ElementType]

    def methods(self, *, displacement: bool) -> tuple[str, str]:
        linear, quadratic = (
            ("c3d4-barycentric", "c3d10-isoparametric")
            if displacement
            else ("c3d4-piecewise-constant-ip1", "c3d10-reference-linear-from-four-native-points")
        )
        left, right = self.families
        return (
            linear if left is ElementType.C3D4 else quadratic,
            linear if right is ElementType.C3D4 else quadratic,
        )


def _comparison_tolerance(
    source: ComparisonFieldSource,
    tolerance: ComparisonTolerance | SampledElementTolerance | None,
) -> ComparisonTolerance | SampledElementTolerance:
    if source == "sampled_element_fields":
        if not isinstance(tolerance, SampledElementTolerance):
            raise ValueError("sampled_element_fields 需要按物理量指定容差。")
        return tolerance
    if isinstance(tolerance, SampledElementTolerance):
        raise ValueError("SampledElementTolerance 只适用于 sampled_element_fields。")
    return tolerance or ComparisonTolerance()


def _check_sampling_selection(
    source: ComparisonFieldSource, plan: CommonPointPlan | None, names: frozenset[str] | None
) -> None:
    if (source in SAMPLED_FIELD_SOURCES) != (plan is not None):
        raise ValueError("共同点场源必须与共同采样点集一同指定。")
    if source == "sampled_displacement" and names not in (None, frozenset({"displacement"})):
        raise ValueError("共同点位移只接受 displacement。")
    if (
        source == "sampled_element_fields"
        and names is not None
        and (not names or not names <= POINT_FIELD_UNITS.keys())
    ):
        raise ValueError("共同点单元场只接受应力、应变和应变能密度。")


def _sampled_field_names(
    source: ComparisonFieldSource, names: frozenset[str] | None
) -> tuple[str, ...]:
    if source == "sampled_displacement":
        return ("displacement",)
    return tuple(name for name in POINT_FIELD_UNITS if names is None or name in names)


def _prepare_point_sampling(
    left: dict[str, Any], right: dict[str, Any], plan: CommonPointPlan, *, require_interior: bool
) -> tuple[
    _PointAlignment | None,
    tuple[Literal["failed", "unverified"], list[dict[str, Any]]],
]:
    meshes, early = _prepare_sampling_meshes(left, right)
    if meshes is None:
        return None, early
    located = []
    for side, mesh in (("left", meshes.left), ("right", meshes.right)):
        try:
            located.append(
                locate_common_points(
                    plan, mesh.nodes, mesh.elements, mesh.parts, require_interior=require_interior
                )
            )
        except (ArithmeticError, ValueError) as exc:
            return None, (
                "unverified",
                [{"reason": "sampling_mesh_invalid", "side": side, "detail": str(exc)}],
            )
    return _PointAlignment(
        plan, located[0], located[1], meshes.identity, (meshes.left.family, meshes.right.family)
    ), early


@dataclass(frozen=True)
class _SamplingMesh:
    nodes: dict[str, tuple[float, float, float]]
    elements: dict[str, tuple[str, ...]]
    parts: dict[str, str]
    family: ElementType


@dataclass(frozen=True)
class _SamplingMeshes:
    """独立核对网格证据后才进入共同点定位或整网格传递。"""

    left: _SamplingMesh
    right: _SamplingMesh
    identity: _SamplingIdentity


def _prepare_sampling_meshes(
    left: dict[str, Any], right: dict[str, Any]
) -> tuple[_SamplingMeshes | None, tuple[Literal["failed", "unverified"], list[dict[str, Any]]]]:
    if mismatches := _result_contract_mismatches(left, right):
        return None, ("failed", mismatches)
    identity = left.get("cad_continuum_digest")
    if not all(_is_sha256(run.get("cad_continuum_digest")) for run in (left, right)):
        return None, ("unverified", [{"reason": "cad_continuum_identity_missing"}])
    if any(
        "cad_physics_digest" in run and not _is_sha256(run["cad_physics_digest"])
        for run in (left, right)
    ):
        return None, ("unverified", [{"reason": "cad_physics_identity_invalid"}])
    physics: str | None = None
    if all("cad_physics_digest" in run for run in (left, right)):
        physics = left["cad_physics_digest"]
        if physics != right["cad_physics_digest"]:
            return None, ("failed", [{"reason": "cad_physics_digest_mismatch"}])
    common_continuum = identity == right["cad_continuum_digest"]
    if physics is None and not common_continuum:
        return None, ("failed", [{"reason": "cad_continuum_digest_mismatch"}])
    units = left.get("units")
    if (
        not isinstance(units, dict)
        or units.get("length") != "mm"
        or left.get("coordinate_system") != _GLOBAL_COORDINATE_SYSTEM
    ):
        return None, ("unverified", [{"reason": "sampling_coordinates_unverified"}])

    prepared: list[_SamplingMesh] = []
    for side, run in (("left", left), ("right", right)):
        try:
            mesh = _point_mesh(run)
            parts = run.get("cad_element_parts")
            if (
                run.get("success") is not True
                or mesh is None
                or not _is_sha256(run.get("cad_mesh_sha256"))
                or ("cad_physics_digest" in run and not _is_sha256(run.get("physical_case_digest")))
                or not isinstance(parts, dict)
                or parts.keys() != mesh[1].keys()
                or not all(isinstance(part, str) and part for part in parts.values())
                or run.get("cad_sampling_digest") != compute_cad_sampling_digest(run)
            ):
                return None, ("unverified", [{"reason": "sampling_mesh_unverified", "side": side}])
            element = next(iter(mesh[1]))
            prepared.append(_SamplingMesh(*mesh, parts, ElementType(run["element_types"][element])))
        except (ArithmeticError, TypeError, ValueError) as exc:
            return None, (
                "unverified",
                [{"reason": "sampling_mesh_invalid", "side": side, "detail": str(exc)}],
            )
    a, b = prepared
    if set(a.parts.values()) != set(b.parts.values()):
        return None, ("failed", [{"reason": "sampling_mesh_parts_mismatch"}])
    # 同族摘要包含单元类型，不能同时标识两份不同单元族的求解输入。
    if a.family != b.family and (physics is None or common_continuum):
        return None, ("failed", [{"reason": "sampling_element_family_mismatch"}])
    return _SamplingMeshes(
        a,
        b,
        _SamplingIdentity(
            cad_continuum_digest=identity if common_continuum else None,
            cad_physics_digest=physics,
            left_mesh_digest=left["mesh_digest"],
            right_mesh_digest=right["mesh_digest"],
            left_cad_mesh_sha256=left["cad_mesh_sha256"],
            right_cad_mesh_sha256=right["cad_mesh_sha256"],
            left_cad_sampling_digest=left["cad_sampling_digest"],
            right_cad_sampling_digest=right["cad_sampling_digest"],
            left_element_type=a.family,
            right_element_type=b.family,
        ),
    ), ("unverified", [])


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _declared_sampling_steps(result: dict[str, Any]) -> dict[int, str] | None:
    declared = result.get("load_steps")
    if not isinstance(declared, list) or not declared:
        return None
    expected: dict[int, str] = {}
    for step in declared:
        if (
            not isinstance(step, dict)
            or not isinstance(step.get("step_id"), str)
            or not step["step_id"]
            or type(step.get("sequence")) is not int
            or step["sequence"] in expected
            or type(step.get("increments")) is not int
            or step["increments"] != 1
        ):
            return None
        expected[step["sequence"]] = step["step_id"]
    if expected.keys() != set(range(1, len(declared) + 1)) or len(set(expected.values())) != len(
        declared
    ):
        return None
    return expected


def _sampling_schedule_issues(
    result: dict[str, Any], records: list[dict[str, Any]], *, side: str
) -> list[str]:
    """单增量静力案例的每个声明步都必须存在求解帧。"""

    expected = _declared_sampling_steps(result)
    if expected is None:
        return [f"{side}:采样需要声明完整的单增量分析步"]
    actual = {(step["sequence"], step["step_id"]) for step in records}
    if expected.items() != actual or len(expected) != len(records):
        return [f"{side}:求解步与分析步计划不一致"]
    return [
        f"{side}:{step['key']}:需要一个编号为 1 的求解帧"
        for step in records
        if [frame["frame_index"] for frame in step["frames"] if frame["frame_role"] == "solution"]
        != [1]
    ]


def _final_sample_payload(result: dict[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    """运行级采样要求最终场和同一原生求解帧一致。"""

    identity = _solution_frame_identity(result)
    if identity is None:
        return {}
    name, sequence, increment, time = identity
    expected = _declared_sampling_steps(result)
    if (
        expected is None
        or sequence != len(expected)
        or expected[sequence] != name
        or increment != 1
    ):
        return {}
    candidates = _native_candidates(_native_frame_groups(result), (name, sequence), increment)
    frames = [row for group in candidates for row in group]
    frame = frames[0] if len(frames) == 1 else None
    fields = result.get("fields")
    if (
        frame is None
        or frame.get("frame_role") != "solution"
        or frame.get("total_time") != time
        or not isinstance(fields, dict)
    ):
        return {}
    if names == ("displacement",):
        return result if frame.get("displacement") == fields.get("displacement") else {}
    if frame.get(POINT_COORDINATES) != fields.get(POINT_COORDINATES) or any(
        integration_point_field(frame, quantity) != integration_point_field(fields, quantity)
        for quantity in names
    ):
        return {}
    return result


def _sampling_comparison(
    left_backend: str,
    right_backend: str,
    source: ComparisonFieldSource,
    tolerance: ComparisonTolerance | SampledElementTolerance,
) -> BackendComparison:
    return BackendComparison(
        status="unverified",
        left_backend=left_backend,
        right_backend=right_backend,
        field_source=source,
        tolerance=tolerance,
    )


def _compare_sampled_points(
    left: dict[str, Any],
    right: dict[str, Any],
    result: BackendComparison,
    alignment: _PointAlignment,
    names: tuple[str, ...],
) -> BackendComparison:
    left_frame, right_frame = _solution_frame_identity(left), _solution_frame_identity(right)
    if left_frame is None or right_frame is None:
        result.differences = [{"reason": "sampling_solution_frame_unverified"}]
        return result
    if left_frame[:3] != right_frame[:3] or not _matching_solution_times(
        left_frame[3], right_frame[3]
    ):
        result.status = "failed"
        result.differences = [{"reason": "sampling_solution_frame_mismatch"}]
        return result

    if isinstance(result.tolerance, SampledElementTolerance):
        return _compare_sampled_elements(left, right, result, alignment, result.tolerance, names)
    return _compare_sampled_displacement(left, right, result, alignment, result.tolerance)


def _point_coverage(
    points: Iterable[tuple[CommonPoint, bool, bool, bool]],
) -> dict[str, PointCoverage]:
    counters: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    for point, left_valid, right_valid, paired in points:
        counts = counters[point.part_id]
        counts[0] += 1
        counts[1] += left_valid
        counts[2] += right_valid
        counts[3] += paired
    return {
        part: PointCoverage(planned=total, left_valid=left, right_valid=right, paired=paired)
        for part, (total, left, right, paired) in counters.items()
    }


def _compare_sampled_displacement(
    left: dict[str, Any],
    right: dict[str, Any],
    result: BackendComparison,
    alignment: _PointAlignment,
    tolerance: ComparisonTolerance,
) -> BackendComparison:
    name = "displacement"
    samples: list[CommonPointResult] = []
    reason: str | None = None
    left_field, right_field = (payload["fields"].get(name) for payload in (left, right))
    for point, left_point, right_point in zip(
        alignment.plan.points, alignment.left, alignment.right, strict=True
    ):
        a, b = left_point.evaluate(left_field), right_point.evaluate(right_field)
        sample = CommonPointResult(point=point, left=a, right=b)
        if a.value_mm is not None and b.value_mm is not None:
            absolute = math.dist(a.value_mm, b.value_mm)
            scale = max(math.hypot(*a.value_mm), math.hypot(*b.value_mm))
            relative = absolute / scale if scale else 0.0
            if not math.isfinite(absolute) or not math.isfinite(scale):
                reason = "sampling_non_finite_error"
                result.differences.append({"reason": reason, "point": point.point_id})
            else:
                sample.absolute_error_mm, sample.relative_error = absolute, relative
                if absolute > tolerance.absolute and relative > tolerance.relative:
                    reason = reason or "sampled_value_difference"
                    result.differences.append(
                        {
                            "field": name,
                            "label": point.point_id,
                            "reason": "sampled_value_difference",
                            "absolute_error": absolute,
                            "relative_error": relative,
                        }
                    )
        samples.append(sample)
    coverage = _point_coverage(
        (
            sample.point,
            sample.left.value_mm is not None,
            sample.right.value_mm is not None,
            sample.absolute_error_mm is not None,
        )
        for sample in samples
    )
    target = len(samples)
    compared = sum(part.paired for part in coverage.values())
    max_absolute = max((sample.absolute_error_mm or 0.0 for sample in samples), default=0.0)
    max_relative = max((sample.relative_error or 0.0 for sample in samples), default=0.0)
    left_method, right_method = alignment.methods(displacement=True)
    mapping = left_method if left_method == right_method else "mixed-tetrahedral"
    status: Literal["failed", "passed", "unverified"] = (
        "failed" if result.differences else "passed" if compared == target else "unverified"
    )
    result.status = status
    result.alignment = {name: mapping}
    result.max_absolute_error, result.max_relative_error = max_absolute, max_relative
    result.compared_fields = [name] if compared else []
    result.unverified_fields = [name] if compared < target else []
    result.field_results = {
        name: FieldComparison(
            status=status,
            alignment=mapping,
            mapping=mapping,
            unit="mm",
            reason=reason or ("sampling_coverage_incomplete" if compared < target else None),
            compared_count=compared,
            left_coverage=sum(part.left_valid for part in coverage.values()) / target,
            right_coverage=sum(part.right_valid for part in coverage.values()) / target,
            max_absolute_error=max_absolute if compared else None,
            max_relative_error=max_relative if compared else None,
        )
    }
    result.common_points = CommonPointEvidence(
        samples=samples,
        left_method=left_method,
        right_method=right_method,
        coverage_by_field={name: coverage},
        **alignment.identity.model_dump(),
    )
    return result


def _compare_sampled_elements(
    left: dict[str, Any],
    right: dict[str, Any],
    result: BackendComparison,
    alignment: _PointAlignment,
    tolerance: SampledElementTolerance,
    names: tuple[str, ...],
) -> BackendComparison:
    left_sampler = ElementFieldSampler(left["fields"], names, tolerance.coordinate)
    right_sampler = ElementFieldSampler(right["fields"], names, tolerance.coordinate)
    thresholds = {name: tolerance.for_field(name) for name in names}
    failed: dict[str, str] = {}
    samples: list[ElementPointResult] = []
    for point, left_point, right_point in zip(
        alignment.plan.points, alignment.left, alignment.right, strict=True
    ):
        a, b = left_sampler.evaluate(left_point), right_sampler.evaluate(right_point)
        sample = ElementPointResult(point=point, left=a, right=b)
        for name, threshold in thresholds.items():
            if name not in a.values or name not in b.values:
                continue
            try:
                error = sampled_element_error(a.values[name], b.values[name])
            except ValueError as exc:
                failed[name] = "sampling_non_finite_error"
                result.differences.append(
                    {
                        "field": name,
                        "label": point.point_id,
                        "reason": failed[name],
                        "detail": str(exc),
                    }
                )
                continue
            sample.errors[name] = error
            if not threshold.accepts(error):
                failed.setdefault(name, "sampled_value_difference")
                result.differences.append(
                    {
                        "field": name,
                        "label": point.point_id,
                        "reason": "sampled_value_difference",
                        "absolute_error": error.absolute,
                        "relative_error": error.relative,
                    }
                )
        samples.append(sample)

    total = len(samples)
    left_method, right_method = alignment.methods(displacement=False)
    mapping = left_method if left_method == right_method else "mixed-tetrahedral"
    coverage_by_field = {}
    for name in names:
        coverage = _point_coverage(
            (
                sample.point,
                name in sample.left.values,
                name in sample.right.values,
                name in sample.errors,
            )
            for sample in samples
        )
        coverage_by_field[name] = coverage
        errors = [sample.errors[name] for sample in samples if name in sample.errors]
        if errors:
            result.compared_fields.append(name)
        if len(errors) < total:
            result.unverified_fields.append(name)
        result.alignment[name] = mapping
        result.field_results[name] = FieldComparison(
            status="failed"
            if name in failed
            else "unverified"
            if len(errors) < total
            else "passed",
            unit=POINT_FIELD_UNITS[name],
            mapping=mapping,
            alignment=mapping,
            reason=failed.get(name)
            or ("sampling_coverage_incomplete" if len(errors) < total else None),
            compared_count=len(errors),
            left_coverage=sum(part.left_valid for part in coverage.values()) / total,
            right_coverage=sum(part.right_valid for part in coverage.values()) / total,
            max_absolute_error=max((error.absolute for error in errors), default=None),
            max_relative_error=max((error.relative for error in errors), default=None),
        )
    result.status = "failed" if failed else "unverified" if result.unverified_fields else "passed"
    result.element_samples = ElementSamplingEvidence(
        samples=samples,
        left_method=left_method,
        right_method=right_method,
        coverage_by_field=coverage_by_field,
        **alignment.identity.model_dump(),
    )
    return result


def _strict_xyz(raw: Any) -> dict[str, tuple[float, float, float]] | None:
    if not isinstance(raw, dict) or not raw:
        return None
    result: dict[str, tuple[float, float, float]] = {}
    for label, point in raw.items():
        if (
            not isinstance(label, str)
            or not isinstance(point, (list, tuple))
            or len(point) != 3
            or not all(finite_value(component) for component in point)
        ):
            return None
        result[label] = (float(point[0]), float(point[1]), float(point[2]))
    return result


def _native_point_coordinates(
    result: dict[str, Any],
) -> dict[str, tuple[float, float, float]] | None:
    fields = result.get("fields")
    field = fields.get(POINT_COORDINATES) if isinstance(fields, dict) else None
    values = point_coordinate_rows(field)
    if values is None:
        return None
    history = result.get("field_history")
    if history is not None:
        identity = _solution_frame_identity(result)
        if not identity or not isinstance(history, list) or not history:
            return None
        name, sequence, increment, time = identity
        native = _native_frames(result)
        final_frame = native.get((name, increment)) or native.get((sequence, increment))
        if (
            final_frame is None
            or final_frame.get("frame_role") != "solution"
            or final_frame.get("total_time") != time
            or final_frame.get(POINT_COORDINATES) != field
        ):
            return None
    return _strict_xyz(values)


def _align_integration_points(
    left: dict[str, Any], right: dict[str, Any], coordinate_tolerance: float
) -> tuple[dict[str, str], str | None]:
    """只对齐同一物理案例、求解帧和四面体网格的实际积分点。"""

    physical_digest = left.get("physical_case_digest")
    if (
        not isinstance(physical_digest, str)
        or re.fullmatch(r"[0-9a-f]{64}", physical_digest) is None
        or physical_digest != right.get("physical_case_digest")
    ):
        return {}, "integration_point_physical_identity_missing"
    left_identity, right_identity = _solution_frame_identity(left), _solution_frame_identity(right)
    if left_identity is None or right_identity is None:
        return {}, "integration_point_frame_identity_missing"
    if left_identity[:3] != right_identity[:3] or not _matching_solution_times(
        left_identity[3], right_identity[3]
    ):
        return {}, "integration_point_frame_mismatch"
    if left.get("coordinate_system") != _GLOBAL_COORDINATE_SYSTEM:
        return {}, "integration_point_global_coordinates_unverified"
    left_mesh, right_mesh = _point_mesh(left), _point_mesh(right)
    if left_mesh is None or right_mesh is None:
        quadratic = any(
            isinstance(types, dict) and "C3D10" in types.values()
            for types in (left.get("element_types"), right.get("element_types"))
        )
        return {}, (
            "integration_point_c3d10_mesh_unverified"
            if quadratic
            else "integration_point_c3d4_mesh_unverified"
        )
    left_nodes, elements = left_mesh
    right_nodes, right_elements = right_mesh
    if (
        elements != right_elements
        or set(left_nodes) != set(right_nodes)
        or left.get("cad_mesh_sha256") != right.get("cad_mesh_sha256")
        or any(
            math.dist(point, right_nodes[label]) > coordinate_tolerance
            for label, point in left_nodes.items()
        )
    ):
        return {}, "integration_point_mesh_mismatch"
    left_xyz, right_xyz = _native_point_coordinates(left), _native_point_coordinates(right)
    if left_xyz is None or right_xyz is None:
        return {}, "integration_point_native_coordinates_missing"
    native_reference = tetrahedron_integration_points(len(next(iter(elements.values()))))
    labels = {
        f"{element}@ip{i}" for element in elements for i in range(1, len(native_reference) + 1)
    }
    if set(left_xyz) != labels or set(right_xyz) != labels:
        return {}, "integration_point_coordinate_coverage_incomplete"
    for element, connectivity in elements.items():
        left_cell, right_cell = (
            [nodes[node] for node in connectivity] for nodes in (left_nodes, right_nodes)
        )
        for index, weights in enumerate(native_reference, start=1):
            label = f"{element}@ip{index}"
            if (
                math.dist(left_xyz[label], right_xyz[label]) > coordinate_tolerance
                or math.dist(left_xyz[label], tetrahedron_point(left_cell, weights))
                > coordinate_tolerance
                or math.dist(right_xyz[label], tetrahedron_point(right_cell, weights))
                > coordinate_tolerance
            ):
                return {}, "integration_point_coordinate_mismatch"
    return {label: label for label in sorted(labels)}, None


def _point_values(field: dict[str, Any], quantity: str) -> dict[str, Any] | None:
    if quantity not in POINT_FIELD_UNITS or field.get("unit") != POINT_FIELD_UNITS[quantity]:
        return None
    if field.get("basis") != GLOBAL_CARTESIAN:
        return None
    if quantity != "strain_energy_density":
        selector = field.get("selector", "vector")
        if selector == "vector":
            canonical = canonical_point_tensor(field, quantity)
            return canonical["values"] if canonical else None
        if not isinstance(selector, str) or (
            tensor_axes(selector.strip(), quantity) is None
            and selector
            not in {"trace", "magnitude", "mises", "tresca", "max_principal", "min_principal"}
        ):
            return None
    # 标量请求场由原生分量推导；剪应变要求统一的张量定义。
    if quantity == "strain" and field.get("shear_convention") != "tensor":
        return None
    values = field["values"]
    return values if all(finite_value(value) for value in values.values()) else None


def _field_mapping_name(left: dict[str, Any] | None, right: dict[str, Any] | None) -> str | None:
    values = [
        str(field["mapping"])
        for field in (left, right)
        if isinstance(field, dict) and isinstance(field.get("mapping"), str)
    ]
    if not values:
        return None
    if len(set(values)) == 1:
        return values[0]
    return " <-> ".join(dict.fromkeys(values))


def _field_coverage(field: dict[str, Any] | None) -> float | None:
    if not isinstance(field, dict) or "coverage" not in field:
        return None
    try:
        value = float(field["coverage"])
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and 0.0 <= value <= 1.0 else None


def _mapping_coverage_mismatch(
    left: dict[str, Any], right: dict[str, Any], field_source: str
) -> str | None:
    if field_source != "mapped_fields":
        return None
    coverages = (_field_coverage(left), _field_coverage(right))
    complete_values = (left.get("complete"), right.get("complete"))
    if any(value is not None and value < 1.0 for value in coverages):
        return "mapping_incomplete"
    if any(value is False for value in complete_values):
        return "mapping_incomplete"
    return None


def _field_compared_count(name: str, compared: list[str]) -> int:
    return sum(1 for item in compared if item.startswith(f"{name}[") or item.startswith(f"{name}."))


def _field_semantics_mismatch(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any] | None:
    """返回两个字段的空间或单位契约冲突。

    原始场的位置或单位不一致时只能保持 ``unverified``；请求字段和统一语义
    字段的同类冲突属于比较契约失败。两侧都未声明单位时保留兼容行为。
    """

    left_location = str(left.get("location", ""))
    right_location = str(right.get("location", ""))
    if left_location != right_location:
        return {
            "reason": "field_location_mismatch",
            "left_location": left_location,
            "right_location": right_location,
        }
    left_unit = str(left.get("unit", ""))
    right_unit = str(right.get("unit", ""))
    if left_unit != right_unit and (left_unit or right_unit):
        return {
            "reason": "field_unit_mismatch",
            "left_unit": left_unit,
            "right_unit": right_unit,
        }
    for key in ("quantity", "component", "invariant", "selector"):
        left_value = left.get(key)
        right_value = right.get(key)
        if left_value is None and right_value is None:
            continue
        if left_value != right_value:
            return {
                "reason": f"field_{key}_mismatch",
                "left": left_value,
                "right": right_value,
            }
    return None


def _mesh_digests_match(left: dict[str, Any], right: dict[str, Any]) -> bool:
    left_digest = left.get("mesh_digest")
    right_digest = right.get("mesh_digest")
    left_computed = compute_mesh_digest(left)
    right_computed = compute_mesh_digest(right)
    if left_computed is None or right_computed is None:
        return False
    if left_computed != left_digest:
        return False
    if right_computed != right_digest:
        return False
    return isinstance(left_digest, str) and bool(left_digest) and left_digest == right_digest


def _result_contract_mismatches(
    left: dict[str, Any], right: dict[str, Any]
) -> list[dict[str, Any]]:
    """检查结果级单位和坐标契约是否一致。

    适配器结果通常携带案例级 ``units`` 和 ``coordinate_system``。两侧只要
    有一侧声明了这些字段，就必须同时声明并保持完全一致；缺失或不一致时
    不进入场量数值比较。两侧都未提供元数据时保留兼容行为，适用于脱离
    案例契约的低层比较工具。
    """

    missing = object()
    mismatches: list[dict[str, Any]] = []
    for key in ("units", "coordinate_system"):
        left_value = left.get(key, missing)
        right_value = right.get(key, missing)
        if left_value is missing and right_value is missing:
            continue
        if left_value is missing or right_value is missing:
            mismatches.append(
                {
                    "reason": f"{key}_missing",
                    "left": None if left_value is missing else left_value,
                    "right": None if right_value is missing else right_value,
                }
            )
            continue
        if not isinstance(left_value, dict) or not isinstance(right_value, dict):
            mismatches.append(
                {
                    "reason": f"{key}_invalid",
                    "left": left_value,
                    "right": right_value,
                }
            )
            continue
        if left_value != right_value:
            mismatches.append(
                {
                    "reason": f"{key}_mismatch",
                    "left": left_value,
                    "right": right_value,
                }
            )
    return mismatches


def compare_support_reactions(
    left: dict[str, Any] | None,
    right: dict[str, Any] | None,
    *,
    nodes: dict[int, Vec3],
    constrained: set[DofKey],
    tolerance: FieldErrorTolerance,
    on_violation: Callable[[SupportReactionDifference], None] | None = None,
) -> SupportReactionComparison:
    """比较约束平动分量；按节点和分量顺序交付各个可比较的超限项。"""

    if not constrained or any(
        label not in nodes or not 1 <= dof <= 3 for label, dof in constrained
    ):
        raise ValueError("支承反力比较需要同网格中的平动约束。")
    left_values, left_issue = support_reaction_values(left, constrained)
    right_values, right_issue = support_reaction_values(right, constrained)
    common = left_values.keys() & right_values.keys()
    expected = len(constrained)
    report = SupportReactionComparison(
        status="unverified",
        expected_dofs=expected,
        compared_dofs=len(common),
        left_coverage=len(left_values) / expected,
        right_coverage=len(right_values) / expected,
        left_issue=left_issue,
        right_issue=right_issue,
    )
    for label, dof in sorted(common):
        a, b = left_values[label, dof], right_values[label, dof]
        error = abs(a - b)
        if not math.isfinite(error):
            report.reason = "nonfinite_support_reaction_difference"
            return report
        scale = max(abs(a), abs(b), tolerance.absolute)
        relative = error / scale if scale else 0.0
        exceeds = error > tolerance.absolute and relative > tolerance.relative
        if exceeds:
            report.exceeded_dofs += 1
        maximum = report.max_difference is None or error > report.max_difference.absolute_error_n
        largest = exceeds and (
            report.largest_violation is None or error > report.largest_violation.absolute_error_n
        )
        if maximum or largest or (exceeds and on_violation is not None):
            difference = SupportReactionDifference(
                node=label,
                position_mm=nodes[label],
                dof=dof,
                left_n=a,
                right_n=b,
                absolute_error_n=error,
                relative_error=relative,
            )
            if maximum:
                report.max_difference = difference
            if largest:
                report.largest_violation = difference
            if exceeds and on_violation is not None:
                on_violation(difference)
    if report.largest_violation == report.max_difference:
        report.largest_violation = None
    if common == constrained:
        report.status = "failed" if report.exceeded_dofs else "passed"
    else:
        report.reason = "incomplete_support_reaction_coverage"
    return report


def support_reaction_values(
    field: dict[str, Any] | None, constrained: set[DofKey]
) -> tuple[dict[DofKey, float], str | None]:
    """读取约束自由度上的原生节点反力，报告单位、分量和覆盖问题。"""

    if field is None:
        return {}, "missing_reaction_force_field"
    if not isinstance(field, dict):
        return {}, "invalid_nodal_reaction_semantics"
    components = field.get("components")
    values = field.get("values")
    if (
        field.get("location") != "node"
        or field.get("unit") != "N"
        or not isinstance(components, list)
        or [str(component).lower() for component in components] != ["rf1", "rf2", "rf3"]
        or not isinstance(values, dict)
    ):
        return {}, "invalid_nodal_reaction_semantics"
    samples: dict[DofKey, float] = {}
    for label, dof in constrained:
        vector = values.get(str(label))
        if isinstance(vector, list) and len(vector) == 3 and finite_value(vector[dof - 1]):
            samples[label, dof] = float(vector[dof - 1])
    return samples, "missing_or_invalid_reaction_components" if len(samples) != len(
        constrained
    ) else None


def evaluate_reaction_balance(
    result: dict[str, Any],
    model: ModelParams,
    *,
    tolerance: ComparisonTolerance | None = None,
) -> EquilibriumReport:
    """校核支撑反力合力是否平衡可计算的外加载荷合力。

    CalculiX 采用求解输入中的离散载荷与原生支承反力；CAD 实体核对面网格
    和约束自由度。通用结果只能按已知载荷区域计算合力，缺少必要证据时
    保持 ``unverified``。
    """

    selected_tolerance = tolerance or ComparisonTolerance()
    load_types = [load.type.value for load in model.loads]
    if result.get("success") is False or result.get("success") == "failed":
        return EquilibriumReport(
            status="failed",
            load_types=load_types,
            tolerance=selected_tolerance,
            reason="求解结果失败，不能进行反力平衡校核。",
        )
    if result.get("success") is not True:
        return EquilibriumReport(
            status="unverified",
            load_types=load_types,
            tolerance=selected_tolerance,
            reason="结果缺少 success=true，不能作为已完成求解结果校核。",
        )
    applied: tuple[float, float, float] | None
    force_scale: float | None = None
    source = "fields.reaction_force + mesh coordinates + model loads"
    if is_cad_solid_model(model):
        source = "fields.reaction_force + CAD mesh boundary map"
        try:
            boundary = prepare_cad_static(model)
        except (OSError, ValueError) as exc:
            return EquilibriumReport(
                status="unverified",
                load_types=load_types,
                tolerance=selected_tolerance,
                source=source,
                reason=str(exc),
            )
        if result.get("cad_mesh_sha256") != boundary.mesh_sha256:
            return EquilibriumReport(
                status="unverified",
                load_types=load_types,
                tolerance=selected_tolerance,
                source=source,
                reason="结果缺少一致的 CAD 网格 SHA-256。",
            )
        applied = boundary.applied_resultant
        force_scale = boundary.reference_force_n
        reaction = _cad_reaction_resultant(result, boundary)
    elif (basis := _compiled_reaction_basis(result)) is not None:
        source = "CalculiX INP *CLOAD and *BOUNDARY + FRD FORC"
        applied, reaction, force_scale = basis
    else:
        applied, load_reason = _applied_load_resultant(model)
        if applied is None:
            return EquilibriumReport(
                status="unverified",
                load_types=load_types,
                tolerance=selected_tolerance,
                source=source,
                reason=_reaction_unavailable(result) or load_reason,
            )
        reaction = _result_reaction_resultant(result, model)
    if reaction is None:
        return EquilibriumReport(
            status="unverified",
            load_types=load_types,
            applied_resultant=applied,
            reference_force_n=force_scale,
            tolerance=selected_tolerance,
            source=source,
            reason=_reaction_unavailable(result) or "结果缺少完整的支撑反力场或对应节点坐标。",
        )
    residual = (
        reaction[0] + applied[0],
        reaction[1] + applied[1],
        reaction[2] + applied[2],
    )
    absolute_error = max(abs(value) for value in residual)
    if force_scale is None:
        force_scale = max(map(abs, (*applied, *reaction)))
    scale = max(force_scale, selected_tolerance.absolute)
    relative_error = absolute_error / scale if scale else 0.0
    passed = (
        absolute_error <= selected_tolerance.absolute
        or relative_error <= selected_tolerance.relative
    )
    return EquilibriumReport(
        status="passed" if passed else "failed",
        load_types=load_types,
        applied_resultant=applied,
        reaction_resultant=reaction,
        reference_force_n=force_scale,
        residual=residual,
        max_absolute_error=absolute_error,
        max_relative_error=relative_error,
        tolerance=selected_tolerance,
        source=source,
        reason=None if passed else "支撑反力合力未达到载荷平衡阈值。",
    )


def _applied_load_resultant(
    model: ModelParams,
) -> tuple[tuple[float, float, float] | None, str | None]:
    total = [0.0, 0.0, 0.0]
    for load in model.loads:
        direction = _unit_vector(load.direction)
        if direction is None:
            return None, f"载荷 {load.region} 的方向无法归一化。"
        factor: float | None
        if load.type is LoadType.FORCE:
            factor = load.magnitude
        elif load.type is LoadType.LINE_LOAD:
            length = model.geometry.dimensions.get("length")
            if model.geometry.type.value != "beam" or length is None:
                return None, "线载荷缺少可计算的梁长度。"
            factor = load.magnitude * length
        elif load.type is LoadType.PRESSURE:
            area = _known_pressure_area(model, load.region)
            if area is None:
                return None, f"压力区域 {load.region} 的面积未在当前契约中定义。"
            factor = load.magnitude * area
        else:
            return None, f"载荷类型 {load.type.value} 没有可计算的合力契约。"
        for index, component in enumerate(direction):
            total[index] += factor * component
    if not all(math.isfinite(value) for value in total):
        return None, "外加载荷合力不是有限数值。"
    return (total[0], total[1], total[2]), None


def _known_pressure_area(model: ModelParams, region: str) -> float | None:
    dimensions = model.geometry.dimensions
    key = region.strip().lower().replace("-", "_").replace(" ", "_")
    if model.geometry.type.value == "plate" and key in {
        "top_surface",
        "surface",
        "plate",
        "all",
    }:
        # 孔口不承受面压力；缺少离散载荷时不能用外包矩形面积替代。
        if (
            "hole_radius" in dimensions
            or dimensions.get("hole_count", 0.0) >= 1.0
            or "slot_length" in dimensions
            or dimensions.get("slot_count", 0.0) >= 1.0
        ):
            return None
        length, width = dimensions.get("length"), dimensions.get("width")
        return None if length is None or width is None else length * width
    if model.geometry.type.value == "solid" and key in {
        "end_face",
        "right_end",
        "free_end",
    }:
        width, height = dimensions.get("width"), dimensions.get("height")
        return None if width is None or height is None else width * height
    return None


def _cad_reaction_resultant(
    result: dict[str, Any], boundary: CADStaticBoundaries
) -> tuple[float, float, float] | None:
    """按求解器输入的约束自由度求和，核对全部支撑节点位置和场覆盖。"""

    fields = result.get("fields")
    reaction = fields.get("reaction_force") if isinstance(fields, dict) else None
    if not isinstance(reaction, dict) or reaction.get("source") not in {
        "RF",
        "FORC - generated CLOAD",
    }:
        return None
    values = _finite_vectors(reaction.get("values"))
    points = _node_coordinates(result.get("nodes"))
    forces: tuple[list[float], list[float], list[float]] = ([], [], [])
    for label, dof in sorted(boundary.constrained):
        vector = values.get(str(label), ())
        point = points.get(str(label))
        if (
            len(vector) < 3
            or point is None
            or not native_node_matches(boundary.nodes[label], point)
        ):
            return None
        forces[dof - 1].append(vector[dof - 1])
    return (math.fsum(forces[0]), math.fsum(forces[1]), math.fsum(forces[2]))


def _reaction_unavailable(result: dict[str, Any]) -> str | None:
    fields = result.get("fields")
    external = fields.get("external_force") if isinstance(fields, dict) else None
    reason = external.get("reaction_unavailable") if isinstance(external, dict) else None
    return reason if isinstance(reason, str) else None


def _compiled_reaction_basis(
    result: dict[str, Any],
) -> tuple[tuple[float, float, float], tuple[float, float, float], float] | None:
    """读取适配器按原生输入和完整反力场求得的两个合力。"""

    fields = result.get("fields")
    reaction = fields.get("reaction_force") if isinstance(fields, dict) else None
    if not isinstance(reaction, dict) or reaction.get("source") != "FORC - generated CLOAD":
        return None
    basis = reaction.get("balance_basis")
    if not isinstance(basis, dict):
        return None
    vectors = _finite_vectors(basis)
    applied = vectors.get("applied_resultant", ())
    support = vectors.get("reaction_resultant", ())
    scale = basis.get("reference_force_n")
    if len(applied) != 3 or len(support) != 3 or not finite_value(scale) or scale < 0.0:
        return None
    return (
        (applied[0], applied[1], applied[2]),
        (support[0], support[1], support[2]),
        float(scale),
    )


def _result_reaction_resultant(
    result: dict[str, Any], model: ModelParams
) -> tuple[float, float, float] | None:
    basis = _compiled_reaction_basis(result)
    if basis is not None:
        return basis[1]
    fields = result.get("fields")
    reaction = fields.get("reaction_force") if isinstance(fields, dict) else None
    values = reaction.get("values") if isinstance(reaction, dict) else None
    vectors = {
        label: vector for label, vector in _finite_vectors(values).items() if len(vector) >= 3
    }
    nodes = _node_coordinates(result.get("nodes"))
    if not nodes:
        nodes = _node_coordinates(result.get("mesh_nodes"))
    if model.geometry.type is GeometryType.SOLID:
        # 矩形实体在 x 最小端面约束平动。缺一个固定端反力也不能以剩余节点代算。
        if not any(
            bc.type in {BCType.FIXED, BCType.ENCASTRE}
            and canonical_region_name(bc.region) == "x_min"
            and {"ux", "uy", "uz"}.issubset(dof.strip().lower() for dof in bc.dofs)
            and all(value == 0 for value in bc.values)
            for bc in model.bcs
        ):
            return None
        input_nodes = _node_coordinates(result.get("mesh_nodes")) or nodes
        labels = axial_end_nodes(input_nodes, upper=False)
        if not labels or any(
            len(vectors.get(label, ())) != 3
            or label not in nodes
            or not native_node_matches(input_nodes[label], nodes[label])
            for label in labels
        ):
            return None
        return _sum_vectors(vectors, labels)
    support_labels = _support_reaction_labels(vectors, nodes, model)
    if support_labels:
        return _sum_vectors(vectors, support_labels)
    return _root_resultant(vectors, nodes)


def _support_reaction_labels(
    vectors: dict[str, tuple[float, ...]],
    nodes: dict[str, tuple[float, float, float]],
    model: ModelParams,
) -> list[str] | None:
    """返回当前边界契约对应的支撑节点，无法确定时返回 ``None``。"""

    if model.geometry.type is not GeometryType.PLATE:
        return None
    regions = {_normalized_region(boundary.region) for boundary in model.bcs}
    if not regions.intersection({"all_edges", "all_boundaries", "boundary", "edges"}):
        return None
    common = set(vectors) & set(nodes)
    if not common:
        return None
    points = [nodes[label] for label in common]
    x_values = [point[0] for point in points]
    y_values = [point[1] for point in points]
    tolerance = max(
        1.0e-8, max(max(x_values) - min(x_values), max(y_values) - min(y_values)) * 1.0e-8
    )
    x_min, x_max = min(x_values), max(x_values)
    y_min, y_max = min(y_values), max(y_values)
    labels = [
        label
        for label in common
        if (
            abs(nodes[label][0] - x_min) <= tolerance
            or abs(nodes[label][0] - x_max) <= tolerance
            or abs(nodes[label][1] - y_min) <= tolerance
            or abs(nodes[label][1] - y_max) <= tolerance
        )
    ]
    return labels or None


def _sum_vectors(
    vectors: dict[str, tuple[float, ...]], labels: list[str]
) -> tuple[float, float, float] | None:
    if not labels:
        return None
    resultant = [0.0, 0.0, 0.0]
    for label in labels:
        vector = vectors[label]
        for index in range(min(len(vector), 3)):
            resultant[index] += vector[index]
    return (resultant[0], resultant[1], resultant[2])


def _normalized_region(value: str) -> str:
    return value.strip().lower().replace("-", "_").replace(" ", "_")


def _unit_vector(value: tuple[float, float, float]) -> tuple[float, float, float] | None:
    norm = math.sqrt(sum(component * component for component in value))
    if not math.isfinite(norm) or norm <= 1.0e-12:
        return None
    return (value[0] / norm, value[1] / norm, value[2] / norm)


def _pairs_cover_fields(
    pairs: dict[str, str], left_values: dict[str, Any], right_values: dict[str, Any]
) -> bool:
    """要求坐标映射覆盖两侧实际场值。"""

    return set(left_values).issubset(pairs) and set(right_values).issubset(set(pairs.values()))


def derive_comparison_fields(
    result: dict[str, Any],
    *,
    elastic_modulus: float,
    poisson_ratio: float,
    model: ModelParams | None = None,
) -> dict[str, dict[str, Any]]:
    """从两个适配器均可得到的原始场生成统一语义比较字段。

    返回的应力字段为全场绝对最大分量，能量字段按各向同性线弹性本构从
    应力重建应变能密度摘要。反力字段按模型的支撑区域汇总，CAD 实体需有
    对应模型与面网格映射。缺少字段所需证据时不生成该摘要。
    """

    if not math.isfinite(elastic_modulus) or elastic_modulus <= 0.0:
        raise ValueError("elastic_modulus 必须是正的有限数。")
    if not math.isfinite(poisson_ratio) or not -1.0 < poisson_ratio < 0.5:
        raise ValueError("poisson_ratio 必须位于 (-1, 0.5)。")
    fields = result.get("fields")
    if not isinstance(fields, dict):
        return {}
    derived: dict[str, dict[str, Any]] = {}
    stress = fields.get("stress")
    stress_values = stress.get("values") if isinstance(stress, dict) else None
    stress_vectors = _finite_vectors(stress_values)
    if stress_vectors:
        stress_numbers = [item for vector in stress_vectors.values() for item in vector]
        derived["stress_max_abs"] = {
            "location": "global",
            "unit": "MPa",
            "values": {"max_abs": max(abs(item) for item in stress_numbers)},
            "summary": {"max_abs": max(abs(item) for item in stress_numbers)},
            "source": "fields.stress",
            "derivation": "全场应力分量绝对最大值",
        }
        energy_density = [
            _strain_energy_density(vector, elastic_modulus, poisson_ratio)
            for vector in stress_vectors.values()
        ]
        derived["strain_energy_density"] = {
            "location": "global",
            "unit": "N/mm^2",
            "values": {
                "max_abs": max(energy_density),
                "mean": sum(energy_density) / len(energy_density),
            },
            "summary": {
                "max_abs": max(energy_density),
                "mean": sum(energy_density) / len(energy_density),
            },
            "source": "fields.stress",
            "derivation": "各向同性线弹性本构的 0.5*sigma:epsilon",
        }
    if model is not None and is_cad_solid_model(model):
        equilibrium = evaluate_reaction_balance(result, model)
        root = equilibrium.reaction_resultant
        basis = "CAD 面网格约束自由度的反力合力"
        source = equilibrium.source
    elif "cad_mesh_sha256" in result:
        root = None
        basis = source = ""
    elif model is not None:
        root = _result_reaction_resultant(result, model)
        basis = "模型支撑区域的反力合力"
        source = "fields.reaction_force + nodes"
    else:
        reaction = fields.get("reaction_force")
        reaction_values = reaction.get("values") if isinstance(reaction, dict) else None
        root = _root_resultant(
            _finite_vectors(reaction_values), _node_coordinates(result.get("nodes"))
        )
        basis = "最大跨度方向最小坐标边界区域反力合力"
        source = "fields.reaction_force + nodes"
    if root is not None:
        derived["reaction_resultant"] = {
            "location": "support_boundary",
            "unit": "N",
            "values": {"fx": root[0], "fy": root[1], "fz": root[2]},
            "source": source,
            "derivation": basis,
        }
    return derived


def _finite_vectors(values: Any) -> dict[str, tuple[float, ...]]:
    if not isinstance(values, dict):
        return {}
    vectors: dict[str, tuple[float, ...]] = {}
    for label, value in values.items():
        if not isinstance(value, (list, tuple)):
            continue
        try:
            vector = tuple(float(item) for item in value)
        except (TypeError, ValueError):
            continue
        if vector and all(math.isfinite(item) for item in vector):
            vectors[str(label)] = vector
    return vectors


def _strain_energy_density(
    stress: tuple[float, ...], elastic_modulus: float, poisson_ratio: float
) -> float:
    if len(stress) < 3:
        raise ValueError("应力场至少需要三个正应力分量。")
    sxx, syy, szz = stress[:3]
    shear = stress[3:6]
    value = (
        sxx * sxx
        + syy * syy
        + szz * szz
        - 2.0 * poisson_ratio * (sxx * syy + syy * szz + szz * sxx)
    ) / (2.0 * elastic_modulus)
    if len(shear) == 3:
        value += (1.0 + poisson_ratio) / elastic_modulus * sum(item * item for item in shear)
    if value < -1.0e-12:
        raise ValueError("重建的应变能密度不能为负。")
    return max(0.0, value)


def _root_resultant(
    vectors: dict[str, tuple[float, ...]], nodes: dict[str, tuple[float, float, float]]
) -> tuple[float, float, float] | None:
    if not vectors or not nodes:
        return None
    common = set(vectors) & set(nodes)
    if not common:
        return None
    spans = [
        max(nodes[label][index] for label in common) - min(nodes[label][index] for label in common)
        for index in range(3)
    ]
    axis = max(range(3), key=lambda index: spans[index])
    minimum = min(nodes[label][axis] for label in common)
    tolerance = max(1.0e-8, max(spans) * 1.0e-8)
    labels = [label for label in common if abs(nodes[label][axis] - minimum) <= tolerance]
    if not labels:
        return None
    return _sum_vectors(vectors, labels)


def _coordinate_pairs(
    left: dict[str, Any],
    right: dict[str, Any],
    tolerance: float,
    *,
    location: str = "node",
) -> dict[str, str]:
    """按节点或单元质心坐标建立一一对应，禁止直接比较标签。"""

    coordinate_key = "element_centroids" if location == "element_centroid" else "nodes"
    left_nodes = _node_coordinates(left.get(coordinate_key))
    right_nodes = _node_coordinates(right.get(coordinate_key))
    if not left_nodes or not right_nodes:
        return {}
    # 取三个投影中候选最少的坐标区间，再按实际三维距离判定。
    indices = [sorted(right_nodes, key=lambda label: right_nodes[label][axis]) for axis in range(3)]
    projections = [[right_nodes[label][axis] for label in ids] for axis, ids in enumerate(indices)]
    available = set(right_nodes)
    pairs: dict[str, str] = {}
    for left_label, left_point in sorted(left_nodes.items()):
        if not available:
            break
        windows = [
            (
                bisect_left(values, math.nextafter(coordinate - tolerance, -math.inf)),
                bisect_right(values, math.nextafter(coordinate + tolerance, math.inf)),
            )
            for coordinate, values in zip(left_point, projections, strict=True)
        ]
        axis = min(range(3), key=lambda i: windows[i][1] - windows[i][0])
        lo, hi = windows[axis]
        match = None
        for index in range(lo, hi):
            label = indices[axis][index]
            if label not in available or math.dist(left_point, right_nodes[label]) > tolerance:
                continue
            if match is not None:
                # 容差内存在多个可用候选时没有确定的物理对应关系。
                return {}
            match = label
        if match is not None:
            pairs[left_label] = match
            available.remove(match)
    return pairs


def _node_coordinates(value: Any) -> dict[str, tuple[float, float, float]]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, tuple[float, float, float]] = {}
    for label, point in value.items():
        if not isinstance(point, (list, tuple)) or len(point) != 3:
            continue
        try:
            coordinates = (
                float(point[0]),
                float(point[1]),
                float(point[2]),
            )
        except (TypeError, ValueError):
            continue
        if all(math.isfinite(item) for item in coordinates):
            result[str(label)] = coordinates
    return result


def _compare_aligned_values(
    field: str,
    left_values: dict[str, Any],
    right_values: dict[str, Any],
    pairs: dict[str, str],
    tolerance: ComparisonTolerance,
    alignment: str = "node-coordinate",
) -> tuple[list[str], list[dict[str, Any]], float, float] | None:
    aligned = _compare_value_maps(
        field,
        [
            (left_label, right_label, left_values[left_label], right_values[right_label])
            for left_label, right_label in pairs.items()
            if left_label in left_values and right_label in right_values
        ],
        tolerance,
        alignment,
    )
    return aligned if aligned[0] else None


def _compare_value_maps(
    field: str,
    values: list[tuple[str, str, Any, Any]],
    tolerance: ComparisonTolerance,
    alignment: str,
) -> tuple[list[str], list[dict[str, Any]], float, float]:
    compared: list[str] = []
    differences: list[dict[str, Any]] = []
    max_abs = 0.0
    max_rel = 0.0
    for left_label, right_label, left_value, right_value in values:
        left_items = _flatten(left_value)
        right_items = _flatten(right_value)
        if len(left_items) != len(right_items):
            continue
        compared.append(f"{field}[{left_label}<->{right_label}]")
        for index, (left_item, right_item) in enumerate(zip(left_items, right_items, strict=True)):
            absolute = abs(left_item - right_item)
            scale = max(abs(left_item), abs(right_item), tolerance.absolute)
            relative = absolute / scale if scale else 0.0
            max_abs = max(max_abs, absolute)
            max_rel = max(max_rel, relative)
            if absolute > tolerance.absolute and relative > tolerance.relative:
                differences.append(
                    {
                        "field": field,
                        "label": left_label,
                        "right_label": right_label,
                        "component": index,
                        "left": left_item,
                        "right": right_item,
                        "absolute_error": absolute,
                        "relative_error": relative,
                        "alignment": alignment,
                    }
                )
    return compared, differences, max_abs, max_rel


def _line_coordinate_values(
    left: dict[str, Any],
    right: dict[str, Any],
    left_values: dict[str, Any],
    right_values: dict[str, Any],
    *,
    left_field: dict[str, Any],
    right_field: dict[str, Any],
    field_name: str,
    coordinate_tolerance: float,
) -> tuple[list[tuple[str, str, Any, Any]], str] | None:
    """对称聚合每个梁截面，只比较双方都完整覆盖的轴向位置。"""

    left_nodes = _node_coordinates(left.get("nodes"))
    right_nodes = _node_coordinates(right.get("nodes"))
    if not left_nodes or not right_nodes or not _is_line_mesh(left_nodes, right_nodes):
        return None
    magnitude = (
        field_name == "displacement"
        and left_field.get("selector") == right_field.get("selector") == "magnitude"
    )
    if magnitude:
        left_raw = _raw_node_vectors(left, "displacement")
        right_raw = _raw_node_vectors(right, "displacement")
        # 先平均截面位移向量，再取幅值，避免把截面转动计为中心线平移。
        if not left_raw.keys() >= left_values.keys() or not right_raw.keys() >= right_values.keys():
            return None
        left_sections = _line_station_means(left_nodes, {k: left_raw[k] for k in left_values})
        right_sections = _line_station_means(right_nodes, {k: right_raw[k] for k in right_values})
    else:
        left_sections = _line_station_means(left_nodes, left_values)
        right_sections = _line_station_means(right_nodes, right_values)
    if len(left_sections) < 2 or len(left_sections) != len(right_sections):
        return None
    pairs: list[tuple[str, str, Any, Any]] = []
    for (lx, lv), (rx, rv) in zip(left_sections, right_sections, strict=True):
        if abs(lx - rx) > coordinate_tolerance or len(lv) != len(rv):
            return None
        if magnitude:
            pairs.append((f"x={lx:g}", f"x={rx:g}", math.hypot(*lv), math.hypot(*rv)))
        else:
            pairs.append((f"x={lx:g}", f"x={rx:g}", lv, rv))
    return pairs, "line-coordinate-centerline" if magnitude else "line-coordinate"


def _line_station_means(
    nodes: dict[str, tuple[float, float, float]], values: dict[str, Any]
) -> list[tuple[float, list[float]]]:
    """按全局 X 坐标归并梁的截面节点，同一截面使用相同维数的场向量。"""

    if not nodes.keys() >= values.keys():
        return []
    groups: dict[float, list[list[float]]] = {}
    for label, value in values.items():
        try:
            components = _flatten(value)
        except (TypeError, ValueError):
            return []
        if not components or not all(math.isfinite(item) for item in components):
            return []
        groups.setdefault(round(nodes[label][0], 8), []).append(components)
    sections = []
    for x, vectors in sorted(groups.items()):
        width = len(vectors[0])
        if any(len(vector) != width for vector in vectors):
            return []
        means = [sum(vector[index] for vector in vectors) / len(vectors) for index in range(width)]
        sections.append((x, means))
    return sections


def _raw_node_vectors(result: dict[str, Any], field_name: str) -> dict[str, tuple[float, ...]]:
    fields = result.get("fields")
    if not isinstance(fields, dict):
        return {}
    field = fields.get(field_name)
    if not isinstance(field, dict) or not isinstance(field.get("values"), dict):
        return {}
    vectors: dict[str, tuple[float, ...]] = {}
    for label, value in field["values"].items():
        if not isinstance(value, (list, tuple)):
            continue
        try:
            vector = tuple(float(item) for item in value)
        except (TypeError, ValueError):
            continue
        if vector and all(math.isfinite(item) for item in vector):
            vectors[str(label)] = vector
    return vectors


def _is_line_mesh(
    left: dict[str, tuple[float, float, float]],
    right: dict[str, tuple[float, float, float]],
) -> bool:
    spans = []
    for nodes in (left, right):
        values = [
            max(point[index] for point in nodes.values())
            - min(point[index] for point in nodes.values())
            for index in range(3)
        ]
        if values[0] <= 0.0 or max(values[1:]) > values[0] * 0.1:
            return False
        spans.append(values[0])
    return abs(spans[0] - spans[1]) <= max(spans) * 1.0e-6


def _compare_summaries(
    field: str,
    left: Any,
    right: Any,
    tolerance: ComparisonTolerance,
) -> tuple[list[str], list[dict[str, Any]], float, float] | None:
    if not isinstance(left, dict) or not isinstance(right, dict):
        return None
    # 网格不同会改变节点数量和极值位置；跨工具只比较可解释的场量幅值与均值。
    keys = sorted((set(left) & set(right)) & {"max_abs", "mean"})
    if not keys:
        return None
    compared: list[str] = []
    differences: list[dict[str, Any]] = []
    max_abs = 0.0
    max_rel = 0.0
    for key in keys:
        left_value = _finite_number(left[key])
        right_value = _finite_number(right[key])
        absolute = abs(left_value - right_value)
        scale = max(abs(left_value), abs(right_value), tolerance.absolute)
        relative = absolute / scale if scale else 0.0
        label = f"summary[{key}]"
        compared.append(f"{field}.{label}")
        max_abs = max(max_abs, absolute)
        max_rel = max(max_rel, relative)
        if absolute > tolerance.absolute and relative > tolerance.relative:
            differences.append(
                {
                    "field": field,
                    "label": label,
                    "component": 0,
                    "left": left_value,
                    "right": right_value,
                    "absolute_error": absolute,
                    "relative_error": relative,
                    "alignment": "summary",
                }
            )
    return compared, differences, max_abs, max_rel


def _finite_number(value: Any) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("结果字段值必须是有限数字。")
    return number


def _flatten(value: Any) -> list[float]:
    if isinstance(value, (list, tuple)):
        return [float(item) for item in value]
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return [float(value)]
    raise ValueError("结果字段值必须是有限数字或数字数组。")
