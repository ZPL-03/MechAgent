"""CalculiX 求解器适配器。"""

from __future__ import annotations

import re
import shutil
from collections.abc import Iterable, Iterator, Sequence
from itertools import combinations
from math import isclose, isfinite, pi, sqrt
from pathlib import Path
from typing import Any, Optional

from mechagent.core.adapters.calculix_forces import attach_static_reactions
from mechagent.core.cad_mesh import (
    CAD_INPUT_MESH_SHA256,
    cad_input_mesh_digest,
    is_cad_solid_model,
    prepare_cad_static,
)
from mechagent.core.exceptions import SolverError
from mechagent.core.executor import (
    AbstractJobExecutor,
    ExecutorConfig,
    JobSpec,
    JobStatus,
    LocalCommandExecutor,
)
from mechagent.core.integration_points import GLOBAL_CARTESIAN, POINT_COORDINATES
from mechagent.core.models import (
    AnalysisType,
    BCType,
    ElementType,
    GeometryType,
    LoadSpec,
    LoadType,
    MaterialSpec,
    MaterialType,
    ModelParams,
    SimulationCase,
)
from mechagent.core.models.geometry import CAD_TETRAHEDRA, STRUCTURED_HEXAHEDRA
from mechagent.core.paths import safe_file_stem
from mechagent.core.regions import axial_end_nodes
from mechagent.core.results import attach_case_result_fields, attach_mapped_result_fields
from mechagent.core.solver import (
    AbstractSolver,
    SolverConfig,
    SolverResult,
    compile_case_steps,
    enrich_solver_result,
    solver_result_provenance,
    validate_linear_static_schedule,
)
from mechagent.core.structured_hex import plan_structured_model, structured_hex_inp_lines
from mechagent.core.tetrahedral import quadratic_tetrahedron_volume

# FRD 累计时间使用定宽十进制字段，指数格式至少保留六位有效数字。
FRD_TIME_RTOL = 5.1e-6
_FRD_FLOAT_PATTERN = re.compile(r"[+-]?(?:(?:\d+\.\d*)|(?:\.\d+)|(?:\d+))(?:[Ee][+-]\d{2,3})?")
_FRD_FIELDS = {
    "DISP": ("displacement", "node", "mm", 3, ("ux", "uy", "uz")),
    "STRESS": ("stress", "node", "MPa", 6, ("sxx", "syy", "szz", "sxy", "syz", "sxz")),
    "TOSTRAIN": ("strain", "node", "", 3, ()),
    "STRAIN": ("strain", "node", "", 3, ()),
    "VOLUME": ("volume", "element", "mm^3", 1, ()),
    "FORC": ("external_force", "node", "N", 3, ("f1", "f2", "f3")),
    "ENER": ("strain_energy_density", "node", "N/mm^2", 1, ()),
}
_FRD_OUTPUT_CARDS = ("*NODE FILE", "U, RF", "*EL FILE", "S, E, EVOL, ENER")
_ENERGY_PRINT_CARDS = ("*EL PRINT, ELSET=EALL, TOTALS=ONLY", "ELSE")
_POINT_PRINT_CARDS = ("*EL PRINT, ELSET=EALL, GLOBAL=YES", "S, E, COORD, ENER")
_DAT_POINT = re.compile(
    r"^\s*(stresses|strains|global coordinates|internal energy density)"
    r"\s*\(elem,\s*integ\.pnt\.,(?P<components>[^)]+)\)"
    r" for set EALL and time\s+(?P<time>\S+)\s*$",
    re.I,
)
_DAT_POINT_FIELDS = {
    "stresses": ("stress_ip", "MPa", ("sxx", "syy", "szz", "sxy", "sxz", "syz")),
    "strains": ("strain_ip", "", ("exx", "eyy", "ezz", "exy", "exz", "eyz")),
    "global coordinates": (POINT_COORDINATES, "mm", ("x", "y", "z")),
    "internal energy density": ("strain_energy_density_ip", "N/mm^2", ("energy",)),
}
_DAT_STEP = re.compile(r"^\s*S\s+T\s+E\s+P\s+(\d+)\s*$")
_DAT_INCREMENT = re.compile(r"^\s*INCREMENT\s+(\d+)\s*$")
_DAT_ENERGY = re.compile(r"^\s*total internal energy for set EALL and time\s+(\S+)\s*$", re.I)
_FRAME_METADATA = {"step_index", "frame_index", "frame_role", "total_time"}


