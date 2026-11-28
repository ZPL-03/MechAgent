"""将当前 OCC 会话的面离散为带拓扑标识的显示三角片。"""

from __future__ import annotations

import math

import gmsh

from mechagent.core.cad import CADGeometrySummary, CADSurfacePreview
from mechagent.core.exceptions import CADError

_MAX_FACES = 256
_MAX_VERTICES = 40_000
_MAX_TRIANGLES = 80_000


def tessellate_cad_surfaces(summary: CADGeometrySummary) -> CADSurfacePreview:
    """仅在摘要所属会话内使用原生面标签；提交和求解始终按稳定面标识校验。"""

    faces = [item for item in summary.topology_entities if item.dimension == 2]
    if not faces:
        raise CADError("该 CAD 模型没有可预览的面。")
    # 同时约束浏览器绘制开销与预检响应大小，超限时不返回残缺曲面。
    if len(faces) > _MAX_FACES:
        raise CADError(f"曲面预览最多支持 {_MAX_FACES} 个面。")
    span = math.dist(summary.bbox_min, summary.bbox_max)
    if not math.isfinite(span) or span <= 0:
        raise CADError("CAD 包围盒无法用于曲面预览。")
    try:
        gmsh.option.setNumber("Mesh.ElementOrder", 1)
        gmsh.option.setNumber("Mesh.RecombineAll", 0)
        gmsh.option.setNumber("Mesh.MeshSizeMin", span / 200)
        gmsh.option.setNumber("Mesh.MeshSizeMax", span / 28)
        gmsh.option.setNumber("Mesh.MeshSizeFromCurvature", 24)
        gmsh.model.mesh.generate(2)
        tags, coordinates, _ = gmsh.model.mesh.getNodes()
    except Exception as exc:  # Gmsh Python 接口以 Exception 报告原生离散错误。
        raise CADError("CAD 曲面离散失败。") from exc
    if len(tags) > _MAX_VERTICES:
        raise CADError(f"曲面预览最多支持 {_MAX_VERTICES} 个顶点。")
    if not len(tags) or len(coordinates) != 3 * len(tags):
        raise CADError("曲面离散未返回完整的顶点坐标。")
    index = {int(tag): i for i, tag in enumerate(tags)}
    vertices = [
        (float(coordinates[i]), float(coordinates[i + 1]), float(coordinates[i + 2]))
        for i in range(0, len(coordinates), 3)
    ]
    if len(index) != len(vertices) or not all(math.isfinite(v) for row in vertices for v in row):
        raise CADError("曲面离散包含重复的顶点标识或无效坐标。")
    triangles: dict[str, list[tuple[int, int, int]]] = {}
    count = 0
    for face in faces:
        try:
            kinds, _, nodes = gmsh.model.mesh.getElements(2, face.native_tag)
        except Exception as exc:
            raise CADError("无法读取与 CAD 面对应的三角片。") from exc
        if list(kinds) != [2] or len(nodes) != 1 or not len(nodes[0]) or len(nodes[0]) % 3:
            raise CADError("曲面离散未覆盖全部 CAD 面。")
        connectivity = nodes[0]
        count += len(connectivity) // 3
        if count > _MAX_TRIANGLES:
            raise CADError(f"曲面预览最多支持 {_MAX_TRIANGLES} 个三角片。")
        try:
            triangles[face.stable_id] = [
                (
                    index[int(connectivity[i])],
                    index[int(connectivity[i + 1])],
                    index[int(connectivity[i + 2])],
                )
                for i in range(0, len(connectivity), 3)
            ]
        except KeyError as exc:
            raise CADError("曲面离散引用了不存在的顶点。") from exc
    return CADSurfacePreview(vertices=vertices, faces=triangles)
