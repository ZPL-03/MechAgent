"""从已校验的 Studio 归档读取六面体原生解帧及实际求解输入。"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, replace
from functools import partial
from itertools import product
from pathlib import Path

import numpy as np
from scripts.hex_reference.elasticity import Axes, ElasticBlock, face_axis_integrals

from mechagent import StructuredCaseInput
from mechagent.core.adapters.abaqus import ODB_TIME_RTOL
from mechagent.core.adapters.calculix import FRD_TIME_RTOL
from mechagent.core.adapters.static_inp import InpCard, fixed_translation_axes, iter_inp_cards
from mechagent.core.cad_mesh import native_node_matches
from mechagent.core.integration_points import finite_value
from mechagent.core.models import (
    AnalysisType,
    BCType,
    CoordinateSystem,
    GeometryType,
    LoadStepSpec,
    LoadType,
    MaterialType,
    UnitSystem,
)
from mechagent.core.models.geometry import STRUCTURED_HEXAHEDRA
from mechagent.core.regions import canonical_region_name
from mechagent.core.results import (
    CaseEndFrame,
    case_end_frames,
    compute_mesh_digest,
    compute_physical_case_digest,
)
from mechagent.core.structured_hex import (
    STRUCTURED_LAYOUT_FIELDS,
    StructuredLayout,
    plan_structured_model,
)
from mechagent.evidence import sha256, verify_manifest

Point = tuple[float, float, float]

# 以下卡片只控制输出，不改变参考问题的物理输入。
_OUTPUT_CARDS = frozenset(
    {
        "*NODE FILE",
        "*EL FILE",
        "*EL PRINT",
        "*OUTPUT",
        "*NODE OUTPUT",
        "*ELEMENT OUTPUT",
        "*ENERGY OUTPUT",
    }
)


@dataclass(frozen=True)
class NativeBlock:
    """核对过源清单、执行网格、分析步和求解输入的双后端结果。"""

    block: ElasticBlock
    element_type: str
    physical_case_digest: str
    mesh_digest: str
    grid_digest: str
    axes: Axes
    labels: dict[Point, int]
    backends: dict[str, tuple[str, list[CaseEndFrame]]]
    manifest: Path
    manifest_sha256: str
    steps: tuple[LoadStepSpec, ...]
    mesh_layout: StructuredLayout


def read_studio_block(directory: Path) -> NativeBlock:
    """读取同网格原生数据；跨后端比较超差不妨碍分析已经完成的解。"""

    manifest = directory.resolve(strict=True) / "manifest.json"
    digest = sha256(manifest)
    if errors := verify_manifest(manifest, require_provenance=True):
        raise ValueError(f"{directory.name} 证据清单校验失败：{'; '.join(errors)}")
    payload = json.loads(_checked_bytes(manifest, digest))
    records = {row["path"]: row["sha256"] for row in payload["artifacts"]}
    details = payload["details"]
    if (
        payload["status"] not in {"passed", "failed"}
        or details["status"] != payload["status"]
        or set(details["backends"]) != {"calculix", "abaqus"}
    ):
        raise ValueError("参考校核需要包含两个后端的 Studio 结构化实体归档。")
    provenance = payload["provenance"]["tools"]
    model = None
    geometry = None
    steps: tuple[LoadStepSpec, ...] = ()
    layout: StructuredLayout = {}
    native: dict[str, tuple[str, list[CaseEndFrame]]] = {}
    for backend, row in details["backends"].items():
        job_id = row["job_id"]
        if not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{32}", job_id):
            raise ValueError("作业标识不符合 Studio 归档格式。")
        prefix = f"runtime/jobs/{job_id}/"
        local = {
            name[len(prefix) :]: value for name, value in records.items() if name.startswith(prefix)
        }

        file = partial(_named_artifact, manifest.parent / prefix, local)
        submitted = StructuredCaseInput.model_validate_json(file("/submitted-case.json"))
        case = submitted.case
        block = _block_case(submitted)
        kind = case.model.mesh.element_type.value
        mesh_file = file(f"/{case.case_id}_mesh.inp")
        mesh_digest = hashlib.sha256(mesh_file).hexdigest()
        mesh_cards = list(iter_inp_cards(mesh_file.decode("utf-8").splitlines()))
        nodes, elements, axes, labels = _brick_grid(mesh_cards, kind, block.dimensions)
        plan = plan_structured_model(case.model)
        expected_axes = tuple(
            tuple(float(f"{value:.12g}") for value in axis) for axis in plan.axis_breakpoints()
        )
        planned_layout = plan.layout_metadata()
        preflight_mesh = row.get("mesh", {})
        if (
            axes != expected_axes
            or not isinstance(preflight_mesh, dict)
            or any(
                preflight_mesh.get(key) != planned_layout.get(key)
                for key in STRUCTURED_LAYOUT_FIELDS
            )
        ):
            raise ValueError("归档的结构化划分、预检与实际网格不一致。")
        deck = list(iter_inp_cards(file(f"/{case.case_id}.inp").decode("utf-8").splitlines()))
        _check_deck(deck, mesh_cards, case.load_steps, block, axes, labels, backend=backend)
        result = json.loads(file("results/0/fields.json"))
        version = row["version"]
        native_ext = "frd" if backend == "calculix" else "odb"
        if (
            submitted.solver != backend
            or not isinstance(version, str)
            or not version
            or provenance[backend]["version"] != version
            or len([name for name in local if name.endswith(f"/{case.case_id}.{native_ext}")]) != 1
            or row["input_physical_case_digest"] != compute_physical_case_digest(case)
            or row["physical_case_digest"] != result["physical_case_digest"]
            or mesh_digest != row["input_mesh_sha256"]
            or mesh_digest != result["input_mesh_sha256"]
            or result["coordinate_system"] != case.coordinate_system.model_dump(mode="json")
            or result["units"] != case.units.model_dump(mode="json")
            or result["load_steps"] != [step.model_dump(mode="json") for step in case.load_steps]
            or _coordinates(result["mesh_nodes"]) != nodes
            or _connectivity(result["elements"]) != elements
            or set(result["element_types"].values()) != {kind}
            or result["element_types"].keys() != result["elements"].keys()
        ):
            raise ValueError(f"{backend} 原生数据与案例、网格、版本或清单不一致。")
        actual_nodes = _coordinates(result["nodes"])
        if actual_nodes.keys() != nodes.keys() or any(
            not native_node_matches(point, actual_nodes[label]) for label, point in nodes.items()
        ):
            raise ValueError(f"{backend} 原生节点不能完整对应执行网格。")
        time_rtol = FRD_TIME_RTOL if backend == "calculix" else ODB_TIME_RTOL
        frames = case_end_frames(case, result["field_history"], output_schedule_time_rtol=time_rtol)
        if len(frames) != len(case.load_steps):
            raise ValueError(f"{backend} 归档缺少结束解帧。")
        grid_digest = compute_mesh_digest({"nodes": nodes, "elements": elements})
        if grid_digest is None:
            raise ValueError("执行网格缺少可校验的节点和单元连接。")
        identity = (kind, row["physical_case_digest"], mesh_digest, grid_digest)
        schedule = tuple(case.load_steps)
        if model is None:
            model, geometry = identity, (block, axes, labels)
            steps, layout = schedule, planned_layout
        elif (
            model != identity
            or geometry != (block, axes, labels)
            or steps != schedule
            or layout != planned_layout
        ):
            raise ValueError("两端的物理案例、分析步或原执行网格不一致。")
        # 报告只计算节点反力和位移；积分点原始场仍由源归档保存。
        native[backend] = (
            version,
            [
                replace(
                    frame,
                    fields={
                        key: frame.fields[key]
                        for key in ("reaction_force", "displacement")
                        if key in frame.fields
                    },
                )
                for frame in frames
            ],
        )
    if model is None or geometry is None:
        raise ValueError("缺少结构化实体结果。")
    for left, right in zip(native["calculix"][1], native["abaqus"][1], strict=True):
        if (
            left.step != right.step
            or left.increment != right.increment
            or left.total_time is None
            or right.total_time is None
            or not math.isclose(
                left.total_time,
                right.total_time,
                rel_tol=FRD_TIME_RTOL + ODB_TIME_RTOL,
                abs_tol=1e-12,
            )
        ):
            raise ValueError("双后端的结束解帧不能对应。")
    block, axes, labels = geometry
    return NativeBlock(block, *model, axes, labels, native, manifest, digest, steps, layout)


def _named_artifact(root: Path, records: dict[str, str], suffix: str) -> bytes:
    matching = [name for name in records if name.endswith(suffix)]
    if len(matching) != 1:
        raise ValueError(f"作业归档缺少唯一的 {suffix}。")
    return _checked_bytes(root / matching[0], records[matching[0]])


def _checked_bytes(path: Path, expected_sha256: str) -> bytes:
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != expected_sha256:
        raise ValueError(f"证据摘要不匹配：{path.name}")
    return content


def _block_case(submission: StructuredCaseInput) -> ElasticBlock:
    case = submission.case
    model = case.model
    if (
        model.geometry.type is not GeometryType.SOLID
        or model.mesh.element_type not in STRUCTURED_HEXAHEDRA
        or model.material.type is not MaterialType.ISOTROPIC
        or model.cad_partition is not None
        or model.analysis.type is not AnalysisType.STATIC
        or model.analysis.nlgeom
        or case.coordinate_system != CoordinateSystem()
        or case.units != UnitSystem()
        or len(model.loads) != 1
        or len(model.bcs) != 1
        or not case.load_steps
        or any(
            step.analysis is not AnalysisType.STATIC
            or step.nlgeom
            or step.load_case
            or step.increments != 1
            for step in case.load_steps
        )
    ):
        raise ValueError("参考模型要求单一各向同性实体、全局坐标和固定增量线弹性静力步。")
    dims = model.geometry.dimensions
    dimensions = (dims["length"], dims["width"], dims["height"])
    load = model.loads[0]
    if (
        canonical_region_name(load.region) != "x_max"
        or load.type not in {LoadType.FORCE, LoadType.PRESSURE}
        or load.direction not in {(1.0, 0.0, 0.0), (-1.0, 0.0, 0.0)}
    ):
        raise ValueError("参考模型只接受均匀 X 向力或压力。")
    bc = model.bcs[0]
    if (
        canonical_region_name(bc.region) != "x_min"
        or bc.type not in {BCType.FIXED, BCType.ENCASTRE}
        or len(bc.dofs) != 3
        or set(bc.dofs) != {"ux", "uy", "uz"}
        or bc.values != [0.0, 0.0, 0.0]
    ):
        raise ValueError("参考模型要求 X 最小端面三向平动完全固定。")
    magnitude = (
        load.magnitude
        if load.type is LoadType.FORCE
        else load.magnitude * dimensions[1] * dimensions[2]
    )
    if magnitude <= 0:
        raise ValueError("参考模型需要正的载荷幅值。")
    return ElasticBlock(
        dimensions, model.material.E, model.material.nu, magnitude * load.direction[0]
    )


def _label(value: object) -> int:
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]*", value):
        return int(value)
    raise ValueError("网格标签必须是正整数。")


def _coordinates(raw: dict[str, list[float]]) -> dict[int, Point]:
    result: dict[int, Point] = {}
    for raw_label, value in raw.items():
        label = _label(raw_label)
        if label in result or len(value) != 3 or not all(finite_value(v) for v in value):
            raise ValueError("网格坐标缺少唯一标签或有限三维值。")
        result[label] = (value[0], value[1], value[2])
    return result


def _connectivity(raw: dict[str, list[int | str]]) -> dict[int, tuple[int, ...]]:
    result: dict[int, tuple[int, ...]] = {}
    for label, nodes in raw.items():
        element = _label(label)
        if element in result or not isinstance(nodes, list):
            raise ValueError("原生单元标签或连接无效。")
        result[element] = tuple(_label(node) for node in nodes)
    return result


def _brick_grid(
    cards: list[InpCard], kind: str, dimensions: Point
) -> tuple[dict[int, Point], dict[int, tuple[int, ...]], Axes, dict[Point, int]]:
    if (
        len(cards) != 2
        or cards[0][:2] != ("*NODE", ())
        or cards[1][:2] != ("*ELEMENT", (f"TYPE={kind}", "ELSET=EALL"))
    ):
        raise ValueError("参考网格仅接受项目生成的单一类型结构化六面体。")
    node_rows = [row.split(",") for row in cards[0][2]]
    raw_nodes = {row[0].strip(): [float(value) for value in row[1:]] for row in node_rows}
    nodes = _coordinates(raw_nodes)
    labels = {point: label for label, point in nodes.items()}
    if not nodes or len(labels) != len(node_rows):
        raise ValueError("参考网格存在重复节点或节点标签。")
    x, y, z = (tuple(sorted({point[i] for point in labels})) for i in range(3))
    axes = (x, y, z)
    if len(labels) != len(x) * len(y) * len(z) or any(
        len(axis) < 2 or axis[0] != 0 or axis[-1] != size
        for axis, size in zip(axes, dimensions, strict=True)
    ):
        raise ValueError("参考网格未覆盖与矩形实体一致的规则格点。")
    elements = {}
    expected = set()
    corners = (
        (0, 0, 0),
        (1, 0, 0),
        (1, 1, 0),
        (0, 1, 0),
        (0, 0, 1),
        (1, 0, 1),
        (1, 1, 1),
        (0, 1, 1),
    )
    for i, j, k in product(range(len(x) - 1), range(len(y) - 1), range(len(z) - 1)):
        expected.add(tuple(labels[x[i + dx], y[j + dy], z[k + dz]] for dx, dy, dz in corners))
    for entry in cards[1][2]:
        label, *connectivity = map(int, entry.split(","))
        if label <= 0 or label in elements or tuple(connectivity) not in expected:
            raise ValueError("六面体单元标签、局部节点顺序或覆盖无效。")
        elements[label] = tuple(connectivity)
        expected.remove(tuple(connectivity))
    if expected:
        raise ValueError("六面体网格缺少单元。")
    return nodes, elements, axes, labels


def _check_deck(
    deck: list[InpCard],
    mesh: list[InpCard],
    steps: list[LoadStepSpec],
    block: ElasticBlock,
    axes: Axes,
    labels: dict[Point, int],
    *,
    backend: str,
) -> None:
    # 参考只接受一个材料、一个实心截面及分析步前的固定约束。
    if (
        len(deck) < 8
        or deck[0] != ("*HEADING", (), ["MechAgent static solid"])
        or deck[1:3] != mesh
        or deck[3][:2] != ("*NSET", ("NSET=ROOT",))
        or deck[4] != ("*MATERIAL", ("NAME=MAT",), [])
        or deck[5][:2] != ("*ELASTIC", ())
        or deck[6] != ("*SOLID SECTION", ("ELSET=EALL", "MATERIAL=MAT"), [])
        or deck[7] != ("*BOUNDARY", (), ["ROOT, 1, 3, 0."])
    ):
        raise ValueError("实际求解输入的网格、材料分配或固定端契约不一致。")
    elasticity = deck[5][2]
    if len(elasticity) != 1 or tuple(map(float, elasticity[0].split(","))) != (
        block.young_mpa,
        block.poisson,
    ):
        raise ValueError("实际求解输入的弹性常数与案例不一致。")
    x, y, z = axes
    expected = {labels[x[0], py, pz]: {0, 1, 2} for py, pz in product(y, z)}
    if fixed_translation_axes(deck[:8]) != expected:
        raise ValueError("实际求解输入的固定端节点与参考问题不一致。")
    w_y, w_z = (face_axis_integrals(np.asarray(axis), 1) for axis in (y, z))
    weights = {
        labels[x[-1], py, pz]: float(w_y[i] * w_z[j]) / (block.dimensions[1] * block.dimensions[2])
        for i, py in enumerate(y)
        for j, pz in enumerate(z)
    }
    ends = [index for index, card in enumerate(deck) if card[0] == "*END STEP"]
    if len(ends) != len(steps) or not ends or ends[-1] != len(deck) - 1:
        raise ValueError("实际求解输入的分析步数量或结束位置不一致。")
    start = 8
    for step, end in zip(steps, ends, strict=True):
        rows = _step_load(deck[start : end + 1], step, backend)
        start = end + 1
        total = block.force_n * step.load_scale
        actual = {}
        for row in rows:
            node, dof, value = row.split(",")
            label = int(node)
            if int(dof) != 1 or label in actual:
                raise ValueError(f"分析步 {step.step_id} 包含重复节点或非轴向载荷。")
            actual[label] = float(value)
        if actual.keys() != (weights.keys() if total else set()) or any(
            not math.isclose(value, weights[label] * total, abs_tol=1e-8, rel_tol=1e-10)
            for label, value in actual.items()
        ):
            raise ValueError(f"分析步 {step.step_id} 缺少目标端面的均匀轴向载荷。")


def _step_load(section: list[InpCard], step: LoadStepSpec, backend: str) -> list[str]:
    # 每步只接受一个重置载荷卡；拒绝跨步、步外和额外载荷定义。
    abaqus = backend == "abaqus"
    options = (f"NAME={step.step_id.upper()}", "INC=1", "AMPLITUDE=RAMP") if abaqus else ()
    timing = ("DIRECT",) if abaqus else ()
    if (
        len(section) < 4
        or section[0] != ("*STEP", options, [])
        or section[1][:2] != ("*STATIC", timing)
        or section[2][:2] != ("*CLOAD", ("OP=NEW",))
        or section[-1] != ("*END STEP", (), [])
        or any(card[0] not in _OUTPUT_CARDS for card in section[3:-1])
    ):
        raise ValueError(f"分析步 {step.step_id} 的静力或载荷卡片不符合参考契约。")
    rows = section[1][2]
    times = tuple(map(float, rows[0].split(","))) if len(rows) == 1 else ()
    if len(times) != (2 if abaqus else 4) or any(
        not math.isclose(value, step.duration, rel_tol=1e-11, abs_tol=0) for value in times
    ):
        raise ValueError(f"分析步 {step.step_id} 的输入时长或增量与案例不一致。")
    return section[2][2]
