"""以同一 CAD 连续模型的目标节点和积分点为位置，评估方向性场传递。"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from itertools import chain
from typing import Any, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field

from mechagent.core.boundary_sampling import BoundaryLocator, BoundaryPoint
from mechagent.core.cad_mesh import CADStaticBoundaries
from mechagent.core.compare import (
    FieldErrorTolerance,
    SampledElementTolerance,
    _matching_solution_times,
    _prepare_sampling_meshes,
    _sampling_schedule_issues,
    _SamplingMesh,
    _step_records,
)
from mechagent.core.exceptions import SolverError
from mechagent.core.field_sampling import (
    ElementFieldSampler,
    LocatedPoint,
    PointDisplacement,
    SampledFieldError,
    SampledFieldValue,
    TetrahedronLocator,
    sampled_element_error,
)
from mechagent.core.integration_points import POINT_FIELD_UNITS, finite_value
from mechagent.core.models import ElementType
from mechagent.core.results import validate_cad_result_mesh
from mechagent.core.tetrahedral import Vec3, tetrahedron_integration_geometry

_Status = Literal["passed", "failed", "unverified"]
_Location = Literal["node", "integration_point"]
_DISPLACEMENT = "displacement"
_UNITS = {_DISPLACEMENT: "mm", **POINT_FIELD_UNITS}


class TransferMeshIdentity(BaseModel):
    """一侧的单元类型、实际求解网格和归属摘要。"""

    model_config = ConfigDict(extra="forbid")

    element_type: ElementType
    mesh_digest: str
    cad_mesh_sha256: str
    cad_sampling_digest: str


class TransferCoverage(BaseModel):
    """目标取值覆盖及仅按有效配对计算的误差。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    planned: int
    source_valid: int
    target_valid: int
    paired: int
    out_of_tolerance: int
    error_invalid: int
    source_issues: dict[str, int]
    target_issues: dict[str, int]
    target_measure_mm3: float | None
    paired_measure_mm3: float | None
    max_absolute_error: float | None
    max_relative_error: float | None
    rms_absolute_error: float | None


class TransferFieldReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: _Status
    target_location: _Location
    unit: str
    coverage: TransferCoverage
    parts: dict[str, TransferCoverage]


class BoundaryDisplacementReport(BaseModel):
    """仅汇总严格源域外的目标节点，不与同坐标结果合并。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    status: _Status
    coverage: TransferCoverage
    max_distance_mm: float | None


class EnergyIntegral(BaseModel):
    """一个材料分区的离散体积与应变能。积分点缺项时保留覆盖数。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    status: Literal["complete", "incomplete", "overflow"]
    planned: int
    valid: int
    volume_mm3: float | None
    energy_n_mm: float | None


class PartitionEnergyBalance(BaseModel):
    """比较源场在两套网格上的积分，目标原生场独立列出。"""

    model_config = ConfigDict(extra="forbid")

    status: _Status
    source_native: EnergyIntegral
    mapped: EnergyIntegral
    target_native: EnergyIntegral
    conservation_error: SampledFieldError | None


