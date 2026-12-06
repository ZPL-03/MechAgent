# 求解器、网格与后处理

本文定义线弹性静力的网格约束、求解输入、结果语义和参考公式。能力解析见 [能力与自然语言解析](capabilities.md)，几何建模和 CAD 网格边界见 [CAD 导入、区域和网格](geometry_ai.md)，求解摘要状态见 [架构与数据契约](architecture.md)。

## 网格生成与质量门禁

自然语言模型按几何尺度给出全局种子尺寸：

- 梁：`seed_size = max(length / 100, 1.0)`。
- 板：`seed_size = max(min(length, width) / 40, 1.0)`。
- 实体块：`seed_size = max(min(length, width, height) / 2, 1.0)`。

### 矩形实体的结构化网格 {#structured-hex-layout}

矩形实体使用 `C3D8` 或 `C3D8R`，长、宽、高对应全局 X、Y、Z。`model.mesh.seed_size` 以案例长度单位给出基准尺寸，各轴默认按 `max(1, round(轴长 / seed_size))` 等分。`model.mesh.section_divisions` 可明确指定 Y、Z 两方向的基准等分数，例如 `{"y": 4, "z": 8}`。两值都须为正整数，不随长度单位换算。该设置保持 X 向分层、材料与端面用途，可与固定端加密同时使用。

