"""CAD 面对应的几何范围、节点插值和归属约束。"""

from __future__ import annotations

import math

import pytest

from mechagent.core.adapters.gmsh_cad_mesh import _inp_coordinate
from mechagent.core.boundary_sampling import BoundaryLocator
from mechagent.core.cad_mesh import CADStaticBoundaries, CADSurfaceMesh, Facet
from mechagent.core.models import ElementType
from mechagent.core.tetrahedral import Vec3


def _surface(
    nodes: dict[int, Vec3],
    faces: dict[str, list[Facet]],
    *,
    element_type: ElementType = ElementType.C3D4,
    unmapped: frozenset[int] = frozenset(),
) -> CADStaticBoundaries:
    return CADStaticBoundaries(
        mesh_lines=[],
        mesh_sha256="",
        nodes=nodes,
        constrained=set(),
        nodal_loads={},
        applied_resultant=(0.0, 0.0, 0.0),
        reference_force_n=0.0,
        elements={},
        element_type=element_type,
        assembly=None,
        materials_by_part={},
        element_parts={},
        surface_faces={
            face: CADSurfaceMesh(part_id="part", cad_area_mm2=0.5, triangles=triangles)
            for face, triangles in faces.items()
        },
        unmapped_exterior_nodes=unmapped,
    )


def test_boundary_intersection_preserves_both_face_ids() -> None:
    coordinates = {1: (0.0, 0.0, 0.0), 2: (1.0, 0.0, 0.0), 3: (0.0, 1.0, 0.0), 4: (0.0, 0.0, 1.0)}
    faces: dict[str, list[Facet]] = {"y": [(1, 2, 4)], "z": [(1, 2, 3)]}
    xyz = (0.25, 0.02, 0.01)
    source = _surface(coordinates, faces)
    target = _surface({**coordinates, 1: xyz}, faces)
    locator = BoundaryLocator(source, target)
    position = locator.locate("1", xyz, frozenset(("part",)), 0.03)
    assert position.face_ids == ("y", "z")
    assert position.source_xyz_mm == (0.25, 0.0, 0.0)
    assert position.distance_mm == pytest.approx(math.hypot(0.02, 0.01))
    assert dict(position.weights) == {"1": 0.75, "2": 0.25}
    assert (
        locator.locate("1", xyz, frozenset(("part",)), 0.02).issue == "source_surface_out_of_range"
    )
    assert (
        locator.locate("1", xyz, frozenset(("part", "other")), 0.03).issue
        == "target_shared_material_node"
    )
    assert (
        BoundaryLocator(source, _surface(target.nodes, faces, unmapped=frozenset({1})))
        .locate("1", xyz, frozenset(("part",)), 0.03)
        .issue
        == "target_surface_unmapped"
    )


def test_quadratic_correspondence_evaluates_on_the_original_surface() -> None:
    points = {
        1: (0.0, 0.0, 0.0),
        2: (1.0, 0.0, 0.0),
        3: (0.0, 1.0, 0.0),
        4: (0.5, 0.0, 0.1),
        5: (0.5, 0.5, 0.0),
        6: (0.0, 0.5, 0.0),
    }
    xyz = (0.25, 0.25, 0.06)
    source = _surface(points, {"face": [(1, 2, 3, 4, 5, 6)]}, element_type=ElementType.C3D10)
    target = _surface({**points, 1: xyz}, {"face": [(1, 2, 3)]})
    result = BoundaryLocator(source, target).locate("1", xyz, frozenset(("part",)), 0.05)
    assert result.source_xyz_mm is not None
    x, y, z = result.source_xyz_mm
    assert z == pytest.approx(0.4 * x * (1 - x - y))
    assert result.distance_mm == pytest.approx(math.dist(xyz, result.source_xyz_mm))
    assert sum(w for _, w in result.weights) == pytest.approx(1.0)
    assert any(w < 0 for _, w in result.weights)


def test_coincident_face_candidates_with_distinct_stencils_are_ambiguous() -> None:
    points = {1: (0.0, 0.0, 0.0), 2: (1.0, 0.0, 0.0), 3: (0.0, 1.0, 0.0)}
    source = _surface(
        {**points, **{i + 3: v for i, v in points.items()}}, {"face": [(1, 2, 3), (4, 5, 6)]}
    )
    target = _surface(points, {"face": [(1, 2, 3)]})
    position = BoundaryLocator(source, target).locate(
        "1", (0.3, 0.3, 0.02), frozenset(("part",)), 0.05
    )
    assert position.issue == "source_surface_ambiguous"
    assert not position.weights


@pytest.mark.parametrize(
    "value", [3.3306690738749999e-15, -1.2345678901234567e-7, 29.962707636612345]
)
def test_cad_coordinate_fits_calculix_and_preserves_geometry(value: float) -> None:
    token = _inp_coordinate(value)
    assert len(token) <= 20
    assert float(token) == pytest.approx(value, rel=5e-14, abs=0.0)