class TransferFrameReport(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    step_id: str
    sequence: int
    frame_index: Literal[1] = 1
    source_time: float
    target_time: float
    fields: dict[str, TransferFieldReport]
    boundary_displacement: BoundaryDisplacementReport | None = None
    partition_energy: dict[str, PartitionEnergyBalance] | None = None


class MeshTransferReport(BaseModel):
    """同一物理案例的一次源网格到目标网格的对照。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1, 2, 3] = 3
    status: _Status
    source: TransferMeshIdentity | None = None
    target: TransferMeshIdentity | None = None
    cad_physics_digest: str | None = None
    cad_continuum_digest: str | None = None
    displacement_tolerance: FieldErrorTolerance
    element_tolerance: SampledElementTolerance
    energy_tolerance: FieldErrorTolerance | None = None
    boundary_distance_mm: float | None = Field(default=None, gt=0.0, allow_inf_nan=False)
    frames: list[TransferFrameReport] = Field(default_factory=list)
    issues: list[dict[str, Any]] = Field(default_factory=list)


class BoundaryDisplacementSample(TypedDict):
    cad_face_ids: tuple[str, ...]
    source_xyz_mm: Vec3 | None
    distance_mm: float | None
    source_weights: tuple[tuple[str, float], ...]
    source_value_mm: Vec3 | None
    source_issue: str | None
    target_issue: str | None
    error: dict[str, float] | None
    out_of_tolerance: bool


class _MeshTransferSample(TypedDict):
    """一条目标位置记录；原生文件不随映射改变。"""

    sequence: int
    frame_index: int
    target_location: _Location
    target_id: str
    part_ids: tuple[str, ...]
    xyz_mm: Vec3
    target_native_xyz_mm: Vec3 | None
    measure_mm3: float | None
    source_element: str | None
    source_weights: tuple[tuple[str, float], ...]
    source_values: dict[str, SampledFieldValue]
    target_values: dict[str, SampledFieldValue]
    source_issues: dict[str, str]
    target_issues: dict[str, str]
    errors: dict[str, dict[str, float]]
    out_of_tolerance: list[str]
    error_invalid: list[str]


class MeshTransferSample(_MeshTransferSample, total=False):
    source_energy_projection: dict[str, Any]
    boundary_displacement: BoundaryDisplacementSample


@dataclass
class _Tally:
    planned: int = 0
    paired: int = 0
    exceeded: int = 0
    invalid_error: int = 0
    total_weight: float = 0.0
    paired_weight: float = 0.0
    maximum: float = 0.0
    relative: float = 0.0
    rms: float = 0.0
    source_issues: Counter[str] = field(default_factory=Counter)
    target_issues: Counter[str] = field(default_factory=Counter)

    def update(
        self,
        weight: float,
        source_issue: str | None,
        target_issue: str | None,
        error: SampledFieldError | None,
        exceeded: bool,
    ) -> None:
        self.planned += 1
        self.total_weight += weight
        if source_issue is not None:
            self.source_issues[source_issue] += 1
        if target_issue is not None:
            self.target_issues[target_issue] += 1
        if error is not None:
            self.paired += 1
            self.exceeded += exceeded
            paired_weight = self.paired_weight + weight
            # 递推 RMS 避免对大数值的误差直接求平方。
            self.rms = math.hypot(
                self.rms * math.sqrt(self.paired_weight / paired_weight),
                error.absolute * math.sqrt(weight / paired_weight),
            )
            self.paired_weight = paired_weight
            self.maximum = max(self.maximum, error.absolute)
            self.relative = max(self.relative, error.relative)
        elif source_issue is None and target_issue is None:
            self.invalid_error += 1

    @property
    def status(self) -> _Status:
        if self.exceeded or self.invalid_error:
            return "failed"
        return "passed" if self.planned > 0 and self.paired == self.planned else "unverified"

    def coverage(self, *, weighted: bool) -> TransferCoverage:
        return TransferCoverage(
            planned=self.planned,
            source_valid=self.planned - self.source_issues.total(),
            target_valid=self.planned - self.target_issues.total(),
            paired=self.paired,
            out_of_tolerance=self.exceeded,
            error_invalid=self.invalid_error,
            source_issues=dict(self.source_issues),
            target_issues=dict(self.target_issues),
            target_measure_mm3=self.total_weight if weighted else None,
            paired_measure_mm3=self.paired_weight if weighted else None,
            max_absolute_error=self.maximum if self.paired else None,
            max_relative_error=self.relative if self.paired else None,
            rms_absolute_error=self.rms if self.paired else None,
        )


@dataclass(frozen=True)
class _TargetPoint:
    label: str
    xyz: Vec3
    parts: frozenset[str]
    element: str | None = None
    ordinal: int = 0
    measure: float | None = None


@dataclass
class _EnergyIntegral:
    planned: int = 0
    valid: int = 0
    volume: float = 0.0
    energy: float = 0.0
    correction: float = 0.0

    def add(self, measure: float, density: SampledFieldValue | None) -> None:
        self.planned += 1
        self.volume += measure
        if isinstance(density, float):
            self.valid += 1
            # 补偿求和保留小单元贡献，每个分区只维护累加值。
            term = density * measure - self.correction
            total = self.energy + term
            self.correction = (total - self.energy) - term
            self.energy = total

    def result(self) -> EnergyIntegral:
        finite = math.isfinite(self.energy) and math.isfinite(self.volume)
        complete = finite and self.planned > 0 and self.valid == self.planned
        return EnergyIntegral(
            status="overflow" if not finite else "complete" if complete else "incomplete",
            planned=self.planned,
            valid=self.valid,
            volume_mm3=self.volume if math.isfinite(self.volume) else None,
            energy_n_mm=self.energy if complete else None,
        )


@dataclass
class _PartitionEnergy:
    source: _EnergyIntegral = field(default_factory=_EnergyIntegral)
    mapped: _EnergyIntegral = field(default_factory=_EnergyIntegral)
    target: _EnergyIntegral = field(default_factory=_EnergyIntegral)

    def balance(self, tolerance: FieldErrorTolerance) -> PartitionEnergyBalance:
        source, mapped, target = self.source.result(), self.mapped.result(), self.target.result()
        error = _field_error(source.energy_n_mm, mapped.energy_n_mm)
        status: _Status = "unverified"
        if "overflow" in (source.status, mapped.status):
            status = "failed"
        elif error is not None:
            status = "passed" if tolerance.accepts(error) else "failed"
        return PartitionEnergyBalance(
            status=status,
            source_native=source,
            mapped=mapped,
            target_native=target,
            conservation_error=error,
        )


@dataclass
class _Frame:
    sequence: int
    step_id: str
    source_time: float
    target_time: float
    source_displacement: Any
    target_displacement: Any
    source_points: ElementFieldSampler
    target_points: ElementFieldSampler
    energy: dict[str, _PartitionEnergy] = field(default_factory=dict)
    boundary_tally: _Tally | None = None
    boundary_max_distance_mm: float | None = None
    totals: dict[str, _Tally] = field(default_factory=lambda: {name: _Tally() for name in _UNITS})
    part_totals: dict[str, dict[str, _Tally]] = field(
        default_factory=lambda: {name: {} for name in _UNITS}
    )

    def report(self, energy_tolerance: FieldErrorTolerance | None) -> TransferFrameReport:
        fields = {}
        for name, tally in self.totals.items():
            weighted = name != _DISPLACEMENT
            fields[name] = TransferFieldReport(
                status=tally.status,
                target_location="integration_point" if weighted else "node",
                unit=_UNITS[name],
                coverage=tally.coverage(weighted=weighted),
                parts={
                    part: part_tally.coverage(weighted=weighted)
                    for part, part_tally in sorted(self.part_totals[name].items())
                },
            )
        return TransferFrameReport(
            sequence=self.sequence,
            step_id=self.step_id,
            source_time=self.source_time,
            target_time=self.target_time,
            fields=fields,
            partition_energy=(
                {
                    part: tally.balance(energy_tolerance)
                    for part, tally in sorted(self.energy.items())
                }
                if energy_tolerance is not None
                else None
            ),
            boundary_displacement=(
                BoundaryDisplacementReport(
                    status=self.boundary_tally.status,
                    coverage=self.boundary_tally.coverage(weighted=False),
                    max_distance_mm=self.boundary_max_distance_mm,
                )
                if self.boundary_tally is not None
                else None
            ),
        )


def compare_backend_mesh_fields(
    source: dict[str, Any],
    target: dict[str, Any],
    *,
    displacement_tolerance: FieldErrorTolerance,
    element_tolerance: SampledElementTolerance,
    source_mesh: CADStaticBoundaries | None = None,
    target_mesh: CADStaticBoundaries | None = None,
    boundary_distance_mm: float | None = None,
    energy_tolerance: FieldErrorTolerance | None = None,
    emit: Callable[[MeshTransferSample], None] | None = None,
) -> MeshTransferReport:
    """对照每个目标节点的位移和每个目标积分点的原生单元场。

    几何查询按物理位置执行一次，所有求解帧复用定位权重。emit 按位置输出各帧
    已配对值和缺项；省略时只保留摘要。单元场由源单元内重建，目标值按原生
    积分点号读取。提供 CAD 求解网格时，用核对后的输入坐标定位，并保留结果
    坐标用于追溯。缺少任何目标值或源定位时，该物理量不判为通过。可选的
    CAD 表面位移对应只对源域外的目标节点计算，单列覆盖和距离。
    """

    report = MeshTransferReport(
        status="unverified",
        displacement_tolerance=displacement_tolerance,
        element_tolerance=element_tolerance,
        boundary_distance_mm=boundary_distance_mm,
        energy_tolerance=energy_tolerance,
    )
    meshes, early = _prepare_sampling_meshes(source, target)
    if meshes is None:
        report.status, report.issues = early
        return report
    report.cad_physics_digest = meshes.identity.cad_physics_digest
    report.cad_continuum_digest = meshes.identity.cad_continuum_digest
    report.source = _side_identity(source, meshes.left)
    report.target = _side_identity(target, meshes.right)

    frames, issues = _paired_frames(source, target, element_tolerance.coordinate)
    if issues:
        report.status = "failed"
        report.issues = [{"reason": "transfer_frames_invalid", "detail": issue} for issue in issues]
        return report

    # 先核完两侧网格和全部目标积分点几何，再开始发布逐点记录。
    try:
        src = _reference_geometry(source, meshes.left, source_mesh)
        dst = _reference_geometry(target, meshes.right, target_mesh)
        _node_parts(src, "源")
        source_ips: set[str] = set()
        if energy_tolerance is not None:
            for frame in frames:
                frame.energy = {
                    part: _PartitionEnergy()
                    for part in set(src.parts.values()) | set(dst.parts.values())
                }
        for point in _integration_targets(src):
            source_ips.add(point.label)
            if energy_tolerance is not None:
                assert point.element is not None and point.measure is not None
                for frame in frames:
                    native = frame.source_points.native(
                        point.element,
                        point.ordinal,
                        point.xyz,
                        quadratic=src.family is ElementType.C3D10,
                    )
                    frame.energy[src.parts[point.element]].source.add(
                        point.measure, native.values.get("strain_energy_density")
                    )
        dst_parts = _node_parts(dst, "目标")
        integration_points = tuple(_integration_targets(dst))
        math.fsum(point.measure for point in integration_points if point.measure is not None)
        locator = TetrahedronLocator(src.nodes, src.elements, src.parts)
        surface = None
        if boundary_distance_mm is not None:
            if source_mesh is None or target_mesh is None:
                raise ValueError("CAD 表面位移对应需要两侧求解网格的面片映射。")
            surface = BoundaryLocator(source_mesh, target_mesh)
            for frame in frames:
                frame.boundary_tally = _Tally()
    except (ArithmeticError, SolverError, ValueError) as exc:
        report.status = "failed"
        report.issues = [{"reason": "transfer_mesh_invalid", "detail": str(exc)}]
        return report

    target_ips = {point.label for point in integration_points}
    for frame in frames:
        for side, sampler, planned in (
            ("source", frame.source_points, source_ips),
            ("target", frame.target_points, target_ips),
        ):
            if extras := sampler.unexpected_labels(planned):
                report.issues.append(
                    {
                        "reason": "unexpected_integration_points",
                        "side": side,
                        "step_id": frame.step_id,
                        "field_counts": extras,
                    }
                )
    if report.issues:
        report.status = "failed"
        return report

    thresholds = {
        _DISPLACEMENT: displacement_tolerance,
        **{name: element_tolerance.for_field(name) for name in POINT_FIELD_UNITS},
    }
    quadratic = dst.family is ElementType.C3D10
    nodes = (
        _TargetPoint(label, dst.nodes[label], frozenset(dst_parts[label]))
        for label in sorted(dst.nodes)
    )
    for point in chain(nodes, integration_points):
        located = locator.locate(point.xyz, point.parts, require_interior=point.element is not None)
        boundary = None
        if (
            surface is not None
            and boundary_distance_mm is not None
            and point.element is None
            and located.issue == "outside_mesh"
        ):
            boundary = surface.locate(point.label, point.xyz, point.parts, boundary_distance_mm)
        for frame in frames:
            _sample_target(
                point, located, frame, quadratic, thresholds, meshes.right.nodes, emit, boundary
            )
    report.frames = [frame.report(energy_tolerance) for frame in frames]
    statuses = {
        item.status for frame_result in report.frames for item in frame_result.fields.values()
    }
    for frame_result in report.frames:
        if frame_result.partition_energy is not None:
            statuses.update(balance.status for balance in frame_result.partition_energy.values())
            if any(
                balance.target_native.status == "overflow"
                for balance in frame_result.partition_energy.values()
            ):
                report.issues.append(
                    {"reason": "target_energy_overflow", "step_id": frame_result.step_id}
                )
                statuses.add("failed")
    report.status = (
        "failed" if "failed" in statuses else "passed" if statuses == {"passed"} else "unverified"
    )
    return report


def _side_identity(result: dict[str, Any], mesh: _SamplingMesh) -> TransferMeshIdentity:
    return TransferMeshIdentity(
        element_type=mesh.family,
        mesh_digest=result["mesh_digest"],
        cad_mesh_sha256=result["cad_mesh_sha256"],
        cad_sampling_digest=result["cad_sampling_digest"],
    )


def _paired_frames(
    source: dict[str, Any], target: dict[str, Any], coordinate: float
) -> tuple[list[_Frame], list[str]]:
    raw_source, source_issues = _step_records(source, "sampled_element_fields")
    raw_target, target_issues = _step_records(target, "sampled_element_fields")
    issues = [
        *(f"source:{issue}" for issue in source_issues),
        *(f"target:{issue}" for issue in target_issues),
        *_sampling_schedule_issues(source, raw_source, side="source"),
        *_sampling_schedule_issues(target, raw_target, side="target"),
    ]
    if issues:
        return [], issues
    a = {(row["sequence"], row["step_id"]): row for row in raw_source}
    b = {(row["sequence"], row["step_id"]): row for row in raw_target}
    if a.keys() != b.keys():
        return [], ["两侧分析步计划不一致。"]
    names = tuple(POINT_FIELD_UNITS)
    frames: list[_Frame] = []
    for sequence, name in sorted(a):
        row_a, row_b = (
            next(
                item
                for item in schedule[(sequence, name)]["frames"]
                if item["frame_role"] == "solution"
            )
            for schedule in (a, b)
        )
        ta, tb = row_a.get("total_time"), row_b.get("total_time")
        if not finite_value(ta) or not finite_value(tb) or not _matching_solution_times(ta, tb):
            issues.append(f"{name}[1]:求解帧累计时间缺失或不一致。")
            continue
        frames.append(
            _Frame(
                sequence,
                name,
                ta,
                tb,
                row_a["native_displacement"],
                row_b["native_displacement"],
                ElementFieldSampler(row_a["fields"], names, coordinate),
                ElementFieldSampler(row_b["fields"], names, coordinate),
            )
        )
    return frames, issues


def _reference_geometry(
    result: dict[str, Any], mesh: _SamplingMesh, reference: CADStaticBoundaries | None
) -> _SamplingMesh:
    if reference is None:
        return mesh
    validate_cad_result_mesh(result, reference)
    return replace(mesh, nodes={str(label): xyz for label, xyz in reference.nodes.items()})


def _node_parts(mesh: _SamplingMesh, side: str) -> dict[str, set[str]]:
    # 共享节点全局只计一次，各材料分区分别保留该节点。
    parts: dict[str, set[str]] = {}
    seen: set[frozenset[str]] = set()
    for cell, row in mesh.elements.items():
        connectivity = frozenset(row)
        if connectivity in seen:
            raise ValueError(f"{side}网格含有节点连接相同的单元 {cell}。")
        seen.add(connectivity)
        for node in row:
            parts.setdefault(node, set()).add(mesh.parts[cell])
    if parts.keys() != mesh.nodes.keys():
        raise ValueError(f"{side}网格包含未连接到单元的节点。")
    return parts


def _integration_targets(mesh: _SamplingMesh) -> Iterator[_TargetPoint]:
    # 目标单元使用求解器的原生积分规则。弯曲单元的积分权重和为离散体积估计。
    for element in sorted(mesh.elements, key=int):
        nodes = [mesh.nodes[node] for node in mesh.elements[element]]
        parts = frozenset((mesh.parts[element],))
        for ordinal, (xyz, measure) in enumerate(tetrahedron_integration_geometry(nodes), start=1):
            label = f"{element}@ip{ordinal}"
            if not all(map(math.isfinite, xyz)) or not math.isfinite(measure) or measure <= 0.0:
                raise ValueError(f"单元 {label} 的积分坐标或雅可比行列式无效。")
            yield _TargetPoint(label, xyz, parts, element, ordinal, measure)


def _sample_target(
    point: _TargetPoint,
    located: LocatedPoint,
    frame: _Frame,
    quadratic: bool,
    thresholds: dict[str, FieldErrorTolerance],
    target_nodes: dict[str, Vec3],
    emit: Callable[[MeshTransferSample], None] | None,
    boundary: BoundaryPoint | None,
) -> None:
    left: dict[str, SampledFieldValue] = {}
    right: dict[str, SampledFieldValue] = {}
    issues_left: dict[str, str] = {}
    issues_right: dict[str, str] = {}
    names: tuple[str, ...]
    native_xyz: Vec3 | None
    boundary_sample = None
    if point.element is None:
        native_xyz = target_nodes[point.label]
        names = (_DISPLACEMENT,)
        u = located.evaluate(frame.source_displacement)
        v = LocatedPoint(node_weights=((point.label, 1.0),)).evaluate(frame.target_displacement)
        if boundary is not None:
            boundary_sample = _sample_boundary(boundary, frame, v, thresholds[_DISPLACEMENT])
        for value, values, issues in ((u, left, issues_left), (v, right, issues_right)):
            if value.value_mm is not None:
                values[_DISPLACEMENT] = value.value_mm
            elif value.issue is not None:
                issues[_DISPLACEMENT] = value.issue
    else:
        names = tuple(POINT_FIELD_UNITS)
        a = frame.source_points.evaluate(located)
        b = frame.target_points.native(point.element, point.ordinal, point.xyz, quadratic=quadratic)
        native_xyz = b.integration_point_xyz_mm
        left, right = a.values, b.values
        if frame.energy:
            assert point.measure is not None
            balance = frame.energy[next(iter(point.parts))]
            balance.mapped.add(point.measure, left.get("strain_energy_density"))
            balance.target.add(point.measure, right.get("strain_energy_density"))
        issues_left.update(a.field_issues if a.issue is None else dict.fromkeys(names, a.issue))
        issues_right.update(b.field_issues if b.issue is None else dict.fromkeys(names, b.issue))
    errors: dict[str, dict[str, float]] = {}
    exceeded: list[str] = []
    invalid: list[str] = []
    for name in names:
        error = _field_error(left.get(name), right.get(name))
        if error is None and name in left and name in right:
            invalid.append(name)
        fail = error is not None and not thresholds[name].accepts(error)
        if emit is not None and error is not None:
            errors[name] = error.model_dump()
            if fail:
                exceeded.append(name)
        update = (point.measure or 1.0, issues_left.get(name), issues_right.get(name), error, fail)
        frame.totals[name].update(*update)
        part_totals = frame.part_totals[name]
        for part in point.parts:
            if part not in part_totals:
                part_totals[part] = _Tally()
            part_totals[part].update(*update)
    if emit is not None:
        weights = located.node_weights
        if located.element_id is not None and point.element is not None:
            weights = tuple(
                (f"{located.element_id}@ip{i}", weight)
                for i, weight in enumerate(located.reconstruction_weights, start=1)
            )
        sample: MeshTransferSample = {
            "sequence": frame.sequence,
            "frame_index": 1,
            "target_location": "node" if point.element is None else "integration_point",
            "target_id": point.label,
            "part_ids": tuple(sorted(point.parts)),
            "xyz_mm": point.xyz,
            "target_native_xyz_mm": native_xyz,
            "measure_mm3": point.measure,
            "source_element": located.element_id,
            "source_weights": weights,
            "source_values": left,
            "target_values": right,
            "source_issues": issues_left,
            "target_issues": issues_right,
            "errors": errors,
            "out_of_tolerance": exceeded,
            "error_invalid": invalid,
        }
        if located.energy_projection is not None:
            sample["source_energy_projection"] = located.energy_projection.model_dump(mode="json")
        if boundary_sample is not None:
            sample["boundary_displacement"] = boundary_sample
        emit(sample)


def _sample_boundary(
    point: BoundaryPoint,
    frame: _Frame,
    target: PointDisplacement,
    tolerance: FieldErrorTolerance,
) -> BoundaryDisplacementSample:
    assert frame.boundary_tally is not None
    source = None
    source_issue: str | None = point.issue
    if source_issue is None:
        interpolated = LocatedPoint(node_weights=point.weights).evaluate(frame.source_displacement)
        source, source_issue = interpolated.value_mm, interpolated.issue
    error = _field_error(source, target.value_mm)
    exceeded = error is not None and not tolerance.accepts(error)
    frame.boundary_tally.update(1.0, source_issue, target.issue, error, exceeded)
    if point.distance_mm is not None:
        frame.boundary_max_distance_mm = max(
            frame.boundary_max_distance_mm or 0.0, point.distance_mm
        )
    return {
        "cad_face_ids": point.face_ids,
        "source_xyz_mm": point.source_xyz_mm,
        "distance_mm": point.distance_mm,
        "source_weights": point.weights,
        "source_value_mm": source,
        "source_issue": source_issue,
        "target_issue": target.issue,
        "error": error.model_dump() if error is not None else None,
        "out_of_tolerance": exceeded,
    }


def _field_error(
    source: SampledFieldValue | None, target: SampledFieldValue | None
) -> SampledFieldError | None:
    if source is None or target is None:
        return None
    try:
        return sampled_element_error(source, target)
    except (ArithmeticError, ValueError):
        return None