class CalculiXAdapter(AbstractSolver):
    """CalculiX `ccx` 求解器适配器。

    Args:
        config: 求解器配置。

    Returns:
        CalculiXAdapter: CalculiX 适配器实例。

    Raises:
        SolverError: 当输入模型不在适配器支持范围内时抛出。

    Example:
        >>> from mechagent.core.solver import SolverConfig
        >>> CalculiXAdapter(SolverConfig(solver_path="ccx"))
        <mechagent.core.adapters.calculix.CalculiXAdapter object at ...>
    """

    def __init__(
        self, config: SolverConfig, executor: Optional[AbstractJobExecutor] = None
    ) -> None:
        """构造 CalculiX 适配器。

        Args:
            config: 求解器配置。
            executor: 作业执行器；为空时使用同步本地命令执行器。注入远程/HPC/容器执行器
                可在不改求解逻辑的前提下切换执行后端。

        Returns:
            无。

        Raises:
            OSError: 当工作目录无法创建时抛出。
        """

        super().__init__(config)
        self.executor: AbstractJobExecutor = executor or LocalCommandExecutor(
            ExecutorConfig(work_dir=config.work_dir, default_timeout=config.timeout)
        )

    def generate_input(self, model_params: ModelParams) -> Path:
        """生成 CalculiX `.inp` 输入文件。

        Args:
            model_params: 结构化仿真参数。

        Returns:
            Path: `.inp` 文件路径。

        Raises:
            SolverError: 当分析类型或几何类型不受支持时抛出。

        Example:
            >>> adapter.generate_input(tc01_model_params()).suffix
            '.inp'
        """

        content = self._input_content(model_params)
        case_id = safe_file_stem(model_params.case_id, "RUN_calculix")
        inp_path = self.config.work_dir / f"{case_id}.inp"
        inp_path.write_text(content, encoding="utf-8")
        return inp_path

    def _input_content(self, model_params: ModelParams) -> str:
        if model_params.analysis.type is not AnalysisType.STATIC:
            msg = f"CalculiXAdapter 不支持分析类型 {model_params.analysis.type.value}。"
            raise SolverError(msg)
        if model_params.analysis.nlgeom:
            msg = "CalculiXAdapter 支持线性静力分析，要求 nlgeom=False。"
            raise SolverError(msg)
        _ensure_supported_material(model_params)
        if is_cad_solid_model(model_params):
            return _solid_static_inp(model_params, model_params.mesh_file)
        mesh_file = _mesh_file_from_model(model_params)
        if model_params.geometry.type is GeometryType.BEAM:
            content = _beam_static_inp(model_params, mesh_file)
        elif model_params.geometry.type is GeometryType.PLATE:
            content = _plate_static_inp(model_params, mesh_file)
        elif model_params.geometry.type is GeometryType.SOLID:
            content = _solid_static_inp(model_params, mesh_file)
        else:
            msg = f"CalculiXAdapter 不支持 {model_params.geometry.type.value} 几何输入生成。"
            raise SolverError(msg)
        return content

    def run_case(self, case: SimulationCase) -> dict[str, Any]:
        """执行 CalculiX 线性静力多步案例并返回 FRD 场与 DAT 总内能。

        每个 `LoadStepSpec` 生成一个 CalculiX `*STEP`，按案例顺序在同一输入文件
        中提交。线性静力步的载荷比例作用于案例载荷；结果字段保存每个输出步的
        节点位移和应力场。未声明或不受支持的分析步在提交前失败。
        """

        case.ensure_execution_ready()
        steps = sorted(case.load_steps, key=lambda step: step.sequence)
        try:
            validate_linear_static_schedule(steps, supports_fixed_increments=False)
        except ValueError as exc:
            raise SolverError(str(exc)) from exc
        prefix, sections, mesh_sha256 = compile_case_steps(case, steps, self._input_content)
        sections = [
            _configure_static_step(section, step.duration)
            for section, step in zip(sections, steps, strict=True)
        ]
        case_id = safe_file_stem(case.case_id or case.model.case_id, "RUN_calculix")
        input_file = self.config.work_dir / f"{case_id}.inp"
        input_file.write_text(prefix + "".join(sections), encoding="utf-8")
        result = self.solve(input_file)
        result = enrich_solver_result(result, input_file)
        extracted = self.extract_results(result)
        extracted = attach_case_result_fields(
            extracted, case, input_mesh_sha256=mesh_sha256, output_schedule_time_rtol=FRD_TIME_RTOL
        )
        extracted = attach_mapped_result_fields(extracted, case)
        return extracted

    def solve(self, input_file: Path) -> SolverResult:
        """调用 `ccx` 执行求解。

        Args:
            input_file: CalculiX `.inp` 输入文件。

        Returns:
            SolverResult: 求解器执行结果。

        Raises:
            SolverError: 当输入文件不存在时抛出。

        Example:
            >>> adapter.solve(Path("model.inp"))
            SolverResult(...)
        """

        if not input_file.exists():
            msg = f"CalculiX 输入文件不存在: {input_file}"
            raise SolverError(msg)

        executable = _resolve_executable(str(self.config.solver_path))
        if executable is None:
            return SolverResult(
                success=False,
                wall_time=0.0,
                error_message=f"未找到 CalculiX 可执行文件: {self.config.solver_path}",
            )

        job_name = input_file.stem
        spec = JobSpec(
            command=[executable, job_name],
            work_dir=input_file.parent,
            env={"OMP_NUM_THREADS": str(self.config.num_cpus)},
            timeout=self.config.timeout,
        )
        job_result = self.executor.run(spec)
        output_files = sorted(input_file.parent.glob(f"{job_name}.*"))
        if job_result.status is JobStatus.SUCCEEDED:
            return SolverResult(
                success=True,
                wall_time=job_result.wall_time,
                output_files=output_files,
                summary={"job_name": job_name, "returncode": job_result.return_code},
            )
        if job_result.return_code is not None and job_result.return_code != 0:
            error_message = job_result.stderr.strip() or job_result.stdout.strip()
        else:
            error_message = job_result.error_message or "CalculiX 求解失败。"
        return SolverResult(
            success=False,
            wall_time=job_result.wall_time,
            output_files=output_files,
            error_message=error_message,
        )

    def extract_results(self, result: SolverResult) -> dict[str, Any]:
        """提取 CalculiX 求解结果元数据。

        Args:
            result: 求解器执行结果。

        Returns:
            dict[str, Any]: 输出文件列表、执行摘要和解析标量。

        Raises:
            SolverError: 当求解失败时抛出。

        Example:
            >>> adapter.extract_results(SolverResult(success=True, wall_time=0, summary={}))
            {'success': True, 'output_files': []}
        """

        if not result.success:
            raise SolverError(result.error_message or "CalculiX 求解失败。")
        frd_file = _first_file_with_suffix(result.output_files, ".frd")
        input_file = _first_file_with_suffix(result.output_files, ".inp")
        input_lines = input_file.read_text(encoding="utf-8").splitlines() if input_file else []
        mesh_nodes = _parse_nodes(input_lines)
        element_blocks = _parse_element_blocks(input_lines)
        elements = {label: nodes for _, rows in element_blocks for label, nodes in rows}
        parsed, native_nodes = _parse_frd(frd_file, mesh_nodes) if frd_file else ({}, {})
        dat_file = _first_file_with_suffix(result.output_files, ".dat")
        if dat_file is not None and dat_file.is_file():
            _attach_dat_fields(parsed, dat_file)
        cad_mesh_digest = cad_input_mesh_digest(input_file)
        point_mesh_type = _tetrahedral_mesh_type(input_lines)
        if cad_mesh_digest is not None or (
            point_mesh_type is not None
            and any(POINT_COORDINATES in frame for frame in parsed.get("field_history", []))
        ):
            if frd_file is None or point_mesh_type is None or not elements:
                raise SolverError("CalculiX 结果缺少与 INP 对应的原生四面体 FRD 网格。")
            try:
                native_elements, _ = read_frd_tetrahedra(frd_file, point_mesh_type)
            except (OSError, ValueError) as exc:
                raise SolverError(str(exc)) from exc
            if native_elements != elements:
                raise SolverError("CalculiX FRD 的四面体标签或连接与 INP 不一致。")
        element_volumes = _element_volumes(input_lines, mesh_nodes, element_blocks)
        if element_volumes:
            volume_field = {
                "location": "element",
                "unit": "mm^3",
                "values": {str(label): value for label, value in element_volumes.items()},
            }
            parsed.setdefault("fields", {}).setdefault("volume", volume_field)
            history = parsed.get("field_history")
            if isinstance(history, list):
                for frame in history:
                    if isinstance(frame, dict):
                        # 单元几何体积与分析步无关；为每个结果帧补齐 EVOL，
                        # 使多步字段契约不会只在最终帧看似完整。
                        frame.setdefault("volume", volume_field)
        history = parsed.get("field_history")
        if isinstance(history, list) and history:
            attach_static_reactions(
                history,
                input_lines,
                mesh_nodes,
                native_nodes,
                element_blocks,
                _first_file_with_suffix(result.output_files, ".12d"),
            )
            parsed["fields"] = _frame_fields(history[-1])
            parsed["steps"] = _steps_from_history(history)
        result_payload = {
            "success": True,
            "output_files": [str(path) for path in result.output_files],
            **solver_result_provenance(result),
            **parsed,
            **result.summary,
        }
        if cad_mesh_digest is not None:
            result_payload["cad_mesh_sha256"] = cad_mesh_digest
        if mesh_nodes:
            result_payload["mesh_nodes"] = {
                str(node): list(point) for node, point in sorted(mesh_nodes.items())
            }
        if elements:
            result_payload["elements"] = {
                str(label): list(nodes) for label, nodes in sorted(elements.items())
            }
            result_payload["element_centroids"] = _element_centroids(mesh_nodes, elements)
            result_payload["element_types"] = {
                str(label): kind for kind, rows in element_blocks for label, _ in rows
            }
        return result_payload


def _beam_static_inp(model_params: ModelParams, mesh_file: Path | None = None) -> str:
    _ensure_supported_beam_case(model_params)
    dimensions = model_params.geometry.dimensions
    length = dimensions["length"]
    width = dimensions["width"]
    height = dimensions["height"]
    elastic_modulus = model_params.material.E
    poisson_ratio = model_params.material.nu
    if mesh_file:
        mesh_lines, nodes, _ = _read_mesh_sections(mesh_file)
        x_values = [point[0] for point in nodes.values()]
        root_nodes = _node_ids_on_axis(nodes, axis=0, target=min(x_values))
        tip_nodes = _node_ids_on_axis(nodes, axis=0, target=max(x_values))
    else:
        element_count = max(4, int(round(length / model_params.mesh.seed_size)))
        nodes = {}
        mesh_lines = ["*NODE"]
        for index in range(element_count + 1):
            node_id = index + 1
            x = length * index / element_count
            nodes[node_id] = (x, 0.0, 0.0)
            mesh_lines.append(f"{node_id}, {x:.12g}, 0., 0.")
        mesh_lines.append("*ELEMENT, TYPE=B31, ELSET=EALL")
        for index in range(element_count):
            element_id = index + 1
            mesh_lines.append(f"{element_id}, {element_id}, {element_id + 1}")
        root_nodes = [1]
        tip_nodes = [element_count + 1]

    force = _first_load_spec(model_params, LoadType.FORCE)
    line_load = _first_load_spec(model_params, LoadType.LINE_LOAD)
    if force is not None:
        load_lines = _beam_point_load_lines(force, tip_nodes)
    elif line_load is not None:
        load_lines = _beam_line_load_lines(line_load, nodes)
    else:
        msg = "梁静力分析缺少 force 或 line_load 载荷。"
        raise SolverError(msg)

    lines = [
        "*HEADING",
        "MechAgent static beam",
        *mesh_lines,
        "*MATERIAL, NAME=MAT",
        "*ELASTIC",
        f"{elastic_modulus:.12g}, {poisson_ratio:.12g}",
        "*BEAM SECTION, ELSET=EALL, MATERIAL=MAT, SECTION=RECT",
        f"{width:.12g}, {height:.12g}",
        "0., 0., 1.",
        "*NSET, NSET=ROOT",
        *_format_id_rows(root_nodes),
        "*NSET, NSET=TIP",
        *_format_id_rows(tip_nodes),
        "*BOUNDARY",
        "ROOT, 1, 6, 0.",
        "*STEP",
        "*STATIC",
        "*CLOAD, OP=NEW",
        *load_lines,
        *_FRD_OUTPUT_CARDS,
        *_ENERGY_PRINT_CARDS,
        "*END STEP",
        "",
    ]
    return "\n".join(lines)


