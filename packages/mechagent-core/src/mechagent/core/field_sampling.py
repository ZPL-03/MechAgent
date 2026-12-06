"""在 CAD 四面体实体分区内定位采样点，读取位移及单元内的场量。"""

from __future__ import annotations

import math
from collections.abc import Iterable, Set
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from mechagent.core.integration_points import (
    GLOBAL_CARTESIAN,
    POINT_COORDINATES,
    POINT_FIELD_UNITS,
    PointTensorTransform,
    finite_value,
    integration_point_field,
    point_coordinate_rows,
)
from mechagent.core.spatial_index import BoundsTree, isoparametric_bounds
from mechagent.core.tetrahedral import (
    TETRAHEDRON_EDGES,
    Barycentric,
    Vec3,
    _cross,
    _dot,
    _minus,
    tetrahedron_integration_points,
    tetrahedron_jacobian,
    tetrahedron_point,
    tetrahedron_shape,
)

# 参考坐标的舍入带用于识别单元场边界，并限制二次逆映射的残差。
_WEIGHT_ROUNDOFF = 1.0e-12
# 归一化行列式的舍入裕量；同一量级用于拒绝无法稳定求逆的雅可比。
_DETERMINANT_ROUNDOFF = 1.0e-12
PointIssue = Literal[
    "outside_mesh",
    "quadratic_inverse_map_unverified",
    "different_part",
    "material_interface",
    "ambiguous_element",
    "element_boundary",
    "displacement_field_missing",
    "displacement_field_semantics_invalid",
    "displacement_node_missing_or_invalid",
]


class CommonPoint(BaseModel):
    """在未变形 CAD 全局坐标系内指定采样点及其实体分区。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    point_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    part_id: str = Field(min_length=1, max_length=256)
    xyz: Vec3

    @field_validator("xyz", mode="before")
    @classmethod
    def _finite_xyz(cls, value: Any) -> Vec3:
        point = _vector(value)
        if point is None:
            raise ValueError("xyz 必须包含三个有限的坐标值。")
        return point


class CommonPointPlan(BaseModel):
    """两侧网格使用相同的点集和坐标，重复点不计作独立证据。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    points: tuple[CommonPoint, ...] = Field(min_length=1, max_length=4096)

    @model_validator(mode="after")
    def _unique_points(self) -> CommonPointPlan:
        if len({point.point_id for point in self.points}) != len(self.points):
            raise ValueError("point_id 不能重复。")
        if len({(point.part_id, point.xyz) for point in self.points}) != len(self.points):
            raise ValueError("同一分区内的采样坐标不能重复。")
        return self


class PointDisplacement(BaseModel):
    """单侧的定位、插值结果或无法采样的原因。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    element_id: str | None = None
    value_mm: Vec3 | None = None
    issue: PointIssue | None = None


class CommonPointResult(BaseModel):
    """同一物理坐标处的求解位移差。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    point: CommonPoint
    left: PointDisplacement
    right: PointDisplacement
    absolute_error_mm: float | None = Field(default=None, ge=0.0)
    relative_error: float | None = Field(default=None, ge=0.0)


SampledFieldValue = float | tuple[float, ...]
_FieldIssue = Literal[
    "field_missing",
    "field_semantics_invalid",
    "integration_point_value_missing_or_invalid",
    "reconstructed_value_invalid",
]
_CoordinateIssue = Literal[
    "integration_point_coordinates_unverified",
    "integration_point_centroid_mismatch",
    "quadratic_integration_point_coordinate_mismatch",
]


class EnergyProjection(BaseModel):
    """积分点子四面体上的凸权重和无量纲权重空间距离。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    weights: tuple[float, ...]
    distance: float = Field(ge=0.0)


class ElementPointValues(BaseModel):
    """单侧容纳单元、求解器输出坐标和各物理量的取值状态。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    element_id: str | None = None
    integration_point_xyz_mm: Vec3 | None = None
    integration_points_mm: dict[str, Vec3] | None = None
    energy_projection: EnergyProjection | None = None
    values: dict[str, SampledFieldValue] = Field(default_factory=dict)
    issue: PointIssue | _CoordinateIssue | None = None
    field_issues: dict[str, _FieldIssue] = Field(default_factory=dict)


