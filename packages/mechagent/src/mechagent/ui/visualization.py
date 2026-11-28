"""MechAgent 工作流摘要可视化。"""

from __future__ import annotations

import html
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, cast

from mechagent.core.adapters.calculix import read_frd_final_nodal_fields
from mechagent.core.exceptions import SolverError
from mechagent.core.models.geometry import STRUCTURED_HEXAHEDRA

_INP_ELEMENT_ARITIES = {
    "beam": {"B31": 2},
    "plate": {"S3": 3, "S4": 4, "S4R": 4, "CPS4": 4},
    "solid": {"C3D4": 4, "C3D10": 10, **{kind.value: 8 for kind in STRUCTURED_HEXAHEDRA}},
}


@dataclass(frozen=True)
class Visualization:
    """单个任务的可视化文档。"""

    task_id: str
    title: str
    kind: str
    svg: str
    caption: str
    scene: dict[str, Any] | None = None
    archive: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "task_id": self.task_id,
            "title": self.title,
            "kind": self.kind,
            "svg": self.svg,
            "caption": self.caption,
        }
        if self.scene is not None:
            data["scene"] = self.scene
        if self.archive is not None:
            data["archive"] = self.archive
        return data


def visualizations_from_summary(summary: dict[str, Any]) -> list[Visualization]:
    """根据公开 SDK 摘要生成任务可视化。"""

    visuals: list[Visualization] = []
    for task in _list_value(summary.get("tasks")):
        if not isinstance(task, dict):
            continue
        model_params = _dict_value(task.get("model_params"))
        solver_result = _dict_value(task.get("solver_result"))
        if not model_params:
            visuals.append(_message_visualization(task, "缺少可视化参数。"))
            continue
        geometry = _dict_value(model_params.get("geometry"))
        geometry_type = str(geometry.get("type", "unknown")).lower()
        try:
            data = _task_field_data(task, geometry_type)
        except (OSError, ValueError):
            visuals.append(_message_visualization(task, "无法读取求解输入中的网格连接。"))
            continue
        except SolverError:
            visuals.append(_message_visualization(task, "无法读取 FRD 的最终解帧。"))
            continue
        if geometry_type == "beam":
            visuals.append(_beam_visualization(task, model_params, solver_result, data))
        elif geometry_type == "plate":
            visuals.append(_plate_visualization(task, model_params, solver_result, data))
        elif geometry_type == "solid":
            visuals.append(_solid_visualization(task, model_params, solver_result, data))
        else:
            visuals.append(_message_visualization(task, f"{geometry_type} 几何没有可用视图模板。"))
    return visuals


def _task_field_data(task: dict[str, Any], geometry_type: str) -> "_FieldData":
    solver_result = _dict_value(task.get("solver_result"))
    mesh_result = _dict_value(task.get("mesh_result"))
    output_files = [Path(str(item)) for item in _list_value(solver_result.get("output_files"))]
    mesh_file = _optional_path(mesh_result.get("mesh_file")) or _optional_path(
        solver_result.get("mesh_file")
    )
    input_file = _first_existing_path(
        [*_paths_with_suffix(output_files, ".inp"), mesh_file],
    )
    frd_file = _first_existing_path(_paths_with_suffix(output_files, ".frd"))
    nodes, elements = _parse_inp_mesh(input_file, geometry_type) if input_file else ({}, [])
    fields = read_frd_final_nodal_fields(frd_file) if frd_file and elements else {}
    displacement_values = fields.get("displacement", {}).get("values", {})
    stress_values = fields.get("stress", {}).get("values", {})
    displacements = {int(label): (v[0], v[1], v[2]) for label, v in displacement_values.items()}
    stresses = {int(label): _stress_tuple(tuple(v)) for label, v in stress_values.items()}
    if geometry_type in {"beam", "plate"}:
        # CalculiX 梁、壳的展开节点需先归并；实体节点直接按求解标签对应。
        displacements = _align_vector_field_to_nodes(nodes, displacements)
        stresses = _align_stress_field_to_nodes(nodes, stresses)
    return _FieldData(
        nodes=nodes,
        elements=elements,
        displacements={label: displacements[label] for label in nodes}
        if nodes.keys() <= displacements.keys()
        else {},
        stresses={label: stresses[label] for label in nodes}
        if nodes.keys() <= stresses.keys()
        else {},
    )


@dataclass(frozen=True)
class _MeshElement:
    label: int
    type: str
    nodes: tuple[int, ...]


@dataclass(frozen=True)
class _FieldData:
    nodes: dict[int, tuple[float, float, float]]
    elements: list[_MeshElement]
    displacements: dict[int, tuple[float, float, float]]
    stresses: dict[int, tuple[float, float, float, float, float, float]]

    @property
    def has_real_mesh(self) -> bool:
        return bool(self.nodes and self.elements)

    @property
    def has_real_results(self) -> bool:
        return bool(self.displacements or self.stresses)


