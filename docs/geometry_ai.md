# CAD 导入、区域和网格

MechAgent 支持参数化结构与 CAD 实体两条路径。参数化路径按[能力目录](capabilities.md)定义的尺寸和特征生成梁、壳或实体网格。CAD 实体路径保留导入几何的面、边与零件归属，通过区域绑定连接网格、载荷和约束。

## 导入与检查

`gmsh-occ` 通过 Gmsh OpenCASCADE 读取 STEP、IGES 和 BREP。摘要使用毫米坐标；无单位的形体按毫米解释。`CADArtifact` 记录源文件格式、大小、SHA-256、单位及拓扑摘要。拓扑实体包含包围盒、中心、几何度量和子实体 ID。零件摘要记录体积、边界面及边的归属。拓扑 ID 在同一摘要内复用，不能跨 CAD 版本直接重用。

`GeometryValidation` 记录实体封闭性、包围盒、拓扑层级、零件归属、源文件及区域引用的检查结果。封闭性依据面边使用次数检查；几何测量、制造约束和自相交需要相应的独立检查。`execution_ready=false` 的形体可查看摘要，不能进入直接网格。

启用 `cad.healing` 且文件包含一个三维实体时，导入调用 OpenCASCADE `healShapes()`。多实体文件保留原始零件拓扑，水密性按各三维实体的边界分别检查。几何总面积按唯一 CAD 面求和，包含共享面。摘要与网格使用相同的修复条件；拓扑摘要不一致时停止网格生成。`min_feature_size` 不参与 Gmsh 导入和网格生成。

## 文件静力案例 {#cad-file-case}

