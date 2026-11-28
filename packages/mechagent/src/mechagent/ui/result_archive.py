"""将工作流求解场写入作业对象，视口网格与原生帧分别索引。"""

from __future__ import annotations

import json
import math
from bisect import bisect_left, bisect_right
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, TextIO, cast

from mechagent.core.cad_mesh import native_node_matches
from mechagent.evidence import atomic_json, atomic_text, public_value, sha256
from mechagent.orchestrator.models import SOLVER_DETAIL_KEYS, SolverRunSummary, WorkflowResult
from mechagent.ui.visualization import (
    Visualization,
    _dict_value,
    _field_metadata,
    _FieldData,
    _list_value,
    _message_visualization,
    _parse_inp_mesh,
    _scene_deformation_scale,
    _scene_deformed_bounds,
    _scene_fields,
    _scene_payload,
    _stress_tuple,
    _von_mises,
)

_SCHEMA_VERSION = 1
_ARCHIVE_ROOT = Path("results")
_DETAIL_KEYS = (SOLVER_DETAIL_KEYS - {"steps", "result_steps", "fields"}) | {
    "mesh_digest",
    "case_digest",
    "physical_case_digest",
    "input_mesh_sha256",
    "units",
    "coordinate_system",
    "load_steps",
    "result_fields",
}
Vector = tuple[float, float, float]


@dataclass(frozen=True)
class _NativeFrameSlice:
    """场归档中的 UTF-8 字节范围；可独立解码为完整的原生帧对象。"""

    offset: int
    length: int
    field_keys: list[str]


def archive_workflow_results(
    workflow: WorkflowResult,
    summary: dict[str, Any],
    directory: Path,
    *,
    secrets: tuple[str, ...] = (),
) -> list[Visualization]:
    """归档工作流内存中的规范场，不重新提取 ODB 或遍历 FRD。"""

    visuals = []
    for index, (record, task) in enumerate(zip(workflow.tasks, summary["tasks"], strict=True)):
        solver = record.solver_result
        if not solver.success:
            visuals.append(_message_visualization(task, "求解未生成可用结果。"))
            continue
        relative = _ARCHIVE_ROOT / str(index)
        detail = {key: solver.get(key) for key in sorted(_DETAIL_KEYS) if key in solver}
        if not detail.get("field_history") and "fields" in solver:
            # 仅输出最终场的适配器以独立字段保留，不为其构造分析步。
            detail["fields"] = solver.get("fields")
        artifact = relative / "fields.json"
        slices: dict[int | None, _NativeFrameSlice] = {}
        if detail:
            slices = _write_details(directory / artifact, detail, secrets)
            task["solver_result"]["field_artifact"] = artifact.as_posix()
        visuals.append(
            _archive_visualization(task, solver, directory, relative, secrets, slices, artifact)
        )
    return visuals


def _write_details(
    path: Path, detail: dict[str, Any], secrets: tuple[str, ...]
) -> dict[int | None, _NativeFrameSlice]:
    # 按帧脱敏和序列化。标记已写入的字节范围，按帧查看时不复制结果文件。
    options: dict[str, Any] = {"ensure_ascii": False, "separators": (",", ":"), "allow_nan": False}
    slices: dict[int | None, _NativeFrameSlice] = {}

    def write_value(
        stream: TextIO, value: Any, *, is_frame: bool = False, index: int | None = None
    ) -> None:
        payload = public_value(value, secrets, sanitize_paths=True)
        fields = (
            [
                key
                for key, field in _dict_value(payload).items()
                if key != "coordinates_ip"
                and isinstance(field, dict)
                and field.get("location") == "integration_point"
                and _dict_value(field.get("values"))
            ]
            if is_frame
            else []
        )
        if fields:
            # 文本流以 UTF-8 写入；tell 在写入位置返回文件字节偏移。
            offset = stream.tell()
            json.dump(payload, stream, **options)
            slices[index] = _NativeFrameSlice(offset, stream.tell() - offset, fields)
        else:
            json.dump(payload, stream, **options)

    with atomic_text(path) as stream:
        stream.write('{"schema_version":1')
        for key, value in detail.items():
            stream.write(f",{json.dumps(key)}:")
            if isinstance(value, list):
                stream.write("[")
                for index, item in enumerate(value):
                    if index:
                        stream.write(",")
                    write_value(stream, item, is_frame=key == "field_history", index=index)
                stream.write("]")
            else:
                write_value(stream, value, is_frame=key == "fields")
        stream.write("}")
    return slices