@dataclass(frozen=True)
class _SceneField:
    key: str
    name: str
    unit: str
    kind: str
    values: dict[int, float]


def _scene_payload(
    task: dict[str, Any],
    model_params: dict[str, Any],
    solver_result: dict[str, Any],
    data: _FieldData,
    *,
    mode: str,
) -> dict[str, Any]:
    geometry = _dict_value(model_params.get("geometry"))
    mesh = _dict_value(model_params.get("mesh"))
    geometry_type = str(geometry.get("type", "unknown")).lower()
    dimensions = _dimensions(model_params)
    nodes = data.nodes
    elements = data.elements
    displacements = data.displacements
    fields = _scene_fields(displacements, data.stresses)
    peak = max((math.hypot(*disp) for disp in displacements.values()), default=0.0)
    deformation_scale = _scene_deformation_scale(geometry_type, nodes, peak, mode)
    original_bounds = _scene_bounds(nodes)
    deformed_bounds = _scene_deformed_bounds(nodes, displacements, deformation_scale)
    node_entries = [
        {
            "id": node_id,
            "position": [point[0], point[1], point[2]],
            **({"displacement": list(displacements[node_id])} if displacements else {}),
            **(
                {
                    "scalar": fields[0].values[node_id],
                    "fields": {field.key: field.values[node_id] for field in fields},
                }
                if fields
                else {}
            ),
        }
        for node_id, point in sorted(nodes.items())
    ]
    element_entries = [
        {"id": element.label, "type": element.type, "nodes": list(element.nodes)}
        for element in elements
    ]
    mesh_metadata = _dict_value(_dict_value(solver_result.get("mesh_metadata")))
    result_meta = {
        "quantity": str(solver_result.get("quantity", "")),
        "unit": str(solver_result.get("unit", "")),
        "predicted": _optional_float(solver_result.get("predicted")),
        "reference": _optional_float(solver_result.get("reference")),
        "relative_error": _optional_float(solver_result.get("relative_error")),
        "tolerance": _optional_float(solver_result.get("tolerance")),
        "absolute_error": _optional_float(solver_result.get("absolute_error")),
        "absolute_tolerance": _optional_float(solver_result.get("absolute_tolerance")),
        "passed": bool(solver_result.get("passed", False)),
        "verification_status": str(solver_result.get("verification_status", "unverified")),
    }
    return {
        "task_id": str(task.get("task_id", "")),
        "task_title": _title(task),
        "mode": mode,
        "geometry_type": geometry_type,
        "dimensions": dimensions,
        "mesh": {
            "element_type": " / ".join(sorted({element.type for element in elements})),
            "seed_size": _optional_float(mesh.get("seed_size")),
            "node_count": len(nodes),
            "element_count": len(elements),
            "source": str(mesh_metadata.get("source", "solver")),
            "quality": _dict_value(_dict_value(solver_result.get("mesh_metadata")).get("quality")),
        },
        "nodes": node_entries,
        "elements": element_entries,
        **({"scalar": _field_metadata(fields[0])} if fields else {}),
        "fields": [_field_metadata(field) for field in fields],
        "loads": _scene_loads(model_params),
        "boundary_conditions": _scene_boundary_conditions(model_params),
        "deformation_scale": deformation_scale,
        "bounds": {
            "original": original_bounds,
            "deformed": deformed_bounds,
        },
        "camera": _scene_camera(geometry_type, original_bounds, deformed_bounds, mode),
        "result": result_meta,
        "has_real_mesh": data.has_real_mesh,
        "has_real_results": data.has_real_results,
    }


def _field_metadata(field: _SceneField) -> dict[str, Any]:
    return {
        "key": field.key,
        "name": field.name,
        "unit": field.unit,
        "kind": field.kind,
        "min": min(field.values.values()),
        "max": max(field.values.values()),
    }


def _scene_loads(model_params: dict[str, Any]) -> list[dict[str, Any]]:
    loads: list[dict[str, Any]] = []
    for item in _list_value(model_params.get("loads")):
        load = _dict_value(item)
        if not load:
            continue
        direction = _direction(load.get("direction"))
        loads.append(
            {
                "type": str(load.get("type", "")),
                "magnitude": _optional_float(load.get("magnitude")),
                "region": str(load.get("region", "")),
                "direction": direction,
            }
        )
    return loads


def _scene_boundary_conditions(model_params: dict[str, Any]) -> list[dict[str, Any]]:
    boundary_conditions: list[dict[str, Any]] = []
    for item in _list_value(model_params.get("bcs")):
        bc = _dict_value(item)
        if not bc:
            continue
        boundary_conditions.append(
            {
                "type": str(bc.get("type", "")),
                "region": str(bc.get("region", "")),
                "dofs": [str(dof) for dof in _list_value(bc.get("dofs"))],
                "values": [
                    value
                    for value in (
                        _optional_float(raw_value) for raw_value in _list_value(bc.get("values"))
                    )
                    if value is not None
                ],
            }
        )
    return boundary_conditions