class SampledFieldError(BaseModel):
    """标量差值或对称张量差值的范数。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    absolute: float = Field(ge=0.0)
    relative: float = Field(ge=0.0)


def sampled_element_error(left: SampledFieldValue, right: SampledFieldValue) -> SampledFieldError:
    """位移使用欧氏范数；应力和应变的非对角分量在 Frobenius 范数中各计两次。"""

    if isinstance(left, tuple) and isinstance(right, tuple):
        diff = tuple(a - b for a, b in zip(left, right, strict=True))
        absolute = math.hypot(*diff, *diff[3:])
        scale = max(math.hypot(*left, *left[3:]), math.hypot(*right, *right[3:]))
    elif isinstance(left, float) and isinstance(right, float):
        absolute = abs(left - right)
        scale = max(abs(left), abs(right))
    else:
        raise ValueError("两侧场量类型不一致。")
    # 当两侧均为零时无相对差异；溢出不能视作通过。
    if not math.isfinite(absolute) or not math.isfinite(scale):
        raise ValueError("场量差值或范数超出数值范围。")
    return SampledFieldError(absolute=absolute, relative=absolute / scale if scale else 0.0)


class ElementPointResult(BaseModel):
    """在共同物理坐标处比较两侧各自的单元内场量。"""

    model_config = ConfigDict(extra="forbid")

    point: CommonPoint
    left: ElementPointValues
    right: ElementPointValues
    errors: dict[str, SampledFieldError] = Field(default_factory=dict)


@dataclass(frozen=True)
class _Tetrahedron:
    label: str
    part: str
    nodes: tuple[str, ...]
    origin: Vec3
    bounds_min: Vec3
    bounds_max: Vec3
    size: float
    inverse_rows: tuple[Vec3, Vec3, Vec3]
    linear_sign_guard: float
    local: tuple[Vec3, ...]

    @classmethod
    def from_nodes(
        cls, label: str, part: str, connectivity: tuple[str, ...], nodes: dict[str, Vec3]
    ) -> _Tetrahedron:
        points = [nodes[node] for node in connectivity]
        origin = points[0]
        edges = [_minus(point, origin) for point in points]
        size = max(math.hypot(*edge) for edge in edges[1:4])
        if not math.isfinite(size) or size == 0.0:
            raise ValueError(f"四面体 {label} 的坐标跨度无效。")
        local = tuple(_ratio(edge, size) for edge in edges)
        inverse = _inverse_columns(local[1], local[2], local[3])
        if inverse is None:
            raise ValueError(f"四面体 {label} 的顶点退化，无法定位。")
        rows, determinant = inverse
        minimum, maximum = isoparametric_bounds(
            points, 4, TETRAHEDRON_EDGES if len(points) == 10 else ()
        )
        return cls(
            label,
            part,
            connectivity,
            origin,
            minimum,
            maximum,
            size,
            rows,
            _DETERMINANT_ROUNDOFF / abs(determinant),
            local,
        )

    def weights(self, point: Vec3, nodes: dict[str, Vec3]) -> tuple[Barycentric | None, bool]:
        delta = _ratio(_minus(point, self.origin), self.size)
        a, b, c = (_dot(row, delta) for row in self.inverse_rows)
        affine = _barycentric(a, b, c)
        if len(self.nodes) == 4:
            # 包围盒内的归一化坐标有界；行列式越小，求逆后的符号误差带越宽。
            nearest = min(affine)
            if abs(nearest) <= self.linear_sign_guard:
                return _exact_linear_weights(point, (nodes[node] for node in self.nodes)), True
            return (affine if nearest > 0.0 else None), True
        barycentric = self._invert_quadratic(delta, affine)
        if barycentric is None:
            return None, False
        if min(barycentric) < -_WEIGHT_ROUNDOFF:
            return None, True
        # 二次形函数会放大舍入误差；先在参考域识别共用面和边，再求形函数。
        w0, w1, w2, w3 = (value if value > _WEIGHT_ROUNDOFF else 0.0 for value in barycentric)
        total = math.fsum((w0, w1, w2, w3))
        return (w0 / total, w1 / total, w2 / total, w3 / total), True

    def _invert_quadratic(self, delta: Vec3, guess: Barycentric) -> Barycentric | None:
        # 以顶点的仿射解为初值，用残差下降约束 Newton 步。
        current = guess
        for _ in range(20):
            residual = _minus(delta, tetrahedron_point(self.local, current))
            distance = math.hypot(*residual)
            if distance <= _WEIGHT_ROUNDOFF:
                return current
            inverse = _inverse_columns(*tetrahedron_jacobian(self.local, current))
            if inverse is None:
                return None
            rows, _ = inverse
            a, b, c = (_dot(row, residual) for row in rows)
            if not all(map(math.isfinite, (a, b, c))):
                return None
            for index in range(10):
                step = 0.5**index
                candidate = _barycentric(
                    current[1] + step * a, current[2] + step * b, current[3] + step * c
                )
                if math.hypot(*_minus(delta, tetrahedron_point(self.local, candidate))) < distance:
                    current = candidate
                    break
            else:
                return None
        return None


def _barycentric(a: float, b: float, c: float) -> Barycentric:
    return math.fsum((1.0, -a, -b, -c)), a, b, c


def _inverse_columns(a: Vec3, b: Vec3, c: Vec3) -> tuple[tuple[Vec3, Vec3, Vec3], float] | None:
    r1, r2, r3 = _cross(b, c), _cross(c, a), _cross(a, b)
    determinant = _dot(a, r1)
    if not math.isfinite(determinant) or abs(determinant) <= _DETERMINANT_ROUNDOFF:
        return None
    return (_ratio(r1, determinant), _ratio(r2, determinant), _ratio(r3, determinant)), determinant


def _exact_linear_weights(point: Vec3, vertices: Iterable[Vec3]) -> Barycentric | None:
    # 求解坐标是二进制有理数。统一分母后用整数核对有向体积，避免将域外点吸附到面上。
    ratios = [value.as_integer_ratio() for row in (*vertices, point) for value in row]
    denominator = max(d for _, d in ratios)
    scaled = [n * (denominator // d) for n, d in ratios]
    x, y, z = scaled[:3]
    a, b, c, p = ((scaled[i] - x, scaled[i + 1] - y, scaled[i + 2] - z) for i in range(3, 15, 3))
    volume = _integer_determinant(a, b, c)
    if not volume:
        raise ValueError("线性四面体的顶点退化，无法定位。")
    w1 = _integer_determinant(p, b, c)
    w2 = _integer_determinant(a, p, c)
    w3 = _integer_determinant(a, b, p)
    w0 = volume - w1 - w2 - w3
    if any(weight * volume < 0 for weight in (w0, w1, w2, w3)):
        return None
    return w0 / volume, w1 / volume, w2 / volume, w3 / volume


def _integer_determinant(
    a: tuple[int, int, int], b: tuple[int, int, int], c: tuple[int, int, int]
) -> int:
    x, y, z = b
    u, v, w = c
    return a[0] * (y * w - z * v) + a[1] * (z * u - x * w) + a[2] * (x * v - y * u)


def _nodal_displacement_values(field: Any) -> dict[str, Any] | None:
    """读取以毫米表示的全局节点位移，分量顺序为 x、y、z。"""
    if (
        not isinstance(field, dict)
        or field.get("location") != "node"
        or field.get("unit") != "mm"
        or field.get("basis", GLOBAL_CARTESIAN) != GLOBAL_CARTESIAN
        or field.get("components") not in (["ux", "uy", "uz"], ["U1", "U2", "U3"])
        or not isinstance(values := field.get("values"), dict)
    ):
        return None
    return values


def mean_nodal_ux(field: Any, node_ids: list[int]) -> float:
    """计算指定节点集合的等权平均 x 位移，每个标签须唯一且有完整位移。"""
    values = _nodal_displacement_values(field)
    if values is None:
        raise ValueError("平均位移需要全局坐标系下的三分量节点位移场，单位为 mm。")
    if not node_ids or any(type(node) is not int or node <= 0 for node in node_ids):
        raise ValueError("区域节点集合必须包含正整数标签。")
    if len(set(node_ids)) != len(node_ids):
        raise ValueError("区域节点集合包含重复标签。")
    components = []
    for node in node_ids:
        vector = _vector(values.get(str(node)))
        if vector is None:
            raise ValueError(f"区域节点 {node} 缺少有效的三分量位移。")
        components.append(vector[0])
    return math.fsum(components) / len(components)


@dataclass(frozen=True)
class LocatedPoint:
    """点在一个单元内的定位权重，可用于该网格的所有求解帧。"""

    issue: PointIssue | None = None
    element_id: str | None = None
    node_weights: tuple[tuple[str, float], ...] = ()
    point_coordinates_mm: tuple[Vec3, ...] = ()
    reconstruction_weights: tuple[float, ...] = ()
    energy_projection: EnergyProjection | None = None

    def evaluate(self, field: Any) -> PointDisplacement:
        if self.issue is not None:
            return PointDisplacement(issue=self.issue)
        if field is None:
            return PointDisplacement(element_id=self.element_id, issue="displacement_field_missing")
        values = _nodal_displacement_values(field)
        if values is None:
            return PointDisplacement(
                element_id=self.element_id, issue="displacement_field_semantics_invalid"
            )
        weighted_values: list[Vec3] = []
        for node, weight in self.node_weights:
            value = _vector(values.get(node))
            if value is None:
                return PointDisplacement(
                    element_id=self.element_id, issue="displacement_node_missing_or_invalid"
                )
            weighted_values.append((weight * value[0], weight * value[1], weight * value[2]))
        try:
            ux, uy, uz = (math.fsum(axis) for axis in zip(*weighted_values, strict=True))
        except OverflowError:
            return PointDisplacement(
                element_id=self.element_id, issue="displacement_node_missing_or_invalid"
            )
        return PointDisplacement(element_id=self.element_id, value_mm=(ux, uy, uz))


@dataclass(frozen=True)
class _FieldReader:
    values: dict[str, Any]
    transform: PointTensorTransform | None

    @classmethod
    def from_field(cls, field: dict[str, Any], name: str) -> _FieldReader | None:
        values = field.get("values")
        if (
            field.get("unit") != POINT_FIELD_UNITS[name]
            or field.get("basis") != GLOBAL_CARTESIAN
            or field.get("quantity", name) != name
            or not isinstance(values, dict)
        ):
            return None
        if name == "strain_energy_density":
            return cls(values, None) if field.get("components") in (None, [], ()) else None
        if field.get("selector", "vector") != "vector":
            return None
        transform = PointTensorTransform.from_field(field, name)
        return cls(values, transform) if transform is not None else None

    def read(self, label: str) -> SampledFieldValue | None:
        value = self.values.get(label)
        if self.transform is not None:
            return self.transform.value(value)
        return float(value) if finite_value(value) and value >= 0.0 else None


class ElementFieldSampler:
    """按原生帧解析字段元数据，只在被选中的单元访问积分点值。"""

    def __init__(self, fields: dict[str, Any], names: tuple[str, ...], coordinate: float):
        self.coordinates = point_coordinate_rows(fields.get(POINT_COORDINATES))
        self.coordinate_tolerance = coordinate
        self.readers: dict[str, _FieldReader] = {}
        self.field_issues: dict[str, _FieldIssue] = {}
        for name in names:
            field = integration_point_field(fields, name)
            if field is None:
                self.field_issues[name] = "field_missing"
            elif (reader := _FieldReader.from_field(field, name)) is None:
                self.field_issues[name] = "field_semantics_invalid"
            else:
                self.readers[name] = reader

    def unexpected_labels(self, planned: Set[str]) -> dict[str, int]:
        """统计原生场中没有对应求解网格位置的积分点号。"""

        rows = {name: reader.values for name, reader in self.readers.items()}
        if self.coordinates is not None:
            rows[POINT_COORDINATES] = self.coordinates
        return {
            name: count for name, values in rows.items() if (count := len(values.keys() - planned))
        }

    def native(
        self, element_id: str, ordinal: int, expected: Vec3, *, quadratic: bool
    ) -> ElementPointValues:
        """按目标单元和积分点号读取原始场，复核同帧坐标。"""

        label = f"{element_id}@ip{ordinal}"
        xyz, issue = self._checked_position(label, expected, quadratic=quadratic)
        result = ElementPointValues(
            element_id=element_id, integration_point_xyz_mm=xyz, issue=issue
        )
        if issue is None:
            self._read_values(result, (label,))
        return result

    def evaluate(self, point: LocatedPoint) -> ElementPointValues:
        if point.issue is not None:
            return ElementPointValues(issue=point.issue)
        assert point.element_id is not None and point.point_coordinates_mm
        labels = tuple(
            f"{point.element_id}@ip{i}" for i in range(1, len(point.point_coordinates_mm) + 1)
        )
        result = ElementPointValues(element_id=point.element_id)
        native: dict[str, Vec3] = {}
        for label, expected in zip(labels, point.point_coordinates_mm, strict=True):
            xyz, issue = self._checked_position(label, expected, quadratic=len(labels) > 1)
            if len(labels) == 1:
                result.integration_point_xyz_mm = xyz
            if issue is not None or xyz is None:
                result.issue = issue
                return result
            native[label] = xyz
        if len(labels) > 1:
            result.integration_points_mm = native
        result.energy_projection = point.energy_projection
        self._read_values(result, labels, point.reconstruction_weights)
        return result

    def _checked_position(
        self, label: str, expected: Vec3, *, quadratic: bool
    ) -> tuple[Vec3 | None, _CoordinateIssue | None]:
        xyz = _vector(self.coordinates.get(label)) if self.coordinates is not None else None
        if xyz is None:
            return None, "integration_point_coordinates_unverified"
        if math.dist(xyz, expected) > self.coordinate_tolerance:
            return xyz, (
                "quadratic_integration_point_coordinate_mismatch"
                if quadratic
                else "integration_point_centroid_mismatch"
            )
        return xyz, None

    def _read_values(
        self,
        result: ElementPointValues,
        labels: tuple[str, ...],
        weights: tuple[float, ...] | None = None,
    ) -> None:
        result.field_issues.update(self.field_issues)
        for name, reader in self.readers.items():
            values = [reader.read(label) for label in labels]
            present = [value for value in values if value is not None]
            if len(present) != len(labels):
                result.field_issues[name] = "integration_point_value_missing_or_invalid"
                continue
            coefficients = weights
            if name == "strain_energy_density" and result.energy_projection is not None:
                coefficients = result.energy_projection.weights
            value = present[0] if coefficients is None else _reconstruct(present, coefficients)
            if value is None or (isinstance(value, float) and value < 0.0):
                result.field_issues[name] = "reconstructed_value_invalid"
            else:
                result.values[name] = value


def _reconstruct(
    values: list[SampledFieldValue], weights: tuple[float, ...]
) -> SampledFieldValue | None:
    def combine(components: tuple[float, ...]) -> float:
        return math.fsum(value * weight for value, weight in zip(components, weights, strict=True))

    try:
        if isinstance(values[0], tuple):
            rows = [value for value in values if isinstance(value, tuple)]
            result = tuple(combine(axis) for axis in zip(*rows, strict=True))
            return result if all(map(math.isfinite, result)) else None
        scalar = combine(tuple(value for value in values if isinstance(value, float)))
        return scalar if math.isfinite(scalar) else None
    except (ValueError, OverflowError):
        return None


def _energy_projection(weights: tuple[float, ...]) -> EnergyProjection | None:
    # 只移动重建位置。积分点凸包内保持仿射梯度，凸包外使用最近凸权重。
    if min(weights) >= 0.0:
        return None
    subtotal, threshold = 0.0, 0.0
    for count, value in enumerate(sorted(weights, reverse=True), start=1):
        if count > 1 and value <= threshold:
            break
        subtotal += value
        threshold = (subtotal - 1.0) / count
    positive = tuple(max(0.0, value - threshold) for value in weights)
    total = math.fsum(positive)
    projected = tuple(value / total for value in positive)
    return EnergyProjection(weights=projected, distance=math.dist(weights, projected))


class TetrahedronLocator:
    """复用包围盒树，在同一份网格中按坐标查找容纳单元。"""

    def __init__(
        self,
        nodes: dict[str, Vec3],
        connectivity: dict[str, tuple[str, ...]],
        parts: dict[str, str],
    ) -> None:
        if not connectivity:
            raise ValueError("采样网格没有单元。")
        if len({frozenset(row) for row in connectivity.values()}) != len(connectivity):
            raise ValueError("采样网格含有节点连接相同的单元。")
        self.nodes = nodes
        self.tree = BoundsTree[_Tetrahedron].build(
            [
                _Tetrahedron.from_nodes(label, parts[label], row, nodes)
                for label, row in connectivity.items()
            ]
        )

    def locate(
        self, xyz: Vec3, parts: frozenset[str], *, require_interior: bool = False
    ) -> LocatedPoint:
        return _locate(self.tree, xyz, parts, self.nodes, require_interior)


def locate_common_points(
    plan: CommonPointPlan,
    nodes: dict[str, Vec3],
    connectivity: dict[str, tuple[str, ...]],
    parts: dict[str, str],
    *,
    require_interior: bool = False,
) -> tuple[LocatedPoint, ...]:
    """对指定点集核对其各自的单元与分区归属。"""

    locator = TetrahedronLocator(nodes, connectivity, parts)
    return tuple(
        locator.locate(point.xyz, frozenset((point.part_id,)), require_interior=require_interior)
        for point in plan.points
    )


def _locate(
    tree: BoundsTree[_Tetrahedron],
    xyz: Vec3,
    expected_parts: frozenset[str],
    nodes: dict[str, Vec3],
    require_interior: bool,
) -> LocatedPoint:
    matches = []
    unresolved = False
    for cell in tree.candidates(xyz):
        weights, converged = cell.weights(xyz, nodes)
        if weights is not None:
            matches.append((cell, weights))
        if not converged:
            unresolved = True
    # 已命中的单元无法排除未收敛的候选；点所属单元或材料分区仍不确定。
    if unresolved:
        return LocatedPoint(issue="quadratic_inverse_map_unverified")
    if not matches:
        return LocatedPoint(issue="outside_mesh")
    parts = {cell.part for cell, _ in matches}
    # 仅连续位移能在目标和源分区归属一致的共节点面使用相同节点支撑。
    if len(parts) > 1 and (require_interior or parts != expected_parts):
        return LocatedPoint(issue="material_interface")
    if parts != expected_parts:
        return LocatedPoint(issue="different_part")
    # 重叠的单元内部、不同拓扑支撑或不一致的面内参考坐标不能按标签选择。
    if len(matches) > 1 and (
        any(min(weights) > 0.0 for _, weights in matches) or not _same_support(matches)
    ):
        return LocatedPoint(issue="ambiguous_element")
    cell, weights = min(matches, key=lambda match: match[0].label)
    if require_interior:
        # 单元场在共享面两侧可取不同值，外表面和舍入容差内的点也不分配给单元。
        if len(matches) != 1 or min(weights) <= _WEIGHT_ROUNDOFF:
            return LocatedPoint(issue="element_boundary")
        integration = tetrahedron_integration_points(len(cell.nodes))
        geometry = [nodes[label] for label in cell.nodes]
        # 四点规则中每个点靠近一个顶点，按参考坐标作仿射重建。
        if len(integration) == 4:
            near, far = integration[0][:2]
            reconstruction = tuple((weight - far) / (near - far) for weight in weights)
        else:
            reconstruction = (1.0,)
        return LocatedPoint(
            element_id=cell.label,
            point_coordinates_mm=tuple(tetrahedron_point(geometry, ref) for ref in integration),
            reconstruction_weights=reconstruction,
            energy_projection=_energy_projection(reconstruction),
        )
    return LocatedPoint(
        element_id=cell.label,
        node_weights=tuple(
            (node, shape)
            for node, shape in zip(
                cell.nodes, tetrahedron_shape(len(cell.nodes), weights), strict=True
            )
            if shape != 0.0
        ),
    )


def _same_support(matches: list[tuple[_Tetrahedron, Barycentric]]) -> bool:
    def support(
        cell: _Tetrahedron, weights: Barycentric
    ) -> tuple[dict[str, float], dict[frozenset[str], str]]:
        corners = {
            node: value for node, value in zip(cell.nodes[:4], weights, strict=True) if value > 0.0
        }
        mids = (
            {
                frozenset((cell.nodes[i], cell.nodes[j])): node
                for (i, j), node in zip(TETRAHEDRON_EDGES, cell.nodes[4:], strict=True)
                if weights[i] > 0.0 and weights[j] > 0.0
            }
            if len(cell.nodes) == 10
            else {}
        )
        return corners, mids

    reference, reference_mids = support(*matches[0])
    for cell, weights in matches[1:]:
        corners, mids = support(cell, weights)
        if mids != reference_mids or corners.keys() != reference.keys():
            return False
        if any(abs(w - reference[node]) > _WEIGHT_ROUNDOFF for node, w in corners.items()):
            return False
    return True


def _vector(value: Any) -> Vec3 | None:
    if (
        not isinstance(value, (list, tuple))
        or len(value) != 3
        or not all(finite_value(item) for item in value)
    ):
        return None
    return (float(value[0]), float(value[1]), float(value[2]))


def _ratio(vector: Vec3, scalar: float) -> Vec3:
    return (vector[0] / scalar, vector[1] / scalar, vector[2] / scalar)