def _plate_static_inp(model_params: ModelParams, mesh_file: Path | None = None) -> str:
    pressure_load = _ensure_supported_plate_case(model_params)
    dimensions = model_params.geometry.dimensions
    length = dimensions["length"]
    width = dimensions["width"]
    thickness = dimensions["thickness"]
    elastic_modulus = model_params.material.E
    poisson_ratio = model_params.material.nu
    if mesh_file:
        mesh_lines, nodes, elements = _read_mesh_sections(mesh_file)
    else:
        mesh_lines, nodes, elements = _regular_plate_mesh(
            length,
            width,
            model_params.mesh.seed_size,
        )

    min_x = min(point[0] for point in nodes.values())
    max_x = max(point[0] for point in nodes.values())
    min_y = min(point[1] for point in nodes.values())
    max_y = max(point[1] for point in nodes.values())
    edge_nodes = [
        node_id
        for node_id, point in nodes.items()
        if _is_close(point[0], min_x, max_x - min_x)
        or _is_close(point[0], max_x, max_x - min_x)
        or _is_close(point[1], min_y, max_y - min_y)
        or _is_close(point[1], max_y, max_y - min_y)
    ]
    lines = [
        "*HEADING",
        "MechAgent static plate",
        *mesh_lines,
        "*NSET, NSET=EDGE",
        *_format_id_rows(edge_nodes),
        "*NSET, NSET=PINXY",
        str(_nearest_node(nodes, target_x=min_x, target_y=min_y)),
        "*NSET, NSET=PINY",
        str(_nearest_node(nodes, target_x=max_x, target_y=min_y)),
    ]
    lines.extend(
        [
            "*MATERIAL, NAME=MAT",
            "*ELASTIC",
            f"{elastic_modulus:.12g}, {poisson_ratio:.12g}",
            "*SHELL SECTION, ELSET=EALL, MATERIAL=MAT",
            f"{thickness:.12g}",
            "*BOUNDARY",
            "EDGE, 3, 3, 0.",
            "PINXY, 1, 2, 0.",
            "PINY, 2, 2, 0.",
            "*STEP",
            "*STATIC",
            "*CLOAD, OP=NEW",
        ]
    )

    lines.extend(_plate_nodal_load_lines(nodes, elements, pressure_load))

    lines.extend([*_FRD_OUTPUT_CARDS, *_ENERGY_PRINT_CARDS, "*END STEP", ""])
    return "\n".join(lines)


def _solid_material_cards(
    material: MaterialSpec, *, element_set: str = "EALL", name: str = "MAT"
) -> list[str]:
    return [
        f"*MATERIAL, NAME={name}",
        "*ELASTIC",
        f"{material.E:.12g}, {material.nu:.12g}",
        f"*SOLID SECTION, ELSET={element_set}, MATERIAL={name}",
    ]


def _solid_static_inp(model_params: ModelParams, mesh_file: Path | None = None) -> str:
    if is_cad_solid_model(model_params):
        try:
            boundary = prepare_cad_static(model_params)
        except (OSError, ValueError) as exc:
            raise SolverError(str(exc)) from exc
        mesh_lines = [CAD_INPUT_MESH_SHA256 + boundary.mesh_sha256, *boundary.mesh_lines]
        material_lines = _solid_material_cards(model_params.material)
        if boundary.assembly is not None:
            material_lines = []
            for index, (part, material) in enumerate(boundary.materials_by_part.items(), start=1):
                group = f"CAD_PART_{index}"
                material_lines.extend(
                    [
                        f"*ELSET, ELSET={group}",
                        *_format_id_rows(boundary.assembly.element_ids_by_part[part]),
                        *_solid_material_cards(
                            material, element_set=group, name=f"CAD_MAT_{index}"
                        ),
                    ]
                )
        constraints = [f"{node}, {dof}, {dof}, 0." for node, dof in sorted(boundary.constrained)]
        load_lines = [
            f"{node}, {dof}, {force:.12g}"
            for (node, dof), force in sorted(boundary.nodal_loads.items())
        ]
        if not load_lines:
            # OP=NEW 清除前一分析步的载荷；零幅值步保留一行以满足输入格式。
            load_lines = [f"{min(boundary.nodes)}, 1, 0."]
    else:
        _ensure_supported_solid_case(model_params)
        material_lines = _solid_material_cards(model_params.material)
        element_type = model_params.mesh.element_type
        planned = None
        if model_params.mesh.has_structured_layout or mesh_file is None:
            if element_type not in STRUCTURED_HEXAHEDRA:
                raise SolverError(f"{element_type.value} 实体求解需要已生成的同类型网格。")
            try:
                plan = plan_structured_model(model_params)
            except ValueError as exc:
                raise SolverError(str(exc)) from exc
            nodes, regular_elements = plan.build()
            planned = structured_hex_inp_lines(nodes, regular_elements, element_type=element_type)
        if mesh_file:
            mesh_lines, nodes, _ = _read_mesh_sections(mesh_file)
            blocks = _parse_element_blocks(mesh_lines)
            # 积分方式是求解输入的一部分，同节点连接不能代替声明的单元类型。
            if {kind for kind, _ in blocks} != {element_type.value}:
                raise SolverError(f"实体网格单元类型与案例声明 {element_type.value} 不一致。")
            if planned is not None and mesh_lines != planned:
                raise SolverError("输入网格的坐标或连接与案例声明的结构化划分不一致。")
            solid_elements = [
                connectivity for _, elements in blocks for _, connectivity in elements
            ]
        else:
            assert planned is not None
            mesh_lines = planned
            blocks = _parse_element_blocks(mesh_lines)
            solid_elements = [
                connectivity for _, elements in blocks for _, connectivity in elements
            ]
            nodes = _parse_nodes(mesh_lines)
        max_x = max(point[0] for point in nodes.values())
        root_nodes = axial_end_nodes(nodes, upper=False)
        if not root_nodes:
            raise SolverError("实体网格缺少可区分的轴向固定端。")
        mesh_lines += ["*NSET, NSET=ROOT", *_format_id_rows(root_nodes)]
        constraints = ["ROOT, 1, 3, 0."]
        load_lines = _solid_end_face_load_lines(nodes, solid_elements, model_params.loads[0], max_x)

    lines = [
        "*HEADING",
        "MechAgent static solid",
        *mesh_lines,
        *material_lines,
        "*BOUNDARY",
        *constraints,
        "*STEP",
        "*STATIC",
        "*CLOAD, OP=NEW",
        *load_lines,
        *_FRD_OUTPUT_CARDS,
        *(_POINT_PRINT_CARDS if _tetrahedral_mesh_type(mesh_lines) else ()),
        *_ENERGY_PRINT_CARDS,
        "*END STEP",
        "",
    ]
    return "\n".join(lines)


def _tetrahedral_mesh_type(lines: Sequence[str]) -> ElementType | None:
    """只有同族四面体网格使用统一的原生积分点契约。"""

    types = {
        match[1]
        for line in lines
        if (match := re.match(r"^\s*\*ELEMENT,.*\bTYPE\s*=\s*([A-Z0-9]+)", line.upper()))
    }
    return next((kind for kind in CAD_TETRAHEDRA if types == {kind.value}), None)