def _direction(value: Any) -> list[float]:
    components: list[float] = []
    for component in _list_value(value):
        number = _optional_float(component)
        components.append(number if number is not None else 0.0)
    while len(components) < 3:
        components.append(0.0)
    return components[:3]


def _scene_fields(
    displacements: dict[int, tuple[float, float, float]],
    stresses: dict[int, tuple[float, float, float, float, float, float]],
) -> list[_SceneField]:
    fields: list[_SceneField] = []
    if displacements:
        fields.extend(
            [
                _SceneField(
                    key="u_mag",
                    name="U 位移模量",
                    unit="mm",
                    kind="displacement",
                    values={node_id: math.hypot(*disp) for node_id, disp in displacements.items()},
                ),
                _SceneField(
                    key="ux",
                    name="Ux 位移",
                    unit="mm",
                    kind="displacement",
                    values={node_id: disp[0] for node_id, disp in displacements.items()},
                ),
                _SceneField(
                    key="uy",
                    name="Uy 位移",
                    unit="mm",
                    kind="displacement",
                    values={node_id: disp[1] for node_id, disp in displacements.items()},
                ),
                _SceneField(
                    key="uz",
                    name="Uz 位移",
                    unit="mm",
                    kind="displacement",
                    values={node_id: disp[2] for node_id, disp in displacements.items()},
                ),
            ]
        )
    if stresses:
        fields.extend(
            [
                _SceneField(
                    key="s_mises",
                    name="S Mises",
                    unit="MPa",
                    kind="stress",
                    values={node_id: _von_mises(stress) for node_id, stress in stresses.items()},
                ),
                _SceneField(
                    key="sxx",
                    name="Sxx 应力",
                    unit="MPa",
                    kind="stress",
                    values={node_id: stress[0] for node_id, stress in stresses.items()},
                ),
                _SceneField(
                    key="syy",
                    name="Syy 应力",
                    unit="MPa",
                    kind="stress",
                    values={node_id: stress[1] for node_id, stress in stresses.items()},
                ),
                _SceneField(
                    key="szz",
                    name="Szz 应力",
                    unit="MPa",
                    kind="stress",
                    values={node_id: stress[2] for node_id, stress in stresses.items()},
                ),
                _SceneField(
                    key="sxy",
                    name="Sxy 应力",
                    unit="MPa",
                    kind="stress",
                    values={node_id: stress[3] for node_id, stress in stresses.items()},
                ),
                _SceneField(
                    key="syz",
                    name="Syz 应力",
                    unit="MPa",
                    kind="stress",
                    values={node_id: stress[4] for node_id, stress in stresses.items()},
                ),
                _SceneField(
                    key="sxz",
                    name="Sxz 应力",
                    unit="MPa",
                    kind="stress",
                    values={node_id: stress[5] for node_id, stress in stresses.items()},
                ),
            ]
        )
    if fields:
        return fields
    return []


def _von_mises(stress: tuple[float, float, float, float, float, float]) -> float:
    sxx, syy, szz, sxy, syz, sxz = stress
    return math.sqrt(
        0.5 * ((sxx - syy) ** 2 + (syy - szz) ** 2 + (szz - sxx) ** 2)
        + 3.0 * (sxy**2 + syz**2 + sxz**2)
    )


def _scene_deformation_scale(
    geometry_type: str,
    nodes: dict[int, tuple[float, float, float]],
    peak_displacement: float,
    mode: str,
) -> float:
    if mode == "geometry":
        return 0.0
    span = max(max(axis) - min(axis) for axis in zip(*nodes.values(), strict=True))
    ratio = {"beam": 0.28, "plate": 0.22, "solid": 0.18}.get(geometry_type, 0.18)
    return _deformation_scale(span, peak_displacement, ratio)


def _scene_bounds(
    nodes: dict[int, tuple[float, float, float]],
) -> dict[str, list[float]]:
    x_values = [point[0] for point in nodes.values()]
    y_values = [point[1] for point in nodes.values()]
    z_values = [point[2] for point in nodes.values()]
    return {
        "min": [min(x_values), min(y_values), min(z_values)],
        "max": [max(x_values), max(y_values), max(z_values)],
    }


