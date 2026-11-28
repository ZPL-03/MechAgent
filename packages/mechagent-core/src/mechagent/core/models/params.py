"""仿真任务结构化参数模型。"""

from __future__ import annotations

import math
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Optional

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from mechagent.core.models.geometry import (
    CAD_TETRAHEDRA,
    STRUCTURED_HEXAHEDRA,
    AnalysisType,
    BCType,
    ElementType,
    GeometryType,
    LoadType,
    MaterialType,
)
from mechagent.core.regions import canonical_region_name

if TYPE_CHECKING:
    from mechagent.core.models.case import SimulationCase


class CompositeSpec(BaseModel):
    """复合材料铺层参数。

    Args:
        layup: 铺层角度列表，单位为度。
        ply_thickness: 单层厚度，单位为 mm。

    Returns:
        CompositeSpec: 经过 Pydantic 校验的复合材料参数。

    Raises:
        pydantic.ValidationError: 当铺层或厚度不满足约束时抛出。

    Example:
        >>> CompositeSpec(layup=[0, 45, -45, 90], ply_thickness=0.125)
        CompositeSpec(layup=[0.0, 45.0, -45.0, 90.0], ply_thickness=0.125)
    """

    model_config = ConfigDict(extra="forbid")

    layup: list[float] = Field(default_factory=list, description="铺层角度，单位为度。")
    ply_thickness: Optional[float] = Field(default=None, gt=0, description="单层厚度，单位为 mm。")

    @model_validator(mode="after")
    def _composite_numbers_must_be_finite(self) -> "CompositeSpec":
        invalid_angles = [
            str(index) for index, angle in enumerate(self.layup) if not math.isfinite(angle)
        ]
        if invalid_angles:
            msg = f"composite.layup 包含非有限角度: {', '.join(invalid_angles)}。"
            raise ValueError(msg)
        if self.ply_thickness is not None and not math.isfinite(self.ply_thickness):
            msg = "composite.ply_thickness 必须是有限数值。"
            raise ValueError(msg)
        return self


class GeometrySpec(BaseModel):
    """几何参数。

    Args:
        type: 结构几何类型。
        dimensions: 几何尺寸字典，长度单位统一为 mm。

    Returns:
        GeometrySpec: 经过校验的几何参数。

    Raises:
        pydantic.ValidationError: 当尺寸字段为空或存在非正值时抛出。

    Example:
        >>> GeometrySpec(type="beam", dimensions={"length": 1000, "width": 20, "height": 40})
        GeometrySpec(type=<GeometryType.BEAM: 'beam'>, dimensions={'length': 1000.0, ...})
    """

    model_config = ConfigDict(extra="forbid")

    type: GeometryType
    dimensions: dict[str, float] = Field(description="几何尺寸，单位为 mm。")

    @field_validator("dimensions")
    @classmethod
    def _dimensions_must_be_positive(cls, value: dict[str, float]) -> dict[str, float]:
        if not value:
            msg = "geometry.dimensions 不能为空。"
            raise ValueError(msg)
        non_finite = [name for name, number in value.items() if not math.isfinite(number)]
        if non_finite:
            msg = f"geometry.dimensions 存在非有限尺寸: {', '.join(non_finite)}。"
            raise ValueError(msg)
        invalid = [name for name, number in value.items() if number <= 0]
        if invalid:
            msg = f"geometry.dimensions 存在非正尺寸: {', '.join(invalid)}。"
            raise ValueError(msg)
        return value


