"""二次几何、面载荷和积分点场的解析回归。"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from mechagent.core.adapters.calculix import read_frd_tetrahedra
from mechagent.core.exceptions import SolverError
from mechagent.core.field_sampling import (
    CommonPoint,
    CommonPointPlan,
    ElementFieldSampler,
    locate_common_points,
)
from mechagent.core.integration_points import GLOBAL_CARTESIAN, POINT_COORDINATES
from mechagent.core.models import ElementType
from mechagent.core.results import _validate_quadratic_point_fields
from mechagent.core.tetrahedral import (
    C3D10_INTEGRATION_POINTS,
    TETRAHEDRON_EDGES,
    Barycentric,
    Vec3,
    integrate_quadratic_face,
    quadratic_tetrahedron_volume,
    tetrahedron_point,
)

_VERTICES: tuple[Barycentric, ...] = (
    (1, 0, 0, 0),
    (0, 1, 0, 0),
    (0, 0, 1, 0),
    (0, 0, 0, 1),
)
_REFERENCE = (
    *_VERTICES,
    *(tuple(0.5 if index in (i, j) else 0.0 for index in range(4)) for i, j in TETRAHEDRON_EDGES),
)


def _geometry(k: float) -> list[Vec3]:
    return [(u, v, w * (1.0 + k * u)) for _, u, v, w in _REFERENCE]


@pytest.mark.parametrize("k", [0.0, 0.8])
def test_quadratic_tetrahedron_signed_volume(k: float) -> None:
    geometry = _geometry(k)
    # z = w(1+ku) 的雅可比行列式为 1+ku，因此 V = 1/6+k/24。
    assert quadratic_tetrahedron_volume(geometry) == pytest.approx(1.0 / 6.0 + k / 24.0)
    point = (0.15, 0.20, 0.27, 0.38)
    assert tetrahedron_point(geometry, point) == pytest.approx((0.2, 0.27, 0.38 * (1 + 0.2 * k)))


def test_quadratic_tetrahedron_rejects_invalid_jacobian() -> None:
    with pytest.raises(ValueError, match="雅可比行列式"):
        quadratic_tetrahedron_volume([(x, y, -z) for x, y, z in _geometry(0.0)])
    with pytest.raises(ValueError, match="雅可比行列式"):
        quadratic_tetrahedron_volume([(x, y, 0.0) for x, y, _ in _geometry(0.0)])


def test_quadratic_triangle_pressure_conserves_resultant_and_linear_work() -> None:
    plane: list[Vec3] = [(0, 0, 0), (1, 0, 0), (0, 1, 0), (0.5, 0, 0), (0.5, 0.5, 0), (0, 0.5, 0)]
    planar = integrate_quadratic_face(plane, 1.0)
    assert planar.area == pytest.approx(0.5)
    assert planar.nodal_areas == pytest.approx((0.0, 0.0, 0.0, 1 / 6, 1 / 6, 1 / 6), abs=1e-12)
    # z=2uv 的定向面积微元为 (-2v,-2u,1) du dv。
    curved = [(u, v, 2.0 * u * v) for u, v, _ in plane]
    pressure = integrate_quadratic_face(curved, -1.0)
    assert pressure.area > 0.5
    assert tuple(
        math.fsum(axis) for axis in zip(*pressure.nodal_area_vectors, strict=True)
    ) == pytest.approx((1 / 3, 1 / 3, -0.5))
    assert math.fsum(
        x * force[2] for (x, _, _), force in zip(curved, pressure.nodal_area_vectors, strict=True)
    ) == pytest.approx(-1 / 6)
    with pytest.raises(ValueError, match="退化"):
        integrate_quadratic_face([(0, 0, 0)] * 6, 1.0)


def _point_fields(geometry: list[Vec3]) -> tuple[dict[str, Any], dict[str, Vec3]]:
    def field(unit: str, values: dict[str, Any], **metadata: Any) -> dict[str, Any]:
        return {
            "location": "integration_point",
            "unit": unit,
            "basis": GLOBAL_CARTESIAN,
            "values": values,
            **metadata,
        }

    coords = {
        f"1@ip{i}": tetrahedron_point(geometry, ref)
        for i, ref in enumerate(C3D10_INTEGRATION_POINTS, 1)
    }
    stress = {
        f"1@ip{i}": [10.0 + 4.0 * u - 2.0 * w, 0, 0, 0, 0, 0]
        for i, (_, u, _, w) in enumerate(C3D10_INTEGRATION_POINTS, 1)
    }
    return {
        POINT_COORDINATES: field("mm", coords.copy(), components=["x", "y", "z"]),
        "stress_ip": field("MPa", stress, components=["sxx", "syy", "szz", "sxy", "syz", "sxz"]),
        "strain_ip": field(
            "",
            {key: [0] * 6 for key in coords},
            components=["exx", "eyy", "ezz", "exy", "eyz", "exz"],
            shear_convention="tensor",
        ),
        "strain_energy_density_ip": field("N/mm^2", dict.fromkeys(coords, 1.0)),
    }, coords


def test_curved_cell_displacement_and_four_point_reconstruction() -> None:
    geometry = _geometry(0.8)
    nodes = {str(i): point for i, point in enumerate(geometry, 1)}
    mesh = {"1": tuple(nodes)}
    parts = {"1": "part"}
    u, v, w = 0.20, 0.27, 0.38
    plan = CommonPointPlan(
        points=(CommonPoint(point_id="check", part_id="part", xyz=(u, v, w * (1 + 0.8 * u))),)
    )
    (point,) = locate_common_points(plan, nodes, mesh, parts)
    displacement = {
        "location": "node",
        "unit": "mm",
        "components": ["ux", "uy", "uz"],
        "values": {
            name: [a * a + 2 * b * c, b * b, c * c]
            for name, (_, a, b, c) in zip(nodes, _REFERENCE, strict=True)
        },
    }
    assert point.evaluate(displacement).value_mm == pytest.approx((u * u + 2 * v * w, v * v, w * w))
    (interior,) = locate_common_points(plan, nodes, mesh, parts, require_interior=True)
    fields, coords = _point_fields(geometry)
    _validate_quadratic_point_fields(fields, coords, "full")
    sample = ElementFieldSampler(fields, ("stress",), 1e-9).evaluate(interior)
    assert sample.values["stress"] == pytest.approx((10 + 4 * u - 2 * w, 0, 0, 0, 0, 0))
    assert sample.integration_points_mm == coords
    assert sample.integration_point_xyz_mm is None
    fields["stress_ip"]["values"].pop("1@ip3")
    assert ElementFieldSampler(fields, ("stress",), 1e-9).evaluate(interior).field_issues == {
        "stress": "integration_point_value_missing_or_invalid"
    }
    with pytest.raises(SolverError, match="stress 原生积分点场覆盖"):
        _validate_quadratic_point_fields(fields, coords, "full")
    fields[POINT_COORDINATES]["values"]["1@ip2"] = coords["1@ip1"]
    assert (
        ElementFieldSampler(fields, ("stress",), 1e-9).evaluate(interior).issue
        == "quadratic_integration_point_coordinate_mismatch"
    )
    with pytest.raises(SolverError, match="积分点 1@ip2 坐标"):
        _validate_quadratic_point_fields(fields, coords, "full")


def test_quadratic_candidate_without_inverse_cannot_be_ignored() -> None:
    # 首个单元的映射在参考域内 det(J)>0，但顶点仿射初值恰好位于域外奇点。
    curved = [(0.2 * u + 0.8 * u * u - v * (1 - v), v, w) for _, u, v, w in _REFERENCE]
    affine = [(-0.175 + 0.25 * u, 0.45 + 0.25 * v, 0.05 + 0.25 * w) for _, u, v, w in _REFERENCE]
    nodes = {str(i): xyz for i, xyz in enumerate(curved + affine, 1)}
    mesh = {"1": tuple(list(nodes)[:10]), "2": tuple(list(nodes)[10:])}
    parts = dict.fromkeys(mesh, "part")
    plan = CommonPointPlan(
        points=(CommonPoint(point_id="overlap", part_id="part", xyz=(-0.125, 0.5, 0.1)),)
    )
    for interior in (False, True):
        (single,) = locate_common_points(
            plan, nodes, {"2": mesh["2"]}, parts, require_interior=interior
        )
        assert single.element_id == "2"
        (combined,) = locate_common_points(plan, nodes, mesh, parts, require_interior=interior)
        assert combined.issue == "quadratic_inverse_map_unverified"
        assert combined.element_id is None


def test_frd_quadratic_connectivity_requires_all_native_nodes(tmp_path: Path) -> None:
    path = tmp_path / "cell.frd"

    def write(kind: int, nodes: tuple[int, ...]) -> None:
        row = "".join(f"{label:10d}" for label in nodes)
        path.write_text(
            f"    3C\n -1{1:10d}{kind:5d}{0:5d}{2:5d}\n -2{row}\n -3\n",
            encoding="ascii",
        )

    labels = tuple(range(1, 11))
    write(6, labels)
    assert read_frd_tetrahedra(path, ElementType.C3D10) == ({1: labels}, {1: 2})
    with pytest.raises(ValueError, match="非 C3D4"):
        read_frd_tetrahedra(path, ElementType.C3D4)
    write(6, labels[:-1])
    with pytest.raises(ValueError, match="连接"):
        read_frd_tetrahedra(path, ElementType.C3D10)


def test_quadratic_energy_reconstruction_uses_convex_integration_points() -> None:
    geometry = _geometry(0.8)
    nodes = {str(i): xyz for i, xyz in enumerate(geometry, 1)}
    refs: tuple[Barycentric, ...] = ((0.25, 0.25, 0.25, 0.25), (0.7, 0.15, 0.1, 0.05))
    points = tuple(
        CommonPoint(point_id=f"sample-{i}", part_id="part", xyz=tetrahedron_point(geometry, ref))
        for i, ref in enumerate(refs)
    )
    inside, outside = locate_common_points(
        CommonPointPlan(points=points),
        nodes,
        {"1": tuple(nodes)},
        {"1": "part"},
        require_interior=True,
    )
    fields, _ = _point_fields(geometry)
    # 仿射外推在第二个位置为负；其最近凸权重为第一个原生积分点。
    energies = (0.2, 0.8, 1.0, 4.0)
    labels = fields["strain_energy_density_ip"]["values"].keys()
    fields["strain_energy_density_ip"]["values"] = dict(zip(labels, energies, strict=True))
    names = ("stress", "strain_energy_density")
    reader = ElementFieldSampler(fields, names, 1e-9)
    assert reader.evaluate(inside).values["strain_energy_density"] == pytest.approx(1.5)
    assert reader.evaluate(inside).energy_projection is None
    sample = reader.evaluate(outside)
    assert sample.energy_projection is not None
    assert sample.energy_projection.weights == pytest.approx((1.0, 0.0, 0.0, 0.0))
    assert sample.energy_projection.distance > 0.0
    assert sample.values["strain_energy_density"] == pytest.approx(0.2)
    assert sample.values["stress"] == pytest.approx((10.5, 0, 0, 0, 0, 0))
    fields["strain_energy_density_ip"]["values"] = dict.fromkeys(labels, 0.0)
    assert (
        ElementFieldSampler(fields, names, 1e-9).evaluate(outside).values["strain_energy_density"]
        == 0.0
    )
    # 零权重不免除原始场完整性检查。
    fields["strain_energy_density_ip"]["values"]["1@ip4"] = -0.1
    assert ElementFieldSampler(fields, names, 1e-9).evaluate(outside).field_issues == {
        "strain_energy_density": "integration_point_value_missing_or_invalid"
    }


def test_quadratic_edge_support_resolves_before_evaluating_shape_functions() -> None:
    vertices: dict[str, Vec3] = {
        "a": (0.0, 0.0, 0.0),
        "b": (1.0, 0.0, 0.0),
        "c": (0.0, 1.0, 0.0),
        "d": (0.0, 0.0, 1.0),
        "e": (0.0, -1.0, 0.0),
        "f": (0.0, 1.0, -1.0),
    }
    nodes = vertices.copy()
    cells = {}
    for label, corner in (("1", ("a", "b", "c", "d")), ("2", ("a", "b", "e", "f"))):
        mids = []
        for i, j in TETRAHEDRON_EDGES:
            m = "".join(sorted((corner[i], corner[j])))
            x, y, z = (
                (a + b) / 2.0 for a, b in zip(vertices[corner[i]], vertices[corner[j]], strict=True)
            )
            nodes[m] = x, y, z
            mids.append(m)
        cells[label] = (*corner, *mids)
    plan = CommonPointPlan(
        points=(CommonPoint(point_id="edge", part_id="part", xyz=(0.75, 4e-13, 0.0)),)
    )
    (position,) = locate_common_points(plan, nodes, cells, dict.fromkeys(cells, "part"))
    assert position.issue is None
    assert dict(position.node_weights) == pytest.approx({"a": -0.125, "b": 0.375, "ab": 0.75})
    (interior,) = locate_common_points(
        plan, nodes, cells, dict.fromkeys(cells, "part"), require_interior=True
    )
    assert interior.issue == "element_boundary"