def _scene_deformed_bounds(
    nodes: dict[int, tuple[float, float, float]],
    displacements: dict[int, tuple[float, float, float]],
    deformation_scale: float,
) -> dict[str, list[float]]:
    points = [
        (
            point[0] + displacements.get(node_id, (0.0, 0.0, 0.0))[0] * deformation_scale,
            point[1] + displacements.get(node_id, (0.0, 0.0, 0.0))[1] * deformation_scale,
            point[2] + displacements.get(node_id, (0.0, 0.0, 0.0))[2] * deformation_scale,
        )
        for node_id, point in nodes.items()
    ]
    x_values = [point[0] for point in points]
    y_values = [point[1] for point in points]
    z_values = [point[2] for point in points]
    return {
        "min": [min(x_values), min(y_values), min(z_values)],
        "max": [max(x_values), max(y_values), max(z_values)],
    }


def _scene_camera(
    geometry_type: str,
    original_bounds: dict[str, list[float]],
    deformed_bounds: dict[str, list[float]],
    mode: str,
) -> dict[str, list[float]]:
    bounds = deformed_bounds if mode == "result" else original_bounds
    min_point = bounds["min"]
    max_point = bounds["max"]
    center = [(min_point[index] + max_point[index]) / 2.0 for index in range(3)]
    span_x = max(max_point[0] - min_point[0], 1.0)
    span_y = max(max_point[1] - min_point[1], 1.0)
    span_z = max(max_point[2] - min_point[2], 1.0)
    span = max(span_x, span_y, span_z)
    if geometry_type == "beam":
        position = [center[0] + span * 1.4, center[1] + span * 0.9, center[2] + span * 0.7]
    elif geometry_type == "plate":
        position = [center[0] + span * 1.0, center[1] + span * 1.0, center[2] + span * 1.1]
    else:
        position = [center[0] + span * 1.2, center[1] + span * 0.9, center[2] + span * 0.8]
    return {
        "position": position,
        "target": center,
        "up": [0.0, 0.0, 1.0 if geometry_type != "beam" else 1.0],
    }


def _span(values: list[float], default: float) -> float:
    if not values:
        return default
    return max(values) - min(values) if max(values) > min(values) else default


def _beam_visualization(
    task: dict[str, Any],
    model_params: dict[str, Any],
    solver_result: dict[str, Any],
    data: _FieldData,
) -> Visualization:
    missing = _missing_result_data(data)
    if missing:
        return _message_visualization(task, missing)
    nodes = data.nodes
    displacements = data.displacements
    length = _span([point[0] for point in nodes.values()], 1000.0)
    points = sorted(nodes.items(), key=lambda item: item[1][0])
    max_deflection = max(
        (abs(displacements.get(node_id, (0.0, 0.0, 0.0))[1]) for node_id, _ in points),
        default=0.0,
    )
    deformation_scale = _deformation_scale(length, max_deflection, 0.28)

    def original_point(point: tuple[float, float, float]) -> tuple[float, float]:
        return _map_xy(point[0], 0.0, (0.0, length), (-length * 0.35, length * 0.35), 740, 220)

    def deformed_point(node_id: int, point: tuple[float, float, float]) -> tuple[float, float]:
        disp = displacements.get(node_id, (0.0, 0.0, 0.0))
        return _map_xy(
            point[0],
            disp[1] * deformation_scale,
            (0.0, length),
            (-length * 0.35, length * 0.35),
            740,
            220,
        )

    original = " ".join(_point_text(*original_point(point)) for _, point in points)
    deformed = " ".join(_point_text(*deformed_point(node_id, point)) for node_id, point in points)
    tip_x, tip_y = deformed_point(points[-1][0], points[-1][1])
    value_label = _metric_label(solver_result)
    svg = f"""
<svg viewBox="0 0 740 220" role="img" aria-label="{_esc(_title(task))} beam visualization" xmlns="http://www.w3.org/2000/svg">
  <rect x="0" y="0" width="740" height="220" rx="10" fill="#f7f8fb"/>
  <text x="28" y="34" class="title">{_esc(_title(task))}</text>
  <text x="28" y="56" class="meta">B31 梁模型 · 蓝色为按位移放大的变形线</text>
  <line x1="72" y1="64" x2="72" y2="166" stroke="#374151" stroke-width="5"/>
  <polyline
    points="{original}"
    fill="none"
    stroke="#9ca3af"
    stroke-width="3"
    stroke-dasharray="8 8"/>
  <polyline
    points="{deformed}"
    fill="none"
    stroke="#2563eb"
    stroke-width="5"
    stroke-linecap="round"
    stroke-linejoin="round"/>
  <circle cx="{tip_x:.2f}" cy="{tip_y:.2f}" r="6" fill="#1d4ed8"/>
  <path
    d="M660 66 L660 118 M660 118 L650 102 M660 118 L670 102"
    fill="none"
    stroke="#dc2626"
    stroke-width="4"
    stroke-linecap="round"/>
  <text x="576" y="60" class="load">载荷方向</text>
  <rect x="28" y="176" width="684" height="30" rx="6" fill="#ffffff" stroke="#e5e7eb"/>
  <text x="44" y="196" class="metric">{_esc(value_label)}</text>
</svg>
"""
    return Visualization(
        task_id=str(task.get("task_id", "")),
        title=_title(task),
        kind="beam",
        svg=_style_svg(svg),
        caption="梁图使用求解器输出的真实节点位移场绘制变形线。",
        scene=_scene_payload(task, model_params, solver_result, data, mode="result"),
    )


