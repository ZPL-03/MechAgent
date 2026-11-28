"""将同一 CAD 源文件与用户确认的外部面绑定为确定性线弹性案例。"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    TypeAdapter,
    field_validator,
    model_serializer,
    model_validator,
)

from mechagent.config import CADSettings, MechAgentConfig
from mechagent.core.cad import (
    CADArtifact,
    CADGeometrySummary,
    CADSurfacePreview,
    GeometryValidation,
)
from mechagent.core.cad_mesh import (
    cad_shared_faces,
    resolve_cad_partition_materials,
    topology_face_owners,
    validate_shared_cad_domain,
)
from mechagent.core.factory import registered_meshers, registered_solvers
from mechagent.core.models import (
    AnalysisSpec,
    AnalysisType,
    BCSpec,
    BCType,
    CADPartitionSpec,
    ElementType,
    GeometrySpec,
    GeometryType,
    LoadSpec,
    LoadStepSpec,
    LoadType,
    MaterialSpec,
    MeshSpec,
    ModelParams,
    SimulationCase,
)
from mechagent.core.models.case import (
    REQUIRED_PROVENANCE_FIELDS,
    Provenance,
    RegionSpec,
    topology_set_id,
)
from mechagent.core.models.geometry import MaterialType
from mechagent.core.paths import file_sha256
from mechagent.orchestrator.agents.geometry import GeometryAgent
from mechagent.orchestrator.capabilities import get_capability
from mechagent.orchestrator.models import TaskItem
from mechagent.orchestrator.structured_case import (
    MAX_STATIC_LOAD_STEPS,
    PreparedStructuredCase,
    StaticOutputBudget,
    StructuredCaseInput,
    read_case_json_bytes,
    static_output_frame_count,
    validate_case_id,
    validate_static_load_steps,
)

CADFormat = Literal["step", "iges", "brep"]
_SHA256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_FaceID = Annotated[str, Field(min_length=1, max_length=128)]
_FORMATS: dict[str, CADFormat] = {
    ".step": "step",
    ".stp": "step",
    ".iges": "iges",
    ".igs": "iges",
    ".brep": "brep",
}
MAX_CAD_BYTES = 8 * 1024 * 1024
MAX_CAD_TOPOLOGY_ENTITIES = 4096
CAD_ELEMENT_FRAME_LIMIT = 500_000
CAD_MESHER = "gmsh-cad-inp"


class CADSourceIdentity(BaseModel):
    """面 ID 绑定到源文件内容与当前导入拓扑。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    format: CADFormat
    sha256: _SHA256
    topology_digest: _SHA256

    @property
    def artifact_path(self) -> str:
        return f"inputs/source.{self.format}"


class CADPreview(BaseModel):
    """几何度量、拓扑、区域候选和执行约束。"""

    model_config = ConfigDict(extra="forbid")

    source: CADSourceIdentity
    source_size: int
    geometry: CADGeometrySummary
    validation: GeometryValidation
    solve_blockers: list[str]


class CADSurfaceInspection(CADPreview):
    """请求三维预览时，返回三角片或离散失败诊断。"""

    surface: CADSurfacePreview | None
    surface_diagnostic: str | None


