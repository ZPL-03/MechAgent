# 架构与数据契约

本文描述 MechAgent 的项目定位、分层架构、包结构、核心 Schema 与求解器契约。Agent 编排与通信见 [编排与 Agent 通信](orchestration.md)，能力与解析见 [能力与自然语言解析](capabilities.md)，几何建模边界见 [CAD 导入、区域和网格](geometry_ai.md)，求解与网格见 [求解器、网格与后处理](solver_mesh.md)。

## 依赖与扩展边界

`mechagent` 依赖 `mechagent-core`；core 不依赖编排。`knowledge` 保持独立知识层职责，不反向引用 `orchestrator`。平台围绕能力注册、工具注册和结构化状态组织任务；各工具的专用格式由适配器封装。模型与输入范围见[能力说明](capabilities.md)。

## 包结构

```text
packages/
  mechagent-core/
    src/mechagent/core/
      models/          # Pydantic v2 仿真参数 schema
      adapters/        # CalculiX、Gmsh 网格与 Gmsh CAD 适配器
      cad.py           # AbstractCADKernel 与 CAD 几何摘要/候选模型
      executor.py      # AbstractJobExecutor 与本地作业执行器
      materials.py     # 内置材料目录
      solver.py        # AbstractSolver 模板方法
      mesher.py        # AbstractMesher
      postproc.py      # PostProcessor
      validation.py    # 解析参考公式和标准验证执行函数
  mechagent/
    src/mechagent/
      cli/             # Typer CLI
      llm/             # OpenAI 兼容 Chat Completions 调用与健康检查
      knowledge/       # JSONL 混合检索与文档标准化
      orchestrator/    # LangGraph DAG、顺序工作流和 Agent 节点
      runtime/         # SQLite 队列、调度、独立 worker 与进程隔离
      evidence.py      # 运行清单、原子写入与文件完整性验证
      ui/              # FastAPI Studio 服务和构建后的静态资源
apps/
  mechagent-studio/    # React/TypeScript Studio 前端源码
config/                # 全局运行配置
scripts/               # 环境检查、标准验证、知识库构建、清理脚本
tests/                 # 单元测试、独立自然语言案例、精度验证测试
```

前端目录结构与模块边界见 [前端架构](frontend_architecture.md)。

## 分层架构

```text
自然语言请求 -> Planner -> Designer ─┐
结构化案例   -> 案例预检 ─────────────┴─> MeshAgent -> SolverAgent -> PostProcAgent -> AnalystAgent -> ReporterAgent

SDK / CLI 直接执行；Studio 通过 API 和 worker 执行。
编排使用 mechagent-core 和 knowledge；外部工具经适配器调用。
```

编排层通过能力注册项和工厂函数创建求解器和网格器。core 工厂提供 `register_solver()`、`unregister_solver()`、`register_mesher()`、`unregister_mesher()`、`create_solver()`、`create_mesher()`，默认注册 CalculiX 与 Abaqus 求解器、`calculix-inp` 参数化网格器和 `gmsh-cad-inp` CAD 实体网格器。配置默认网格器仍为 `calculix-inp`；`gmsh-cad-inp` 仅用于具备受控 CAD 源摘要的三维实体。`SimulationCapability.solver_name` 与 `SimulationCapability.mesher_name` 可绑定能力默认工具；未声明时使用配置中的 `solver.default` 与 `mesher.default`。配置默认工具和能力默认工具均按工厂注册名称校验；能力默认工具在注册时规范化为工厂注册名。`knowledge` 不反向引用 `orchestrator`。Agent 间结构化数据使用 Pydantic v2 模型。