def _plate_visualization(
    task: dict[str, Any],
    model_params: dict[str, Any],
    solver_result: dict[str, Any],
    data: _FieldData,
) -> Visualization:
    missing = _missing_result_data(data)
    if missing:
        return _message_visualization(task, missing)
    nodes = data.nodes
    displacements = data.displacements
    length = _span([point[0] for point in nodes.values()], 300.0)
    width = _span([point[1] for point in nodes.values()], 200.0)
    elements = [element.nodes for element in data.elements]
    if not elements:
        return _message_visualization(task, "真实网格不含可绘制的板单元。")
    uz_values = [abs(displacements.get(node_id, (0.0, 0.0, 0.0))[2]) for node_id in nodes]
    max_uz = max(uz_values, default=0.0)
    polygons = []
    for element in elements[:1600]:
        if not all(node_id in nodes for node_id in element):
            continue
        intensity = sum(
            abs(displacements.get(node_id, (0.0, 0.0, 0.0))[2]) for node_id in element
        ) / max(
            len(element),
            1,
        )
        color = _heat_color(intensity / max_uz if max_uz > 0 else 0.0)
        points = " ".join(
            _point_text(
                *_map_xy(
                    nodes[node_id][0],
                    nodes[node_id][1],
                    (0.0, length),
                    (0.0, width),
                    740,
                    360,
                )
            )
            for node_id in element
        )
        polygons.append(
            f'<polygon points="{points}" fill="{color}" stroke="#e5e7eb" stroke-width="0.8"/>'
        )
    svg = f"""
<svg viewBox="0 0 740 360" role="img" aria-label="{_esc(_title(task))} plate visualization" xmlns="http://www.w3.org/2000/svg">
  <rect x="0" y="0" width="740" height="360" rx="10" fill="#f7f8fb"/>
  <text x="28" y="34" class="title">{_esc(_title(task))}</text>
  <text x="28" y="56" class="meta">S4 板模型 · 颜色表示 |Uz| 位移幅值</text>
  <g>{"".join(polygons)}</g>
  <rect x="560" y="84" width="128" height="15" fill="url(#heat)"/>
  <text x="560" y="117" class="meta">低</text>
  <text x="664" y="117" class="meta">高</text>
  <defs>
    <linearGradient id="heat" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="#dbeafe"/>
      <stop offset="50%" stop-color="#60a5fa"/>
      <stop offset="100%" stop-color="#dc2626"/>
    </linearGradient>
  </defs>
  <rect x="28" y="310" width="684" height="34" rx="6" fill="#ffffff" stroke="#e5e7eb"/>
  <text x="44" y="332" class="metric">{_esc(_metric_label(solver_result))}</text>
</svg>
"""
    return Visualization(
        task_id=str(task.get("task_id", "")),
        title=_title(task),
        kind="plate",
        svg=_style_svg(svg),
        caption="板图使用壳单元网格、位移场和可用应力场生成工程视图。",
        scene=_scene_payload(task, model_params, solver_result, data, mode="result"),
    )


def _solid_visualization(
    task: dict[str, Any],
    model_params: dict[str, Any],
    solver_result: dict[str, Any],
    data: _FieldData,
) -> Visualization:
    missing = _missing_result_data(data)
    if missing:
        return _message_visualization(task, missing)
    if any(element.type in {"C3D4", "C3D10"} for element in data.elements):
        caption = "几何视图显示有限元网格外表面。结果场量取自 CalculiX FRD 最终解帧。"
        message = _message_visualization(task, "四面体网格和结果场需要 WebGL 视图。")
        return Visualization(
            task_id=message.task_id,
            title=message.title,
            kind="solid",
            svg=message.svg,
            caption=caption,
            scene=_scene_payload(task, model_params, solver_result, data, mode="result"),
        )
    nodes = data.nodes
    displacements = data.displacements
    length = _span([point[0] for point in nodes.values()], 200.0)
    max_u1 = max(
        (abs(displacements.get(node_id, (0.0, 0.0, 0.0))[0]) for node_id in nodes),
        default=0.0,
    )
    deformation_scale = _deformation_scale(length, max_u1, 0.18)
    original = _solid_box_paths(nodes, {})
    deformed = _solid_box_paths(nodes, displacements, deformation_scale)
    svg = f"""
<svg viewBox="0 0 740 320" role="img" aria-label="{_esc(_title(task))} solid visualization" xmlns="http://www.w3.org/2000/svg">
  <rect x="0" y="0" width="740" height="320" rx="10" fill="#f7f8fb"/>
  <text x="28" y="34" class="title">{_esc(_title(task))}</text>
  <text x="28" y="56" class="meta">实体包围盒 · 蓝色为放大后的变形包围盒</text>
  <g opacity="0.7">{original}</g>
  <g>{deformed}</g>
  <rect x="28" y="270" width="684" height="34" rx="6" fill="#ffffff" stroke="#e5e7eb"/>
  <text x="44" y="292" class="metric">{_esc(_metric_label(solver_result))}</text>
</svg>
"""
    return Visualization(
        task_id=str(task.get("task_id", "")),
        title=_title(task),
        kind="solid",
        svg=_style_svg(svg),
        caption="结果场量取自 CalculiX FRD 最终解帧。",
        scene=_scene_payload(task, model_params, solver_result, data, mode="result"),
    )