def _archive_visualization(
    task: dict[str, Any],
    solver: SolverRunSummary,
    directory: Path,
    relative: Path,
    secrets: tuple[str, ...],
    native_slices: dict[int | None, _NativeFrameSlice],
    field_artifact: Path,
) -> Visualization:
    model = _dict_value(task.get("model_params"))
    geometry = _dict_value(model.get("geometry")).get("type")
    if geometry not in {"beam", "plate", "solid"}:
        return _message_visualization(task, "该几何没有可用视图。")
    try:
        input_file = _job_input_path(solver, directory)
        if input_file is None:
            return _message_visualization(task, "作业缺少可读取的求解输入网格。")
        nodes, elements = _parse_inp_mesh(input_file, geometry)
    except (OSError, ValueError):
        return _message_visualization(task, "无法读取求解输入中的网格连接。")
    if not nodes or not elements:
        return _message_visualization(task, "作业缺少可读取的求解输入网格。")

    mesh = _scene_payload(
        task,
        model,
        _dict_value(task.get("solver_result")),
        _FieldData(nodes, elements, {}, {}),
        mode="geometry",
    )
    # 任务级载荷是模型输入；分析步切换时不能在场图上把它当成当前帧的载荷。
    mesh["loads"] = []
    mesh_path = relative / "mesh.json"
    atomic_json(
        directory / mesh_path, public_value(mesh, secrets, sanitize_paths=True), compact=True
    )
    mesh_digest = sha256(directory / mesh_path)
    native_nodes = _dict_value(solver.get("nodes"))
    backend = solver.solver.lower()
    groups, section = _node_groups(nodes, native_nodes, geometry, backend)
    try:
        frames = _frame_history(solver.values)
        diagnostic = None
    except ValueError:
        frames = []
        diagnostic = "求解历史缺少可区分的分析步或帧标识。"

    # 任务内使用同一显示倍率，形变比例随物理位移变化。
    def displacement(fields: dict[str, Any]) -> dict[int, Vector]:
        return cast(dict[int, Vector], _nodal_values(fields.get("displacement"), groups, 3, "mm"))

    peak = max(
        (
            math.hypot(*vector)
            for _, fields, _ in frames
            for vector in displacement(fields).values()
        ),
        default=0.0,
    )
    scale = _scene_deformation_scale(geometry, nodes, peak, "result")
    ids = sorted(nodes)
    frame_index = []
    for index, (identity, fields, original_index) in enumerate(frames):
        displacements = displacement(fields)
        stresses = {
            label: _stress_tuple(value)
            for label, value in _nodal_values(fields.get("stress"), groups, 6, "MPa").items()
        }
        scalars = _scene_fields(displacements, stresses)
        artifact = None
        source = (
            "frd_section"
            if section
            else "frd_node"
            if backend == "calculix"
            else "odb_node"
            if backend == "abaqus"
            else "solver_node"
        )
        if scalars:
            path = relative / "frames" / f"{index}.json"
            atomic_json(
                directory / path,
                {
                    "schema_version": _SCHEMA_VERSION,
                    "id": index,
                    "mesh_sha256": mesh_digest,
                    "displacements": [displacements[label] for label in ids]
                    if displacements
                    else None,
                    "fields": [
                        {
                            **_field_metadata(field),
                            "source": source,
                            "values": [field.values[label] for label in ids],
                        }
                        for field in scalars
                    ],
                    "deformation_scale": scale,
                    "deformed_bounds": _scene_deformed_bounds(nodes, displacements, scale),
                },
                compact=True,
            )
            artifact = path.as_posix()
        entry = {
            "id": index,
            **identity,
            "artifact": artifact,
            "field_keys": [field.key for field in scalars],
        }
        if native_slice := native_slices.get(original_index):
            entry["native_fields"] = {"artifact": field_artifact.as_posix(), **asdict(native_slice)}
        frame_index.append(entry)
    caption = "几何视图显示求解输入网格的外表面。"
    message = _message_visualization(task, "求解网格和分析帧需要 WebGL 视图。")
    return replace(
        message,
        kind=geometry,
        caption=caption,
        archive={
            "schema_version": _SCHEMA_VERSION,
            "mesh_artifact": mesh_path.as_posix(),
            "mesh_sha256": mesh_digest,
            "frames": frame_index,
            "diagnostic": diagnostic,
        },
    )