后处理使用 `PostProcessor`，材料使用内置目录；二者没有独立工厂注册 API。求解器、网格器、CAD 内核和执行器采用注册/工厂/配置模式。除求解器（`AbstractSolver`）与网格器（`AbstractMesher`）外，core 提供 CAD 内核抽象 `AbstractCADKernel`（`load -> repair -> summarize` 模板，产出 `CADGeometrySummary` 与 `CADImportResult`）和作业执行器抽象 `AbstractJobExecutor`（`submit / status / result / cancel` 契约与 `run` 模板，内置同步 `LocalCommandExecutor` 默认后端）。对应工厂为 `register_cad_kernel()`/`create_cad_kernel()` 与 `register_executor()`/`create_executor()`，配置项为 `cad.default` 与 `executor.default`（默认 `local`）。

CAD 内核、`GeometryAgent` 和直接网格适配器分别负责导入检查、案例补全及区域离散。`SimulationCase.regions` 在案例投影中写入 `metadata.case_regions`；`gmsh-cad-inp` 将拓扑与实际面片绑定在网格 INP 内。两个静力适配器及工程评价共享同一面映射。`MeshProvenance` 和求解输入摘要分别记录网格与执行产物的来源。数据对象与输入边界见 [CAD 导入、区域和网格](geometry_ai.md)。

## 核心 Schema

`ModelParams` 是仿真参数单点模型：

- `geometry`：几何类型和尺寸，长度单位为 mm；尺寸必须为有限正数。
- `material`：`E`、`nu`、`rho`，单位为 MPa、无量纲、tonne/mm^3；各向同性材料 `nu` 的稳定范围为 `(-1, 0.5)`，材料数值必须为有限数值。
- `loads`：载荷类型、大小、作用区域和方向，载荷幅值和方向向量必须为有限数值，且必须非零。
- `bcs`：边界类型、区域、自由度和值；约束值必须为有限数值。
- `mesh`：单元类型、全局网格种子尺寸和可选的 CAD 局部尺寸场；`mesh.seed_size` 必须为有限正数。
  `local_size_fields` 的区域名称不能重复，局部 `size` 不得大于全局尺寸，`distance` 不得小于
  `size`，三个长度值均使用 mm。当前只有带受控 CAD 拓扑摘要的 `gmsh-cad-inp` 执行该契约；
  内置参数化 `calculix-inp` 在收到局部尺寸场时明确失败。
- `cad_partition`：可选的 CAD 实体材料与共享面声明，随案例单位换算并参与物理案例摘要。
- `analysis`：分析类型和几何非线性开关。
- `case_id`：模型能力或标准验证案例编号，例如 `STATIC-BEAM`、`STATIC-PLATE`、`STATIC-PERFORATED-PLATE`、`STATIC-SOLID`。
- `load_case`：载荷工况编号，例如 `cantilever_tip_force`、`cantilever_uniform_line_load`、`simply_supported_pressure`、`perforated_plate_pressure`、`fixed_solid_axial_pressure`。
- `mesh.root_refinement`：结构化实体固定端的加密控制；尺寸和深度随案例长度单位换算。预检和网格器共用 `core.structured_hex` 的划分。空值不改变案例摘要和作业幂等序列。
- `mesh_file`：供求解器读取的 `.inp` 网格路径。`MeshAgent` 写入 `mesh_metadata.mesh_sha256`，`SolverAgent` 求解前校验文件摘要。适配器还检查各步共用网格、材料及边界定义，归档编译使用的 `input_mesh_sha256`。
- `metadata`：输入来源和扩展诊断信息，不作为求解控制字段。

跨 API、编排和工具边界使用 `SimulationCase` 作为版本化封装。其 `model` 使用 `ModelParams`，几何、材料、载荷和边界只在 `model` 定义。外层还包含：