def _message_visualization(task: dict[str, Any], message: str) -> Visualization:
    svg = f"""
<svg viewBox="0 0 740 220" role="img" aria-label="{_esc(_title(task))} message" xmlns="http://www.w3.org/2000/svg">
  <rect x="0" y="0" width="740" height="220" rx="10" fill="#f7f8fb"/>
  <text x="28" y="38" class="title">{_esc(_title(task))}</text>
  <rect x="28" y="72" width="684" height="94" rx="8" fill="#fff7ed" stroke="#fed7aa"/>
  <text x="48" y="124" class="metric">{_esc(message)}</text>
</svg>
"""
    return Visualization(
        task_id=str(task.get("task_id", "")),
        title=_title(task),
        kind="message",
        svg=_style_svg(svg),
        caption=message,
    )


def _missing_result_data(data: _FieldData) -> str | None:
    if not data.has_real_mesh:
        return "缺少真实网格文件，无法生成结果视图。"
    if not data.has_real_results:
        return "缺少覆盖网格节点的 FRD 最终解帧场量，无法生成结果视图。"
    return None


def _style_svg(svg: str) -> str:
    style = """
<style>
  .title {
    font: 650 18px "Segoe UI Variable Text", "Segoe UI", "Inter", "Microsoft YaHei UI", sans-serif;
    fill: #111827;
  }
  .meta {
    font: 12px "Segoe UI Variable Text", "Segoe UI", "Inter", "Microsoft YaHei UI", sans-serif;
    fill: #6b7280;
  }
  .metric {
    font: 650 14px "Segoe UI Variable Text", "Segoe UI", "Inter", "Microsoft YaHei UI", sans-serif;
    font-variant-numeric: tabular-nums;
    fill: #1f2937;
  }
  .load {
    font: 12px "Segoe UI Variable Text", "Segoe UI", "Inter", "Microsoft YaHei UI", sans-serif;
    fill: #b91c1c;
  }
</style>
"""
    return svg.replace(">", f">{style}", 1).strip()


def _parse_inp_mesh(
    path: Path, geometry_type: str
) -> tuple[dict[int, tuple[float, float, float]], list[_MeshElement]]:
    """读取适配器平铺 INP，保留求解节点和单元标签及连接顺序。"""

    arities = _INP_ELEMENT_ARITIES.get(geometry_type, {})
    nodes: dict[int, tuple[float, float, float]] = {}
    elements: dict[int, _MeshElement] = {}
    section = ""
    element_type = ""
    pending: list[int] = []
    with path.open(encoding="utf-8-sig") as stream:
        for raw in stream:
            line = raw.strip()
            if not line or line.startswith("**"):
                continue
            if line.startswith("*"):
                if pending:
                    raise ValueError("INP 单元连接记录不完整。")
                keyword, *options = [part.strip() for part in line.upper().split(",")]
                section = keyword
                if keyword == "*ELEMENT":
                    element_type = next(
                        (
                            value.strip()
                            for option in options
                            for key, _, value in [option.partition("=")]
                            if key.strip() == "TYPE"
                        ),
                        "",
                    )
                    if element_type not in arities:
                        raise ValueError("INP 单元类型不支持此几何的视图。")
                continue
            parts = [part.strip() for part in line.rstrip(",").split(",")]
            if section == "*NODE":
                label = int(parts[0])
                if len(parts) != 4 or label <= 0 or label in nodes:
                    raise ValueError("INP 节点记录无效。")
                point = (float(parts[1]), float(parts[2]), float(parts[3]))
                if not all(math.isfinite(value) for value in point):
                    raise ValueError("INP 节点坐标必须为有限数值。")
                nodes[label] = point
            elif section == "*ELEMENT":
                pending.extend(int(part) for part in parts)
                if line.endswith(",") and len(pending) < arities[element_type] + 1:
                    continue
                label, *connectivity = pending
                if (
                    label <= 0
                    or label in elements
                    or len(set(connectivity)) != arities[element_type]
                    or len(connectivity) != arities[element_type]
                ):
                    raise ValueError("INP 单元标签或连接不符合单元类型。")
                elements[label] = _MeshElement(label, element_type, tuple(connectivity))
                pending = []
    if pending or any(
        label not in nodes for element in elements.values() for label in element.nodes
    ):
        raise ValueError("INP 单元连接缺少节点。")
    return nodes, list(elements.values())