def _job_input_path(solver: SolverRunSummary, directory: Path) -> Path | None:
    """从作业目录选择唯一求解输入，若有输入摘要则核对内容。"""

    root = directory.resolve()
    candidates = {path.resolve() for path in solver.output_files if path.suffix.lower() == ".inp"}
    candidates = {path for path in candidates if path.is_relative_to(root) and path.is_file()}
    expected = solver.get("input_sha256")
    if expected:
        candidates = {path for path in candidates if sha256(path) == expected}
    elif not candidates and solver.mesh_file is not None:
        mesh = solver.mesh_file.resolve()
        if mesh.is_relative_to(root) and mesh.is_file():
            candidates.add(mesh)
    return next(iter(candidates)) if len(candidates) == 1 else None


def _frame_history(
    data: dict[str, Any],
) -> list[tuple[dict[str, Any], dict[str, Any], int | None]]:
    """按原生步和增量排序；相同累计时间可以对应不同步的帧。"""

    raw = data.get("field_history")
    if raw is None or raw == []:
        fields = _dict_value(data.get("fields"))
        return [({"role": "final"}, fields, None)] if fields else []
    if not isinstance(raw, list):
        raise ValueError("结果帧历史必须为数组。")
    steps = [step for step in _list_value(data.get("load_steps")) if isinstance(step, dict)]
    names: dict[str, int] = {}
    for step in steps:
        name, sequence = step.get("step_id"), step.get("sequence")
        if not isinstance(name, str) or type(sequence) is not int or sequence < 1 or name in names:
            raise ValueError("分析步定义无效。")
        names[name] = sequence
    if len(set(names.values())) != len(names):
        raise ValueError("分析步序号重复。")
    by_sequence = {sequence: name for name, sequence in names.items()}
    # 不含案例元数据的 ODB 提取结果按原生分析步的出现顺序编号。
    if not names:
        names = {
            name: index
            for index, name in enumerate(
                dict.fromkeys(
                    frame["step_name"]
                    for frame in raw
                    if isinstance(frame, dict) and isinstance(frame.get("step_name"), str)
                ),
                1,
            )
        }
    ordered: dict[tuple[int, int], tuple[dict[str, Any], dict[str, Any], int | None]] = {}
    for source_index, frame in enumerate(raw):
        if not isinstance(frame, dict):
            raise ValueError("结果帧必须为对象。")
        name = frame.get("step_name")
        sequence = frame.get("step_index")
        if sequence is None and isinstance(name, str):
            sequence = names.get(name)
        if name is None and type(sequence) is int:
            name = by_sequence.get(sequence)
        increment = frame.get("frame_index")
        role = frame.get("frame_role")
        time = frame.get("total_time")
        if (
            type(sequence) is not int
            or sequence < 1
            or type(increment) is not int
            or increment < 0
            or role not in {"initial", "solution"}
            or (role == "initial") != (increment == 0)
            or (name is not None and (not isinstance(name, str) or names.get(name) != sequence))
            or (
                time is not None
                and (type(time) not in {int, float} or not math.isfinite(time) or time < 0)
            )
            or (sequence, increment) in ordered
        ):
            raise ValueError("分析步或增量标识不一致。")
        ordered[(sequence, increment)] = (
            {
                "step": sequence,
                "step_name": name,
                "increment": increment,
                "role": role,
                "total_time": time,
            },
            frame,
            source_index,
        )
    return [ordered[key] for key in sorted(ordered)]