- `schema_version`：当前案例契约版本为 `1`；未知未来版本拒绝校验。
- `units`：显式的输入单位系统；当前支持长度 `mm`/`cm`/`m`/`in`、力 `N`/`kN`/`lbf`、应力 `MPa`/`kPa`/`Pa`/`GPa`/`psi`、密度 `tonne/mm^3`/`kg/m^3`/`g/cm^3` 和温度 `C`。`SimulationCase.to_model_params()` 将已声明的几何、材料、载荷、边界位移、网格和坐标转换为 N-mm-MPa-tonne/mm³ 基线；未声明的量不会按字段名推断单位。
- `coordinate_system`：右手坐标系名称、原点和轴名称。
- `regions`：载荷和边界区域的命名、区域类型、当前几何摘要内可追踪的标识及来源。
- `request`：原始用户请求、解析器名称和解析版本。
- `provenance`：几何、材料、载荷、边界、网格和分析设置的来源与置信度。
- `load_steps`：按 `sequence` 排序的分析步、载荷工况继承关系、载荷比例、增量和输出字段引用。
- `result_fields`：结果量、位置、分量或不变量、单位和是否必需的后处理请求。显式单位是
  后端结果的契约要求；结果选择器会逐步校验位置和单位，冲突或缺失的必需场量直接失败，
  不用请求单位覆盖后端实际单位。每个选定字段保留 `source` 和 `derivation`。
- `solver_control`：可选迭代、容差和时间步字段；具体后端未声明支持时不得自行解释。

旧 `ModelParams` 案例在读取时会补齐一个默认分析步和主位移结果请求。`to_model_params()`
会把分析步和结果字段写入兼容模型的公开 `metadata`；旧入口只表达单个、未缩放且与
`ModelParams.analysis` 一致的分析步。CalculiX 与 Abaqus/Standard 适配器通过
`AbstractSolver.run_case()` 按案例顺序生成多个线性静力步，并保留逐步场量；不一致分析设置
仍在执行前报错，避免静默丢失契约字段。结果字段请求描述后处理目标，具体字段是否由某个
求解器提供仍由能力注册项和适配器契约决定。

Studio、SDK 和 CLI 的文件作业使用同一案例契约。网格器读取附带区域绑定的 `ModelParams`；采用案例接口的求解器读取包含执行网格的 `SimulationCase`，按步编译载荷和结果请求。结果层根据案例验证输出增量和累计伪时间；CalculiX 返回每步的结束解帧，Abaqus/Standard 另保存初始帧及声明间隔对应的解帧。统一结果层按 `load_steps.sequence` 排列 `step_results`。结果评价器从执行案例读取各步载荷，从原生结束解帧读取位移和反力。

`SimulationCase.execution_readiness()` 检查六类必需字段来源及全部载荷/边界区域来源的
`confidence`。默认执行门槛为 `0.80`；缺失置信度或低于门槛的案例可以被读取和迁移，
但 `ensure_execution_ready()` 会拒绝其进入网格和求解。`ModelParams.to_simulation_case()`
只有在调用方显式传入 `provenance_confidence` 时才写入置信度。Designer 将通过契约校验
的模型投影到案例，写入任务意图的置信度。LLM 候选不参与该投影。
`TaskItem.execution_confidence` 将案例的执行置信度传递给后续节点及失败记录。

Designer 生成 `ModelParams` 后调用 `mechagent.core.rules.ensure_parameter_ranges()`，并调用当前 `SimulationCapability.execution_validator` 声明的能力执行契约。内置结构静力能力绑定 `mechagent.core.rules.ensure_static_execution_contract()`；该契约约束结构静力执行路径的分析类型、材料类型、几何必需尺寸、几何-单元组合、边界条件、载荷区域和载荷方向。参数范围以 `mechagent.core.rules` 作为运行时单点来源；执行契约由能力注册项显式绑定。网格尺寸范围按参与网格划分的代表长度判断：梁使用长度，`PLATE`、`SHELL` 和 `STIFFENED_PANEL` 使用面内长宽，其他实体使用三维尺寸最小值；枚举存在不等于对应网格器和求解器已经发布。

### 求解与评价状态 {#case-evaluation}

`SolverRunSummary` 记录执行状态与工程评价。末步字段供只读取一个结果值的接口使用。

