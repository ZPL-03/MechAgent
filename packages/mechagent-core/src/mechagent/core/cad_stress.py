"""用 Lamé 平面应变解评价圆筒网格的原生积分点应力。"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from itertools import chain
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from mechagent.core.cad_mesh import CADStaticBoundaries
from mechagent.core.field_sampling import ElementFieldSampler
from mechagent.core.integration_points import TENSOR_AXES
from mechagent.core.models import ElementType, SimulationCase
from mechagent.core.results import CaseEndFrame, case_end_frames
from mechagent.core.tetrahedral import Vec3, tetrahedron_integration_geometry

PRESSURE_STRESS_RMS_RELATIVE = 0.05
PRESSURE_STRESS_RMS_FLOOR_MPA = 1.0e-5
NATIVE_STRESS_COORDINATE_TOLERANCE_MM = 1.0e-4


@dataclass(frozen=True)
class LamePlaneStrain:
    """均匀各向同性圆筒、外壁自由、轴向平面应变下的应力常数。"""

    a: float
    b: float
    poisson: float

    @classmethod
    def from_pressure(
        cls, inner_radius: float, outer_radius: float, pressure: float, poisson: float
    ) -> LamePlaneStrain:
        a = pressure * inner_radius**2 / (outer_radius**2 - inner_radius**2)
        return cls(a, a * outer_radius**2, poisson)

    def scaled(self, scale: float) -> LamePlaneStrain:
        return LamePlaneStrain(scale * self.a, scale * self.b, self.poisson)

    def stress(self, x: float, y: float) -> tuple[float, ...]:
        radius_squared = x * x + y * y
        # 径向和环向主应力旋转到全局笛卡尔轴；轴向应变为零。
        hoop = self.b / radius_squared
        normal = hoop * (y * y - x * x) / radius_squared
        shear = -2.0 * hoop * x * y / radius_squared
        return (self.a + normal, self.a - normal, 2.0 * self.poisson * self.a, shear, 0.0, 0.0)


def pressure_stress_rms_limit(pressure_mpa: float) -> float:
    return max(PRESSURE_STRESS_RMS_FLOOR_MPA, pressure_mpa * PRESSURE_STRESS_RMS_RELATIVE)


class NativeStressPeak(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    label: str
    xyz_mm: Vec3
    component: str
    actual_mpa: float
    reference_mpa: float
    error_mpa: float


class NativeStressDistribution(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    point_count: int
    quadrature_volume_mm3: float
    component_rms_mpa: float
    weighted_component_rms_mpa: float
    weighted_p95_point_max_mpa: float
    peak: NativeStressPeak


class NativePressureStressFrame(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    step: str
    total_time: float
    pressure_mpa: float
    rms_limit_mpa: float
    status: Literal["passed", "failed", "unverified"]
    expected_points: int
    verified_points: int
    issues: dict[str, int]
    whole: NativeStressDistribution | None = None
    bore_band: NativeStressDistribution | None = None
    outside_band: NativeStressDistribution | None = None


# 每行保留体积权重、六分量平方和和该点最大分量误差。
_Observation = tuple[float, float, float]
_Point = tuple[str, int, Vec3, float]


def evaluate_cylinder_native_stress(
    case: SimulationCase,
    mesh: CADStaticBoundaries,
    result: dict[str, Any],
    *,
    inner_radius_mm: float,
    outer_radius_mm: float,
    bore_band_outer_radius_mm: float,
    pressure_mpa: float,
) -> list[NativePressureStressFrame]:
    """核对各分析步的完整积分点场，在同一坐标与解析应力比较。"""

    if not 0.0 < inner_radius_mm < bore_band_outer_radius_mm < outer_radius_mm:
        raise ValueError("内壁带外缘应位于圆筒内外半径之间。")
    if not math.isfinite(pressure_mpa) or pressure_mpa <= 0.0:
        raise ValueError("圆筒参考内压必须为正的有限值。")
    if any(step.increments != 1 for step in case.load_steps):
        raise ValueError("圆筒原生应力评价仅接受单增量静力步。")
    # FRD 累计时间有有效数字舍入；原生帧必须与声明的单增量计划一致。
    frames = case_end_frames(case, result.get("field_history"), output_schedule_time_rtol=5.1e-6)
    reference = LamePlaneStrain.from_pressure(
        inner_radius_mm, outer_radius_mm, pressure_mpa, case.model.material.nu
    )
    positions: dict[str, _Point] = {}
    for element, connectivity in sorted(mesh.elements.items()):
        geometry = [mesh.nodes[node] for node in connectivity]
        for ordinal, (xyz, weight) in enumerate(
            tetrahedron_integration_geometry(geometry), start=1
        ):
            label = f"{element}@ip{ordinal}"
            if not math.isfinite(weight) or weight <= 0.0 or not all(map(math.isfinite, xyz)):
                raise ValueError(f"积分点 {label} 的求解坐标或体积权重无效。")
            positions[label] = (str(element), ordinal, xyz, weight)
    if not positions:
        raise ValueError("求解网格没有积分点。")
    return [
        _evaluate_frame(
            frame,
            positions,
            reference.scaled(frame.step.load_scale),
            pressure_mpa * frame.step.load_scale,
            bore_band_outer_radius_mm,
            quadratic=mesh.element_type is ElementType.C3D10,
        )
        for frame in frames
    ]


def _evaluate_frame(
    frame: CaseEndFrame,
    positions: dict[str, _Point],
    reference: LamePlaneStrain,
    pressure: float,
    band_radius: float,
    *,
    quadratic: bool,
) -> NativePressureStressFrame:
    sampler = ElementFieldSampler(frame.fields, ("stress",), NATIVE_STRESS_COORDINATE_TOLERANCE_MM)
    issues = Counter(
        {
            f"unexpected_labels:{name}": n
            for name, n in sampler.unexpected_labels(positions.keys()).items()
        }
    )
    records: dict[bool, list[_Observation]] = {True: [], False: []}
    peaks: dict[bool, NativeStressPeak] = {}
    for label, (element, ordinal, planned_xyz, weight) in positions.items():
        point = sampler.native(element, ordinal, planned_xyz, quadratic=quadratic)
        if issue := point.issue or point.field_issues.get("stress"):
            issues[issue] += 1
            continue
        xyz, actual = point.integration_point_xyz_mm, point.values.get("stress")
        assert xyz is not None and isinstance(actual, tuple)
        radius = math.hypot(xyz[0], xyz[1])
        if radius <= 0.0:
            issues["invalid_reference_radius"] += 1
            continue
        target = reference.stress(xyz[0], xyz[1])
        delta = tuple(abs(value - exact) for value, exact in zip(actual, target, strict=True))
        squared = math.fsum(value * value for value in delta)
        peak_idx = max(range(len(delta)), key=delta.__getitem__)
        max_error = delta[peak_idx]
        if not math.isfinite(weight * squared):
            issues["non_finite_error"] += 1
            continue
        # 内壁带使用固定物理半径，不随局部尺寸场或网格密度改变。
        in_band = radius <= band_radius
        records[in_band].append((weight, squared, max_error))
        if in_band not in peaks or max_error > peaks[in_band].error_mpa:
            peaks[in_band] = NativeStressPeak(
                label=label,
                xyz_mm=xyz,
                component="s" + TENSOR_AXES[peak_idx],
                actual_mpa=actual[peak_idx],
                reference_mpa=target[peak_idx],
                error_mpa=max_error,
            )

    assert frame.total_time is not None  # 单增量计划已经核对累计时间。
    limit = pressure_stress_rms_limit(pressure)
    report = NativePressureStressFrame(
        step=frame.step.step_id,
        total_time=frame.total_time,
        pressure_mpa=pressure,
        rms_limit_mpa=limit,
        status="unverified",
        expected_points=len(positions),
        verified_points=sum(map(len, records.values())),
        issues=dict(issues),
    )
    if not all(records.values()):
        report.issues["empty_radial_band"] = sum(not region for region in records.values())
    if report.issues:
        return report
    report.whole = _distribution(
        list(chain.from_iterable(records.values())),
        max(peaks.values(), key=lambda value: value.error_mpa),
    )
    report.bore_band = _distribution(records[True], peaks[True])
    report.outside_band = _distribution(records[False], peaks[False])
    report.status = "passed" if report.whole.component_rms_mpa <= limit else "failed"
    return report


def _distribution(rows: list[_Observation], peak: NativeStressPeak) -> NativeStressDistribution:
    volume = math.fsum(weight for weight, _, _ in rows)
    threshold = 0.95 * volume
    # 取累积体积达到 95% 时的点误差；加密区不会仅因积分点更多而获得更大权重。
    cumulative = 0.0
    p95 = 0.0
    for weight, _, worst in sorted(rows, key=lambda row: row[2]):
        cumulative += weight
        p95 = worst
        if cumulative >= threshold:
            break
    return NativeStressDistribution(
        point_count=len(rows),
        quadrature_volume_mm3=volume,
        component_rms_mpa=math.sqrt(math.fsum(squared for _, squared, _ in rows) / (6 * len(rows))),
        weighted_component_rms_mpa=math.sqrt(
            math.fsum(weight * squared for weight, squared, _ in rows) / (6 * volume)
        ),
        weighted_p95_point_max_mpa=p95,
        peak=peak,
    )