`CADCaseInput` 绑定原始 CAD 文件、材料、网格、用户确认的表面和静力载荷序列。文件上限为 8 MiB，拓扑实体最多 4,096 个。单实体接受 STEP（`.step`、`.stp`）、IGES（`.iges`、`.igs`）或 BREP（`.brep`）。多实体只接受通过几何校验且经共享面连通的 BREP，须按[材料分区与共节点连接](#material-partitions)确认。独立面、未连通实体和未通过校验的几何只供检查。Studio 的显示三角片由导入会话按拓扑面生成，体网格在作业执行时生成。

```powershell
python -m mechagent.cli cad inspect model.step
python -m mechagent.cli cad run model.step cad-case.json
```

`cad inspect` 输出 `source`、`geometry`、`validation` 和 `solve_blockers`。使用同一配置预览与执行，从 `geometry.topology_entities` 查找 `dimension=2` 的面，结合面积、中心和方向候选确认区域。`cad-case.json` 使用以下字段：

| 字段 | 含义 |
| --- | --- |
| `kind`、`schema_version`、`case_id` | `cad`、`1`、案例标识。标识以英文字母开头，最多 64 个字符，可包含字母、数字、下划线和连字符。 |
| `source` | 预览返回的 `format`、`sha256` 和 `topology_digest`。 |
| `fixed_faces`、`loaded_faces` | 固定面和受载面各至少一个，最多 256 个。每组面标识唯一，两组互不重叠。固定面约束三个平移自由度。 |
| `material` | 各向同性弹性材料的 `E`（MPa）、`nu`（无量纲）和 `rho`（t/mm³）。多实体的分区材料可引用该项。 |
| `cad_partition` | 多实体必填、单实体省略。`materials` 按实体 ID 赋值，`null` 引用 `material`；`shared_face_ids` 列出确认的全部共享面。 |
| `element_type`、`seed_size` | `C3D4` 或 `C3D10`，全局目标尺寸为正值（mm）。网格规模满足[文件案例输出预算](local_setup.md#static-output-budget)。 |
| `load` | `type=force` 时指定 `magnitude`（N）和全局三分量 `direction`，合力分配到全部受载面；`type=normal_pressure` 时只指定 `magnitude`（MPa），正值指向实体内部。 |
| `load_steps` | 可省略，默认一个满载步，时长为 1。显式序列包含 1–16 个分析步，执行时共用同一网格、材料、固定面和受载面。 |
| `solver` | `calculix` 或 `abaqus`。 |

`load_steps` 的 `sequence` 从 1 连续编号，决定执行顺序。`step_id` 以英文字母开头，最多 64 个字符，可包含字母、数字、点、下划线和连字符；名称不区分大小写，必须唯一。`load_scale` 为非负有限数，0 表示卸载。`duration` 是正的静力伪时间，所有步骤的累计时间必须有限且严格递增。每步使用一个线弹性静力增量和统一的场量输出，材料、约束和载荷类型在步间保持一致。例如，先施加规定载荷，再卸载：

```json
{
  "load_steps": [
    {"step_id": "load", "sequence": 1, "load_scale": 1, "duration": 0.25},
    {"step_id": "unload", "sequence": 2, "load_scale": 0, "duration": 0.5}
  ]
}
```

服务在入队前校验文件摘要、拓扑、外部面和分区，执行端读取归档文件并复核。文件或导入条件变化后须重新确认。CLI 和 `MechAgent.inspect_cad()`、`MechAgent.run_cad_case()` 在本机执行；[Studio CAD 文件](studio_ui.md#studio-cad-file)使用作业队列和对象归档。

## 案例区域

`GeometryAgent` 根据几何摘要创建 `GeometryCandidate`。包围盒的薄度和细长比用于建议几何类型，材料、载荷和约束由用户补全。实体路径从 CAD 重新生成网格；梁、薄板的参数模型使用所选类型的解析参数与网格，不能保留任意 CAD 拓扑。

`SimulationCase.regions` 用 `RegionSpec` 记录名称、类型、来源、置信度和拓扑 ID。显式绑定覆盖同名候选，未声明区域可使用置信度不低于 0.80 的唯一映射。方向候选包含 `x_min`、`x_max`、`y_min`、`y_max`、`z_min` 和 `z_max`；例如 `root` 对应 `x_min`，`end_face` 对应 `x_max`。用户可为同一案例绑定其他命名区域。一组面可作为一个区域，边区域可用于局部尺寸场和节点集合。歧义、缺失或零件归属冲突时停止执行并返回对应区域。

## 实体网格

`gmsh-cad-inp` 核对源文件和拓扑摘要，生成四面体网格。C3D4 使用四个顶点；C3D10 在每条边增加中节点，边界中节点沿 CAD 投影。文件案例通过 `element_type` 选择单元，底层 `SimulationCase` 使用 `model.mesh.element_type`。适配器核对 Gmsh `minSICN` 和二次单元最小雅可比行列式。适配器将每个外部面片绑定到唯一的 CAD 面及所属实体，检查面片节点连接、体单元归属和外表面覆盖。网格 INP 保存 CAD 来源、拓扑及网格内容摘要、外表面与共享面映射、区域引用及 CAD 面积。节点坐标在 CalculiX 与 Abaqus 共用的 INP 中按每项最多 20 字符写入，保留可容纳的有效位。归档只含部分外表面映射时，未映射面片上的节点缺少表面对应依据。`MeshResult.metadata.face_areas` 分别记录 CAD 面积、三角网格面积和面片数量；`MeshProvenance` 保存网格器、尺寸、质量、区域和文件摘要。

材料和连接使用源摘要中的三维实体及共享面 ID；载荷和位移约束绑定外部面。面法向压力、约束和反力规则见[求解器、网格与后处理](solver_mesh.md)。

## 材料分区与共节点连接 {#material-partitions}

`CADCaseInput.cad_partition` 与 `SimulationCase.model.cad_partition` 使用 `CADPartitionSpec`。每个三维实体 ID 对应一项 `MaterialSpec`；`null` 引用案例的主材料。文件案例使用 N-mm-MPa；通用 `SimulationCase` 按声明的单位换算。`shared_face_ids` 必须与源 BREP 的全部双侧共享面一致，并将所有实体连成一个求解域。连接依据相同拓扑 ID 的两侧归属。几何位置重合的独立面不形成连接。

每个单元恰好归属一个实体。网格和求解输入核对分区覆盖、每体连通性及共享面片的两侧邻接；C3D10 还核对共用边的中节点。共享面不能用作外部载荷或位移约束。INP 面映射的 schema v1、v2 分别表示单实体和多实体 C3D4 网格；schema v3 保存 C3D10 网格的六节点面片，可包含多实体分区。

| `connection_semantics` | 含义 |
| --- | --- |
| `single_part` | 单实体网格 |
| `unconnected_parts` | 实体间无共享面，供检查使用 |
| `shared_faces_unbound` | 网格含共享面，案例缺少材料与连接声明 |
| `shared_nodes` | 网格与案例声明的共节点连接一致 |

共节点连接适用于各向同性线弹性静力。接触、独立网格间的绑定及自动装配组合属于独立能力。双后端参考算例见[验证与质量门禁](validation.md)。