| 字段 | 含义 |
| --- | --- |
| `success` | 求解与结果提取是否完成 |
| `quantity`、`unit`、`predicted`、`reference` | 主结果的物理量、单位、计算值和参考值 |
| `relative_error`、`tolerance` | 相对误差与容差，以比例表示 |
| `absolute_error`、`absolute_tolerance` | 绝对误差与容差，单位与主结果一致。采用绝对容差的判据不填写相对误差字段 |
| `verification_step` | 顶层计算值及参考校核对应的步名；没有步身份时为空 |
| `verification_status`、`passed` | 顶层参考校核的判定；`passed` 仅表示该参考校核通过 |
| `reference_reason` | 缺少计算值或参考判据时的原因 |
| `equilibrium` | 顶层外力、支撑反力与残差，独立于参考校核 |
| `step_evaluations` | 按 `sequence` 排列的结束解帧评价，每条含 `step_id`、`sequence`、`increment`、`total_time`、计算值、参考校核及反力平衡 |
| `case_verification_status` | 任一步参考解或反力平衡超限为 `failed`；无超限但有缺失证据为 `unverified`；全部通过为 `passed` |

`SolverRunSummary.from_mapping()` 接受有限数值和有限数值字符串；非有限值、布尔值或不可解析的文本按缺失处理。评价器未提供 `predicted` 时，可读取与 `quantity` 同名的数值字段。`success` 和 `passed` 接受布尔值、0/1 与标准真假文本；求解失败时，参考校核为 `failed`，`passed` 为假。

工作流 `success` 表示从规划到报告的执行链路无错误且求解阶段成功。初始帧没有工程判定。仅保留末步摘要的档案不推断其他步，`step_evaluations` 为空，`case_verification_status` 为空。求解阶段异常会生成失败状态的 `SolverRunSummary`，保留 `solver`、`model_case_id`、`task_title`、`mesh_file` 和 `mesh_metadata`；错误原因通过同一任务的 `ErrorRecord` 进入报告和 JSON 摘要。

## 求解器契约

`AbstractSolver.run()` 是模板方法，固定执行：

```text
generate_input -> solve -> extract_results
```

子类实现 `generate_input()`、`solve()`、`extract_results()`，`run()` 由基类统一提供。这一约束由 `__init_subclass__` 强制执行。CalculiX 适配器实现见 [求解器、网格与后处理](solver_mesh.md)。

## 持久执行与证据

Studio 的运行层位于应用包 `runtime/`，与 core 的工具执行器契约分层。自然语言、矩形实体和 CAD 文件提交、同步兼容入口及显式重试共用 SQLite 队列。`BEGIN IMMEDIATE` 事务串行化领取、取消和终态提交，并在数据库层限制活动 worker 数量；FastAPI 生命周期仅管理调度线程，每个任务由独立 Python 进程调用 SDK。SDK 和 CLI 直接运行时绕过 Studio 队列。

`/api/v1` 的 HTTP 错误响应统一为 `{ "code": "...", "detail": ... }`。`code` 使用稳定的机器可读值（包括 `authentication_required`、`forbidden`、`not_found`、`conflict`、`validation_error`、`rate_limited`、`storage_quota_exceeded` 和 `service_unavailable`），`detail` 保留当前语言的诊断文本或参数校验明细。旧 `/api` 入口返回相同字段并继续通过弃用响应头声明迁移终点；作业终态中的 `error_code` 仍表示 worker 或存储阶段的领域错误，不与 HTTP 状态码混用。

状态依次为 `queued → starting → running → succeeded/failed`，取消经过 `cancelling → cancelled`；未登记或失联的执行进程为 `interrupted`。取消先于结果提交时，worker 不得覆盖取消状态。进程身份使用 PID 与创建时间核验；Windows worker 先加入带 `KILL_ON_JOB_CLOSE` 的 Job Object，再登记身份和执行工作，隔离失败不开始求解。Windows 下 worker 异常退出会终止其后代。POSIX 使用独立进程组处理主动取消；worker 被外部终止后的孤儿进程回收未验收。调度器持有进程句柄时记录退出码，重启后接管的历史 worker 没有该句柄时退出码为空。