def _finite_tuple(raw: Any, size: int) -> tuple[float, ...] | None:
    if not isinstance(raw, (list, tuple)) or len(raw) != size:
        return None
    if not all(type(value) in {float, int} and math.isfinite(value) for value in raw):
        return None
    return tuple(raw)


def _node_groups(
    nodes: dict[int, Vector],
    native: dict[str, Any],
    geometry: str,
    backend: str,
) -> tuple[dict[int, tuple[str, ...]], bool]:
    """直接场校验标签和坐标；CalculiX 展开截面按轴线或中面坐标归并。"""

    positions = {
        label: point
        for label, value in native.items()
        if (point := _finite_tuple(value, 3)) is not None
    }
    rel = 5e-6 if backend == "calculix" else 1e-10
    extent = max(max(axis) - min(axis) for axis in zip(*nodes.values(), strict=True))
    absolute = max(extent * 1e-9, 1e-10)

    def matches(point: Vector, candidate: tuple[float, ...], axes: range) -> bool:
        return all(
            math.isclose(point[axis], candidate[axis], rel_tol=rel, abs_tol=absolute)
            for axis in axes
        )

    if all(
        str(label) in positions and native_node_matches(point, cast(Vector, positions[str(label)]))
        for label, point in nodes.items()
    ):
        return {label: (str(label),) for label in nodes}, False
    if backend != "calculix" or geometry not in {"beam", "plate"} or not positions:
        return {}, False
    axes = range(1 if geometry == "beam" else 2)
    anchor = next(iter(nodes.values()))
    if not all(matches(anchor, point, range(axes.stop, 3)) for point in nodes.values()):
        return {}, False
    ordered = sorted((point[0], label) for label, point in positions.items())
    stations = [position for position, _ in ordered]
    used: set[str] = set()
    groups: dict[int, tuple[str, ...]] = {}
    for label, point in nodes.items():
        slack = max(absolute, abs(point[0]) * rel / (1 - rel))
        candidates = tuple(
            native_label
            for _, native_label in ordered[
                bisect_left(stations, point[0] - slack) : bisect_right(stations, point[0] + slack)
            ]
            if matches(point, positions[native_label], axes)
        )
        if not candidates or used.intersection(candidates):
            return {}, False
        groups[label] = candidates
        used.update(candidates)
    return groups, True


def _nodal_values(
    field: Any,
    groups: dict[int, tuple[str, ...]],
    size: int,
    unit: str,
) -> dict[int, tuple[float, ...]]:
    if not isinstance(field, dict) or field.get("location") != "node" or field.get("unit") != unit:
        return {}
    values = _dict_value(field.get("values"))
    aligned = {}
    for label, members in groups.items():
        entries = []
        for member in members:
            value = _finite_tuple(values.get(member), size)
            if value is None:
                return {}
            entries.append(value)
        if size == 3:
            aligned[label] = tuple(
                math.fsum(axis) / len(entries) for axis in zip(*entries, strict=True)
            )
        else:
            # 保留截面中等效应力最大的同一组分量，避免拼出并不存在的张量。
            aligned[label] = max(entries, key=lambda row: _von_mises(_stress_tuple(row)))
    return aligned