class MaterialSpec(BaseModel):
    """材料参数。

    Args:
        type: 材料类型。
        E: 弹性模量，单位为 MPa。
        nu: 泊松比。
        rho: 密度，单位为 tonne/mm^3。
        composite: 复合材料铺层信息。

    Returns:
        MaterialSpec: 经过校验的材料参数。

    Raises:
        pydantic.ValidationError: 当弹性模量、泊松比或密度不满足约束时抛出。

    Example:
        >>> MaterialSpec(E=210000, nu=0.3, rho=7.85e-9)
        MaterialSpec(type=<MaterialType.ISOTROPIC: 'isotropic'>, E=210000.0, ...)
    """

    model_config = ConfigDict(extra="forbid")

    type: MaterialType = MaterialType.ISOTROPIC
    E: float = Field(gt=0, description="弹性模量，单位为 MPa。")
    nu: float = Field(gt=-1.0, lt=0.5, description="泊松比。")
    rho: float = Field(gt=0, description="密度，单位为 tonne/mm^3。")
    composite: Optional[CompositeSpec] = None

    @model_validator(mode="after")
    def _material_numbers_must_be_finite(self) -> "MaterialSpec":
        invalid = [
            name
            for name, number in (("E", self.E), ("nu", self.nu), ("rho", self.rho))
            if not math.isfinite(number)
        ]
        if invalid:
            msg = f"material 包含非有限数值: {', '.join(invalid)}。"
            raise ValueError(msg)
        return self


_TopologyID = Annotated[str, Field(min_length=1, max_length=128)]


class CADPartitionSpec(BaseModel):
    """按 CAD 实体分配材料，按共享 CAD 面声明共节点连接。"""

    model_config = ConfigDict(extra="forbid")

    materials: dict[_TopologyID, MaterialSpec | None] = Field(min_length=2, max_length=4096)
    shared_face_ids: list[_TopologyID] = Field(min_length=1, max_length=4096)

    @field_validator("shared_face_ids")
    @classmethod
    def _unique_faces(cls, ids: list[str]) -> list[str]:
        if len(set(ids)) != len(ids):
            raise ValueError("CAD 分区共享面 ID 必须唯一。")
        return sorted(ids)

    def materials_by_part(self, default: MaterialSpec) -> dict[str, MaterialSpec]:
        """空值是对模型主材料的显式引用。"""

        return {
            part: default if material is None else material
            for part, material in sorted(self.materials.items())
        }


class LoadSpec(BaseModel):
    """载荷参数。

    Args:
        type: 载荷类型。
        magnitude: 载荷幅值，单位按载荷类型解释。面法向压力为正时指向材料。
        region: 载荷作用区域。
        direction: 全局方向向量。`normal_pressure` 从网格外法线定向，省略方向。

    Returns:
        LoadSpec: 经过校验的载荷参数。

    Raises:
        pydantic.ValidationError: 当载荷幅值或方向不符合所选类型时抛出。

    Example:
        >>> LoadSpec(type="force", magnitude=1000, region="tip", direction=[0, -1, 0])
        LoadSpec(type=<LoadType.FORCE: 'force'>, magnitude=1000.0, ...)
    """

    model_config = ConfigDict(extra="forbid")

    type: LoadType
    magnitude: float
    region: str = Field(min_length=1)
    direction: tuple[float, float, float] = (0.0, 0.0, 0.0)

    @model_validator(mode="after")
    def _load_must_be_effective(self) -> "LoadSpec":
        if not math.isfinite(self.magnitude):
            msg = "loads.magnitude 必须是有限数值。"
            raise ValueError(msg)
        non_finite_direction = [
            str(index)
            for index, component in enumerate(self.direction)
            if not math.isfinite(component)
        ]
        if non_finite_direction:
            msg = f"loads.direction 包含非有限分量: {', '.join(non_finite_direction)}。"
            raise ValueError(msg)
        if abs(self.magnitude) <= 1.0e-12:
            msg = "loads.magnitude 不能为 0。"
            raise ValueError(msg)
        if self.type is LoadType.NORMAL_PRESSURE:
            if any(self.direction):
                raise ValueError("normal_pressure 不接受指定的方向向量。")
            return self
        if all(abs(component) <= 1.0e-12 for component in self.direction):
            msg = "loads.direction 不能是零向量。"
            raise ValueError(msg)
        return self