class CADFaceLoad(BaseModel):
    """外部面的总合力（N）或面法向压力（MPa）。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    type: Literal["force", "normal_pressure"]
    magnitude: float
    direction: tuple[float, float, float] = (0.0, 0.0, 0.0)

    @model_validator(mode="after")
    def _validate_load(self) -> CADFaceLoad:
        self.to_model()
        return self

    def to_model(self) -> LoadSpec:
        return LoadSpec(
            type=LoadType(self.type),
            magnitude=self.magnitude,
            direction=self.direction,
            region="loaded",
        )


class CADCaseInput(BaseModel):
    """绑定外部面、可选 BREP 材料分区和线弹性静力载荷序列；使用 N-mm-MPa。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    kind: Literal["cad"] = "cad"
    schema_version: Literal[1] = 1
    case_id: str
    source: CADSourceIdentity
    material: MaterialSpec
    cad_partition: CADPartitionSpec | None = None
    element_type: Literal[ElementType.C3D4, ElementType.C3D10] = ElementType.C3D10
    seed_size: float = Field(gt=0)
    fixed_faces: tuple[_FaceID, ...] = Field(min_length=1, max_length=256)
    loaded_faces: tuple[_FaceID, ...] = Field(min_length=1, max_length=256)
    load: CADFaceLoad
    load_steps: tuple[LoadStepSpec, ...] | None = Field(
        default=None, min_length=1, max_length=MAX_STATIC_LOAD_STEPS
    )
    solver: Literal["calculix", "abaqus"] = "calculix"

    @field_validator("case_id")
    @classmethod
    def _case_id(cls, value: str) -> str:
        return validate_case_id(value)

    @field_validator("fixed_faces", "loaded_faces")
    @classmethod
    def _canonical_faces(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(values)) != len(values):
            raise ValueError("同一区域的 CAD 面 ID 必须唯一。")
        return tuple(sorted(values))

    @field_validator("load_steps")
    @classmethod
    def _canonical_steps(
        cls, values: tuple[LoadStepSpec, ...] | None
    ) -> tuple[LoadStepSpec, ...] | None:
        return tuple(sorted(values, key=lambda step: step.sequence)) if values is not None else None

    @model_validator(mode="after")
    def _case_constraints(self) -> CADCaseInput:
        if self.material.type is not MaterialType.ISOTROPIC or self.material.composite is not None:
            raise ValueError("CAD 静力案例仅支持各向同性材料。")
        if set(self.fixed_faces).intersection(self.loaded_faces):
            raise ValueError("固定和载荷区域不能包含同一个 CAD 面。")
        if self.load_steps is not None:
            validate_static_load_steps(
                self.load_steps,
                solver=self.solver,
                load_case="",
                load_magnitudes=(self.load.magnitude,),
            )
            if any(step.result_fields for step in self.load_steps):
                raise ValueError("CAD 文件作业使用统一的结果输出，不能按步指定 result_fields。")
        return self

    @property
    def step_count(self) -> int:
        return len(self.load_steps) if self.load_steps is not None else 1

    @property
    def output_frame_count(self) -> int:
        return static_output_frame_count(self.load_steps or (LoadStepSpec(),), solver=self.solver)

    def output_budget(self, node_frame_limit: int) -> StaticOutputBudget:
        """从确认的分析步推导节点和单元的归档规模限制。"""
        return StaticOutputBudget(
            self.output_frame_count, node_frame_limit, CAD_ELEMENT_FRAME_LIMIT
        )

    @classmethod
    def from_json_file(cls, path: Path) -> CADCaseInput:
        """读取已确认的 CAD 案例，不从 JSON 接收文件路径。"""

        return cls.model_validate_json(read_case_json_bytes(path))

    @model_serializer(mode="wrap")
    def _serialize_case(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # 省略未声明的扩展字段，旧输入的归档 JSON 和幂等指纹保持一致。
        data: dict[str, Any] = handler(self)
        for key in ("cad_partition", "load_steps"):
            if data.get(key) is None:
                data.pop(key, None)
        return data

    def canonical_json(self) -> str:
        return json.dumps(
            self.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )


STORED_CASE: TypeAdapter[StructuredCaseInput | CADCaseInput] = TypeAdapter(
    StructuredCaseInput | CADCaseInput
)


def cad_format(path: Path) -> CADFormat:
    try:
        return _FORMATS[path.suffix.lower()]
    except KeyError as exc:
        raise ValueError("CAD 文件格式必须为 STEP、IGES 或 BREP。") from exc


def read_cad_source(source: Path) -> bytes:
    """读取有明确格式和大小界限的文件快照。"""

    cad_format(source)
    with source.open("rb") as stream:
        content = stream.read(MAX_CAD_BYTES + 1)
    if not 0 < len(content) <= MAX_CAD_BYTES:
        raise ValueError("CAD 文件必须为 1 字节至 8 MiB。")
    return content


def check_cad_source_bytes(content: bytes, expected: CADSourceIdentity) -> None:
    """检查提交字节是否与用户确认的预览一致。"""

    if not 0 < len(content) <= MAX_CAD_BYTES:
        raise ValueError("CAD 文件必须为 1 字节至 8 MiB。")
    if hashlib.sha256(content).hexdigest() != expected.sha256:
        raise ValueError("CAD 文件 SHA-256 与确认值不一致，请重新预览。")


def inspect_cad_source(
    source: Path, settings: CADSettings, *, include_surface: bool = False
) -> CADPreview:
    """用与直接网格相同的 OCC 导入设置检查源文件。"""

    source_format = cad_format(source)
    size = source.stat().st_size
    if not source.is_file() or not 0 < size <= MAX_CAD_BYTES:
        raise ValueError("CAD 文件必须为 1 字节至 8 MiB。")
    if settings.default not in (None, "gmsh-occ"):
        raise ValueError("CAD 直接网格要求配置 gmsh-occ 内核。")
    analysis = GeometryAgent(MechAgentConfig(cad=settings), source.parent).analyze(
        source, include_surface=include_surface
    )
    summary, validation = analysis.summary, analysis.validation
    if not analysis.success or summary is None or validation is None:
        raise ValueError(analysis.error_message or "CAD 导入未返回几何摘要。")
    if len(summary.topology_entities) > MAX_CAD_TOPOLOGY_ENTITIES:
        raise ValueError(f"CAD 拓扑实体数超过 {MAX_CAD_TOPOLOGY_ENTITIES}。")
    blockers = [*validation.blockers, *validation.warnings]
    if validation.execution_ready:
        try:
            _solid_faces(summary)
        except ValueError as exc:
            blockers.append(str(exc))
    preview = CADPreview(
        source=CADSourceIdentity(
            format=source_format,
            sha256=summary.source_sha256,
            topology_digest=summary.topology_digest,
        ),
        source_size=size,
        geometry=summary,
        validation=validation,
        solve_blockers=blockers,
    )
    if include_surface:
        return CADSurfaceInspection(
            **dict(preview),
            surface=analysis.surface,
            surface_diagnostic=analysis.surface_diagnostic,
        )
    return preview


def _solid_faces(
    summary: CADGeometrySummary,
) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
    """按同次导入的拓扑划分外部面与共享面，不按坐标拼接独立实体。"""

    topology = {entity.stable_id: entity for entity in summary.topology_entities}
    parts = {part.part_id: set(part.face_ids) for part in summary.parts}
    expected = {
        part: set(entity.children) for part, entity in topology.items() if entity.dimension == 3
    }
    if parts != expected or len(parts) != len(summary.parts) or len(parts) != summary.solid_count:
        raise ValueError("CAD 实体与零件摘要的面归属不一致。")
    owners = topology_face_owners(topology)
    if owners.keys() != {key for key, entity in topology.items() if entity.dimension == 2}:
        raise ValueError("文件含有不属于三维实体的独立面。")
    shared = cad_shared_faces(topology)
    if summary.solid_count > 1:
        validate_shared_cad_domain(summary.source_format, set(parts), shared)
    return {face: ids[0] for face, ids in owners.items() if len(ids) == 1}, shared


def check_cad_confirmation(
    submission: CADCaseInput, preview: CADPreview, budget: StaticOutputBudget
) -> dict[str, str]:
    """验证面与分区的确认值，返回外部面到唯一实体的映射。"""

    if submission.source != preview.source:
        raise ValueError("CAD 源文件或拓扑摘要与确认值不一致，请重新预览。")
    if preview.solve_blockers or not preview.validation.execution_ready:
        raise ValueError("CAD 文件不能用于静力求解：" + "；".join(preview.solve_blockers))
    summary = preview.geometry
    exterior, shared = _solid_faces(summary)
    partition = submission.cad_partition
    if summary.solid_count > 1:
        if partition is None:
            raise ValueError("多实体 CAD 案例必须确认共享面和每个实体的材料。")
        resolve_cad_partition_materials(
            partition, submission.material, {part.part_id for part in summary.parts}, shared
        )
    elif partition is not None:
        raise ValueError("单实体 CAD 案例不能包含材料分区声明。")
    for name, selection in (
        ("fixed_faces", submission.fixed_faces),
        ("loaded_faces", submission.loaded_faces),
    ):
        if set(selection).difference(exterior):
            raise ValueError(f"{name} 必须引用当前求解域的外部面 ID。")
    if submission.solver not in registered_solvers() or CAD_MESHER not in registered_meshers():
        raise ValueError("CAD 作业所需的求解器或网格器未注册。")
    # 用包围盒和种子尺寸估计规模；生成网格后核对实际节点和单元数。
    divisions = [
        (upper - lower) / submission.seed_size
        for lower, upper in zip(summary.bbox_min, summary.bbox_max, strict=True)
    ]
    node_limit = budget.max_nodes
    if any(not math.isfinite(count) or count > node_limit for count in divisions) or (
        math.prod(max(1, math.ceil(count)) for count in divisions) > node_limit
    ):
        raise ValueError(
            f"CAD 网格按 {budget.frame_count} 个结果帧估计，"
            f"超过节点帧上限 {budget.node_frame_limit}；请调整网格尺寸或输出间隔。"
        )
    return exterior


def prepare_cad_case(
    submission: CADCaseInput, source_path: Path, config: MechAgentConfig
) -> PreparedStructuredCase:
    """从归档源文件重新获取拓扑；模型路径和元数据仅由执行端生成。"""

    if file_sha256(source_path) != submission.source.sha256:
        raise ValueError("CAD 源文件与确认的 SHA-256 不一致。")
    preview = inspect_cad_source(source_path, config.cad)
    budget = submission.output_budget(config.output.static_node_frame_limit)
    exterior = check_cad_confirmation(submission, preview, budget)
    summary = preview.geometry
    dimensions = {
        key: upper - lower
        for key, lower, upper in zip(
            ("length", "width", "height"), summary.bbox_min, summary.bbox_max, strict=True
        )
    }
    provenance = Provenance(source="user", reference="CADCaseInput", confidence=1.0)
    model = ModelParams(
        case_id=submission.case_id,
        geometry=GeometrySpec(type=GeometryType.SOLID, dimensions=dimensions),
        material=submission.material,
        cad_partition=submission.cad_partition,
        loads=[submission.load.to_model()],
        bcs=[BCSpec(type=BCType.FIXED, region="fixed", dofs=["ux", "uy", "uz"], values=[0, 0, 0])],
        mesh=MeshSpec(element_type=submission.element_type, seed_size=submission.seed_size),
        analysis=AnalysisSpec(type=AnalysisType.STATIC),
        metadata={
            "geometry_source": "cad",
            "cad_geometry": {
                **summary.model_dump(mode="json"),
                "source_path": str(source_path.resolve()),
                "artifact": CADArtifact(
                    source_path=str(source_path.resolve()),
                    source_format=submission.source.format,
                    source_sha256=submission.source.sha256,
                    source_size=preview.source_size,
                    topology_digest=submission.source.topology_digest,
                ).model_dump(mode="json"),
                "geometry_validation": preview.validation.model_dump(mode="json"),
            },
        },
    )
    step_input: dict[str, Any] = (
        {"load_steps": list(submission.load_steps)} if submission.load_steps is not None else {}
    )
    case = SimulationCase(
        case_id=submission.case_id,
        model=model,
        provenance={
            name: Provenance(source="file", reference=submission.source.sha256, confidence=1.0)
            if name == "geometry"
            else provenance
            for name in REQUIRED_PROVENANCE_FIELDS
        },
        regions={
            name: RegionSpec(
                name=name,
                kind="topology",
                topology_ids=list(ids),
                part_ids=sorted({exterior[face] for face in ids}),
                stable_id=ids[0] if len(ids) == 1 else topology_set_id(ids),
                provenance=provenance,
            )
            for name, ids in (
                ("fixed", submission.fixed_faces),
                ("loaded", submission.loaded_faces),
            )
        },
        **step_input,
    )
    case.ensure_execution_ready()
    capability = get_capability("structural_static")
    return PreparedStructuredCase(
        case=case,
        task=TaskItem(
            task_id="TASK_1",
            case_id=capability.task_case_id,
            title=submission.case_id,
            capability_id=capability.capability_id,
            analysis_type=capability.analysis_type,
        ),
        solver=submission.solver,
        mesher=CAD_MESHER,
        node_count=None,
        element_count=None,
        output_budget=budget,
    )
