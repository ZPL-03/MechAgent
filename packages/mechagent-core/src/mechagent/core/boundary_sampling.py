"""在已核验的 CAD 外表面上建立方向性位移对应。"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Literal

from mechagent.core.cad_mesh import CADStaticBoundaries, Facet
from mechagent.core.spatial_index import BoundsTree, isoparametric_bounds
from mechagent.core.tetrahedral import (
    _TRIANGLE_EDGES,
    Vec3,
    _cross,
    _dot,
    _minus,
    _quadratic_shape,
    _weighted_vector,
)

_SUBFACES = ((0, 3, 5), (3, 1, 4), (5, 4, 2), (3, 4, 5))
_SUBEDGES = ((0, 2), (2, 1))
_BoundaryIssue = Literal[
    "target_interior_node",
    "target_surface_unmapped",
    "target_shared_material_node",
    "source_surface_unmapped",
    "source_surface_out_of_range",
    "source_surface_ambiguous",
]


@dataclass(frozen=True)
class BoundaryPoint:
    """同一 CAD 面或面交界上的候选位置及其有限元节点权重。"""

    face_ids: tuple[str, ...] = ()
    source_xyz_mm: Vec3 | None = None
    distance_mm: float | None = None
    weights: tuple[tuple[str, float], ...] = ()
    issue: _BoundaryIssue | None = None


@dataclass(frozen=True)
class _Patch:
    labels: tuple[str, ...]
    points: tuple[Vec3, ...]
    corners: int
    edges: tuple[tuple[int, int], ...]
    bounds_min: Vec3
    bounds_max: Vec3

    @classmethod
    def build(cls, mesh: CADStaticBoundaries, facet: Facet, corners: int) -> _Patch:
        points = tuple(mesh.nodes[node] for node in facet)
        edges: tuple[tuple[int, int], ...] = _TRIANGLE_EDGES if corners == 3 else ((0, 1),)
        if len(facet) == corners:
            edges = ()
        minimum, maximum = isoparametric_bounds(points, corners, edges)
        return cls(tuple(map(str, facet)), points, corners, edges, minimum, maximum)

    def proposals(self, point: Vec3) -> Iterator[tuple[Vec3, tuple[tuple[str, float], ...]]]:
        # 用子三角形或子线段提供参考坐标，再由原生形函数计算位置及位移权重。
        if not self.edges:
            weights = _closest_weights(point, self.points)
            yield _weighted_vector(self.points, weights), self._stencil(weights)
            return
        # 参考节点为顶点的单位向量及其边中点。
        refs = tuple(
            tuple(float(i == j) for j in range(self.corners)) for i in range(self.corners)
        ) + tuple(
            tuple(0.5 if k in (i, j) else 0.0 for k in range(self.corners)) for i, j in self.edges
        )
        for sub in _SUBFACES if self.corners == 3 else _SUBEDGES:
            sub_weights = _closest_weights(point, tuple(self.points[i] for i in sub))
            ref = tuple(
                math.fsum(refs[i][axis] * value for i, value in zip(sub, sub_weights, strict=True))
                for axis in range(self.corners)
            )
            weights = _quadratic_shape(ref, self.edges)
            yield _weighted_vector(self.points, weights), self._stencil(weights)

    def _stencil(self, weights: Sequence[float]) -> tuple[tuple[str, float], ...]:
        return tuple(
            sorted((node, w) for node, w in zip(self.labels, weights, strict=True) if w != 0.0)
        )


class BoundaryLocator:
    """用双方均已绑定的 CAD 面识别外表面、交边和角点。"""

    def __init__(self, source: CADStaticBoundaries, target: CADStaticBoundaries) -> None:
        self.source_faces = source.surface_faces
        self.target_faces = target.surface_faces
        self.target_unmapped = target.unmapped_exterior_nodes
        self.target_signatures = _node_faces(target)
        source_signatures = _node_faces(source)
        patches: defaultdict[tuple[str, ...], list[_Patch]] = defaultdict(list)
        edge_faces: defaultdict[Facet, set[str]] = defaultdict(set)
        for face_id, face in source.surface_faces.items():
            for facet in face.triangles:
                patches[face_id,].append(_Patch.build(source, facet, 3))
                for edge_index, (i, j) in enumerate(_TRIANGLE_EDGES):
                    edge = tuple(sorted((facet[i], facet[j])))
                    if len(facet) == 6:
                        edge += (facet[edge_index + 3],)
                    edge_faces[edge].add(face_id)
        for edge, faces in edge_faces.items():
            if len(faces) > 1:
                patches[tuple(sorted(faces))].append(_Patch.build(source, edge, 2))
        surface_corners = {
            node
            for face in source.surface_faces.values()
            for facet in face.triangles
            for node in facet[:3]
        }
        for node in sorted(surface_corners - source.unmapped_exterior_nodes):
            signature = source_signatures[node]
            if len(signature) > 1:
                patches[signature].append(_Patch.build(source, (node,), 1))
        self.index = {faces: BoundsTree[_Patch].build(items) for faces, items in patches.items()}

    def locate(
        self, label: str, xyz: Vec3, parts: frozenset[str], distance_mm: float
    ) -> BoundaryPoint:
        node = int(label)
        faces = self.target_signatures.get(node, ())
        if len(parts) != 1:
            return BoundaryPoint(faces, issue="target_shared_material_node")
        if node in self.target_unmapped:
            return BoundaryPoint(faces, issue="target_surface_unmapped")
        if not faces:
            return BoundaryPoint(issue="target_interior_node")
        tree = self.index.get(faces)
        if tree is None or any(
            face not in self.source_faces
            or self.source_faces[face].part_id != self.target_faces[face].part_id
            for face in faces
        ):
            return BoundaryPoint(faces, issue="source_surface_unmapped")
        proposals = []
        for patch in tree.candidates(xyz, distance_mm):
            for location, weights in patch.proposals(xyz):
                distance = math.dist(location, xyz)
                if distance <= distance_mm:
                    proposals.append((distance, location, weights))
        if not proposals:
            return BoundaryPoint(faces, issue="source_surface_out_of_range")
        distance, location, weights = min(proposals)
        # 距离在浮点分辨率内相同的候选须有一致的位移支撑。
        epsilon = 16 * math.ulp(max(1.0, *map(abs, xyz)))
        if any(
            other_distance - distance <= epsilon and not _same_stencil(weights, other_weights)
            for other_distance, _, other_weights in proposals
        ):
            return BoundaryPoint(faces, issue="source_surface_ambiguous")
        return BoundaryPoint(faces, location, distance, weights)


def _node_faces(mesh: CADStaticBoundaries) -> dict[int, tuple[str, ...]]:
    faces_by_node: defaultdict[int, set[str]] = defaultdict(set)
    for face_id, face in mesh.surface_faces.items():
        for facet in face.triangles:
            for node in facet:
                faces_by_node[node].add(face_id)
    return {node: tuple(sorted(faces)) for node, faces in faces_by_node.items()}


def _same_stencil(
    left: tuple[tuple[str, float], ...], right: tuple[tuple[str, float], ...]
) -> bool:
    a, b = dict(left), dict(right)
    return all(abs(a.get(n, 0.0) - b.get(n, 0.0)) <= 1e-12 for n in a.keys() | b.keys())


def _segment_parameter(point: Vec3, first: Vec3, last: Vec3) -> float:
    direction = _minus(last, first)
    length_squared = _dot(direction, direction)
    return (
        min(1.0, max(0.0, _dot(_minus(point, first), direction) / length_squared))
        if length_squared
        else 0.0
    )


def _closest_weights(point: Vec3, simplex: tuple[Vec3, ...]) -> tuple[float, ...]:
    if len(simplex) == 1:
        return (1.0,)
    if len(simplex) == 2:
        t = _segment_parameter(point, *simplex)
        return 1.0 - t, t
    a, b, c = simplex
    u, v, x = _minus(b, a), _minus(c, a), _minus(point, a)
    normal = _cross(u, v)
    area_squared = _dot(normal, normal)
    if area_squared > 0.0:
        w1 = _dot(_cross(x, v), normal) / area_squared
        w2 = _dot(_cross(u, x), normal) / area_squared
        w0 = math.fsum((1.0, -w1, -w2))
        if min(w0, w1, w2) >= 0.0:
            return w0, w1, w2
    # 平面投影落在三角形之外时，最近点位于三条边之一。
    choices = []
    for i, j in _TRIANGLE_EDGES:
        t = _segment_parameter(point, simplex[i], simplex[j])
        weights = tuple(1.0 - t if k == i else t if k == j else 0.0 for k in range(3))
        choices.append((math.dist(point, _weighted_vector(simplex, weights)), weights))
    return min(choices)[1]