def _regular_plate_mesh(
    length: float,
    width: float,
    seed_size: float,
) -> tuple[list[str], dict[int, tuple[float, float, float]], list[tuple[int, ...]]]:
    nx = max(4, int(round(length / seed_size)))
    ny = max(4, int(round(width / seed_size)))

    def node_id(i: int, j: int) -> int:
        return j * (nx + 1) + i + 1

    nodes: dict[int, tuple[float, float, float]] = {}
    elements: list[tuple[int, ...]] = []
    lines = ["*NODE"]
    for j in range(ny + 1):
        y = width * j / ny
        for i in range(nx + 1):
            node = node_id(i, j)
            x = length * i / nx
            nodes[node] = (x, y, 0.0)
            lines.append(f"{node}, {x:.12g}, {y:.12g}, 0.")
    lines.append("*ELEMENT, TYPE=S4, ELSET=EALL")
    element_id = 1
    for j in range(ny):
        for i in range(nx):
            element_nodes = (
                node_id(i, j),
                node_id(i + 1, j),
                node_id(i + 1, j + 1),
                node_id(i, j + 1),
            )
            elements.append(element_nodes)
            lines.append(
                f"{element_id}, {element_nodes[0]}, {element_nodes[1]}, "
                f"{element_nodes[2]}, {element_nodes[3]}"
            )
            element_id += 1
    return lines, nodes, elements


def _mesh_file_from_model(model_params: ModelParams) -> Path | None:
    if model_params.mesh_file is None:
        return None
    path = Path(model_params.mesh_file)
    if not path.exists():
        msg = f"model_params.mesh_file 指向的网格文件不存在: {path}"
        raise SolverError(msg)
    return path


def _ensure_supported_material(model_params: ModelParams) -> None:
    # CAD 分区的实际材料由 CAD 编译器逐体校验。
    if model_params.cad_partition is not None and is_cad_solid_model(model_params):
        return
    if (
        model_params.material.type is not MaterialType.ISOTROPIC
        or model_params.material.composite is not None
    ):
        msg = "结构静力输入需要各向同性线弹性材料。"
        raise SolverError(msg)


def _ensure_supported_beam_case(model_params: ModelParams) -> None:
    _ensure_required_dimensions(model_params, ("length", "width", "height"), "CalculiX 梁静力路径")
    if model_params.mesh.element_type is not ElementType.B31:
        msg = "CalculiX 梁静力路径支持 B31 单元。"
        raise SolverError(msg)
    if not _has_bc(
        model_params,
        types={BCType.FIXED, BCType.ENCASTRE},
        regions={"root", "fixed_end", "left_end"},
        dofs={"ux", "uy", "uz", "rx", "ry", "rz"},
    ):
        msg = "CalculiX 梁静力路径需要 root 固支边界并约束 ux/uy/uz/rx/ry/rz。"
        raise SolverError(msg)
    load = _single_supported_load(
        model_params,
        {
            LoadType.FORCE: {"tip", "free_end", "right_end"},
            LoadType.LINE_LOAD: {"span", "full_span"},
        },
        "梁静力路径支持 tip 集中力或 span 全跨均布线载荷。",
    )
    if not _is_axis_aligned(load.direction, 1):
        msg = "CalculiX 梁静力路径支持纯全局 Y 向横向载荷。"
        raise SolverError(msg)


def _ensure_supported_plate_case(model_params: ModelParams) -> LoadSpec:
    _ensure_required_dimensions(
        model_params,
        ("length", "width", "thickness"),
        "CalculiX 板静力路径",
    )
    if model_params.mesh.element_type is not ElementType.S4:
        msg = "CalculiX 板静力路径支持 S4 壳单元。"
        raise SolverError(msg)
    if not _has_bc(
        model_params,
        types={BCType.SIMPLE_SUPPORT},
        regions={"all_edges", "edges"},
        dofs={"uz"},
    ):
        msg = "CalculiX 板静力路径需要 all_edges 简支边界并约束 uz。"
        raise SolverError(msg)
    load = _single_supported_load(
        model_params,
        {LoadType.PRESSURE: {"top_surface", "surface", "plate", "all"}},
        "板静力路径支持 top_surface 均布压力。",
    )
    if not _is_axis_aligned(load.direction, 2):
        msg = "CalculiX 板静力路径支持纯全局 Z 向面载荷。"
        raise SolverError(msg)
    return load


def _ensure_supported_solid_case(model_params: ModelParams) -> None:
    _ensure_required_dimensions(
        model_params,
        ("length", "width", "height"),
        "CalculiX 实体静力路径",
    )
    if model_params.mesh.element_type not in STRUCTURED_HEXAHEDRA | {ElementType.C3D4}:
        msg = "实体静力路径支持规则 C3D8/C3D8R 或已生成的 C3D4 网格。"
        raise SolverError(msg)
    if not _has_bc(
        model_params,
        types={BCType.FIXED, BCType.ENCASTRE},
        regions={"root", "fixed_end", "left_end"},
        dofs={"ux", "uy", "uz"},
    ):
        msg = "CalculiX 实体静力路径需要 root 固定边界并约束 ux/uy/uz。"
        raise SolverError(msg)
    load = _single_supported_load(
        model_params,
        {
            LoadType.PRESSURE: {"end_face", "right_end", "free_end"},
            LoadType.FORCE: {"end_face", "right_end", "free_end"},
        },
        "实体静力路径支持 end_face 轴向压力或端面合力。",
    )
    if not _is_axis_aligned(load.direction, 0):
        msg = "CalculiX 实体静力路径支持纯全局 X 向端面轴向载荷。"
        raise SolverError(msg)


def _has_bc(
    model_params: ModelParams,
    *,
    types: set[BCType],
    regions: set[str],
    dofs: set[str],
) -> bool:
    for bc in model_params.bcs:
        if bc.type not in types:
            continue
        if _region_key(bc.region) not in regions:
            continue
        if dofs.issubset({_dof_key(dof) for dof in bc.dofs}):
            return True
    return False


def _single_supported_load(
    model_params: ModelParams,
    allowed: dict[LoadType, set[str]],
    error_message: str,
) -> LoadSpec:
    if len(model_params.loads) != 1:
        raise SolverError(error_message)
    supported = [
        load
        for load in model_params.loads
        if load.type in allowed and _region_key(load.region) in allowed[load.type]
    ]
    if len(supported) != 1:
        raise SolverError(error_message)
    return supported[0]


def _ensure_required_dimensions(
    model_params: ModelParams,
    required: tuple[str, ...],
    context: str,
) -> None:
    missing = [name for name in required if name not in model_params.geometry.dimensions]
    if missing:
        msg = f"{context}缺少几何尺寸字段: {', '.join(missing)}。"
        raise SolverError(msg)


def _is_axis_aligned(direction: tuple[float, float, float], axis: int) -> bool:
    axis_value = abs(direction[axis])
    if axis_value <= 1.0e-12:
        return False
    tolerance = max(1.0e-12, axis_value * 1.0e-9)
    return all(abs(value) <= tolerance for index, value in enumerate(direction) if index != axis)


def _region_key(value: str) -> str:
    return value.strip().lower().replace("-", "_").replace(" ", "_")


def _dof_key(value: str) -> str:
    return value.strip().lower()