def _align_vector_field_to_nodes(
    nodes: dict[int, tuple[float, float, float]],
    values: dict[int, tuple[float, float, float]],
) -> dict[int, tuple[float, float, float]]:
    if not nodes or not values:
        return values
    node_ids = sorted(nodes)
    if set(node_ids) & set(values):
        return {node_id: values[node_id] for node_id in node_ids if node_id in values}
    grouped = _group_derived_field_values(node_ids, values)
    if grouped is None:
        return values
    aligned: dict[int, tuple[float, float, float]] = {}
    for node_id, entries in grouped.items():
        averaged = tuple(
            sum(entry[index] for entry in entries) / len(entries) for index in range(3)
        )
        aligned[node_id] = (averaged[0], averaged[1], averaged[2])
    return aligned


def _align_stress_field_to_nodes(
    nodes: dict[int, tuple[float, float, float]],
    values: dict[int, tuple[float, float, float, float, float, float]],
) -> dict[int, tuple[float, float, float, float, float, float]]:
    if not nodes or not values:
        return values
    node_ids = sorted(nodes)
    if set(node_ids) & set(values):
        return {node_id: values[node_id] for node_id in node_ids if node_id in values}
    grouped = _group_derived_field_values(node_ids, values)
    if grouped is None:
        return values
    return {
        node_id: max(
            (_stress_tuple(entry) for entry in entries),
            key=_von_mises,
        )
        for node_id, entries in grouped.items()
    }


def _group_derived_field_values(
    node_ids: list[int],
    values: Mapping[int, tuple[float, ...]],
) -> dict[int, list[tuple[float, ...]]] | None:
    if not node_ids or len(values) % len(node_ids) != 0:
        return None
    group_size = len(values) // len(node_ids)
    if group_size <= 0:
        return None
    ordered_values = [values[key] for key in sorted(values)]
    grouped: dict[int, list[tuple[float, ...]]] = {}
    for index, node_id in enumerate(node_ids):
        start = index * group_size
        grouped[node_id] = ordered_values[start : start + group_size]
    return grouped


def _stress_tuple(value: tuple[float, ...]) -> tuple[float, float, float, float, float, float]:
    return cast(tuple[float, float, float, float, float, float], value[:6])


def _solid_box_paths(
    nodes: dict[int, tuple[float, float, float]],
    displacements: dict[int, tuple[float, float, float]],
    deformation_scale: float = 1.0,
) -> str:
    points = _bbox_points(nodes, displacements, deformation_scale)
    projected = {key: _project_solid(*point) for key, point in points.items()}
    min_x = min(x for x, _ in projected.values())
    max_x = max(x for x, _ in projected.values())
    min_y = min(y for _, y in projected.values())
    max_y = max(y for _, y in projected.values())

    def fit(point: tuple[float, float]) -> tuple[float, float]:
        x, y = point
        sx = 92 + (x - min_x) / max(max_x - min_x, 1.0e-9) * 500
        sy = 90 + (y - min_y) / max(max_y - min_y, 1.0e-9) * 140
        return sx, sy

    edges = [
        ("000", "100"),
        ("100", "110"),
        ("110", "010"),
        ("010", "000"),
        ("001", "101"),
        ("101", "111"),
        ("111", "011"),
        ("011", "001"),
        ("000", "001"),
        ("100", "101"),
        ("110", "111"),
        ("010", "011"),
    ]
    color = "#2563eb" if displacements else "#9ca3af"
    dash = "" if displacements else ' stroke-dasharray="8 8"'
    lines = []
    for a, b in edges:
        x1, y1 = fit(projected[a])
        x2, y2 = fit(projected[b])
        lines.append(
            f'<line x1="{x1:.2f}" y1="{y1:.2f}" x2="{x2:.2f}" y2="{y2:.2f}" '
            f'stroke="{color}" stroke-width="3"{dash}/>'
        )
    return "".join(lines)


