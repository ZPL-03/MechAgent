"""规则格网全积分弹性算子的张量积实现。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from itertools import permutations

import numpy as np
from numpy.typing import NDArray
from scipy.linalg import eigh
from scipy.sparse import coo_matrix, csr_matrix
from scipy.sparse.linalg import LinearOperator, cg

FloatArray = NDArray[np.float64]


@dataclass(frozen=True)
class AxisIntegrals:
    """一维质量、刚度和试函数导数积分。"""

    mass: csr_matrix
    stiffness: csr_matrix
    derivative: csr_matrix


def axis_integrals(
    edges: FloatArray,
    order: int,
    basis: Callable[[float], tuple[FloatArray, FloatArray]],
) -> AxisIntegrals:
    positions, weights = np.polynomial.legendre.leggauss(order + 1)
    values, gradients = map(np.stack, zip(*(basis(t) for t in positions), strict=True))
    m = values.T @ (weights[:, None] * values)
    k = gradients.T @ (weights[:, None] * gradients)
    d = gradients.T @ (weights[:, None] * values)
    widths = np.diff(edges)
    local = order * np.arange(len(widths))[:, None] + np.arange(order + 1)
    rows = np.repeat(local, order + 1)
    cols = np.tile(local, (1, order + 1)).ravel()
    shape = (int(local[-1, -1]) + 1,) * 2

    def assemble(data: FloatArray) -> csr_matrix:
        return coo_matrix((data.ravel(), (rows, cols)), shape=shape).tocsr()

    return AxisIntegrals(
        assemble(widths[:, None, None] * m / 2),
        assemble(2 * k[None, :, :] / widths[:, None, None]),
        assemble(np.broadcast_to(d, (len(widths), *d.shape))),
    )


def _along(matrix: csr_matrix | FloatArray, values: FloatArray, axis: int) -> FloatArray:
    first = np.moveaxis(values, axis, 0)
    # 同一轴上的一维积分矩阵作用于其余轴的所有切片。
    result = matrix @ first.reshape(len(first), -1)
    return np.moveaxis(result.reshape((matrix.shape[0], *first.shape[1:])), 0, axis)


def _product(matrices: tuple[csr_matrix, ...], values: FloatArray) -> FloatArray:
    for axis, matrix in enumerate(matrices):
        values = _along(matrix, values, axis)
    return values


def solve_elasticity(
    axes: tuple[AxisIntegrals, ...],
    load: FloatArray,
    free: NDArray[np.intp],
    *,
    mu: float,
    lam: float,
    symmetry_quarter: bool,
    absolute_residual_n: float,
) -> tuple[FloatArray, FloatArray]:
    """以标量 Poisson 算子预条件共轭梯度，返回位移与未约束的全量方程残差。"""

    mass = tuple(axis.mass for axis in axes)
    stiffness = tuple(axis.stiffness for axis in axes)
    derivative = tuple(axis.derivative for axis in axes)
    transpose = tuple(matrix.T.tocsr() for matrix in derivative)
    directional = tuple(
        tuple(stiffness[i] if i == j else mass[i] for i in range(3)) for j in range(3)
    )
    cross = [
        (
            a,
            b,
            tuple(
                derivative[i] if i == b else transpose[i] if i == a else mass[i] for i in range(3)
            ),
            tuple(
                transpose[i] if i == b else derivative[i] if i == a else mass[i] for i in range(3)
            ),
        )
        for a, b in permutations(range(3), 2)
    ]

    def elastic(values: FloatArray) -> FloatArray:
        # λ div(v) div(u) + 2μ ε(v):ε(u)，各项均由精确一维积分组成。
        result = np.zeros_like(values)
        for j, matrices in enumerate(directional):
            contribution = _product(matrices, values)
            result += mu * contribution
            result[..., j] += (mu + lam) * contribution[..., j]
        for a, b, shear, volume in cross:
            result[..., a] += mu * _product(shear, values[..., b])
            result[..., a] += lam * _product(volume, values[..., b])
        return result

    # 各分量只在本分量有零位移的平面剔除首节点；其余方向为自然边界。
    boundaries = [(axis, slice(int(axis == 0), None)) for axis in range(3)]

    def modes(axis: int, start: int) -> tuple[FloatArray, FloatArray]:
        active = slice(start, None)
        eigenvalues, vectors = eigh(
            stiffness[axis][active, active].toarray(), mass[axis][active, active].toarray()
        )
        return np.asarray(eigenvalues, dtype=np.float64), np.asarray(vectors, dtype=np.float64)

    modal = {axis: modes(axis, int(active.start)) for axis, active in boundaries}
    symmetric = {axis: modes(axis, 1) for axis in (1, 2)} if symmetry_quarter else {}
    preconditioners: list[tuple[tuple[slice, ...], tuple[FloatArray, ...], FloatArray]] = []
    for comp in range(3):
        specs = tuple(
            slice(1, None) if axis == comp and axis in symmetric else active
            for axis, active in boundaries
        )
        e0, v0 = modal[0]
        e1, v1 = symmetric[1] if comp == 1 and symmetry_quarter else modal[1]
        e2, v2 = symmetric[2] if comp == 2 and symmetry_quarter else modal[2]
        spectrum = mu * (e0[:, None, None] + e1[None, :, None] + e2[None, None, :])
        preconditioners.append((specs, (v0, v1, v2), spectrum))

    def expand(values: FloatArray) -> FloatArray:
        field = np.zeros(load.size)
        field[free] = values
        return field.reshape(load.shape)

    def apply(values: FloatArray) -> FloatArray:
        return elastic(expand(values)).ravel()[free]

    def precondition(values: FloatArray) -> FloatArray:
        source = expand(values)
        result = np.zeros_like(source)
        for comp, (specs, vectors, spectrum) in enumerate(preconditioners):
            key = (specs[0], specs[1], specs[2], comp)
            part = source[key]
            for axis, vec in enumerate(vectors):
                part = _along(vec.T, part, axis)
            part /= spectrum
            for axis, vec in enumerate(vectors):
                part = _along(vec, part, axis)
            result[key] = part
        return result.ravel()[free]

    shape = (len(free), len(free))
    values, info = cg(
        LinearOperator(shape, matvec=apply, dtype=np.dtype(np.float64)),
        load.ravel()[free],
        rtol=0,
        atol=absolute_residual_n,
        M=LinearOperator(shape, matvec=precondition, dtype=np.dtype(np.float64)),
        maxiter=200,
    )
    if info != 0:
        raise RuntimeError(f"二次全积分参考的共轭梯度未收敛：{info}。")
    displacement = expand(values)
    return displacement, elastic(displacement) - load