class BCSpec(BaseModel):
    """边界条件参数。

    Args:
        type: 边界条件类型。
        region: 约束区域。
        dofs: 约束自由度名称。
        values: 对应自由度取值。

    Returns:
        BCSpec: 经过校验的边界条件参数。

    Raises:
        pydantic.ValidationError: 当自由度数量与取值数量不一致时抛出。

    Example:
        >>> BCSpec(type="fixed", region="root", dofs=["ux", "uy"], values=[0, 0])
        BCSpec(type=<BCType.FIXED: 'fixed'>, region='root', ...)
    """

    model_config = ConfigDict(extra="forbid")

    type: BCType
    region: str = Field(min_length=1)
    dofs: list[str] = Field(min_length=1)
    values: list[float] = Field(min_length=1)

    @model_validator(mode="after")
    def _dofs_and_values_must_match(self) -> "BCSpec":
        blank_dofs = [dof for dof in self.dofs if not dof.strip()]
        if blank_dofs:
            msg = "bcs.dofs 不能包含空白自由度。"
            raise ValueError(msg)
        non_finite_values = [
            str(index) for index, value in enumerate(self.values) if not math.isfinite(value)
        ]
        if non_finite_values:
            msg = f"bcs.values 包含非有限数值: {', '.join(non_finite_values)}。"
            raise ValueError(msg)
        if len(self.dofs) != len(self.values):
            msg = "bcs.dofs 与 bcs.values 数量必须一致。"
            raise ValueError(msg)
        return self


class MeshSizeFieldSpec(BaseModel):
    """按 CAD 区域定义的局部网格尺寸场。

    `region` 必须解析为当前 CAD 摘要中的唯一拓扑区域。`size` 是区域附近
    的目标单元尺寸，`distance` 是从该区域过渡到全局尺寸的最大距离；两者
    均使用 mm。该契约只描述尺寸场输入，不保证区域已完成拓扑映射。
    """

    model_config = ConfigDict(extra="forbid")

    region: str = Field(min_length=1, max_length=128)
    size: float = Field(gt=0, description="局部目标单元尺寸，单位为 mm。")
    distance: float = Field(gt=0, description="局部尺寸场影响距离，单位为 mm。")

    @model_validator(mode="after")
    def _size_field_numbers_must_be_valid(self) -> "MeshSizeFieldSpec":
        if not self.region.strip():
            raise ValueError("mesh.local_size_fields.region 不能是空白字符串。")
        if not math.isfinite(self.size) or not math.isfinite(self.distance):
            raise ValueError("mesh.local_size_fields 的尺寸和影响距离必须是有限数值。")
        if self.distance < self.size:
            raise ValueError("mesh.local_size_fields.distance 不能小于 size。")
        return self


class CADCurvePairSpec(BaseModel):
    """目标 CAD 边使用基准边网格的平移副本。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    reference_topology_id: str = Field(min_length=1, max_length=128)
    target_topology_id: str = Field(min_length=1, max_length=128)
    translation: tuple[float, float, float]

    @model_validator(mode="after")
    def _validate_pair(self) -> "CADCurvePairSpec":
        ids = (self.reference_topology_id, self.target_topology_id)
        if any(not item.strip() or item.strip() != item for item in ids) or ids[0] == ids[1]:
            raise ValueError("配对需要两个不同的 CAD 拓扑 ID。")
        if not any(self.translation):
            raise ValueError("配对平移向量不能为零。")
        return self


class StructuredRootRefinement(BaseModel):
    """矩形实体自 X=0 固定端起的轴向加密。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    size: float = Field(gt=0, description="加密区的最大轴向层厚，使用案例长度单位。")
    depth: float = Field(gt=0, description="加密区沿 X 方向的最小覆盖深度，使用案例长度单位。")