def _bbox_points(
    nodes: dict[int, tuple[float, float, float]],
    displacements: dict[int, tuple[float, float, float]],
    deformation_scale: float,
) -> dict[str, tuple[float, float, float]]:
    x_values = [point[0] for point in nodes.values()]
    y_values = [point[1] for point in nodes.values()]
    z_values = [point[2] for point in nodes.values()]
    min_x, max_x = min(x_values), max(x_values)
    min_y, max_y = min(y_values), max(y_values)
    min_z, max_z = min(z_values), max(z_values)

    def point(x: float, y: float, z: float) -> tuple[float, float, float]:
        if not displacements:
            return (x, y, z)
        node_id = min(
            nodes,
            key=lambda item: (
                (nodes[item][0] - x) ** 2 + (nodes[item][1] - y) ** 2 + (nodes[item][2] - z) ** 2
            ),
        )
        disp = displacements.get(node_id, (0.0, 0.0, 0.0))
        return (
            x + disp[0] * deformation_scale,
            y + disp[1] * deformation_scale,
            z + disp[2] * deformation_scale,
        )

    return {
        "000": point(min_x, min_y, min_z),
        "100": point(max_x, min_y, min_z),
        "110": point(max_x, max_y, min_z),
        "010": point(min_x, max_y, min_z),
        "001": point(min_x, min_y, max_z),
        "101": point(max_x, min_y, max_z),
        "111": point(max_x, max_y, max_z),
        "011": point(min_x, max_y, max_z),
    }


def _project_solid(x: float, y: float, z: float) -> tuple[float, float]:
    return (x + 0.45 * y, -0.32 * x + 0.72 * z)


def _map_xy(
    x: float,
    y: float,
    x_range: tuple[float, float],
    y_range: tuple[float, float],
    width: int,
    height: int,
) -> tuple[float, float]:
    margin_x = 72.0
    margin_y = 82.0
    inner_w = width - margin_x * 2
    inner_h = height - margin_y - 56.0
    sx = margin_x + (x - x_range[0]) / max(x_range[1] - x_range[0], 1.0e-9) * inner_w
    sy = margin_y + (1.0 - (y - y_range[0]) / max(y_range[1] - y_range[0], 1.0e-9)) * inner_h
    return sx, sy


def _point_text(x: float, y: float) -> str:
    return f"{x:.2f},{y:.2f}"


def _deformation_scale(length: float, max_displacement: float, ratio: float) -> float:
    if max_displacement <= 0:
        return 1.0
    return max(1.0, length * ratio / max_displacement)


def _heat_color(value: float) -> str:
    clamped = min(max(value, 0.0), 1.0)
    if clamped < 0.5:
        t = clamped / 0.5
        return _rgb(
            int(219 + (96 - 219) * t),
            int(234 + (165 - 234) * t),
            int(254 + (250 - 254) * t),
        )
    t = (clamped - 0.5) / 0.5
    return _rgb(
        int(96 + (220 - 96) * t),
        int(165 + (38 - 165) * t),
        int(250 + (38 - 250) * t),
    )


def _rgb(r: int, g: int, b: int) -> str:
    return f"#{r:02x}{g:02x}{b:02x}"


def _dimensions(model_params: dict[str, Any]) -> dict[str, Any]:
    return _dict_value(_dict_value(model_params.get("geometry")).get("dimensions"))


def _title(task: dict[str, Any]) -> str:
    task_id = str(task.get("task_id", "")).strip()
    title = str(task.get("title", "")).strip() or "仿真任务"
    return f"{task_id} · {title}" if task_id else title


def _metric_label(solver_result: dict[str, Any]) -> str:
    quantity = str(solver_result.get("quantity", "result"))
    predicted = _optional_float(solver_result.get("predicted"))
    reference = _optional_float(solver_result.get("reference"))
    relative_error = _optional_float(solver_result.get("relative_error"))
    absolute_error = _optional_float(solver_result.get("absolute_error"))
    unit = str(solver_result.get("unit", "")).strip()
    status = (
        "通过"
        if solver_result.get("passed") is True
        else str(solver_result.get("verification_status", "unverified"))
    )
    parts = [f"{quantity}: {_number_text(predicted)} {unit}".strip()]
    if reference is not None:
        parts.append(f"参考值 {_number_text(reference)} {unit}".strip())
    if absolute_error is not None:
        parts.append(f"绝对误差 {_number_text(absolute_error)} {unit}".strip())
    elif relative_error is not None:
        parts.append(f"相对误差 {relative_error:.4%}")
    parts.append(f"状态 {status}")
    return " · ".join(parts)


def _number_text(value: Optional[float]) -> str:
    if value is None:
        return "N/A"
    return f"{value:.6g}"


def _first_existing_path(paths: Sequence[Optional[Path]]) -> Optional[Path]:
    for path in paths:
        if path is not None and path.exists():
            return path
    return None


def _paths_with_suffix(paths: list[Path], suffix: str) -> list[Path]:
    return [path for path in paths if path.suffix.lower() == suffix]


def _optional_path(value: Any) -> Optional[Path]:
    if not value:
        return None
    path = Path(str(value))
    return path if path.exists() else None


def _list_value(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _dict_value(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _optional_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _esc(value: str) -> str:
    return html.escape(value, quote=True)
