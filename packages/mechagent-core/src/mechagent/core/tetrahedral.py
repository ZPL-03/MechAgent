"""四面体的等参几何与六节点三角面载荷积分。"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import permutations

Vec3 = tuple[float, float, float]
Barycentric = tuple[float, float, float, float]

# INP 前四项为顶点；其余六项依此关联各边中节点。
TETRAHEDRON_EDGES = ((0, 1), (1, 2), (2, 0), (0, 3), (1, 3), (2, 3))
_TETRA_GRADIENTS: tuple[Vec3, ...] = (
    (-1.0, -1.0, -1.0),
    (1.0, 0.0, 0.0),
    (0.0, 1.0, 0.0),
    (0.0, 0.0, 1.0),
)
_TRIANGLE_EDGES = ((0, 1), (1, 2), (2, 0))
_TRIANGLE_GRADIENTS = ((-1.0, -1.0), (1.0, 0.0), (0.0, 1.0))

_IP_NEAR = (5.0 + 3.0 * math.sqrt(5.0)) / 20.0
_IP_FAR = (1.0 - _IP_NEAR) / 3.0
C3D10_INTEGRATION_POINTS: tuple[Barycentric, ...] = (
    (_IP_NEAR, _IP_FAR, _IP_FAR, _IP_FAR),
    (_IP_FAR, _IP_NEAR, _IP_FAR, _IP_FAR),
    (_IP_FAR, _IP_FAR, _IP_NEAR, _IP_FAR),
    (_IP_FAR, _IP_FAR, _IP_FAR, _IP_NEAR),
)
# 参考三角形面积为 1/2；五次规则精确积分四次的法向面积向量载荷。
_TRIANGLE_QUADRATURE = (
    ((1.0 / 3.0, 1.0 / 3.0, 1.0 / 3.0), 0.225 / 2.0),
    *(
        (barycentric, weight / 2.0)
        for near, far, weight in (
            (0.059715871789770, 0.470142064105115, 0.132394152788506),
            (0.797426985353087, 0.101286507323456, 0.125939180544827),
        )
        for barycentric in sorted(set(permutations((near, far, far))))
    ),
)
# 二次四面体的 det(J) 为三次多项式，对体积使用五点三次积分。
_TETRA_VOLUME_QUADRATURE: tuple[tuple[Barycentric, float], ...] = (
    ((0.25, 0.25, 0.25, 0.25), -2.0 / 15.0),
    ((0.5, 1 / 6, 1 / 6, 1 / 6), 3.0 / 40.0),
    ((1 / 6, 0.5, 1 / 6, 1 / 6), 3.0 / 40.0),
    ((1 / 6, 1 / 6, 0.5, 1 / 6), 3.0 / 40.0),
    ((1 / 6, 1 / 6, 1 / 6, 0.5), 3.0 / 40.0),
)


def _quadratic_shape(
    weights: Sequence[float], edges: Sequence[tuple[int, int]]
) -> tuple[float, ...]:
    return (
        *(value * (2.0 * value - 1.0) for value in weights),
        *(4.0 * weights[i] * weights[j] for i, j in edges),
    )


def _quadratic_shape_derivative(
    weights: Sequence[float], derivatives: Sequence[float], edges: Sequence[tuple[int, int]]
) -> tuple[float, ...]:
    return (
        *((4.0 * value - 1.0) * deriv for value, deriv in zip(weights, derivatives, strict=True)),
        *(4.0 * (derivatives[i] * weights[j] + weights[i] * derivatives[j]) for i, j in edges),
    )


def _weighted_vector(points: Sequence[Vec3], weights: Sequence[float]) -> Vec3:
    x, y, z = (
        math.fsum(point[axis] * weight for point, weight in zip(points, weights, strict=True))
        for axis in range(3)
    )
    return x, y, z


def _cross(a: Vec3, b: Vec3) -> Vec3:
    x, y, z = a
    u, v, w = b
    return y * w - z * v, z * u - x * w, x * v - y * u


def _minus(a: Vec3, b: Vec3) -> Vec3:
    return a[0] - b[0], a[1] - b[1], a[2] - b[2]


def _dot(a: Vec3, b: Vec3) -> float:
    return math.fsum(x * y for x, y in zip(a, b, strict=True))


def determinant(columns: tuple[Vec3, Vec3, Vec3]) -> float:
    a, b, c = columns
    return _dot(a, _cross(b, c))


def tetrahedron_integration_points(node_count: int) -> tuple[Barycentric, ...]:
    """返回 INP 单元族的原生积分点顺序。"""

    if node_count == 4:
        return ((0.25, 0.25, 0.25, 0.25),)
    if node_count == 10:
        return C3D10_INTEGRATION_POINTS
    raise ValueError(f"不支持的四面体节点数：{node_count}")


def tetrahedron_shape(node_count: int, weights: Barycentric) -> tuple[float, ...]:
    """返回与 INP 节点顺序一致的等参形函数。"""

    if node_count == 4:
        return weights
    if node_count == 10:
        return _quadratic_shape(weights, TETRAHEDRON_EDGES)
    raise ValueError(f"不支持的四面体节点数：{node_count}")


def tetrahedron_point(points: Sequence[Vec3], weights: Barycentric) -> Vec3:
    return _weighted_vector(points, tetrahedron_shape(len(points), weights))


def tetrahedron_jacobian(points: Sequence[Vec3], weights: Barycentric) -> tuple[Vec3, Vec3, Vec3]:
    """对后三项重心坐标求导，返回雅可比矩阵的三列。"""

    gradients = tuple(zip(*_TETRA_GRADIENTS, strict=True))
    if len(points) == 10:
        gradients = tuple(
            _quadratic_shape_derivative(weights, deriv, TETRAHEDRON_EDGES) for deriv in gradients
        )
    elif len(points) != 4:
        raise ValueError(f"不支持的四面体节点数：{len(points)}")
    base = points[0]
    local = [(x - base[0], y - base[1], z - base[2]) for x, y, z in points]
    a, b, c = (_weighted_vector(local, deriv) for deriv in gradients)
    return a, b, c


def tetrahedron_integration_geometry(points: Sequence[Vec3]) -> tuple[tuple[Vec3, float], ...]:
    """返回原生积分点位置和参考权重乘以 det(J) 的离散体积权重。"""

    rule = tetrahedron_integration_points(len(points))
    weight = 1.0 / (6 * len(rule))
    return tuple(
        (tetrahedron_point(points, ref), weight * determinant(tetrahedron_jacobian(points, ref)))
        for ref in rule
    )


def quadratic_tetrahedron_volume(points: Sequence[Vec3]) -> float:
    """积分二次等参单元的带符号体积，拒绝异常积分采样值。"""

    if len(points) != 10:
        raise ValueError("二次四面体体积积分需要十个节点。")
    determinants = [
        determinant(tetrahedron_jacobian(points, q)) for q, _ in _TETRA_VOLUME_QUADRATURE
    ]
    # 体积积分点与求解器四个积分点不同，两组均须具有有效取向。
    native = (determinant(tetrahedron_jacobian(points, q)) for q in C3D10_INTEGRATION_POINTS)
    if any(not math.isfinite(value) or value <= 0.0 for value in (*determinants, *native)):
        raise ValueError("二次四面体的雅可比行列式无效或不为正。")
    volume = math.fsum(
        value * weight
        for value, (_, weight) in zip(determinants, _TETRA_VOLUME_QUADRATURE, strict=True)
    )
    if not math.isfinite(volume) or volume <= 0.0:
        raise ValueError("二次四面体的积分体积无效。")
    return volume


@dataclass(frozen=True)
class FaceIntegral:
    """面节点的形函数对标量面积及外法向面积向量的积分。"""

    area: float
    nodal_areas: tuple[float, ...]
    nodal_area_vectors: tuple[Vec3, ...]


def integrate_quadratic_face(points: Sequence[Vec3], outward_sign: float) -> FaceIntegral:
    """节点顺序为三个顶点及 a-b、b-c、c-a 边的中节点。"""

    if len(points) != 6 or outward_sign not in {-1.0, 1.0}:
        raise ValueError("二次面片需要六个节点和明确的外法向取向。")
    area = 0.0
    nodal_areas = [0.0] * 6
    area_vectors = [[0.0, 0.0, 0.0] for _ in range(6)]
    du, dv = zip(*_TRIANGLE_GRADIENTS, strict=True)
    # 消去平移以避免远离坐标原点时由导数加和产生的消去误差。
    base = points[0]
    local = [(x - base[0], y - base[1], z - base[2]) for x, y, z in points]
    for barycentric, weight in _TRIANGLE_QUADRATURE:
        shape = _quadratic_shape(barycentric, _TRIANGLE_EDGES)
        tangents = (
            _weighted_vector(
                local, _quadratic_shape_derivative(barycentric, deriv, _TRIANGLE_EDGES)
            )
            for deriv in (du, dv)
        )
        u, v = tangents
        vector = _cross(u, v)
        jac = math.hypot(*vector)
        if not math.isfinite(jac) or jac <= 0.0:
            raise ValueError("CAD 二次面片在积分点处退化。")
        area += weight * jac
        for index, factor in enumerate(shape):
            coefficient = factor * weight
            nodal_areas[index] += coefficient * jac
            for axis, value in enumerate(vector):
                area_vectors[index][axis] += outward_sign * coefficient * value
    return FaceIntegral(area, tuple(nodal_areas), tuple((x, y, z) for x, y, z in area_vectors))
