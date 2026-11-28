"""规则长方体线弹性参考：独立稀疏装配、求解和支承虚功对照。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from functools import lru_cache, partial
from itertools import pairwise, product
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy.sparse import coo_matrix, csr_matrix
from scipy.sparse.linalg import spsolve
from scripts.hex_reference.tensor import axis_integrals, solve_elasticity

FloatArray = NDArray[np.float64]
Axes = tuple[tuple[float, ...], tuple[float, ...], tuple[float, ...]]
Integration = Literal["full", "mean_dilatation", "c3d8r_calculix", "c3d8r_abaqus"]


@dataclass(frozen=True)
class ElasticBlock:
    """支承端固定、另一端均匀施加轴向力的各向同性长方体，采用 mm、N、MPa。"""

    dimensions: tuple[float, float, float]
    young_mpa: float
    poisson: float
    force_n: float


@dataclass(frozen=True)
class BlockSolution:
    """按 X、Y、Z 格点排序的位移，以及 X 最小端面的有限元残差。"""

    axes: tuple[FloatArray, FloatArray, FloatArray]
    displacement_mm: FloatArray
    support_reaction_n: FloatArray
    free_residual_n: float


@dataclass(frozen=True)
class SupportReference:
    """二次单元支承端结果，已通过反射恢复到完整截面。"""

    axes: tuple[FloatArray, FloatArray]
    reaction_n: FloatArray
    elements: tuple[int, int, int]
    free_residual_n: float


def face_axis_integrals(edges: FloatArray, order: Literal[1, 2]) -> FloatArray:
    """积分各格点的 Lagrange 形函数；张量积用于均布面载荷和支承权重。"""

    weights = (0.5, 0.5) if order == 1 else (1 / 6, 2 / 3, 1 / 6)
    result = np.zeros(order * (len(edges) - 1) + 1)
    for index, weight in enumerate(weights):
        result[index : index + order * (len(edges) - 1) : order] += weight * np.diff(edges)
    return result


def _lagrange(t: float, order: Literal[1, 2]) -> tuple[FloatArray, FloatArray]:
    if order == 1:
        return np.array([(1 - t) / 2, (1 + t) / 2]), np.array([-0.5, 0.5])
    return (
        np.array([t * (t - 1) / 2, 1 - t * t, t * (t + 1) / 2]),
        np.array([t - 0.5, -2 * t, t + 0.5]),
    )


@lru_cache(maxsize=2)
def _quadrature(order: Literal[1, 2]) -> list[tuple[float, FloatArray]]:
    positions, weights = np.polynomial.legendre.leggauss(order + 1)
    rows = []
    for samples in product(range(len(positions)), repeat=3):
        basis = [_lagrange(positions[idx], order) for idx in samples]
        weight = math.prod(weights[idx] for idx in samples)
        # 导数沿一轴，另两轴保留形函数；局部顺序为 X、Y、Z 的张量积。
        columns = [
            np.einsum("i,j,k->ijk", *(basis[dim][int(dim == axis)] for dim in range(3))).ravel()
            for axis in range(3)
        ]
        rows.append((weight, np.column_stack(columns)))
    return rows


@lru_cache(maxsize=1)
def _brick_modes() -> tuple[FloatArray, FloatArray]:
    signs = np.asarray(list(product((-1.0, 1.0), repeat=3)))
    x, y, z = signs.T
    # 直角砖的单元平均梯度等于中心梯度。四个符号模式与线性位移正交。
    return signs / 8, np.column_stack((x * y, x * z, y * z, x * y * z))


def _element_stiffness(
    widths: FloatArray, mu: float, bulk: float, order: Literal[1, 2], integration: Integration
) -> FloatArray:
    size = 3 * (order + 1) ** 3
    # 工程剪应变使用 γ，因而剪切对角项是 μ。
    constitutive = np.diag(np.array([2 * mu] * 3 + [mu] * 3))
    constitutive[:3, :3] -= 2 * mu / 3
    if integration != "mean_dilatation":
        constitutive[:3, :3] += bulk
    stiffness = np.zeros((size, size))
    integral_trace = np.zeros(size)
    volume = float(np.prod(widths))
    if integration in ("c3d8r_calculix", "c3d8r_abaqus"):
        if order != 1:
            raise ValueError("平均应变与沙漏刚度仅适用于一阶砖单元。")
        average, modes = _brick_modes()
        quadrature = [(8.0, average)]
        directional: FloatArray
        if integration == "c3d8r_calculix":
            # CalculiX 2.23：shape8hr 和 hgstiffness 使用杨氏模量及梯度平方和。
            young = mu * (9 / (3 + mu / bulk))
            factor = 0.005 * young * volume * float(np.sum((average * (2 / widths)) ** 2))
            directional = np.full(3, factor)
        else:
            # Abaqus/Standard 2023 默认控制的原生矩阵：各方向模态刚度为
            # 0.9428 × 0.005G × V/h²。符号列范数平方为 8，装配时除以 8。
            directional = (0.9428 * 0.005 * mu * volume / 8) / widths**2
        stiffness += np.kron(modes @ modes.T, np.diag(directional))
    else:
        quadrature = _quadrature(order)
    for weight, natural_gradient in quadrature:
        gradient = natural_gradient * (2 / widths)
        strain = np.zeros((6, size))
        for axis in range(3):
            strain[axis, axis::3] = gradient[:, axis]
        for row, (i, j) in enumerate(((0, 1), (1, 2), (0, 2)), start=3):
            strain[row, i::3] = gradient[:, j]
            strain[row, j::3] = gradient[:, i]
        measure = weight * volume / 8
        stiffness += measure * (strain.T @ constitutive @ strain)
        if integration == "mean_dilatation":
            integral_trace += measure * strain[:3].sum(axis=0)
    if integration == "mean_dilatation":
        # 体积应变仅保留单元均值，偏应变仍使用完整积分。
        stiffness += (bulk / volume) * np.outer(integral_trace, integral_trace)
    return stiffness


def residual_limit_n(force_n: float) -> float:
    """独立参考的自由自由度和轴向合力残差阈值。"""

    return 1e-8 * max(1.0, abs(force_n))


def solve_block(
    axes: Axes,
    block: ElasticBlock,
    *,
    order: Literal[1, 2],
    integration: Integration = "full",
    symmetry_quarter: bool = False,
) -> BlockSolution:
    """解一阶或二阶砖单元，不调用生产求解器。四分之一域的荷载为全截面的四分之一。"""

    edge_axes = tuple(np.asarray(axis) for axis in axes)
    strides = tuple(np.diff(axis) for axis in edge_axes)
    if (
        not math.isfinite(block.force_n)
        or not math.isfinite(block.young_mpa)
        or block.young_mpa <= 0
        or not -1 < block.poisson < 0.5
        or any(
            not len(delta) or not np.isfinite(delta).all() or np.any(delta <= 0)
            for delta in strides
        )
    ):
        raise ValueError("线弹性参考需要有限载荷、正弹性模量、有效泊松比及递增格轴。")
    spans = tuple(float(axis[-1] - axis[0]) for axis in edge_axes)
    expected = (
        (block.dimensions[0], block.dimensions[1] / 2, block.dimensions[2] / 2)
        if symmetry_quarter
        else block.dimensions
    )
    if not all(
        math.isclose(h, d, rel_tol=1e-12, abs_tol=1e-12)
        for h, d in zip(spans, expected, strict=True)
    ):
        raise ValueError("参考网格尺寸与连续模型不一致。")
    if order != 1 and integration != "full":
        raise ValueError("选择性积分和缩减积分仅用于一阶模型对照。")
    nodal = [_nodal_axis(axis, order) for axis in edge_axes]
    axes_xyz = (nodal[0], nodal[1], nodal[2])
    nx, ny, nz = (len(axis) for axis in nodal)
    shape = (nx, ny, nz, 3)
    load = np.zeros(shape)
    wy = face_axis_integrals(edge_axes[1], order)
    wz = face_axis_integrals(edge_axes[2], order)
    traction_mpa = block.force_n / (block.dimensions[1] * block.dimensions[2])
    load[-1, :, :, 0] = traction_mpa * np.outer(wy, wz)
    fixed = np.zeros(shape, dtype=np.bool_)
    fixed[0] = True
    if symmetry_quarter:
        fixed[:, 0, :, 1] = True
        fixed[:, :, 0, 2] = True
    free = np.flatnonzero(~fixed.ravel())
    limit_n = residual_limit_n(block.force_n)
    if order == 1:
        displacement, residual = _solve_first_order(strides, block, load, free, integration)
    else:
        mu = block.young_mpa / (2 * (1 + block.poisson))
        lam = block.poisson * block.young_mpa / ((1 + block.poisson) * (1 - 2 * block.poisson))
        integrals = tuple(
            axis_integrals(axis, order, partial(_lagrange, order=order)) for axis in edge_axes
        )
        displacement, residual = solve_elasticity(
            integrals,
            load,
            free,
            mu=mu,
            lam=lam,
            symmetry_quarter=symmetry_quarter,
            absolute_residual_n=limit_n / 1000,
        )
    max_free = float(np.max(np.abs(residual.ravel()[free])))
    axial_residual = math.fsum(residual[0, :, :, 0].ravel()) + math.fsum(load[..., 0].ravel())
    if (
        not np.isfinite(displacement).all()
        or not math.isfinite(max_free)
        or max(max_free, abs(axial_residual)) > limit_n
    ):
        raise RuntimeError("参考求解未满足自由自由度残差或轴向合力校核。")
    return BlockSolution(axes_xyz, displacement, residual[0].copy(), max_free)


def _solve_first_order(
    strides: tuple[FloatArray, ...],
    block: ElasticBlock,
    load: FloatArray,
    free: NDArray[np.intp],
    integration: Integration,
) -> tuple[FloatArray, FloatArray]:
    n = load.size
    _, ny, nz, _ = load.shape
    order: Literal[1] = 1
    sizes = tuple(len(delta) for delta in strides)
    index = np.indices(sizes, dtype=np.intp).reshape(3, -1).T
    local = np.asarray(list(product(range(order + 1), repeat=3)), dtype=np.intp)
    vertices = order * index[:, None, :] + local[None, :, :]
    node = (vertices[..., 0] * ny + vertices[..., 1]) * nz + vertices[..., 2]
    dofs = (3 * node[:, :, None] + np.arange(3)).reshape(len(index), -1)
    widths = np.column_stack([strides[i][index[:, i]] for i in range(3)])
    unique, group = np.unique(widths, axis=0, return_inverse=True)
    mu = block.young_mpa / (2 * (1 + block.poisson))
    bulk = block.young_mpa / (3 * (1 - 2 * block.poisson))
    stiff = csr_matrix((n, n))
    # 分块组装限制三元组内存，重复尺寸只计算一次局部积分。
    for group_id, width in enumerate(unique):
        item = _element_stiffness(width, mu, bulk, order, integration).ravel()
        entries = dofs[group == group_id]
        for start in range(0, len(entries), 512):
            batch = entries[start : start + 512]
            m = batch.shape[1]
            rows = np.repeat(batch, m, axis=1).ravel()
            cols = np.tile(batch, (1, m)).ravel()
            stiff += coo_matrix((np.tile(item, len(batch)), (rows, cols)), shape=(n, n)).tocsr()
    u = np.zeros(n)
    rhs = load.ravel()
    u[free] = spsolve(stiff[free, :][:, free].tocsc(), rhs[free], permc_spec="MMD_AT_PLUS_A")
    return u.reshape(load.shape), np.asarray(stiff @ u - rhs, dtype=np.float64).reshape(load.shape)


def _nodal_axis(edges: FloatArray, order: Literal[1, 2]) -> FloatArray:
    if order == 1:
        return edges
    result = np.empty(2 * len(edges) - 1)
    result[::2] = edges
    result[1::2] = (edges[:-1] + edges[1:]) / 2
    return result


def refined_support(
    block: ElasticBlock, y: tuple[float, ...], z: tuple[float, ...], divisions: int
) -> SupportReference:
    """细分横向断点，在固定端加密轴向网格，解二次四分之一域。"""

    length, width, height = block.dimensions
    upper_y = _upper_split(y, width, divisions)
    upper_z = _upper_split(z, height, divisions)
    axial = [0.0]
    dx = min(min(np.diff(upper_y)), min(np.diff(upper_z)), length)
    # 轴向首层与横向最细尺寸相称，远离固定端的格距逐级增大。
    while length - axial[-1] > 1.5 * dx:
        axial.append(axial[-1] + dx)
        dx = min(1.35 * dx, max(width, height))
    axial.append(length)
    quarter = solve_block((tuple(axial), upper_y, upper_z), block, order=2, symmetry_quarter=True)
    qy, qz = quarter.axes[1:]
    ny, nz = len(qy), len(qz)
    reaction = np.zeros((2 * ny - 1, 2 * nz - 1, 3))
    for sy, sz in product((-1, 1), repeat=2):
        iy = ny - 1 + sy * np.arange(ny)
        iz = nz - 1 + sz * np.arange(nz)
        # 对称面上，同一节点的各子域贡献相加；镜像方向的分量异号。
        reaction[np.ix_(iy, iz)] += quarter.support_reaction_n * np.array([1, sy, sz])
    full_y = np.r_[width - qy[:0:-1], qy]
    full_z = np.r_[height - qz[:0:-1], qz]
    return SupportReference(
        (full_y, full_z),
        reaction,
        (len(axial) - 1, len(upper_y) - 1, len(upper_z) - 1),
        quarter.free_residual_n,
    )


def _upper_split(edges: tuple[float, ...], width: float, divisions: int) -> tuple[float, ...]:
    if divisions <= 0:
        raise ValueError("参考截面细分数必须为正整数。")
    # 原网格节点与其镜像都保留为断点，保证支承虚位移在细网格上可精确展开。
    span = [width / 2]
    tolerance = _trace_tolerance(width)
    for edge in sorted(max(value, width - value) for value in edges):
        if edge - span[-1] > tolerance and width - edge > tolerance:
            span.append(edge)
    span.append(width)
    return tuple(
        float(x) for a, b in pairwise(span) for x in np.linspace(a, b, divisions, endpoint=False)
    ) + (span[-1],)


def project_support(reference: SupportReference, y: FloatArray, z: FloatArray) -> FloatArray:
    """将二次参考的支承反力换算到目标支承面。"""

    return transfer_support(reference.axes, reference.reaction_n, (y, z))


def transfer_support(
    source: tuple[FloatArray, FloatArray],
    reaction_n: FloatArray,
    target: tuple[FloatArray, FloatArray],
) -> FloatArray:
    """以目标面的双线性形函数汇集节点力，保持同一虚位移下的虚功。"""

    if reaction_n.shape != (len(source[0]), len(source[1]), 3) or not np.isfinite(reaction_n).all():
        raise ValueError("源网格缺少完整的三分量支承反力。")
    result = reaction_n
    # 先沿 Y 汇集，再沿 Z 汇集；仅使用每个源节点相邻的两个目标断点。
    for axis, (points, edges) in enumerate(zip(source, target, strict=True)):
        left, fraction = _linear_weights(points, edges)
        values = np.moveaxis(result, axis, 0)
        out = np.zeros((len(edges), *values.shape[1:]), dtype=np.float64)
        weight_shape = (len(points),) + (1,) * (values.ndim - 1)
        weight = fraction.reshape(weight_shape)
        np.add.at(out, left, (1 - weight) * values)
        np.add.at(out, left + 1, weight * values)
        result = np.moveaxis(out, 0, axis)
    if not np.isfinite(result).all():
        raise ValueError("投影反力包含非有限数值。")
    return result


def _trace_tolerance(width: float) -> float:
    # INP 按 12 位有效数字记录坐标；同一对称断点的舍入差不能形成狭小单元。
    return 1e-11 * width


def _linear_weights(points: FloatArray, edges: FloatArray) -> tuple[NDArray[np.intp], FloatArray]:
    if any(a.ndim != 1 or len(a) < 2 or not np.isfinite(a).all() for a in (points, edges)):
        raise ValueError("支承网格须提供有限的逐轴断点。")
    tolerance = _trace_tolerance(float(edges[-1] - edges[0]))
    if (
        tolerance <= 0
        or np.any(np.diff(edges) <= tolerance)
        or np.any(np.diff(points) <= tolerance)
        or abs(points[0] - edges[0]) > tolerance
        or abs(points[-1] - edges[-1]) > tolerance
    ):
        raise ValueError("源网格与目标网格须按序覆盖同一支承面。")
    right = np.clip(np.searchsorted(points, edges), 1, len(points) - 1)
    if np.any(np.minimum(abs(points[right] - edges), abs(points[right - 1] - edges)) > tolerance):
        raise ValueError("源支承网格须包含目标面全部断点。")
    left = np.clip(np.searchsorted(edges, points, side="right") - 1, 0, len(edges) - 2)
    fraction = (np.clip(points, edges[0], edges[-1]) - edges[left]) / (
        edges[left + 1] - edges[left]
    )
    return left, fraction
