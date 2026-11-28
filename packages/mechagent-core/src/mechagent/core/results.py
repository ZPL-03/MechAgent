"""统一结果场字段选择与逐步结果归档。"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from mechagent.core.cad_mesh import (
    CADStaticBoundaries,
    is_cad_solid_model,
    native_node_matches,
    prepare_cad_static,
)
from mechagent.core.exceptions import SolverError
from mechagent.core.integration_points import (
    GLOBAL_CARTESIAN,
    POINT_COORDINATES,
    POINT_FIELD_UNITS,
    TENSOR_AXES,
    canonical_point_tensor,
    finite_value,
    integration_point_field,
    point_coordinate_rows,
    tensor_axes,
)
from mechagent.core.models import (
    AnalysisType,
    ElementType,
    LoadStepSpec,
    ResultFieldSpec,
    SimulationCase,
)
from mechagent.core.models.geometry import CAD_TETRAHEDRA
from mechagent.core.models.params import STRUCTURED_LAYOUT_FIELDS
from mechagent.core.tetrahedral import Vec3, tetrahedron_integration_points, tetrahedron_point

_QUANTITY_ALIASES = {
    "U": "displacement",
    "DISPLACEMENT": "displacement",
    "S": "stress",
    "STRESS": "stress",
    "E": "strain",
    "STRAIN": "strain",
    "EVOL": "volume",
    "VOLUME": "volume",
    "SENER": "strain_energy_density",
    "STRAIN_ENERGY_DENSITY": "strain_energy_density",
    "RF": "reaction_force",
    "REACTION_FORCE": "reaction_force",
    "ENER": "energy",
    "ENERGY": "energy",
    "COORD": "coordinates",
    "COORDINATES": "coordinates",
}
_COMPONENT_INDEX = {
    "ux": 0,
    "uy": 1,
    "uz": 2,
    "x": 0,
    "y": 1,
    "z": 2,
    "u1": 0,
    "u2": 1,
    "u3": 2,
    "sxx": 0,
    "syy": 1,
    "szz": 2,
    "sxy": 3,
    "syz": 4,
    "sxz": 5,
    "s11": 0,
    "s22": 1,
    "s33": 2,
    "s12": 3,
    "s23": 4,
    "s13": 5,
    "rf1": 0,
    "rf2": 1,
    "rf3": 2,
}


@dataclass(frozen=True)
class CaseEndFrame:
    """案例分析步的原生结束解帧及其身份。"""

    step: LoadStepSpec
    increment: int
    total_time: float | None
    fields: dict[str, Any]


@dataclass(frozen=True)
class _FieldMapping:
    """保存一次原始场到单元场映射的值与覆盖证据。"""

    values: dict[str, float | list[float]]
    source_count: int
    target_count: int
    mapping: str
    source_location: str

    @property
    def mapped_count(self) -> int:
        return len(self.values)

    @property
    def coverage(self) -> float:
        if self.target_count == 0:
            return 0.0
        return self.mapped_count / self.target_count

    @property
    def complete(self) -> bool:
        return self.target_count > 0 and self.mapped_count == self.target_count


def global_internal_energy(fields: Mapping[str, Any]) -> float | None:
    """读取 FRD/DAT 或 ODB 的全模型总内能（N·mm）。"""

    field = fields.get("energy")
    if not isinstance(field, Mapping) or field.get("unit") != "N*mm":
        return None
    values = field.get("values")
    if not isinstance(values, Mapping):
        return None
    recorded = [values[key] for key in ("internal_energy", "ALLIE") if key in values]
    if not recorded or not all(
        isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        for value in recorded
    ):
        return None
    if len(recorded) > 1 and recorded[0] != recorded[1]:
        return None
    return float(recorded[0])


def attach_case_result_fields(
    extracted: dict[str, Any],
    case: SimulationCase,
    *,
    input_mesh_sha256: str | None = None,
    output_schedule_time_rtol: float | None = None,
) -> dict[str, Any]:
    """按案例字段契约生成请求字段，并保留每个输出步的字段场。

    适配器提供原始求解器字段；本函数只做确定性的字段别名、分量和不变量
    计算，不改变原始场值。缺失的必需字段会使作业失败，避免界面展示不完整
    的“成功”结果。单增量静力适配器提供时间读取公差时，逐步校验初始与结束解帧。
    """

    # 先核对求解输入身份，再对照各后端结果字段。
    extracted["case_digest"] = compute_case_digest(case)
    extracted["physical_case_digest"] = compute_physical_case_digest(
        case, input_mesh_sha256=input_mesh_sha256
    )
    if input_mesh_sha256 is not None:
        extracted["input_mesh_sha256"] = input_mesh_sha256
    extracted["case_schema_version"] = case.schema_version
    extracted["case_id"] = case.case_id or case.model.case_id
    extracted["units"] = case.units.model_dump(mode="json")
    extracted["coordinate_system"] = case.coordinate_system.model_dump(mode="json")
    mesh_digest = compute_mesh_digest(extracted)
    declared_mesh_digest = extracted.get("mesh_digest")
    if declared_mesh_digest is not None and declared_mesh_digest != mesh_digest:
        raise SolverError("结果中的 mesh_digest 与节点/单元拓扑不一致。")
    if mesh_digest is not None:
        extracted["mesh_digest"] = mesh_digest
    steps = sorted(case.load_steps, key=lambda step: step.sequence)
    extracted["load_steps"] = [step.model_dump(mode="json") for step in steps]
    extracted["result_fields"] = [field.model_dump(mode="json") for field in case.result_fields]
    extracted["step_count"] = len(steps)
    history = _case_step_history(case, extracted.get("field_history"))
    if output_schedule_time_rtol is not None:
        _validate_output_schedule(case, history, time_rtol=output_schedule_time_rtol)
    _attach_cad_sampling_contract(extracted, case, history)

    raw_fields = extracted.get("fields")
    if not isinstance(raw_fields, Mapping):
        raw_fields = {}
    requested = _select_fields(raw_fields, case.result_fields)
    step_results: list[dict[str, Any]] = []
    for step, frames in history:
        # 初始帧描述求解前的状态，不能作为分析步完成的依据。
        if frames[-1].get("frame_role") == "initial":
            raise SolverError(f"分析步 {step.step_id} 缺少结束解帧。")
        specs = _step_result_specs(case, step)
        selected_frames = [
            {
                **_frame_identity(frame),
                "fields": _select_fields(
                    _native_frame_fields(frame),
                    specs,
                    required=frame.get("frame_role") != "initial",
                ),
            }
            for frame in frames
        ]
        step_results.append(
            {
                **_step_identity(step, frames),
                "frames": selected_frames,
                "fields": selected_frames[-1]["fields"],
            }
        )
    if not step_results and len(case.load_steps) == 1:
        # 只有一步的后端可以提供最终场；不为兼容输入补造帧。
        step = case.load_steps[0]
        step_results = [
            {
                "step_id": step.step_id,
                "sequence": step.sequence,
                "fields": _select_fields(
                    raw_fields,
                    _step_result_specs(case, step),
                    required=True,
                ),
            }
        ]
    if len(step_results) != len(case.load_steps):
        raise SolverError(
            "多步结果缺少完整分析步字段："
            f"需要 {len(case.load_steps)} 步，实际 {len(step_results)} 步。"
        )
    extracted["requested_fields"] = requested
    extracted["step_results"] = step_results
    # ``result_steps`` is the stable name for the selected, per-step contract;
    # ``step_results`` remains for compatibility with existing reports.
    extracted["result_steps"] = step_results
    return extracted


def compute_case_digest(case: SimulationCase) -> str:
    """计算完整案例契约指纹。

    该指纹包含结果字段的原生位置和案例来源元数据，用于判断两个结果是否
    由完全相同的 ``SimulationCase`` 契约生成。
    """

    return _digest_payload(_digest_case_payload(case))


def compute_physical_case_digest(
    case: SimulationCase, *, input_mesh_sha256: str | None = None
) -> str:
    """计算与后端原生结果位置无关的物理案例指纹。

    指纹包含几何、材料、载荷、边界、网格、分析步、求解控制、单位、坐标、
    区域和案例 schema。``request``、``provenance`` 以及案例标识属于来源和
    归档元数据，不参与物理身份；结果字段保留其物理量、选择器、单位和
    必需性，但排除仅由后端输出位置决定的 ``location``。适配器提供实际编译
    的网格摘要时，以网格内容替代路径；CAD 源文件已有内容摘要时，运行目录中的
    副本路径也不参与物理身份。未提供网格摘要时，按案例原有路径计算。
    """

    payload = _physical_case_payload(case)
    if input_mesh_sha256 is not None:
        if case.model.mesh_file is None or not re.fullmatch(r"[0-9a-f]{64}", input_mesh_sha256):
            raise ValueError("输入网格摘要必须与案例网格文件对应，且为有效的 SHA-256。")
        model = payload["model"]
        model["mesh_file"] = None
        cad = model["metadata"].get("cad_geometry")
        if isinstance(cad, dict):
            source_digest = cad.get("source_sha256")
            if isinstance(source_digest, str) and re.fullmatch(r"[0-9a-f]{64}", source_digest):
                cad.pop("source_path", None)
                artifact = cad.get("artifact")
                if isinstance(artifact, dict) and artifact.get("source_sha256") == source_digest:
                    artifact.pop("source_path", None)
        payload["input_mesh_sha256"] = input_mesh_sha256
    return _digest_payload(payload)


def _physical_case_payload(case: SimulationCase) -> dict[str, Any]:
    payload = _digest_case_payload(case)
    payload.pop("request", None)
    payload.pop("provenance", None)
    payload.pop("case_id", None)
    model = payload.get("model")
    if isinstance(model, dict):
        model.pop("case_id", None)
    result_fields = payload.get("result_fields")
    if isinstance(result_fields, list):
        payload["result_fields"] = [
            {key: value for key, value in field.items() if key != "location"}
            for field in result_fields
            if isinstance(field, dict)
        ]
    return payload


def compute_cad_continuum_digest(case: SimulationCase) -> str | None:
    """计算同族网格共同点记录使用的 CAD 模型摘要。"""

    digests = _cad_sampling_identities(case)
    return digests[0] if digests is not None else None


def compute_cad_physics_digest(case: SimulationCase) -> str | None:
    """标识四面体离散方式之外的 CAD 线弹性静力输入。"""

    digests = _cad_sampling_identities(case)
    return digests[1] if digests is not None else None


def _cad_sampling_identities(case: SimulationCase) -> tuple[str, str] | None:
    model = case.model
    cad = model.metadata.get("cad_geometry")
    if (
        not is_cad_solid_model(model)
        or model.mesh.element_type not in CAD_TETRAHEDRA
        or model.analysis.type is not AnalysisType.STATIC
        or model.analysis.nlgeom
        or not isinstance(cad, dict)
    ):
        return None
    source, topology = cad.get("source_sha256"), cad.get("topology_digest")
    if not all(
        isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
        for value in (source, topology)
    ):
        return None

    payload = _physical_case_payload(case)
    physical_model = payload["model"]
    # 网格文件与尺寸控制不参与连续模型身份。文件路径由 CAD 内容指纹取代。
    physical_model.pop("mesh_file")
    physical_model["mesh"].pop("seed_size")
    physical_model["mesh"].pop("local_size_fields")
    physical_model["mesh"].pop("translated_curve_pairs", None)
    physical_model["metadata"]["cad_geometry"] = {
        "source_sha256": source,
        "topology_digest": topology,
    }
    for region in payload["regions"].values():
        region.pop("provenance")
    # 同族摘要保留单元类型，按该摘要归档的结果可直接复算。
    scope = f"cad-{model.mesh.element_type.value.lower()}-linear-static-v1"
    continuum = _digest_payload({"scope": scope, "case": payload})
    # 跨族摘要同时承认不同几何阶次；材料、区域与载荷仍由同一案例定义。
    physical_model.pop("mesh")
    payload["load_steps"].sort(key=lambda step: step["sequence"])
    physics = _digest_payload({"scope": "cad-tetrahedral-linear-static-v1", "case": payload})
    return continuum, physics


def compute_cad_sampling_digest(result: Mapping[str, Any]) -> str:
    """绑定连续模型、已执行网格及各单元的分区身份。"""

    keys: tuple[str, ...] = (
        "cad_continuum_digest",
        "cad_mesh_sha256",
        "mesh_digest",
        "cad_element_parts",
    )
    if "cad_physics_digest" in result:
        keys += ("cad_physics_digest", "physical_case_digest", "load_steps")
    return _digest_payload({key: result.get(key) for key in keys})


def validate_cad_result_mesh(extracted: Mapping[str, Any], bound: CADStaticBoundaries) -> None:
    """核对原生节点、有序单元连接、单元族及已附加的材料分区归属。"""

    coordinates = _normalise_coordinates(extracted.get("nodes"))
    expected_elements = {
        str(label): tuple(map(str, nodes)) for label, nodes in bound.elements.items()
    }
    if (
        extracted.get("cad_mesh_sha256") != bound.mesh_sha256
        or _normalise_elements(extracted.get("elements")) != expected_elements
        or set(coordinates) != {str(label) for label in bound.nodes}
        or any(
            not native_node_matches(point, coordinates[str(label)])
            for label, point in bound.nodes.items()
        )
        or extracted.get("element_types")
        != dict.fromkeys(expected_elements, bound.element_type.value)
        or (
            "cad_element_parts" in extracted
            and extracted["cad_element_parts"]
            != {str(label): part for label, part in bound.element_parts.items()}
        )
    ):
        raise SolverError("CAD 结果的节点、单元、材料分区或网格指纹与求解输入不一致。")


def _attach_cad_sampling_contract(
    extracted: dict[str, Any],
    case: SimulationCase,
    history: list[tuple[LoadStepSpec, list[dict[str, Any]]]],
) -> None:
    if not is_cad_solid_model(case.model):
        return
    if extracted.get("cad_mesh_sha256") is None:
        if case.model.mesh.element_type is ElementType.C3D10:
            raise SolverError("CAD 二次四面体结果缺少求解网格指纹。")
        return
    identities = _cad_sampling_identities(case)
    if identities is None or not case.load_steps or extracted.get("mesh_digest") is None:
        raise SolverError("CAD 结果缺少连续模型或网格指纹。")
    try:
        bound = prepare_cad_static(case.to_step_model_params(case.load_steps[0].step_id))
    except (OSError, ValueError) as exc:
        raise SolverError(f"无法核对结果对应的 CAD 网格：{exc}") from exc
    validate_cad_result_mesh(extracted, bound)
    if bound.element_type is ElementType.C3D10:
        points = {
            f"{element}@ip{number}": tetrahedron_point(cell, barycentric)
            for element, connectivity in bound.elements.items()
            for cell in ([bound.nodes[label] for label in connectivity],)
            for number, barycentric in enumerate(tetrahedron_integration_points(10), start=1)
        }
        if not history:
            raise SolverError("CAD 二次四面体结果缺少求解帧。")
        for step, frames in history:
            solution_frames = [frame for frame in frames if frame.get("frame_role") != "initial"]
            if not solution_frames:
                raise SolverError(f"分析步 {step.step_id} 缺少求解帧。")
            for frame in solution_frames:
                _validate_quadratic_point_fields(_native_frame_fields(frame), points, step.step_id)
    extracted["cad_continuum_digest"], extracted["cad_physics_digest"] = identities
    extracted["cad_element_parts"] = {
        str(label): part for label, part in bound.element_parts.items()
    }
    extracted["cad_sampling_digest"] = compute_cad_sampling_digest(extracted)


def _validate_quadratic_point_fields(
    fields: Mapping[str, Any], points: dict[str, Vec3], step_id: str
) -> None:
    # 计算坐标只核对求解器的 COORD；场和值始终取自同一个原生结果帧。
    xyz = point_coordinate_rows(fields.get(POINT_COORDINATES))
    if xyz is None or xyz.keys() != points.keys():
        raise SolverError(f"分析步 {step_id} 的二次四面体积分点坐标覆盖不完整。")
    for label, expected in points.items():
        point = xyz[label]
        if (
            not isinstance(point, (list, tuple))
            or len(point) != 3
            or not all(finite_value(value) for value in point)
            or not native_node_matches(expected, (point[0], point[1], point[2]))
        ):
            raise SolverError(f"分析步 {step_id} 的积分点 {label} 坐标与二次网格不一致。")
    for name, unit in POINT_FIELD_UNITS.items():
        field = integration_point_field(fields, name)
        values = field.get("values") if field is not None else None
        if (
            field is None
            or field.get("unit") != unit
            or field.get("basis") != GLOBAL_CARTESIAN
            or not isinstance(values, Mapping)
            or values.keys() != points.keys()
        ):
            raise SolverError(f"分析步 {step_id} 的 {name} 原生积分点场覆盖或单位无效。")
        if name == "strain_energy_density":
            valid = all(finite_value(value) and value >= 0.0 for value in values.values())
        else:
            valid = canonical_point_tensor(field, name) is not None
        if not valid:
            raise SolverError(f"分析步 {step_id} 的 {name} 原生积分点分量或数值无效。")


def _digest_case_payload(case: SimulationCase) -> dict[str, Any]:
    # 已存档的单材料案例不包含 cad_partition，保持既有摘要可复算。
    exclude = {"model": {"cad_partition"}} if case.model.cad_partition is None else None
    payload = case.model_dump(mode="json", exclude=exclude)
    # 未启用的可选网格参数不改变既有案例的摘要。
    mesh = payload["model"]["mesh"]
    for name in ("translated_curve_pairs", *STRUCTURED_LAYOUT_FIELDS):
        if not mesh[name]:
            mesh.pop(name)
    return payload


def _digest_payload(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()


def attach_mapped_result_fields(extracted: dict[str, Any], case: SimulationCase) -> dict[str, Any]:
    """生成具有明确空间语义的跨工具单元场。

    后端 ``fields`` 保留求解器原生位置和标签。本函数只对能够由单元拓扑、
    节点坐标和原始场值确定映射的字段生成 ``mapped_fields``：正应力/正应变
    的第一分量、单元体积，以及实体单元的应变能密度。梁求解器的截面展开
    节点可以生成轴向截面平均值，但不会伪装成完整截面场。
    """

    elements = _normalise_elements(extracted.get("elements"))
    element_centroids = _normalise_coordinates(extracted.get("element_centroids"))
    if not elements or not element_centroids:
        return extracted

    fields = extracted.get("fields")
    if isinstance(fields, Mapping):
        mapped = _map_fields_to_elements(
            fields,
            elements,
            extracted,
            case,
        )
        if mapped:
            extracted["mapped_fields"] = mapped

    mapped_steps = _map_history_to_elements(extracted, elements, case)
    if mapped_steps:
        extracted["mapped_step_fields"] = mapped_steps

    if "mapped_fields" in extracted or mapped_steps:
        extracted["element_centroids"] = {
            str(label): list(point) for label, point in sorted(element_centroids.items())
        }
    return extracted


def _map_fields_to_elements(
    fields: Mapping[str, Any],
    elements: dict[str, tuple[str, ...]],
    extracted: Mapping[str, Any],
    case: SimulationCase,
) -> dict[str, Any]:
    """将一个输出帧映射为单元质心字段，并附带覆盖证据。"""

    mapped: dict[str, Any] = {}
    allow_axis_station = case.model.geometry.type.value == "beam"
    for name, quantity, component in (
        ("stress_sxx", "stress", "sxx"),
        ("strain_exx", "strain", "exx"),
    ):
        field = fields.get(quantity)
        mapping = _map_field_to_elements(
            field,
            elements,
            extracted,
            component_index=0,
            allow_axis_station=allow_axis_station,
        )
        if mapping is not None and mapping.values:
            mapped[name] = _mapped_field_payload(
                quantity=quantity,
                component=component,
                unit=str(field.get("unit", "")) if isinstance(field, Mapping) else "",
                values=mapping,
                source=f"fields.{quantity}",
                derivation="按单元连接或积分点的场值均值聚合到单元质心",
            )

    volume = fields.get("volume")
    volume_mapping = _map_field_to_elements(
        volume,
        elements,
        extracted,
        allow_axis_station=allow_axis_station,
    )
    volume_source = "fields.volume"
    if (
        volume_mapping is None or not volume_mapping.values
    ) and case.model.geometry.type.value == "beam":
        volume_values = _beam_element_volumes(elements, extracted, case)
        if volume_values:
            volume_mapping = _FieldMapping(
                values=dict(volume_values),
                source_count=0,
                target_count=len(elements),
                mapping="beam-volume-from-mesh-and-geometry",
                source_location="derived",
            )
            volume_source = "mesh_nodes+case.geometry"
    if volume_mapping is not None and volume_mapping.values:
        mapped["volume"] = _mapped_field_payload(
            quantity="volume",
            unit="mm^3",
            values=volume_mapping,
            source=volume_source,
            derivation="按单元标签或连接映射体积；梁缺少体积场时按轴向长度与截面面积计算",
        )

    # Abaqus exposes SENER at integration points; CalculiX exposes the same
    # quantity at nodes for solid meshes. Beam section values have different
    # conventions and remain outside this normalized field.
    if case.model.geometry.type.value != "beam":
        energy = fields.get("strain_energy_density")
        energy_mapping = _map_field_to_elements(
            energy,
            elements,
            extracted,
            allow_axis_station=False,
        )
        if energy_mapping is not None and energy_mapping.values:
            mapped["strain_energy_density"] = _mapped_field_payload(
                quantity="strain_energy_density",
                unit=str(energy.get("unit", "")) if isinstance(energy, Mapping) else "",
                values=energy_mapping,
                source="fields.strain_energy_density",
                derivation="按单元连接或积分点的应变能密度均值聚合到单元质心",
            )
    return mapped


def _mapped_field_payload(
    *,
    quantity: str,
    values: _FieldMapping,
    source: str,
    derivation: str,
    unit: str,
    component: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "quantity": quantity,
        "location": "element_centroid",
        "unit": unit,
        "values": values.values,
        "source": source,
        "derivation": derivation,
        "mapping": values.mapping,
        "source_location": values.source_location,
        "source_count": values.source_count,
        "target_count": values.target_count,
        "mapped_count": values.mapped_count,
        "coverage": values.coverage,
        "complete": values.complete,
    }
    if component is not None:
        payload["component"] = component
    return payload


def case_end_frames(
    case: SimulationCase,
    raw_history: Any,
    *,
    output_schedule_time_rtol: float | None = None,
) -> list[CaseEndFrame]:
    """按案例身份选择每步的原生结束解帧。"""

    history = _case_step_history(case, raw_history)
    if output_schedule_time_rtol is not None:
        _validate_output_schedule(case, history, time_rtol=output_schedule_time_rtol)
    if len(case.load_steps) == 1 and (not history or history[0][1][-1].get("frame_role") is None):
        # 只提供最终场或没有帧角色的单步适配器仍使用末步摘要。
        return []
    if len(history) != len(case.load_steps):
        raise SolverError("结果帧历史没有覆盖全部分析步。")
    result = []
    for step, frames in history:
        frame = frames[-1]
        increment = frame["frame_index"]
        time = frame.get("total_time")
        if (
            frame.get("frame_role") != "solution"
            or increment < 1
            or (time is not None and (not finite_value(time) or time <= 0))
        ):
            raise SolverError(f"分析步 {step.step_id} 缺少有效的结束解帧。")
        result.append(CaseEndFrame(step, increment, time, _native_frame_fields(frame)))
    return result


def _case_step_history(
    case: SimulationCase, history: Any
) -> list[tuple[LoadStepSpec, list[dict[str, Any]]]]:
    """按案例标识关联原生帧；无法定位的多步记录不能按列表位置补齐。"""

    if history is None:
        return []
    if not isinstance(history, list):
        raise SolverError("结果帧历史必须是数组。")
    by_name = {step.step_id: step for step in case.load_steps}
    by_sequence = {step.sequence: step for step in case.load_steps}
    groups: dict[int, dict[int, dict[str, Any]]] = {}
    for frame in history:
        if not isinstance(frame, Mapping):
            raise SolverError("结果帧历史包含非对象记录。")
        name, sequence = frame.get("step_name"), frame.get("step_index")
        if name is not None:
            step = by_name.get(name) if isinstance(name, str) else None
            if (
                step is not None
                and sequence is not None
                and (type(sequence) is not int or sequence != step.sequence)
            ):
                raise SolverError(f"结果分析步 {name} 的编号与案例不一致。")
        elif sequence is not None:
            step = by_sequence.get(sequence) if type(sequence) is int else None
        else:
            step = case.load_steps[0] if len(case.load_steps) == 1 else None
        if step is None:
            raise SolverError(f"多步结果缺少完整分析步字段：无法识别分析步 {name or sequence!r}。")
        frames = groups.setdefault(step.sequence, {})
        index = frame.get("frame_index", len(frames))
        if (
            type(index) is not int
            or index < 0
            or index in frames
            or (frame.get("frame_role") is not None and "frame_index" not in frame)
        ):
            raise SolverError(f"分析步 {step.step_id} 的帧标识无效或重复：{index!r}。")
        role = frame.get("frame_role")
        if role is not None and role not in ("initial", "solution"):
            raise SolverError(f"分析步 {step.step_id} 的帧语义无效：{role!r}。")
        frames[index] = {**frame, "frame_index": index}
    return [
        (by_sequence[sequence], [frames[index] for index in sorted(frames)])
        for sequence, frames in sorted(groups.items())
    ]


def _validate_output_schedule(
    case: SimulationCase,
    history: list[tuple[LoadStepSpec, list[dict[str, Any]]]],
    *,
    time_rtol: float,
) -> None:
    """检查声明的输出增量、末帧及累计伪时间，不插值补齐缺失帧。"""

    if len(history) != len(case.load_steps):
        raise SolverError("结果帧历史没有覆盖全部分析步。")
    start = previous = 0.0
    for step, frames in history:
        end = start + step.duration
        expected = [
            (increment, "solution", start + step.duration * (increment / step.increments))
            for increment in step.output_increments()
        ]
        if frames and frames[0]["frame_index"] == 0:
            expected.insert(0, (0, "initial", start))
        if len(frames) != len(expected):
            raise SolverError(f"分析步 {step.step_id} 缺少声明的输出帧或结束解帧。")
        for frame, (index, role, time) in zip(frames, expected, strict=True):
            actual = frame.get("total_time")
            if (
                frame["frame_index"] != index
                or frame.get("frame_role") != role
                or not finite_value(actual)
                or not math.isclose(actual, time, rel_tol=time_rtol)
                or (role == "solution" and actual <= previous)
            ):
                raise SolverError(f"分析步 {step.step_id} 的增量、帧角色或累计时间不符合案例。")
            if role == "solution":
                previous = float(actual)
        start = end


def _step_identity(step: LoadStepSpec, frames: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "step_id": step.step_id,
        "sequence": step.sequence,
        **{key: frames[0][key] for key in ("step_name", "step_index") if key in frames[0]},
    }


def _frame_identity(frame: Mapping[str, Any]) -> dict[str, Any]:
    return {key: frame[key] for key in ("frame_index", "frame_role", "total_time") if key in frame}


def _native_frame_fields(frame: Mapping[str, Any]) -> dict[str, Any]:
    return {
        name: value
        for name, value in frame.items()
        if name in _QUANTITY_ALIASES.values()
        or name == POINT_COORDINATES
        or (name.endswith("_ip") and name[:-3] in POINT_FIELD_UNITS)
    }


def _map_history_to_elements(
    extracted: Mapping[str, Any],
    elements: dict[str, tuple[str, ...]],
    case: SimulationCase,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for step, frames in _case_step_history(case, extracted.get("field_history")):
        mapped_frames = [
            {
                **_frame_identity(frame),
                "mapped_fields": _map_fields_to_elements(
                    _native_frame_fields(frame), elements, extracted, case
                ),
            }
            for frame in frames
        ]
        result.append(
            {
                **_step_identity(step, frames),
                "frames": mapped_frames,
                "mapped_fields": mapped_frames[-1]["mapped_fields"],
            }
        )
    return result


def _map_field_to_elements(
    field: Any,
    elements: dict[str, tuple[str, ...]],
    extracted: Mapping[str, Any],
    *,
    component_index: int | None = None,
    allow_axis_station: bool = False,
) -> _FieldMapping | None:
    if not isinstance(field, Mapping) or not isinstance(field.get("values"), Mapping):
        return None
    values = {str(label): value for label, value in field["values"].items()}
    location = str(field.get("location", ""))
    target_count = len(elements)
    if location in {"element", "integration_point"}:
        grouped: dict[str, list[Any]] = {}
        for label, value in values.items():
            grouped.setdefault(label.split("@", 1)[0], []).append(value)
        result: dict[str, float | list[float]] = {}
        for element_id in elements:
            items = grouped.get(element_id)
            if items:
                result[element_id] = _mean_field_values(items, component_index)
        return _FieldMapping(
            values=result,
            source_count=len(values),
            target_count=target_count,
            mapping=("element-label-mean" if location == "element" else "integration-point-mean"),
            source_location=location,
        )
    if location != "node":
        return None

    result = {}
    direct = all(node in values for nodes in elements.values() for node in nodes)
    if direct:
        for element_id, nodes in elements.items():
            result[element_id] = _mean_field_values(
                [values[node] for node in nodes], component_index
            )
        return _FieldMapping(
            values=result,
            source_count=len(values),
            target_count=target_count,
            mapping="element-connectivity-mean",
            source_location=location,
        )

    if not allow_axis_station:
        return None

    # Beam FRD files may replace the input centerline nodes with section nodes.
    # Average values at the nearest axial station and retain that limitation in
    # the mapping metadata rather than pairing unrelated node labels.
    coordinates = _normalise_coordinates(extracted.get("nodes"))
    centroids = _normalise_coordinates(extracted.get("element_centroids"))
    if not coordinates or not centroids:
        return None
    axes = [
        max(point[index] for point in coordinates.values())
        - min(point[index] for point in coordinates.values())
        for index in range(3)
    ]
    axis = max(range(3), key=lambda index: axes[index])
    stations: dict[float, list[Any]] = {}
    for label, value in values.items():
        point = coordinates.get(label)
        if point is not None:
            stations.setdefault(round(point[axis], 8), []).append(value)
    if not stations:
        return None
    result = {}
    for element_id in elements:
        point = centroids.get(element_id)
        if point is None:
            continue
        station = min(stations, key=lambda value: (abs(value - point[axis]), value))
        result[element_id] = _mean_field_values(stations[station], component_index)
    return _FieldMapping(
        values=result,
        source_count=len(values),
        target_count=target_count,
        mapping="axis-station-mean",
        source_location=location,
    )


def _mean_field_values(values: Sequence[Any], component_index: int | None) -> float | list[float]:
    if not values:
        raise ValueError("结果场不能为空。")
    vectors: list[list[float]] = []
    for value in values:
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            vector = [float(item) for item in value]
        else:
            vector = [float(value)]
        if not all(math.isfinite(item) for item in vector):
            raise SolverError("结果场映射值必须是有限数字。")
        vectors.append(vector)
    width = len(vectors[0])
    if any(len(vector) != width for vector in vectors):
        raise SolverError("结果场映射的分量数量不一致。")
    mean = [sum(vector[index] for vector in vectors) / len(vectors) for index in range(width)]
    if component_index is not None:
        if component_index >= len(mean):
            raise SolverError("结果场映射缺少请求分量。")
        return mean[component_index]
    return mean[0] if width == 1 else mean


def _beam_element_volumes(
    elements: dict[str, tuple[str, ...]], extracted: Mapping[str, Any], case: SimulationCase
) -> dict[str, float]:
    # CalculiX keeps the original mesh coordinates under ``mesh_nodes`` while
    # Abaqus ODB extraction exposes the same topology as ``nodes``.  Both are
    # valid sources for the deterministic beam volume calculation.
    nodes = _normalise_coordinates(extracted.get("mesh_nodes")) or _normalise_coordinates(
        extracted.get("nodes")
    )
    dimensions = case.model.geometry.dimensions
    width = dimensions.get("width")
    height = dimensions.get("height")
    if not nodes or width is None or height is None:
        return {}
    area = float(width) * float(height)
    volumes: dict[str, float] = {}
    for element_id, connectivity in elements.items():
        points = [nodes[node] for node in connectivity if node in nodes]
        if len(points) != len(connectivity) or len(points) < 2:
            continue
        length = math.sqrt(sum((points[1][index] - points[0][index]) ** 2 for index in range(3)))
        volumes[element_id] = length * area
    return volumes


def _normalise_elements(value: Any) -> dict[str, tuple[str, ...]]:
    if not isinstance(value, Mapping):
        return {}
    result: dict[str, tuple[str, ...]] = {}
    for label, nodes in value.items():
        if not isinstance(nodes, Sequence) or isinstance(nodes, (str, bytes)):
            continue
        normalized = tuple(str(node) for node in nodes)
        if normalized:
            result[str(label)] = normalized
    return result


def _normalise_coordinates(value: Any) -> dict[str, tuple[float, float, float]]:
    if not isinstance(value, Mapping):
        return {}
    result: dict[str, tuple[float, float, float]] = {}
    for label, point in value.items():
        if not isinstance(point, Sequence) or isinstance(point, (str, bytes)) or len(point) != 3:
            continue
        coordinates = (float(point[0]), float(point[1]), float(point[2]))
        if all(math.isfinite(item) for item in coordinates):
            result[str(label)] = coordinates
    return result


def compute_mesh_digest(extracted: Mapping[str, Any]) -> str | None:
    """根据节点坐标和单元连接生成可复核的网格指纹。"""

    nodes = _normalise_coordinates(extracted.get("nodes")) or _normalise_coordinates(
        extracted.get("mesh_nodes")
    )
    elements = _normalise_elements(extracted.get("elements"))
    if not nodes or not elements:
        return None
    if any(node not in nodes for connectivity in elements.values() for node in connectivity):
        return None
    payload = {
        "nodes": {label: list(nodes[label]) for label in sorted(nodes)},
        "elements": {label: list(elements[label]) for label in sorted(elements)},
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()


def _step_result_specs(case: SimulationCase, step: LoadStepSpec | None) -> list[ResultFieldSpec]:
    """返回一个分析步声明的结果字段；空声明表示案例全部字段。"""

    if step is None or not step.result_fields:
        return list(case.result_fields)
    by_name = {spec.name: spec for spec in case.result_fields}
    return [by_name[name] for name in step.result_fields if name in by_name]


def canonical_result_quantity(quantity: str) -> str:
    return _QUANTITY_ALIASES.get(quantity.strip().upper(), quantity.strip().lower())


def _select_fields(
    fields: Mapping[str, Any], specs: Sequence[ResultFieldSpec], *, required: bool = True
) -> dict[str, Any]:
    selected: dict[str, Any] = {}
    for spec in specs:
        key = canonical_result_quantity(spec.quantity)
        point_field = (
            integration_point_field(fields, key) if spec.location == "integration_point" else None
        )
        raw = point_field if point_field is not None else fields.get(key)
        if raw is None:
            if required and spec.required:
                raise SolverError(f"结果字段 {spec.name} 所需的 {spec.quantity} 场不存在。")
            continue
        if not isinstance(raw, Mapping) or not isinstance(raw.get("values"), Mapping):
            if required and spec.required:
                raise SolverError(f"结果字段 {spec.name} 的 {key} 场格式无效。")
            continue
        raw_location = str(raw.get("location", "")).strip()
        if raw_location and raw_location != spec.location:
            if required and spec.required:
                raise SolverError(
                    f"结果字段 {spec.name} 请求位置 {spec.location}，后端只提供 {raw_location}。"
                )
            continue
        raw_unit = raw.get("unit", "")
        if raw_unit is None:
            raw_unit = ""
        if not isinstance(raw_unit, str):
            if required and spec.required:
                raise SolverError(f"结果字段 {spec.name} 的后端单位格式无效。")
            continue
        raw_unit = raw_unit.strip()
        requested_unit = spec.unit.strip()
        if requested_unit and raw_unit != requested_unit:
            if required and spec.required:
                provided = raw_unit or "未声明"
                raise SolverError(
                    f"结果字段 {spec.name} 请求单位 {requested_unit}，后端只提供 {provided}。"
                )
            continue
        values = raw["values"]
        if not values:
            if required and spec.required:
                raise SolverError(f"结果字段 {spec.name} 的 {key} 场没有任何值。")
            continue
        # 请求场使用统一张量顺序与张量剪应变，原始结果值保持不变。
        normalised = (
            canonical_point_tensor(raw, key)
            if raw_location == "integration_point" and key in {"stress", "strain"}
            else None
        )
        if normalised is not None:
            raw, values = normalised, normalised["values"]
        metadata = {
            name: raw[name]
            for name in ("basis", "shear_convention", "components")
            if name in raw and (name != "components" or not (spec.component or spec.invariant))
        }
        if (
            raw_location == "integration_point"
            and key in {"stress", "strain"}
            and normalised is None
        ):
            metadata.pop("basis", None)
        selected[spec.name] = {
            **metadata,
            "quantity": spec.quantity,
            "location": raw.get("location", spec.location),
            "unit": requested_unit or raw_unit,
            "selector": spec.component or spec.invariant or "vector",
            "source": str(raw.get("source") or f"fields.{key}"),
            "derivation": str(
                raw.get("derivation") or "按 ResultFieldSpec 选择求解器原始场的分量或不变量"
            ),
            "values": {
                str(label): _select_value(value, spec, key) for label, value in values.items()
            },
        }
        selected[spec.name]["summary"] = _summarize_values(selected[spec.name]["values"])
    return selected


def _summarize_values(values: Mapping[str, Any]) -> dict[str, float]:
    """生成跨网格比较使用的确定性标量摘要。"""

    numbers = [number for value in values.values() for number in _flatten_numeric(value)]
    if not numbers:
        return {"count": 0.0}
    return {
        "count": float(len(numbers)),
        "min": min(numbers),
        "max": max(numbers),
        "max_abs": max(abs(number) for number in numbers),
        "mean": sum(numbers) / len(numbers),
    }


def _flatten_numeric(value: Any) -> list[float]:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return [number for item in value for number in _flatten_numeric(item)]
    number = float(value)
    if not math.isfinite(number):
        raise SolverError("结果字段值必须是有限数字。")
    return [number]


def _select_value(value: Any, spec: ResultFieldSpec, quantity: str) -> float | list[float]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        scalar = float(value)
        return scalar if spec.component or spec.invariant else scalar
    vector = [float(item) for item in value]
    if spec.component:
        component = spec.component.strip().lower()
        axes = tensor_axes(component, quantity)
        index = TENSOR_AXES.index(axes) if axes is not None else _COMPONENT_INDEX.get(component)
        if index is None or index >= len(vector):
            raise SolverError(f"结果字段 {spec.name} 的分量 {spec.component} 不受支持。")
        return vector[index]
    if spec.invariant == "magnitude":
        return math.sqrt(sum(item * item for item in vector))
    if spec.invariant == "trace":
        return sum(vector[index] for index in (0, 1, 2) if index < len(vector))
    if spec.invariant in {"max_principal", "min_principal", "tresca", "mises"}:
        if quantity == "stress" and len(vector) >= 6:
            sxx, syy, szz, sxy, syz, sxz = vector[:6]
            principal = _principal_stresses(sxx, syy, szz, sxy, syz, sxz)
            mean = sum(principal) / 3.0
            j2 = sum((value - mean) ** 2 for value in principal) / 2.0
            mises = math.sqrt(max(0.0, 3.0 * j2))
            if spec.invariant == "mises":
                return mises
            if spec.invariant == "tresca":
                return principal[0] - principal[2]
            return principal[0] if spec.invariant == "max_principal" else principal[2]
        raise SolverError(f"结果字段 {spec.name} 的 {spec.invariant} 需要六分量应力场。")
    return vector


def _principal_stresses(
    sxx: float, syy: float, szz: float, sxy: float, syz: float, sxz: float
) -> tuple[float, float, float]:
    """返回对称三维应力张量的降序主应力。"""

    mean = (sxx + syy + szz) / 3.0
    a = sxx - mean
    b = syy - mean
    c = szz - mean
    p = math.sqrt(
        max(0.0, (a * a + b * b + c * c + 2.0 * (sxy * sxy + syz * syz + sxz * sxz)) / 6.0)
    )
    if p <= 1.0e-15:
        return (mean, mean, mean)
    det = a * (b * c - syz * syz) - sxy * (sxy * c - syz * sxz) + sxz * (sxy * syz - b * sxz)
    r = max(-1.0, min(1.0, det / (2.0 * p**3)))
    angle = math.acos(r) / 3.0
    root = 2.0 * p
    values = (
        mean + root * math.cos(angle),
        mean + root * math.cos(angle - 2.0 * math.pi / 3.0),
        mean + root * math.cos(angle - 4.0 * math.pi / 3.0),
    )
    ordered = sorted(values, reverse=True)
    return (ordered[0], ordered[1], ordered[2])