class StructuredSectionDivisions(BaseModel):
    """矩形实体在全局 Y、Z 方向的等距基准划分数。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    y: int = Field(gt=0)
    z: int = Field(gt=0)


class StructuredSectionEdgeRefinement(BaseModel):
    """从 Y、Z 轴各端向内选取对称带，平分其中的基准层。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    y_layers: int = Field(default=0, ge=0, description="Y 向每侧二等分的基准层数。")
    z_layers: int = Field(default=0, ge=0, description="Z 向每侧二等分的基准层数。")
    y_offset: int = Field(default=0, ge=0, description="在 Y 向每侧加密区外保留的基准层数。")
    z_offset: int = Field(default=0, ge=0, description="在 Z 向每侧加密区外保留的基准层数。")

    @model_validator(mode="after")
    def _validate_active_axis(self) -> "StructuredSectionEdgeRefinement":
        if not (self.y_layers or self.z_layers):
            raise ValueError("截面加密至少需要一个非零层数。")
        if (self.y_offset and not self.y_layers) or (self.z_offset and not self.z_layers):
            raise ValueError("未加密的方向不能指定偏移层数。")
        return self

    @model_serializer(mode="wrap")
    def _serialize_offsets(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        # 省略零偏移，保证同一布局的案例摘要和幂等序列一致。
        for name in ("y_offset", "z_offset"):
            if data.get(name) == 0:
                data.pop(name)
        return data


STRUCTURED_LAYOUT_FIELDS = ("root_refinement", "section_divisions", "section_edge_refinement")


class MeshSpec(BaseModel):
    """网格参数。

    Args:
        element_type: 单元类型。
        seed_size: 全局网格种子尺寸，单位为 mm。
        local_size_fields: 绑定到 CAD 拓扑区域的局部尺寸场。
        translated_curve_pairs: 共享一维离散的平移全等 CAD 边。
        root_refinement: 矩形实体固定端的轴向加密控制。
        section_divisions: 矩形实体的 Y、Z 基准划分数，省略时由种子尺寸确定。
        section_edge_refinement: 矩形实体 Y、Z 方向每侧的加密层数及偏移。

    Returns:
        MeshSpec: 经过校验的网格参数。

    Raises:
        pydantic.ValidationError: 当网格尺寸非正时抛出。

    Example:
        >>> MeshSpec(element_type="B31", seed_size=10)
        MeshSpec(element_type=<ElementType.B31: 'B31'>, seed_size=10.0, local_size_fields=[],
                 translated_curve_pairs=[], root_refinement=None, section_divisions=None,
                 section_edge_refinement=None)
    """

    model_config = ConfigDict(extra="forbid")

    element_type: ElementType
    seed_size: float = Field(gt=0, description="全局网格种子尺寸，单位为 mm。")
    local_size_fields: list[MeshSizeFieldSpec] = Field(
        default_factory=list,
        max_length=128,
        description="CAD 区域局部尺寸场，尺寸单位为 mm。",
    )

    translated_curve_pairs: list[CADCurvePairSpec] = Field(default_factory=list)
    root_refinement: StructuredRootRefinement | None = None
    section_divisions: StructuredSectionDivisions | None = None
    section_edge_refinement: StructuredSectionEdgeRefinement | None = None

    @property
    def has_structured_layout(self) -> bool:
        return any(getattr(self, name) is not None for name in STRUCTURED_LAYOUT_FIELDS)

    @field_validator("seed_size")
    @classmethod
    def _seed_size_must_be_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            msg = "mesh.seed_size 必须是有限数值。"
            raise ValueError(msg)
        return value

    @model_validator(mode="after")
    def _validate_discretization(self) -> "MeshSpec":
        if self.has_structured_layout:
            if self.element_type not in STRUCTURED_HEXAHEDRA:
                raise ValueError("结构化网格划分需要 C3D8 或 C3D8R 单元。")
            if self.local_size_fields or self.translated_curve_pairs:
                raise ValueError("结构化网格划分不能与 CAD 局部尺寸场或边配对同时使用。")
        names = [canonical_region_name(item.region) for item in self.local_size_fields]
        if len(names) != len(set(names)):
            raise ValueError("mesh.local_size_fields.region 不能重复。")
        oversized = [item.region for item in self.local_size_fields if item.size > self.seed_size]
        if oversized:
            raise ValueError(
                "mesh.local_size_fields.size 不能大于全局 seed_size: "
                + ", ".join(sorted(oversized))
            )
        ids = [
            curve
            for pair in self.translated_curve_pairs
            for curve in (pair.reference_topology_id, pair.target_topology_id)
        ]
        if len(ids) != len(set(ids)):
            raise ValueError("同一 CAD 边只能参与一组平移配对。")
        return self


class AnalysisSpec(BaseModel):
    """分析设置。

    Args:
        type: 分析类型。
        nlgeom: 是否启用几何非线性。

    Returns:
        AnalysisSpec: 经过校验的分析设置。

    Raises:
        pydantic.ValidationError: 当分析类型不在枚举范围内时抛出。

    Example:
        >>> AnalysisSpec(type="static", nlgeom=False)
        AnalysisSpec(type=<AnalysisType.STATIC: 'static'>, nlgeom=False)
    """

    model_config = ConfigDict(extra="forbid")

    type: AnalysisType
    nlgeom: bool = False


class ModelParams(BaseModel):
    """Agent 与工具层共享的仿真任务参数。

    Args:
        geometry: 几何参数。
        material: 材料参数。
        loads: 载荷列表。
        bcs: 边界条件列表。
        mesh: 网格参数。
        analysis: 分析设置。
        case_id: 模型能力或验证案例编号。
        load_case: 载荷工况编号。
        mesh_file: 求解使用的网格文件。
        cad_partition: 多实体 CAD 的材料分区和连接声明。
        metadata: 输入来源和扩展诊断元数据。

    Returns:
        ModelParams: 完整仿真任务参数。

    Raises:
        pydantic.ValidationError: 当任一字段违反 schema 时抛出。

    Example:
        >>> ModelParams(
        ...     geometry={
        ...         "type": "beam",
        ...         "dimensions": {"length": 1000, "width": 20, "height": 40},
        ...     },
        ...     material={"E": 210000, "nu": 0.3, "rho": 7.85e-9},
        ...     loads=[
        ...         {"type": "force", "magnitude": 1000, "region": "tip", "direction": [0, -1, 0]}
        ...     ],
        ...     bcs=[{"type": "fixed", "region": "root", "dofs": ["ux"], "values": [0]}],
        ...     mesh={"element_type": "B31", "seed_size": 10},
        ...     analysis={"type": "static"},
        ... )
        ModelParams(...)
    """

    model_config = ConfigDict(extra="forbid")

    geometry: GeometrySpec
    material: MaterialSpec
    loads: list[LoadSpec] = Field(min_length=1)
    bcs: list[BCSpec] = Field(min_length=1)
    mesh: MeshSpec
    analysis: AnalysisSpec
    case_id: str = ""
    load_case: str = ""
    mesh_file: Optional[Path] = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    cad_partition: CADPartitionSpec | None = None

    @model_validator(mode="after")
    def _validate_mesh_features(self) -> "ModelParams":
        linear_cad = (
            self.geometry.type is GeometryType.SOLID
            and self.mesh.element_type in CAD_TETRAHEDRA
            and self.analysis.type is AnalysisType.STATIC
            and not self.analysis.nlgeom
            and isinstance(self.metadata.get("cad_geometry"), dict)
        )
        if self.cad_partition is not None and not linear_cad:
            raise ValueError("CAD 材料分区需要四面体直接网格及线弹性静力模型。")
        if self.mesh.translated_curve_pairs and not linear_cad:
            raise ValueError("CAD 边配对需要四面体直接网格及线弹性静力模型。")
        if self.mesh.has_structured_layout and (
            self.geometry.type is not GeometryType.SOLID
            or set(self.geometry.dimensions) != {"length", "width", "height"}
            or self.analysis.type is not AnalysisType.STATIC
            or self.analysis.nlgeom
            or "cad_geometry" in self.metadata
        ):
            raise ValueError("结构化网格划分适用于参数化矩形实体的线弹性静力分析。")
        return self

    def to_simulation_case(
        self,
        *,
        raw_request: str | None = None,
        parser: str = "legacy",
        parser_version: str = "",
        provenance_confidence: float | None = None,
    ) -> SimulationCase:
        """显式转换为版本化 `SimulationCase`，保持旧调用方兼容。"""

        from mechagent.core.models.case import SimulationCase

        return SimulationCase.from_model_params(
            self,
            raw_request=raw_request,
            parser=parser,
            parser_version=parser_version,
            provenance_confidence=provenance_confidence,
        )