### 数据库、配额和身份

`JobStore` 管理 SQLite schema v11，支持在事务内迁移未标记版本的库和 v1 至 v10。版本超出支持范围时拒绝迁移，也不切换日志模式。多个服务共享本机数据库时须使用相同的调度配置。

`jobs.case_input_json` 保存矩形实体或 CAD 的版本化输入及求解器，只有 `NULL` 表示自然语言作业。无法解析的案例拒绝执行和重试。历史作业的配置摘要保留原记录；没有原始摘要时，worker 拒绝执行，可使用当前配置显式重试以创建关联作业。

`max_storage_bytes` 统计数据库父目录和本地 `artifact_root` 中不跟随符号链接的普通文件。入队前超额返回 HTTP 507；结果写入后超额时，作业以 `storage_quota_exceeded` 结束。空值关闭本机配额。S3 容量和保留策略由对象存储配置管理。服务配置项见[本地开发配置](local_setup.md)。

主体目录只保存 API key 的 SHA-256 摘要。管理员通过 `/api/v1/identities` 设置同组织主体的角色和项目范围，并可停用、轮换或设置过期时间。创建和轮换响应返回一次明文 key。`expires_at` 的非空值为带时区的未来时间；更新省略该字段时保留原值，显式 `null` 表示永不过期。

### 对象与作业证据 {#studio-objects}

Studio 服务与 worker 使用服务启动时确定的数据库、对象存储和结果限额。作业的结果、报告、输入、网格、求解输出和清单按 SHA-256 归档，相同内容复用已校验的对象。归档期间 SQLite 可接受心跳和取消；归档成功后，同一事务登记 `job_artifacts` 引用并提交终态。归档失败保留本地文件和清单，不发布不完整的对象索引；本应成功的作业以 `artifact_archive_failed` 结束。

本地和 S3 对象按摘要读取。S3 读取校验同一个响应的元数据、字节数和 SHA-256，文件下载通过校验后发布本地副本。

一个本地对象目录或 S3 桶前缀由一个作业库管理。回收使用当前版本的作业库和匹配的对象存储，不创建或迁移数据库。回收保留 `jobs.result_hash`、`job_artifacts.digest` 和有效 CAD 上传租约保护的对象。预览读取引用快照；执行时持有 SQLite 写锁，直到完成清单扫描和删除。执行要求至少一条持久引用；数据库版本不匹配、有非终态或未知状态的作业、引用对象缺失、清单扫描失败时均停止。回收核对引用对象是否存在；字节数和摘要由归档读回及备份校验。