预检、网格器和两个求解适配器使用同一划分规则。预检核算节点数与[输出预算](local_setup.md#static-output-budget)，并取各单元短边与长边之比的最小值；低于 `mesher.min_quality` 时拒绝提交。生成网格后再检查质量。实际划分写入 `mesh_metadata`；`input_mesh_sha256` 标识求解使用的 INP 网格。声明了截面划分或加密时，输入网格的坐标或连接与计划不一致即拒绝求解。

#### 截面局部加密

`model.mesh.section_edge_refinement` 定义 Y、Z 两轴每侧平分的基准层数 `y_layers`、`z_layers`。`y_offset`、`z_offset` 指定从各端向内保留多少层不平分，默认均为 0。例如 `{"y_layers": 1, "y_offset": 1}` 保留 Y 向最外各一层，平分其内侧各一层。Y 向由 12 层形成 14 层，Z 向保持基准划分。

各值须为非负整数，至少一个方向加密，未加密的方向不能设偏移。每轴的 `2 × (偏移层数 + 加密层数)` 不得大于基准层数。全部基准断点保留，最小加密层厚须大于相应轴的坐标公差。截面加密可与固定端轴向加密组合。

#### 固定端轴向加密 {#structured-root-refinement}

`model.mesh.root_refinement` 只细化 `X = 0` 固定端附近的 X 向网格。`size` 是加密区的最大层厚，`depth` 是从固定端量起的最小覆盖深度，均使用案例长度单位。`size` 须小于基准 X 向层厚；`depth` 须留出至少一个完整基准层用于过渡。

加密深度向上取到最近的基准断点，覆盖的层反复二等分，直到满足 `size`。相邻的一层容纳过渡，轴向相邻层厚之比不超过 2，其余基准断点保持不变。最薄层须大于端面识别公差 `max(10⁻⁸ mm, 10⁻⁸ × length)`。预检返回实际加密深度、层厚和过渡边界，单位为 mm。逐步位移、平衡及局部反力结果见[矩形实体网格对照](validation.md#verify-structured-mesh-study)。

### CAD 尺寸场、边配对与体网格优化

`MeshSpec.local_size_fields` 可为 CAD 拓扑区域声明局部尺寸场。每项包含 `region`、`size` 和
`distance`：`size` 是区域附近的目标单元尺寸，`distance` 是向全局 `seed_size` 过渡的最大距离，
单位均为 mm。`size` 必须为正数且不大于全局尺寸，`distance` 不得小于 `size`，区域名称在同一
案例中不能重复。案例的单位转换同时缩放这三个长度值。

`gmsh-cad-inp` 仅接受已映射且置信度不低于 0.80 的 CAD 面或边区域。适配器在三维网格生成前
将区域的稳定拓扑 ID 解析为当前 Gmsh 实体，创建 Distance/Threshold 尺寸场，并将多个区域场
按最小尺寸合并。区域缺失、拓扑 ID 不存在、绑定置信度不足、区域含三维实体或拓扑摘要不一致
都会阻断网格生成并返回具体诊断；不会使用包围盒或其他未绑定区域替代。成功结果的
`metadata.local_size_fields` 和 `MeshResult.provenance.local_size_fields` 记录实际绑定的拓扑 ID、
维度、目标尺寸和影响距离；来源摘要还校验区域别名、拓扑 ID、拓扑维度和全局尺寸之间的一致性。
CAD 尺寸场的 C3D4 验收见[厚壁圆筒算例](validation.md#verify-cad-local-refinement)。`calculix-inp` 拒绝 CAD 尺寸场和边配对。

`MeshSpec.translated_curve_pairs` 用于同一 CAD C3D4 静力案例中的平移全等边。每项指定 `reference_topology_id`、`target_topology_id` 和 `translation`；向量从基准边指向目标边，使用案例长度单位。两条边须为同类型的直线段或开圆弧，不共享拓扑端点，同一边只参与一组配对。

网格器在源 CAD 上核对平移关系，将基准边的一阶网格分段复制到目标边。目标边分段以基准边的网格为准。导出前核对全部节点和线段的一一对应，节点坐标平移容差为 10⁻⁶ mm。INP 映射与 `MeshResult.provenance.translated_curve_pairs` 记录两边的拓扑 ID、平移量、节点对和最大坐标偏差。配对只控制网格，两边保留各自的节点编号，不施加周期边界条件。几何不满足配对条件或节点和线段映射不完整时，网格不导出；网格配对与案例声明不一致或节点坐标超差时，求解输入不生成。配置示例见[厚壁圆筒加密与边配对](validation.md#verify-cad-local-refinement)。

`mesher.cad_volume_optimization` 控制 `gmsh-cad-inp` 的 C3D4 体网格优化。`none` 直接评估生成的网格；`netgen` 对体单元执行三次优化迭代，核对 CAD 面片连接、边节点和边界坐标，并在 `metadata.volume_optimization` 记录输入网格的质量和边界核对状态。最终网格的质量写入 `MeshResult.quality`。边界改变、质量记录不完整、单元退化或反转、最小 `minSICN` 低于阈值时，网格不进入求解。

### 网格来源与质量

启用 LLM Agent 时，MeshAgent 先确定网格器，再将案例及网格设置提供给 LLM。候选值限于全局 `seed_size` 和 `element_type`。全局尺寸须为有限数值，介于 `max(0.1 mm, 当前尺寸 / 5)` 和 `当前尺寸 × 5` 之间，并且不小于已声明的局部尺寸。单元类型须与几何和网格器匹配，`gmsh-cad-inp` 支持 C3D4 和 C3D10。局部尺寸、边配对和材料分区沿用案例声明。候选值通过完整模型校验后生效；不符合约束时保留案例参数，原因写入 `mesh_llm_trace.error`。

MeshAgent 要求成功网格结果提供存在的 `mesh_file`，并在结果元数据中记录该文件的 `mesh_sha256`；同时生成版本化 `MeshResult.provenance`，记录案例、几何、网格器、尺寸、单元类型、质量门禁、区域名称、实体 ID、连接语义、共享面 ID 和可用 CAD 摘要。SolverAgent 在启动求解器前重新读取文件并校验摘要，并将该来源对象放入求解摘要。文件缺失、摘要缺失或摘要不一致会阻断求解。`MeshResult.quality` 中的数值必须为有限数值。`MeshConfig.seed_size`、`MeshConfig.min_quality` 和 `SolverResult.wall_time` 在公共模型层拒绝非有限数值。运行配置模型同样拒绝非有限 `llm.temperature`、`mesher.min_quality`、`knowledge.bm25_weight` 和 `knowledge.tfidf_weight`。

配置项 `mesher.min_quality` 只应用于网格结果中的 `min_*` 质量指标；低于阈值的网格结果进入失败状态。`max_*` 等上界指标不使用最小质量阈值判定。工作流在 MeshAgent 阶段记录 `mesh_failed` 并停止该任务的求解。

`calculix-inp` 生成 B31 结构化梁、C3D8 或 C3D8R 规则实体和薄板壳网格。两种实体单元共用规则网格坐标与连接，INP 写入案例声明的单元类型，积分方式由求解器决定。[同网格复现](validation.md#verify-hex-support-reference)给出 C3D8 在两个后端的离散解对照。编译时核对声明与已有网格的类型；不一致时返回求解输入错误。矩形板采用 Gmsh 四边形网格；圆孔、多圆孔和水平长圆槽孔薄板采用 Gmsh OCC 布尔生成区域，并按最小开孔特征设置网格尺度。CAD 实体使用 [直接 CAD 网格](geometry_ai.md)。各路径输出 INP 网格片段，并记录单元类型、节点数和单元数。

Gmsh 网格以单元 `minSICN` 为质量指标，记录最小值和均值。结构化梁记录 `min_jacobian`；结构化实体记录 `min_edge_ratio` 与 `max_aspect_ratio`。`MeshAgent` 在 `metadata.quality_gate` 保存参与判定的最小值、阈值和状态。

## CalculiX 适配器

`CalculiXAdapter` 支持结构线弹性静力：

- 梁：B31 单元，根部 1 至 6 自由度约束；纯全局 Y 向端部集中力或全跨均布线载荷转换为节点力。
- 矩形板：S4 四节点壳路径；四边 `U3` 简支约束；纯全局 Z 向均布压力按单元面积转换为节点力。
- 开孔薄板：Gmsh 圆孔、多圆孔或长圆槽孔壳网格，支持 S3/S4 壳单元读取；外框 `U3` 简支约束，开孔边界保持自由；纯全局 Z 向均布压力按三角形或四边形单元面积转换为节点力。
- 矩形实体块：C3D8 或 C3D8R；根部 `U1/U2/U3` 固定，纯全局 X 向端面压力或端面合力转换为端面节点力。

适配器在 `.inp` 生成前校验 `ModelParams` 的材料类型、几何非线性开关、单元类型、边界条件、载荷区域和载荷方向。不属于上述验证物理子域的输入以 `SolverError` 结束，不生成与请求不一致的求解文件。CalculiX 的 `ccx` 进程调用经作业执行器抽象 `AbstractJobExecutor` 执行：适配器构造 `JobSpec` 并由执行器运行，默认使用同步本地执行器 `LocalCommandExecutor`，可注入远程/HPC/容器执行器在不改求解逻辑的前提下切换执行后端（见 [架构与数据契约](architecture.md)）。`solver.calculix.num_cpus` 通过 `OMP_NUM_THREADS` 传入 CalculiX 子进程；`solver.calculix.timeout` 传入子进程超时控制。默认 `num_cpus=1` 用于小型标准验证和自然语言验收案例的确定性执行；工程任务可在配置中提高该值。标准验证和生产求解共用这两个配置。网格文件和求解输入文件使用 core 层统一的文件名规范化函数，`ModelParams.case_id` 不会作为路径片段写出到工作目录外。

`CalculiXAdapter.run_case()` 按 `LoadStepSpec.sequence` 写入分析步。线弹性静力每步接受一个求解增量，独立施加该步的载荷比例。FRD 与 DAT 按分析步、增量和累计时间归入 `field_history`。对于 C3D4 和 C3D10 网格，FRD 保存位移和节点应力等节点场；DAT 保存 `S`、`E`、`ENER` 和 `COORD` 的积分点记录。提取器核对 FRD 的单元标签和连接、INP 拓扑及 DAT 帧时间。重复记录、非有限数和无法对应的帧使提取失败。`run(ModelParams)` 保持单步执行。

| 原生输出 | 统一字段 | 位置与单位 |
| --- | --- | --- |
| FRD `DISP`、`STRESS`、`TOSTRAIN` | `displacement`、`stress`、`strain` | 节点；mm、MPa、无量纲 |
| FRD `FORC` | `external_force` | 节点；N；包含施加载荷与约束反力 |
| FRD `FORC` 与 INP `*CLOAD` | `reaction_force` | 节点；N；转换范围见[反力平衡校核](#reaction-balance) |
| FRD `ENER` | `strain_energy_density` | 节点；N/mm² |
| DAT `ELSE`，`EALL` 总值 | `energy` | 全模型；N·mm；按累计时间匹配帧 |
| FRD `EVOL` 或由网格重建 | `volume` | 单元；mm³ |

缺少 `EVOL` 时，适配器按输入网格和截面信息重建几何体积：一阶实体使用角节点，C3D10 对二次几何的雅可比行列式积分，梁使用轴向长度和截面积，壳使用面积和厚度。不能重建的单元保持缺项。成功结果保留 `input_sha256` 和 `artifacts`，用于定位相同输入与原生输出。

`attach_case_result_fields()` 按案例步名或步号核对增量编号、帧角色、累计时间和必需字段。初始帧保存该步开始前可读取的字段。缺少约定的中间帧、结束解帧或解帧必需字段时，结果提取失败。

## CAD 实体的载荷与约束

CalculiX 和 Abaqus 使用同一 `CADMeshBoundaryMap` 生成各向同性线弹性 C3D4 或 C3D10 静力输入。分区案例为各实体生成独立的单元集合与 `*SOLID SECTION`，共享面两侧沿用相同节点编号。在导入网格的全局 XYZ 坐标中定义多个外部面载荷和多个零平移约束。每条约束应用到面片的全部节点，仅作用于声明的 `ux`、`uy`、`uz` 分量；同节点同分量合并，未消除六个刚体自由度时停止生成输入。每步沿用相同的约束，按 `load_scale` 设置该步载荷，比例为零表示卸载。

| `LoadSpec.type` | `magnitude` | 方向 |
| --- | --- | --- |
| `pressure` | 均布牵引强度，N/mm² | 按归一化的 `direction`；幅值取绝对值 |
| `force` | 整个区域的合力，N | 按归一化的 `direction`；幅值取绝对值 |
| `normal_pressure` | 有符号的均布压力，N/mm² | 省略 `direction`。正值指向材料，负值沿材料外法线 |

编译器按初始面片的形函数积分节点力。C3D4 的三个顶点各承担面片合力的三分之一。C3D10 使用六节点曲面；定向载荷积分标量面积，法向压力积分有向面积向量。四面体对顶点确定外侧取向，正压力指向材料，方向不随变形更新。`force` 在积分前除以区域离散面积；同节点同分量的贡献累加。

求解输入引用原网格 SHA-256；缺少面片映射、区域不一致或网格校验失败时停止生成输入。只有节点集合的 CAD 网格需从源几何重新生成。多实体求解需要[材料及连接声明](geometry_ai.md)。非零位移约束不在该编译路径内。

## 反力平衡校核 {#reaction-balance}

`equilibrium` 记录载荷合力、支承反力、三个方向的残差及判定阈值。判定取残差的最大绝对分量，满足 0.005 N 绝对阈值或 1% 相对阈值即通过；缺少载荷、约束或反力的对应证据时为 `unverified`。该判定适用于力的合力，不评价力矩或局部应力。

- **CalculiX。** 原生 `FORC` 保存在 `external_force`。平台静力输入将载荷离散成 `*CLOAD`；合力取同一结束解帧对应的节点载荷之和。开孔和槽孔的压力只作用于实际壳网格。梁与壳用 `.12d` 的单元展开关系核对 FRD 节点，按对应节点扣除输入载荷；实体核对原生节点编号和坐标。支承合力只累加 `*BOUNDARY` 指定的平动分量；缺少完整对应关系时不生成派生反力。
- **Abaqus。** 支承反力来自 ODB 的 `RF`。矩形实体以输入网格的最小 X 端面确定支承节点，CAD 实体以网格的面绑定确定约束自由度，两者核对全部所需节点的坐标和反力覆盖。CAD 外力依据离散节点载荷。

离散载荷的相对误差基准 `reference_force_n` 为各轴节点力绝对值之和的最大值，适用于合力近似相消的载荷。支承合力、独立参考解及[同网格逐节点反力](validation.md#verify-nodal-reactions)分别判定。

## Abaqus/Standard 适配器

`AbaqusAdapter` 通过 `core.factory` 注册为 `abaqus`，编译梁、矩形板、参数化实体与直接 CAD 实体的 Abaqus/Standard 线弹性静力输入。每步接受 1 至 100 个固定增量。`increments` 决定步内划分，载荷从上一步末值（首步为零）线性变化至该步的目标值。`output_interval` 是保存场和能量历史的增量间隔，结束解帧总是保存。例如 5 个增量、间隔 2，保存初始帧和第 2、4、5 个解帧。`abaqus python` 从 ODB 读取这些帧，保存步内时间、累计时间、增量号和帧类型。`U`、`RF` 来自节点，`S`、`E` 与 `SENER` 保留积分点标签和原生分量，`EVOL` 对应单元体积。C3D4 和 C3D10 的 `COORD` 提供全局积分点坐标；单元类型和连接从 ODB 读取。`ALLIE`、`ALLSE`、`ALLWK`、`ALLPD` 保留为历史量，其中 `ALLIE` 按步内时间对应到帧，作为全模型 `energy`（N·mm）。找不到唯一历史观测值时，该帧不生成总内能。

适配器检查 launcher、进程返回状态、ODB 文件、锁文件和 ODB 提取脚本结果。`SolverConfig` 或
`solver.abaqus` 配置可提供本地并发槽位和只读许可证探针；探针失败或槽位等待超时会明确返回
失败状态；该任务保持在 Abaqus 适配器路径。Abaqus 许可证、版本和工作目录由本机安装负责；便携 CI 不执行商业工具。`scripts/run_abaqus_smoke.py` 验证独立工具链，适配器真实多步运行证据由平台路径单独记录。
`scripts/run_abaqus_multistep.py` 在同一 `SimulationCase` 上运行两个线性静力步，并在
`manifest.json` 中核对原生步、输出增量、请求字段和每个解帧的位移、峰值应力、内能及反力。复算命令见[固定增量与结果帧](validation.md#verify-abaqus-increments)。

## `.frd` 后处理

`.frd` 解析输出：

- `tip_deflection_mm`
- `center_deflection_mm`
- `axial_displacement_mm`
- `max_displacement_mm`
- `max_abs_u1_mm`
- `max_abs_u2_mm`
- `max_abs_u3_mm`
- `max_stress_mpa`

求解器标量描述最终场。文件作业的[逐步评价](architecture.md#case-evaluation)独立从原生结束帧计算，场量请求不会改变评价来源。矩形实体在输入网格的 X 最大端面读取 `|U1|` 峰值；零载荷步以 0 mm 为参考，使用 10⁻⁹ mm 绝对公差。通用 CAD 实体报告全网格节点位移模长的最大值；没有适用参考解的模型保持未验证。

## 解析参考公式

悬臂梁端部集中力：

```text
delta = P L^3 / (3 E I)
I = b h^3 / 12
```

悬臂梁全跨均布线载荷：

```text
delta = q L^4 / (8 E I)
I = b h^3 / 12
```

四边简支矩形薄板均布压力使用 Navier 双重级数：

```text
D = E h^3 / (12 (1 - nu^2))
w(a/2,b/2) = sum_m sum_n q_mn / [D pi^4 ((m/a)^2 + (n/b)^2)^2]
```

验收计算截断阶数为 151。

矩形实体块端面轴向载荷：

```text
delta = F L / (A E)
A = b h
```

标准验证数值见 [验证与质量门禁](validation.md)。

## 逐步字段与跨后端比较

`requested_fields` 按 `ResultFieldSpec` 的物理量、位置和单位查找原生场，再计算所选分量、位移幅值或应力不变量。同一物理量可以同时声明节点和积分点请求，例如 `quantity="S"` 分别配合 `location="node"` 和 `location="integration_point"`。必需字段缺失、为空或不符合声明时，结果提取失败。`step_results` 与 `mapped_step_fields` 使用同一帧定位规则，以 `step_id` 和增量标识输出逐帧结果；步级字段指向最后一个求解帧。`result_steps` 是 `step_results` 的兼容别名。

`mapped_fields` 把节点或积分点值按单元连接聚合至单元质心，记录单位、来源、映射方式、源值数、目标数、已映射数、覆盖率和完整性。`comparison_fields` 保存可独立检验的工程摘要。映射结果可比较相同物理量，不能替代原生积分点场或证明不同离散方式逐点等价。

`compare_backend_results()` 比较请求场、原始场、映射场或工程摘要。`physical_case_digest` 用于核对物理输入及离散条件。使用独立网格文件时，编译后的物理指纹绑定 `input_mesh_sha256`。CAD 源文件已有内容摘要时，物理指纹使用源摘要和拓扑内容，CAD 副本位置与网格文件位置不参与物理身份。`case_digest` 保存完整案例契约；`mesh_digest` 描述结果中的节点坐标和单元连接。原始节点场按坐标匹配；梁截面完整对应时可比较中心线平均位移。原始单元场按唯一质心坐标配对；无质心坐标时要求相同的网格指纹和单元键。

`element_centroids` 保存各单元节点的平均位置，用于聚合字段定位；曲面单元的该位置与按体积求得的形心可以不同。积分点与共同点的取值使用下列各自的几何契约。

### 原生积分点比较 {#integration-point-fields}

场源 `integration_point_fields` 从 `fields` 选取积分点应力、应变和应变能密度，使用同帧 `coordinates_ip` 对齐。原始场保存求解器的数值、分量标签、单位和来源。CalculiX 分别以 `stress` 和 `stress_ip` 保存节点和积分点应力，应变和应变能密度沿用同一命名规则；Abaqus 的对应字段直接来自 ODB 积分点。

逐点比较要求同一物理案例、网格、分析步、求解增量及全局直角坐标系。两侧输入和输出的单元类型、标签、有序连接须一致，节点和积分点坐标须符合声明的距离容差。C3D4 每单元一个积分点，按质心核对 `@ip1`；C3D10 每单元四个积分点，按二次等参几何核对 `@ip1` 至 `@ip4`。计算坐标只用于校验。CAD C3D10 求解帧缺少原生坐标或所需场覆盖时停止提取；独立比较缺少对应证据时为 `unverified`。

全局张量按 `xx, yy, zz, xy, yz, xz` 对照。Abaqus 工程剪应变除以 2 得到张量剪应变；CalculiX DAT 剪应变使用张量定义。转换用于请求场和比较，DAT 与 ODB 的原始值保留。应力单位为 MPa，应变无量纲，应变能密度单位为 N/mm²。坐标、帧或覆盖证据不足时保留原因；通过配对但数值超过容差时判为 `failed`。该模式不跨网格配对，也不处理壳截面或梁展开场。

`compare_backend_step_fields()` 逐步、逐求解帧校验时间和字段。仅有一侧输出的 `initial` 帧列入 `unmatched_frames`；其他分析步或求解帧缺失使比较失败。重复标识、无效帧类型或显式空帧数组列入 `invalid_records`。只有未提供帧数组时才接受步级最终字段兼容表示。

### 独立网格的共同点比较 {#common-point-displacement}

共同点比较适用于同一 CAD 线弹性小变形静力案例的 C3D4 或 C3D10 网格，两侧可采用不同网格和单元族。`cad_physics_digest` 绑定 CAD 源内容、拓扑、材料及分区、区域、载荷、约束、单位、坐标和分析步，不含网格路径、尺寸控制或单元族。比较要求两侧的物理摘要一致，并各自复核 `cad_sampling_digest`，该摘要绑定已执行网格、单元分区和声明的分析步。只有 `cad_continuum_digest` 的归档按同族契约比较，要求此摘要和单元族一致。

点集 `CommonPointPlan` 的 `points` 记录 `point_id`、`xyz` 和 `part_id`，坐标采用未变形模型的全局 XYZ（mm），`part_id` 为 CAD 三维实体的 `stable_id`。每份网格独立定位，区分域外点、错误分区、材料界面和定位歧义。

- C3D4 由重心坐标判定归属。靠近单元边面时，用求解输入坐标的精确有向体积复核重心权重符号。负权重判为域外；零权重标识边面，非零权重的节点参与位移插值。
- C3D10 求物理坐标到参考四面体的逆映射，用 10⁻¹² 的无量纲重心权重舍入带识别边面。候选单元的逆映射未收敛时，该点归属未确认。
- 节点位移在共享边或面上取值时，匹配单元须有相同的顶点、中节点和面内坐标。单元场只在唯一归属且最小重心权重大于 10⁻¹² 的位置取值。积分点坐标容差用于核对原生输出。

| 场源 | 取值方法 | 记录 |
| --- | --- | --- |
| `sampled_displacement` | 用 C3D4 线性或 C3D10 二次等参形函数插值节点位移。同一分区的共节点面可取连续位移。 | `common_points` 按点记录两侧单元、位移及向量距离。 |
| `sampled_element_fields` | 共同点须位于两侧各自的单元内部；用于重建的积分点须有可校验的原生 `COORD`。 | `element_samples` 按点记录两侧单元、原生积分点坐标、场量、能量权重投影、缺项原因及误差。 |

节点位移用欧氏范数衡量差值。采样应力、应变采用全局对称张量的 Frobenius 范数，每个剪切分量计入对称矩阵中的两个位置；应变能密度用标量绝对差。张量分量顺序和剪应变换算与[原生积分点场](#integration-point-fields)一致。单元场分别指定应力（MPa）、应变（无量纲）和应变能密度（N/mm²）的绝对与相对容差，不合并不同单位的误差。

相对误差为差值范数除以两侧范数的较大值；两侧为零时取零。绝对和相对误差同时超过各自阈值的点使该场判为 `failed`。没有超限且全部点都成功配对时判为 `passed`，覆盖不足时为 `unverified`。报告同时记录各侧单元类型、取值方法及 `coverage_by_field`：按物理量和 CAD 分区统计计划点数、两侧有效值数和已配对数。覆盖率为各侧有效值数除以计划点数。逐帧比较要求声明的每个单增量分析步都有对应的原生求解帧。只比较最终场时，结果须对应声明的末步，且最终场与该步的原生求解帧一致。

C3D4 使用唯一积分点的原生值作为单元常值。C3D10 在参考四面体内用四个原生值仿射重建应力与应变。应变能密度在四个积分点的凸包内使用同一组权重；在凸包外，将权重按欧氏距离投影到非负且和为一的单纯形，再计算加权值。`energy_projection` 保存有效权重及无量纲权重空间距离。原生能量值须全部有限且非负。重建误差以双方指定点的场量计算；凸权重只约束取值范围，不能据此推断单元内能量守恒。比较结论适用于指定点集和求解帧。对照结果见[C3D4 独立网格](validation.md#verify-common-point-displacement)、[C3D10 曲面实体](validation.md#verify-cad-quadratic)和[不同单元族](validation.md#verify-mixed-tetrahedra)。

### 整网格场传递 {#cad-mesh-field-transfer}

`compare_backend_mesh_fields(source, target, ...)` 以一侧网格的场量估计另一侧网格上的值。两侧须属于同一 CAD 线弹性静力案例，使用一致的单位、坐标、材料分区和分析步。每侧可独立采用 C3D4 或 C3D10；使用不同单元族时须提供一致的 CAD 物理指纹。每个声明步须有唯一的单增量求解帧。

| 目标位置 | 源侧取值 | 目标侧取值 |
| --- | --- | --- |
| 全部网格节点 | 用源单元形函数插值位移。材料共节点处须核对两侧分区归属；多个源单元命中时须有一致的节点支撑 | 按原生节点标签取该帧位移 |
| 全部单元积分点 | 仅在对应材料分区内唯一容纳该点的源单元中重建应力、应变和应变能密度。重建方法见[共同点比较](#common-point-displacement) | 按单元标签和积分点号读取同帧原生值，并核对积分点坐标 |

报告按帧、场量和材料分区记录计划点数、两侧有效点数、配对数、误差和未取值原因。共享节点在全局统计中计一次，在所属分区分别计入。节点的均方根误差按点等权计算；积分点采用目标积分规则的权重与雅可比行列式，配对权重之和表示目标网格的离散体积估计，不能作为连续域交集或守恒量。原生积分点越出输入网格定义、网格积分位置无效或帧身份冲突时停止比较；局部域外、界面歧义、坐标不符及缺场分别记录。误差判定沿用共同点规则：存在超限点为 `failed`；无超限且覆盖不足为 `unverified`；全部配对且满足阈值为 `passed`。

`compare_backends.py transfer` 核对归档中的 CAD 源、案例摘要、实际 INP 网格、原生结果和清单，再用求解输入坐标定位。`transfer.json` 汇总结果，`samples.jsonl` 保存每帧的目标坐标、源权重、场量和误差。`source_energy_projection` 按 `source_weights` 的积分点顺序记录能量权重及投影距离。`manifest.json` 绑定复算输入和产物。方向反转后须重新计算。映射结果和原生场分别保存。

`--boundary-distance-mm` 可为严格比较中位于源离散域外的目标节点计算表面位移对应。两份求解网格须提供相关 CAD 面映射。单面节点使用同一 CAD 面上的片；交边和角点使用同时属于各关联面的位置。未绑定的外表面、材料共节点、内部节点及超距或等距但支撑不同的候选均记录原因。C3D4 在面片或边上求最近位置；C3D10 通过子三角形或子线段确定候选参考坐标，再在二次几何上计算候选位置和位移权重，按实际距离选取。二次候选的距离表示两离散位置的差，不是到连续 CAD 曲面的最短距离。

每个候选保留原目标坐标、CAD 面 ID、源采样坐标与权重、距离和位移误差。`boundary_displacement` 按帧汇总源域外节点的配对与超差。该汇总独立于严格覆盖和总判定；积分点仍须在源单元内部取值。命令和实测范围见[整网格场传递验收](validation.md#verify-cad-mesh-transfer)。

`--energy-tolerance ABS_N_MM REL` 按分析帧和 CAD 材料分区检查应变能。每个分区先在源网格上积分原生能量密度，再将同一源场传到目标积分点，用目标单元的体积权重积分。两次积分之差取绝对值，相对差以两者绝对值的较大者为分母，两者均为零时相对差为零。满足任一容差时该分区通过。目标求解器的原生应变能另列，供后端对照。

`partition_energy` 记录各分区的离散体积、计划与有效积分点数和应变能（N·mm）。缺少源值、定位或有效坐标时，对应积分为空，无法计算守恒误差。任一分区超差时整网格判定失败。使用 `--summary-only` 时仍检查全部目标节点与积分点，只保存 `transfer.json` 和 `manifest.json`。实测范围见[分区应变能验证](validation.md#verify-partition-energy)。

### 同一求解器的共同点稳定性 {#cad-sampled-convergence}

`run_cad_mesh_convergence.py sampled` 读取按粗到细排列的 CAD 算例清单，核对归档的源 CAD、求解输入、结果文件和网格摘要。各档使用同一求解器版本和连续模型，提交同族、互不相同且单元数递增的四面体网格，并通过指定的最小 `minSICN`。每对相邻网格使用同一点集、同一容差和对应原生求解帧，逐点计算三种单元场的变化。

至少三档且所有相邻比较均满足容差时，所选点集判为 `passed`。已知超限或输入检查失败为 `failed`；没有失败且有效比较不足时为 `unverified`。报告保留各档输入摘要、网格设置及逐帧点值，用于复算。判定限于该系列和点集，解析解误差、输入载荷、反力平衡及跨后端一致性分别评价。复算命令见[厚壁圆筒加密与边配对](validation.md#verify-cad-local-refinement)。

### 厚壁圆筒的原生应力参考 {#cad-native-stress-reference}

`run_cad_mesh_convergence.py native-stress` 读取同一厚壁圆筒算例按单元数递增排列的归档。各档使用同一后端、工具版本、连续模型和单元族，可改变全局尺寸、局部尺寸场和网格优化设置。命令按算例的 CAD 区域、材料、压力、约束及分析步核对输入，使用实际 INP 复核原生积分点标签和坐标。所有步均取单增量结束解帧。原生应力须为全局笛卡尔六分量，单位为 MPa；坐标为 mm。

外壁无压力、轴向平面应变时，半径 `r` 处的径向与环向应力分别为 `A − B/r²`、`A + B/r²`，轴向应力为 `2νA`。`A = p·rᵢ²/(rₒ² − rᵢ²)`，`B = A·rₒ²`；每步按内压 `p` 计算，再转为全局分量，与该积分点的原生值相减。

报告分别统计全域、内壁带及带外的点数与误差。内壁带按积分点半径与固定外缘比较。等权 RMS 对每点的六个分量等权；体积加权 RMS 用积分规则的参考权重乘以雅可比行列式，报告体积为该规则下的离散估计。体积加权 P95 以每点最大的绝对分量误差排序，取累计体积达到 95% 时的误差。峰值同时记录单元、积分点号、坐标、分量、求解值和解析值。

点标签、坐标、场或分带覆盖不全时，该帧为 `unverified`。无效网格、归档或帧身份使序列失败。完整帧按全域等权 RMS 判定；加权统计和峰值用于分析局部误差。参考通过、相邻网格稳定性及同网格后端一致性分别记录。命令与实测值见[圆筒 C3D4 原生应力](validation.md#verify-cad-native-stress)。

## Abaqus 独立工具检查

独立 CAE 验证使用 100×10×10 mm 实体及 C3D8R 网格，在 1 MPa 轴向拉伸下核对几何体积、端面位移和平均 S11。工具检查与平台适配器使用不同输入路径，分别保存证据。命令、参考误差和跨后端结果见[验证与质量门禁](validation.md)。