def _read_mesh_sections(
    path: Path,
) -> tuple[list[str], dict[int, tuple[float, float, float]], list[tuple[int, ...]]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    nodes = _parse_nodes(lines)
    if not nodes:
        msg = f"网格文件缺少 *NODE 数据: {path}"
        raise SolverError(msg)
    elements = _parse_shell_elements(lines)
    has_element_section = any(line.strip().upper().startswith("*ELEMENT") for line in lines)
    if not has_element_section:
        msg = f"网格文件缺少 *ELEMENT 数据: {path}"
        raise SolverError(msg)
    return [line for line in lines if line.strip()], nodes, elements


def _parse_nodes(lines: list[str]) -> dict[int, tuple[float, float, float]]:
    nodes: dict[int, tuple[float, float, float]] = {}
    active = False
    for raw in lines:
        line = raw.strip()
        upper = line.upper()
        if line.startswith("**"):
            continue
        if upper.split(",", 1)[0].strip() == "*NODE":
            active = True
            continue
        if active and line.startswith("*"):
            active = False
            continue
        if not active or not line:
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 4:
            continue
        nodes[int(parts[0])] = (float(parts[1]), float(parts[2]), float(parts[3]))
    return nodes


def _parse_shell_elements(lines: list[str]) -> list[tuple[int, ...]]:
    elements: list[tuple[int, ...]] = []
    active = False
    expected_nodes = 0
    for raw in lines:
        line = raw.strip()
        upper = line.upper()
        if upper.startswith("*ELEMENT"):
            active = "S3" in upper or "S4" in upper
            expected_nodes = 3 if "S3" in upper else 4 if "S4" in upper else 0
            continue
        if active and line.startswith("*"):
            active = False
            expected_nodes = 0
            continue
        if not active or not line:
            continue
        parts = [part.strip() for part in line.split(",")]
        if expected_nodes and len(parts) >= expected_nodes + 1:
            elements.append(tuple(int(part) for part in parts[1 : expected_nodes + 1]))
    return elements


def _node_ids_on_axis(
    nodes: dict[int, tuple[float, float, float]],
    axis: int,
    target: float,
) -> list[int]:
    values = [point[axis] for point in nodes.values()]
    span = max(values) - min(values)
    return [node_id for node_id, point in nodes.items() if _is_close(point[axis], target, span)]


def _nearest_node(
    nodes: dict[int, tuple[float, float, float]],
    target_x: float,
    target_y: float,
) -> int:
    return min(
        nodes,
        key=lambda node_id: (
            (nodes[node_id][0] - target_x) ** 2 + (nodes[node_id][1] - target_y) ** 2
        ),
    )


def _plate_nodal_load_lines(
    nodes: dict[int, tuple[float, float, float]],
    elements: list[tuple[int, ...]],
    load: LoadSpec,
) -> list[str]:
    dof, sign = _load_dof_and_sign(load)
    if dof != 3:
        msg = "板面载荷必须沿全局 Z 向。"
        raise SolverError(msg)
    if not elements:
        msg = "板面载荷需要至少一个 S3 或 S4 壳单元。"
        raise SolverError(msg)
    loads = dict.fromkeys(nodes, 0.0)
    for element in elements:
        area = _polygon_area([nodes[node_id] for node_id in element])
        nodal_force = sign * abs(load.magnitude) * area / len(element)
        for node_id in element:
            loads[node_id] += nodal_force
    return [f"{node_id}, 3, {force:.12g}" for node_id, force in sorted(loads.items())]


def _solid_end_face_load_lines(
    nodes: dict[int, tuple[float, float, float]],
    elements: Sequence[Sequence[int]],
    load: LoadSpec,
    target_x: float,
) -> list[str]:
    dof, sign = _load_dof_and_sign(load)
    face_loads = dict.fromkeys(nodes, 0.0)
    face_areas: dict[int, float] = dict.fromkeys(nodes, 0.0)
    for element in elements:
        if len(element) < 4:
            continue
        faces: list[tuple[int, ...]]
        if len(element) == 8:
            faces = [(element[1], element[2], element[6], element[5])]
        elif len(element) == 4:
            faces = [tuple(face) for face in combinations(element, 3)]
        else:
            continue
        for end_face in faces:
            on_target = all(
                _is_close(nodes[node_id][0], target_x, target_x) for node_id in end_face
            )
            if not on_target:
                continue
            area = _polygon_area([nodes[node_id] for node_id in end_face])
            for node_id in end_face:
                face_areas[node_id] += area / len(end_face)

    total_area = sum(face_areas.values())
    if total_area <= 0:
        msg = "实体端面载荷未找到可施加载荷的端面节点。"
        raise SolverError(msg)

    if load.type is LoadType.PRESSURE:
        for node_id, area in face_areas.items():
            face_loads[node_id] = sign * abs(load.magnitude) * area
    else:
        for node_id, area in face_areas.items():
            face_loads[node_id] = sign * abs(load.magnitude) * area / total_area
    return [
        f"{node_id}, {dof}, {force:.12g}"
        for node_id, force in sorted(face_loads.items())
        if abs(force) > 0.0
    ]


def _beam_point_load_lines(load: LoadSpec, tip_nodes: list[int]) -> list[str]:
    dof, sign = _load_dof_and_sign(load)
    load_per_tip_node = sign * abs(load.magnitude) / len(tip_nodes)
    return [f"{node_id}, {dof}, {load_per_tip_node:.12g}" for node_id in tip_nodes]


def _beam_line_load_lines(
    load: LoadSpec,
    nodes: dict[int, tuple[float, float, float]],
) -> list[str]:
    dof, sign = _load_dof_and_sign(load)
    ordered = sorted(nodes, key=lambda node_id: nodes[node_id][0])
    if len(ordered) < 2:
        msg = "梁线载荷需要至少两个节点。"
        raise SolverError(msg)

    lines: list[str] = []
    for index, node_id in enumerate(ordered):
        if index == 0:
            tributary_length = (nodes[ordered[1]][0] - nodes[node_id][0]) / 2.0
        elif index == len(ordered) - 1:
            tributary_length = (nodes[node_id][0] - nodes[ordered[index - 1]][0]) / 2.0
        else:
            tributary_length = (nodes[ordered[index + 1]][0] - nodes[ordered[index - 1]][0]) / 2.0
        force = sign * abs(load.magnitude) * abs(tributary_length)
        lines.append(f"{node_id}, {dof}, {force:.12g}")
    return lines


def _load_dof_and_sign(load: LoadSpec) -> tuple[int, float]:
    direction = load.direction
    x_component = direction[0]
    y_component = direction[1]
    z_component = direction[2]
    if abs(x_component) > max(abs(y_component), abs(z_component)):
        return (1, 1.0 if x_component >= 0 else -1.0)
    if abs(z_component) > abs(y_component):
        return (3, 1.0 if z_component >= 0 else -1.0)
    return (2, 1.0 if y_component >= 0 else -1.0)


def _quad_area(points: list[tuple[float, float, float]]) -> float:
    if len(points) != 4:
        msg = "四边形面积计算需要 4 个节点。"
        raise SolverError(msg)
    return _triangle_area(points[0], points[1], points[2]) + _triangle_area(
        points[0],
        points[2],
        points[3],
    )


def _polygon_area(points: list[tuple[float, float, float]]) -> float:
    if len(points) == 3:
        return _triangle_area(points[0], points[1], points[2])
    if len(points) == 4:
        return _quad_area(points)
    if len(points) > 4:
        return sum(
            _triangle_area(points[0], points[index], points[index + 1])
            for index in range(1, len(points) - 1)
        )
    msg = "壳单元面积计算需要至少 3 个节点。"
    raise SolverError(msg)


def _triangle_area(
    a: tuple[float, float, float],
    b: tuple[float, float, float],
    c: tuple[float, float, float],
) -> float:
    ab = (b[0] - a[0], b[1] - a[1], b[2] - a[2])
    ac = (c[0] - a[0], c[1] - a[1], c[2] - a[2])
    cross = (
        ab[1] * ac[2] - ab[2] * ac[1],
        ab[2] * ac[0] - ab[0] * ac[2],
        ab[0] * ac[1] - ab[1] * ac[0],
    )
    return 0.5 * sqrt(cross[0] ** 2 + cross[1] ** 2 + cross[2] ** 2)


def _is_close(value: float, target: float, span: float) -> bool:
    return abs(value - target) <= max(1e-8, abs(span) * 1e-8)


def _format_id_rows(ids: list[int], row_size: int = 16) -> list[str]:
    return [
        ", ".join(str(item) for item in ids[index : index + row_size])
        for index in range(0, len(ids), row_size)
    ]


def _first_load_spec(params: ModelParams, load_type: LoadType) -> LoadSpec | None:
    for load in params.loads:
        if load.type is load_type:
            return load
    return None


def _configure_static_step(section: str, duration: float) -> str:
    """写入线弹性静力步的时长；CalculiX 返回一个结束解帧。"""

    time = f"{duration:.12g}"
    replacement = f"*STATIC\n{time}, {time}, {time}, {time}\n"
    if "*STATIC\n" not in section:
        raise SolverError("生成的 CalculiX 分析步缺少 *STATIC。")
    return section.replace("*STATIC\n", replacement, 1)


def _resolve_executable(executable: str) -> str | None:
    path = Path(executable)
    if path.exists():
        return str(path)
    return shutil.which(executable)


def _first_file_with_suffix(paths: list[Path], suffix: str) -> Path | None:
    for path in paths:
        if path.suffix.lower() == suffix:
            return path
    return None


def _element_node_count(header: str) -> int:
    match = re.search(r"TYPE\s*=\s*([A-Z0-9]+)", header)
    if match is None:
        return 0
    element_type = match.group(1)
    for prefix, count in (
        ("C3D20", 20),
        ("C3D15", 15),
        ("C3D10", 10),
        ("C3D8", 8),
        ("C3D6", 6),
        ("C3D4", 4),
        ("S8", 8),
        ("S6", 6),
        ("S4", 4),
        ("S3", 3),
        ("B32", 3),
        ("B31", 2),
    ):
        if element_type.startswith(prefix):
            return count
    return 0


def _element_centroids(
    nodes: dict[int, tuple[float, float, float]], elements: dict[int, tuple[int, ...]]
) -> dict[str, list[float]]:
    centroids: dict[str, list[float]] = {}
    for element_id, connectivity in elements.items():
        points = [nodes[node_id] for node_id in connectivity if node_id in nodes]
        if len(points) != len(connectivity):
            continue
        centroids[str(element_id)] = [
            sum(point[index] for point in points) / len(points) for index in range(3)
        ]
    return centroids


def _element_volumes(
    lines: list[str],
    nodes: dict[int, tuple[float, float, float]],
    element_blocks: list[tuple[str, list[tuple[int, tuple[int, ...]]]]],
) -> dict[int, float]:
    """从输入网格重建单元体积，作为缺少 FRD EVOL 时的确定性字段。

    CalculiX 不会为所有单元族写出 ``EVOL`` FRD 记录，尤其是梁和壳单元。
    输入文件包含单元拓扑以及梁截面/壳厚度，因此可以在不猜测求解结果的
    情况下重建几何体积。未知单元族保持缺失，调用方会按结果字段契约拒绝
    声称完整的场量。
    """

    beam_area, shell_thickness = _parse_section_properties(lines)
    volumes: dict[int, float] = {}
    for element_type, rows in element_blocks:
        for element_id, connectivity in rows:
            try:
                points = [nodes[node_id] for node_id in connectivity]
            except KeyError:
                continue
            volume: float | None = None
            if element_type == ElementType.C3D10.value:
                try:
                    volume = quadratic_tetrahedron_volume(points)
                except ValueError as exc:
                    raise SolverError(f"INP 单元 {element_id} 的二次体积无效：{exc}") from exc
            elif element_type.startswith("C3D"):
                corners = _solid_corner_points(element_type, points)
                if len(corners) == 4:
                    volume = _tetra_volume(corners)
                elif len(corners) == 6:
                    volume = _wedge_volume(corners)
                elif len(corners) == 8:
                    volume = _hexa_volume(corners)
            elif element_type.startswith("B3") and beam_area is not None:
                volume = _polyline_length(points) * beam_area
            elif element_type.startswith("S") and shell_thickness is not None:
                volume = _surface_area(points, element_type) * shell_thickness
            if volume is None:
                continue
            if isfinite(volume) and volume > 0.0:
                volumes[element_id] = volume
    return volumes


def _parse_element_blocks(
    lines: list[str],
) -> list[tuple[str, list[tuple[int, tuple[int, ...]]]]]:
    """解析输入文件中每个 ``*ELEMENT`` 块的类型和连接关系。"""

    blocks: list[tuple[str, list[tuple[int, tuple[int, ...]]]]] = []
    current_type = ""
    current_rows: list[tuple[int, tuple[int, ...]]] = []

    def flush() -> None:
        nonlocal current_type, current_rows
        if current_type and current_rows:
            blocks.append((current_type, current_rows))
        current_type = ""
        current_rows = []

    for raw in lines + ["*"]:
        line = raw.strip()
        upper = line.upper()
        if upper.startswith("*ELEMENT"):
            flush()
            match = re.search(r"TYPE\s*=\s*([A-Z0-9]+)", upper)
            current_type = match.group(1) if match else ""
            continue
        if line.startswith("*"):
            flush()
            continue
        if not current_type or not line:
            continue
        expected_nodes = _element_node_count(f"TYPE={current_type}")
        parts = [part.strip() for part in line.split(",")]
        if not expected_nodes or len(parts) < expected_nodes + 1:
            continue
        try:
            current_rows.append(
                (int(parts[0]), tuple(int(part) for part in parts[1 : expected_nodes + 1]))
            )
        except ValueError:
            continue
    return blocks


def _parse_section_properties(lines: list[str]) -> tuple[float | None, float | None]:
    """读取支持的梁截面积和壳厚度；未知截面保持缺失。"""

    beam_area: float | None = None
    shell_thickness: float | None = None
    for index, raw in enumerate(lines):
        header = raw.strip().upper()
        if not header.startswith(("*BEAM SECTION", "*SHELL SECTION")):
            continue
        for data in lines[index + 1 :]:
            value = data.strip()
            if not value or value.startswith("**"):
                continue
            if value.startswith("*"):
                break
            try:
                numbers = [float(item.strip()) for item in value.split(",") if item.strip()]
            except ValueError:
                break
            if header.startswith("*BEAM SECTION"):
                section_match = re.search(r"SECTION\s*=\s*([A-Z0-9]+)", header)
                section = section_match.group(1) if section_match else ""
                if section == "RECT" and len(numbers) >= 2:
                    area = numbers[0] * numbers[1]
                elif section == "CIRC" and numbers:
                    area = pi * (numbers[0] / 2.0) ** 2
                else:
                    area = 0.0
                if isfinite(area) and area > 0.0:
                    beam_area = area
            elif header.startswith("*SHELL SECTION") and numbers:
                thickness = numbers[0]
                if isfinite(thickness) and thickness > 0.0:
                    shell_thickness = thickness
            break
    return beam_area, shell_thickness


def _solid_corner_points(
    element_type: str, points: list[tuple[float, float, float]]
) -> list[tuple[float, float, float]]:
    if element_type.startswith("C3D10") or element_type.startswith("C3D4"):
        return points[:4]
    if element_type.startswith("C3D15") or element_type.startswith("C3D6"):
        return points[:6]
    if element_type.startswith("C3D20") or element_type.startswith("C3D8"):
        return points[:8]
    return []


def _polyline_length(points: list[tuple[float, float, float]]) -> float:
    return sum(
        sqrt(sum((right[index] - left[index]) ** 2 for index in range(3)))
        for left, right in zip(points, points[1:], strict=False)
    )


def _surface_area(points: list[tuple[float, float, float]], element_type: str = "") -> float:
    """按壳单元角点连接计算面积，忽略二次单元的中边节点。"""

    corner_count = 3 if element_type.startswith(("S3", "S6")) else 4
    corners = points[:corner_count]
    return _polygon_area(corners) if len(corners) >= 3 else 0.0


def _wedge_volume(points: list[tuple[float, float, float]]) -> float:
    if len(points) != 6:
        return 0.0
    tetrahedra = ((0, 1, 2, 3), (1, 2, 4, 3), (2, 4, 5, 3))
    return sum(
        _tetra_volume([points[index] for index in tetrahedron]) for tetrahedron in tetrahedra
    )


def _parse_solid_element_rows(
    lines: list[str],
) -> list[tuple[int, tuple[int, ...]]]:
    """兼容旧调用方，只返回实体单元连接关系。"""

    rows: list[tuple[int, tuple[int, ...]]] = []
    for element_type, block in _parse_element_blocks(lines):
        if element_type.startswith("C3D"):
            rows.extend(block)
    return rows


def _tetra_volume(points: list[tuple[float, float, float]]) -> float:
    a, b, c, d = points
    ab = tuple(b[index] - a[index] for index in range(3))
    ac = tuple(c[index] - a[index] for index in range(3))
    ad = tuple(d[index] - a[index] for index in range(3))
    cross = (
        ab[1] * ac[2] - ab[2] * ac[1],
        ab[2] * ac[0] - ab[0] * ac[2],
        ab[0] * ac[1] - ab[1] * ac[0],
    )
    return abs(sum(cross[index] * ad[index] for index in range(3))) / 6.0


def _hexa_volume(points: list[tuple[float, float, float]]) -> float:
    tetrahedra = ((0, 1, 3, 4), (1, 2, 3, 6), (1, 3, 4, 6), (1, 4, 5, 6), (3, 4, 6, 7))
    return sum(
        _tetra_volume([points[index] for index in tetrahedron]) for tetrahedron in tetrahedra
    )


def _parse_frd(
    path: Path,
    node_coordinates: dict[int, tuple[float, float, float]] | None = None,
) -> tuple[dict[str, Any], dict[int, tuple[float, float, float]]]:
    """按 FRD 的分析步和增量组装场，并单独保留原生节点坐标。"""

    lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    native_nodes = _parse_frd_coordinates(lines)
    node_coordinates = native_nodes or node_coordinates
    result, frames = _read_frd_frames(lines)
    if node_coordinates:
        result["nodes"] = {
            str(node): list(point) for node, point in sorted(node_coordinates.items())
        }
    if not frames:
        return result, native_nodes
    history = [frames[key] for key in sorted(frames)]
    # 汇总字段只读取最终帧，不能以较早帧的场量填补最终帧的缺失字段。
    final_fields = _frame_fields(history[-1])
    result["fields"] = final_fields
    result["field_history"] = history
    _add_frd_metrics(result, final_fields, node_coordinates)
    return result, native_nodes


def read_frd_final_nodal_fields(path: Path) -> dict[str, Any]:
    """流式读取最终解帧的节点位移和应力；未输出的场不从前序帧补齐。"""

    try:
        with path.open(encoding="utf-8", errors="ignore") as stream:
            _, frames = _read_frd_frames(stream, final_nodal_only=True)
    except OSError as exc:
        raise SolverError("CalculiX FRD 无法读取。") from exc
    return _frame_fields(frames[max(frames)]) if frames else {}


def _read_frd_frames(
    lines: Iterable[str], *, final_nodal_only: bool = False
) -> tuple[dict[str, Any], dict[tuple[int, int], dict[str, Any]]]:
    """用同一 FRD 契约读取求解历史或最终节点场。"""

    frames: dict[tuple[int, int], dict[str, Any]] = {}
    step_index, increment = 1, 1
    latest_key = (1, 1)
    total_time: float | None = None
    field: dict[str, Any] | None = None
    min_components = 0
    result: dict[str, Any] = {}
    for line in lines:
        header = line.lstrip()
        if header.startswith("1UVERSION"):
            version = re.fullmatch(r"1UVERSION\s+Version\s+([0-9]+(?:\.[0-9]+)+)\s*", header)
            if version is not None:
                result["solver_version"] = version[1]
        elif header.startswith("1PSTEP"):
            parts = header.split()
            if len(parts) != 4 or not all(
                part.isascii() and part.isdecimal() for part in parts[1:]
            ):
                raise SolverError("CalculiX FRD 分析步或增量标识无效。")
            increment, step_index = int(parts[2]), int(parts[3])
            if step_index < 1 or increment < 1:
                raise SolverError("CalculiX FRD 分析步和增量必须为正整数。")
            if final_nodal_only and (step_index, increment) > latest_key:
                latest_key = (step_index, increment)
                frames.clear()
            total_time, field = None, None
        elif header.startswith("100CL"):
            # 100CL 的累计时间位于第 13 至 24 列，下一列开始为节点数。
            try:
                total_time = float(line[12:24])
            except ValueError as exc:
                raise SolverError("CalculiX FRD 累计时间无效。") from exc
            if not isfinite(total_time) or total_time < 0.0:
                raise SolverError("CalculiX FRD 累计时间必须是非负有限数。")
        elif line.startswith(" -4 "):
            parts = line.split()
            descriptor = _FRD_FIELDS.get(parts[1]) if len(parts) > 1 else None
            field = None
            if descriptor is None:
                continue
            name, location, unit, min_components, components = descriptor
            if final_nodal_only and (
                (step_index, increment) != latest_key or name not in {"displacement", "stress"}
            ):
                continue
            frame = frames.setdefault(
                (step_index, increment),
                {"step_index": step_index, "frame_index": increment, "frame_role": "solution"},
            )
            frame_name = f"分析步 {step_index} 增量 {increment}"
            if total_time is not None and frame.setdefault("total_time", total_time) != total_time:
                raise SolverError(f"CalculiX FRD {frame_name} 的时间不一致。")
            if name in frame:
                raise SolverError(f"CalculiX FRD {frame_name} 的场 {name} 重复。")
            field = {"location": location, "unit": unit, "values": {}}
            if components:
                field["components"] = list(components)
            if name == "external_force":
                field["source"] = "FORC"
            frame[name] = field
        elif line.startswith(" -3"):
            field = None
        elif field is not None and line.startswith(" -1"):
            parsed = _parse_frd_data_line(line[3:])
            if parsed is None or len(parsed[1]) <= min_components:
                raise SolverError("CalculiX FRD 场值格式无效。")
            label, values = parsed
            data = values[1:] if name == "strain" else values[1 : min_components + 1]
            if not all(isfinite(value) for value in data) or str(label) in field["values"]:
                raise SolverError(f"CalculiX FRD 场值标签 {label} 重复或数值无效。")
            field["values"][str(label)] = data[0] if min_components == 1 else data

    return result, frames


def _add_frd_metrics(
    result: dict[str, Any],
    fields: dict[str, Any],
    node_coordinates: dict[int, tuple[float, float, float]] | None,
) -> None:
    """从最终帧的节点向量计算工程标量。"""

    displacements = {
        int(label): (values[0], values[1], values[2])
        for label, values in fields.get("displacement", {}).get("values", {}).items()
    }
    if displacements:
        max_u1, max_u2, max_u3 = (
            max(abs(value[index]) for value in displacements.values()) for index in range(3)
        )
        result.update(
            max_abs_u1_mm=max_u1,
            max_abs_u2_mm=max_u2,
            max_abs_u3_mm=max_u3,
            max_displacement_mm=max(max_u1, max_u2, max_u3),
            displacement_node_count=len(displacements),
        )
        tip_deflection = center_deflection = axial_displacement = None
        if node_coordinates:
            end = max(point[0] for point in node_coordinates.values())
            tip_deflection = _max_abs_component_on_axis(
                displacements, node_coordinates, component=1, axis=0, target=end
            )
            center_deflection = _abs_component_near_bbox_center(
                displacements, node_coordinates, component=2
            )
            axial_displacement = _max_abs_component_on_axis(
                displacements, node_coordinates, component=0, axis=0, target=end
            )
        result.update(
            tip_deflection_mm=tip_deflection if tip_deflection is not None else max_u2,
            center_deflection_mm=center_deflection if center_deflection is not None else max_u3,
            axial_displacement_mm=axial_displacement if axial_displacement is not None else max_u1,
        )
    stresses = fields.get("stress", {}).get("values", {})
    if stresses:
        result["max_stress_mpa"] = max(abs(value[0]) for value in stresses.values())
        result["stress_node_count"] = len(stresses)


def _dat_number(text: str) -> float:
    value = float(text.upper().replace("D", "E"))
    if not isfinite(value):
        raise ValueError("非有限数")
    return value


def _dat_point_values(rows: Iterator[str], width: int) -> dict[str, float | list[float]]:
    values: dict[str, float | list[float]] = {}
    for row in rows:
        parts = row.split()
        if not parts and not values:
            continue
        if not parts:
            break
        if len(parts) != width + 2:
            raise ValueError("积分点记录的分量数量不符")
        element, point = map(int, parts[:2])
        key = f"{element}@ip{point}"
        if element < 1 or point < 1 or key in values:
            raise ValueError(f"积分点标签无效或重复：{key}")
        items = [_dat_number(part) for part in parts[2:]]
        values[key] = items[0] if width == 1 else items
    if not values:
        raise ValueError("积分点块没有数值")
    return values


def _dat_fields(path: Path) -> dict[tuple[int, int], dict[str, tuple[float, dict[str, Any]]]]:
    """按 DAT 分析步、增量与累计时间读取 EALL 总内能和原生积分点记录。"""

    step = increment = 0
    fields: dict[tuple[int, int], dict[str, tuple[float, dict[str, Any]]]] = {}
    with path.open(encoding="utf-8", errors="ignore") as rows:
        for row in rows:
            if step_match := _DAT_STEP.fullmatch(row):
                step, increment = int(step_match[1]), 0
                continue
            if increment_match := _DAT_INCREMENT.fullmatch(row):
                increment = int(increment_match[1])
                continue
            energy = _DAT_ENERGY.fullmatch(row)
            points = _DAT_POINT.fullmatch(row)
            if not energy and not points:
                continue
            key = (step, increment)
            frame = fields.setdefault(key, {})
            try:
                if energy:
                    name = "energy"
                    time = _dat_number(energy[1])
                    actual = next((item.strip() for item in rows if item.strip()), "")
                    payload: dict[str, Any] = {
                        "location": "global",
                        "unit": "N*mm",
                        "source": "DAT ELSE EALL TOTALS=ONLY",
                        "values": {"internal_energy": _dat_number(actual)},
                    }
                else:
                    assert points is not None
                    name, unit, expected = _DAT_POINT_FIELDS[points[1].lower()]
                    components = tuple(
                        part.strip().lower() for part in points["components"].split(",")
                    )
                    if components != expected:
                        raise ValueError(f"{name} 的分量顺序无效：{components}")
                    time = _dat_number(points["time"])
                    payload = {
                        "location": "integration_point",
                        "unit": unit,
                        "basis": GLOBAL_CARTESIAN,
                        "source": f"DAT {points[1].lower()} EALL",
                        "values": _dat_point_values(rows, len(components)),
                        **({"components": list(components)} if len(components) > 1 else {}),
                        **({"shear_convention": "tensor"} if name == "strain_ip" else {}),
                    }
                if min(key) < 1 or time < 0.0 or name in frame:
                    raise ValueError(f"{name} 的帧标识无效或重复")
            except ValueError as exc:
                raise SolverError(f"CalculiX DAT 分析步 {step} 增量 {increment}：{exc}。") from exc
            frame[name] = (time, payload)
    return fields


def _attach_dat_fields(parsed: dict[str, Any], path: Path) -> None:
    history = parsed.get("field_history")
    if not isinstance(history, list) or not history:
        return
    fields = _dat_fields(path)
    for frame in history:
        key = (frame["step_index"], frame["frame_index"])
        frd_time = frame.get("total_time")
        for name, (time, field) in fields.pop(key, {}).items():
            if (frd_time is None and name != "energy") or (
                frd_time is not None
                and not isclose(time, frd_time, rel_tol=1.0e-6, abs_tol=1.0e-12)
            ):
                raise SolverError(
                    f"CalculiX FRD 和 DAT 分析步 {key[0]} 增量 {key[1]} 的时间无法对应：{name}。"
                )
            frame[name] = field
    if fields:
        raise SolverError(f"CalculiX DAT 存在无法对应 FRD 的分析步和增量：{sorted(fields)}。")
    parsed["fields"] = _frame_fields(history[-1])


def _frame_fields(frame: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in frame.items() if key not in _FRAME_METADATA}


def _steps_from_history(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """保持 FRD 原生增量编号，不用列表下标替代帧标识。"""

    grouped: dict[int, list[dict[str, Any]]] = {}
    for frame in history:
        grouped.setdefault(frame["step_index"], []).append(frame)
    steps: list[dict[str, Any]] = []
    for step_index, frames in sorted(grouped.items()):
        steps.append(
            {
                "name": f"step-{step_index}",
                "frame": frames[-1]["frame_index"],
                "fields": _frame_fields(frames[-1]),
                "frames": [
                    {
                        **{key: value for key, value in frame.items() if key in _FRAME_METADATA},
                        "fields": _frame_fields(frame),
                    }
                    for frame in frames
                ],
                "history": {},
            }
        )
    return steps


def read_frd_tetrahedra(
    path: Path, element_type: ElementType
) -> tuple[dict[int, tuple[int, ...]], dict[int, int]]:
    """读取 ASCII FRD 的 3C 单元块，保留求解器写出的节点顺序和材料编号。"""

    kind, arity = {ElementType.C3D4: (3, 4), ElementType.C3D10: (6, 10)}[element_type]
    elements: dict[int, tuple[int, ...]] = {}
    materials: dict[int, int] = {}
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if line[:6].strip() == "3C":
                break
        else:
            raise ValueError("FRD 不包含 3C 单元块。")
        for line in stream:
            if line[:3].strip() == "-3":
                return elements, materials
            if line[:3].strip() != "-1" or int(line[13:18]) != kind:
                raise ValueError(f"FRD 单元块包含非 {element_type.value} 记录。")
            label = int(line[3:13])
            connectivity = next(stream, "")
            if (
                label in elements
                or connectivity[:3].strip() != "-2"
                or len(connectivity.rstrip()) != 3 + 10 * arity
            ):
                raise ValueError(f"FRD 单元 {label} 缺少有效且唯一的四面体连接。")
            elements[label] = tuple(
                int(connectivity[i : i + 10]) for i in range(3, 3 + 10 * arity, 10)
            )
            materials[label] = int(line[23:28])
    raise ValueError("FRD 单元块未闭合。")


def _parse_frd_coordinates(lines: list[str]) -> dict[int, tuple[float, float, float]]:
    """解析 FRD 的 `2C` 节点坐标记录，覆盖梁单元展开后的内部节点。"""

    coordinates: dict[int, tuple[float, float, float]] = {}
    active = False
    for line in lines:
        if line.startswith("    2C"):
            active = True
            continue
        if active and line.startswith(" -3"):
            break
        if not active or not line.startswith(" -1"):
            continue
        parsed = _parse_frd_data_line(line[3:])
        if parsed is None or len(parsed[1]) != 4:
            raise SolverError("CalculiX FRD 节点坐标记录无效。")
        node, values = parsed
        if node < 1 or node in coordinates or not all(isfinite(value) for value in values[1:]):
            raise SolverError(f"CalculiX FRD 节点 {node} 重复、标签无效或坐标非有限数。")
        coordinates[node] = (values[1], values[2], values[3])
    return coordinates


def _max_abs_component_on_axis(
    displacements: dict[int, tuple[float, float, float]],
    nodes: dict[int, tuple[float, float, float]],
    *,
    component: int,
    axis: int,
    target: float,
) -> float | None:
    coordinates = [point[axis] for point in nodes.values()]
    span = max(coordinates) - min(coordinates)
    values = [
        abs(displacements[node_id][component])
        for node_id, point in nodes.items()
        if node_id in displacements and _is_close(point[axis], target, span)
    ]
    if not values:
        return None
    return max(values)


def _abs_component_near_bbox_center(
    displacements: dict[int, tuple[float, float, float]],
    nodes: dict[int, tuple[float, float, float]],
    *,
    component: int,
) -> float | None:
    common_nodes = [node_id for node_id in nodes if node_id in displacements]
    if not common_nodes:
        return None
    x_values = [nodes[node_id][0] for node_id in common_nodes]
    y_values = [nodes[node_id][1] for node_id in common_nodes]
    target_x = 0.5 * (min(x_values) + max(x_values))
    target_y = 0.5 * (min(y_values) + max(y_values))
    node_id = min(
        common_nodes,
        key=lambda item: (nodes[item][0] - target_x) ** 2 + (nodes[item][1] - target_y) ** 2,
    )
    return abs(displacements[node_id][component])


def _parse_frd_data_line(text: str) -> tuple[int, list[float]] | None:
    node_text = text[:10].strip()
    data_text = text[10:]
    if node_text.isdigit():
        node = int(node_text)
    else:
        match = re.match(r"\s*(\d+)(?=[+-])", text)
        if not match:
            return None
        node = int(match.group(1))
        data_text = text[match.end() :]
    values = [float(token) for token in _FRD_FLOAT_PATTERN.findall(data_text)]
    return node, [float(node), *values]