只删除早于保留时间阈值、未被引用且符合 SHA-256 分片格式的对象。删除中断时记录失败摘要和已确认删除项。回收期间同一对象范围须暂停独立写入、恢复和外部到期删除。命令、权限和证据见[对象回收](validation.md#artifact-retention)。

Abaqus 适配器的 `solver.abaqus.license_queue_path` 可指向共享 SQLite 许可证队列。队列按启动器标识和
容量登记租约，使用 WAL 事务防止同一资源超额领取，并通过心跳续租与过期回收处理进程异常退出。
该机制覆盖同一可用文件系统上的多个 Python 进程；网络文件系统、FLEXnet 状态、集群调度和跨主机
故障转移须在目标环境验收。

每个 Studio 作业使用数据库同目录下的 `jobs/<job_id>/`，其中 `runs/` 保存 SDK 运行，`results/<任务序号>/` 保存求解场归档、网格与帧对象，`result.json` 保存公开摘要与索引，`manifest.json` 保存清单。原始 `worker.log` 仅作本地故障诊断，不通过 API 公开，也不纳入清单；日志目录仍应按工程数据管理。队列保存请求或结构化输入、配置路径及其源文件哈希，不保存展开后的密钥。CAD 作业将源文件存入对象存储。上传期间 `input_uploads` 保护在途摘要，远端传输不占用数据库写锁；提交事务同时登记作业及源文件引用。worker 读取受摘要保护的源文件并重新校验拓扑和区域，再生成网格。worker 执行前校验配置文件哈希，配置变化导致显式失败；`.env` 与进程环境在 worker 启动时解析，环境变更不在源文件哈希覆盖范围内。

Studio API 的公开序列化层对结果、事件、健康检查、诊断和预检响应统一处理文件路径。`work_dir`、`report_path`、`mesh_file`、`output_files`、ODB/场量路径、配置路径和解释器路径只返回文件名或工作目录内相对路径；绝对路径、UNC 路径和父目录跳转不会进入 API 响应。已持久化的历史结果在读取时再次经过同一规则，内部 worker 仍使用受控绝对路径访问本机文件。请求正文保留用户输入内容，路径策略不改变工程请求的来源文本。

worker 从同一份求解器提取结果生成工程摘要和视口对象。网格由作业目录中的求解输入生成，帧仅包含可对应至网格节点的字段；原生产物、规范场和已计算的映射字段由作业归档保留。公开响应不内嵌密集场和网格，客户端通过[作业对象接口](studio_ui.md#result-archive)按需读取。

SDK 的运行清单包含 schema、Python/操作系统、包版本、脱敏有效配置、请求、公开摘要、产物相对路径、大小与 SHA-256。`mechagent.evidence-provenance.v1` 记录源 Git 提交和脏状态、运行时、包版本、显式配置摘要及工具版本；工具版本无法确定时明确为 `unknown` 或 `unavailable`，包版本与求解器二进制版本分别记录。异常、取消和中断保存已有产物；哈希不跟随目录外的符号链接。清单按临时文件、刷盘和原子替换写入，校验可发现清单列出的文件缺失、内容变化和 provenance 结构错误；作者身份和物理正确性分别由签名与工程验收证据提供。数值复现依赖相同模型、工具和验收容差，文件内容可能存在逐字节差异。

Core 层的 `SolverResult` 同时记录输入文件 SHA-256，以及工作目录内输入和输出文件的相对路径、大小和 SHA-256。适配器结果保留这些记录，路径不包含本机绝对目录；符号链接或工作目录外的求解产物会阻断结果契约。该记录用于定位输入、结果和备份对象之间的对应关系，不代表数值结果或物理模型已经通过工程验收。

### 备份与恢复

冷备份要求停止 Studio 服务和 worker，所有作业处于 `succeeded`、`failed`、`cancelled` 或 `interrupted` 状态，且没有有效的在途 CAD 上传。SQLite backup API 将 WAL 中已提交的数据包含在快照中，源库不执行 checkpoint 或迁移。备份以快照内的版本、状态和对象引用为准。

备份包含 `jobs.sqlite3`、`jobs/` 和 `objects/<摘要前两位>/<摘要剩余部分>`。本地存储和 S3 均按 `jobs.result_hash` 及 `job_artifacts.digest` 提取对象，同一摘要只保存一份。数据库记录的大小和 SHA-256 须与对象相符；本地作业文件存在时，其摘要须与索引一致。已索引文件的本地副本可以缺失，恢复后由对象存储提供内容。

`backup-manifest.json` 记录各文件的 SHA-256 和唯一对象数。提供独立取得的源清单摘要时，系统先核对清单身份，再用这份清单验证源目录和暂存副本。校验拒绝不支持的数据库版本、完整性错误、文件缺失或内容不符，以及符号链接、Windows junction 和因大小写或 Unicode 规范化产生的路径冲突。

备份和恢复在目标同级目录暂存，校验通过且目标不存在时以目录重命名发布。默认恢复将对象放在目标目录内的 `objects/objects/`；指定独立文件系统目录或 S3 时，先写入并校验对象，再发布数据库和作业文件。对象写入和目录发布相互独立，目标存储中已写入的对象按引用与保留策略管理。恢复后的服务可以读取状态、结果和归档文件；求解器内部断点续算尚无统一契约。操作和演练见[备份与恢复](validation.md#studio-recovery)。
