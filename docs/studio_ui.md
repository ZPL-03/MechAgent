# Studio 使用指南

Studio 是本地工程工作台，用于提交请求、检查网格与结果、追踪 Agent 阶段和导出报告。界面状态来自 Python 编排与公开摘要。

![英文浅色工作台](assets/studio-light-en.png)

## 启动与请求

激活项目虚拟环境后执行：

```powershell
python -m mechagent.cli studio --open-browser
python -m mechagent.cli demo
python -m mechagent.cli demo --example SC-27
```

默认监听 `127.0.0.1:8765`。`demo` 使用示例库中的 `SC-27`，提交长圆槽孔薄板请求；启用 LLM 使用 `--llm-agents`，运行前配置检查见[本地开发配置](local_setup.md)。

### 连接与项目 {#studio-session}

单用户回环部署可直接打开工作台。服务启用 `studio.auth_required` 时，在「连接 Studio」输入管理员分配的 API key；内网地址须通过 HTTPS 访问。配置只有一个项目时直接打开。其他情况下先选择项目；具有跨组织权限的管理员同时指定组织。顶栏显示当前组织和项目。

- 查看者可预检、打开有权访问的作业及下载归档；运行者还可提交、取消和重试。管理员的管理权限见[部署与数据安全](MechAgent-threat-model.md)。
- 点击顶栏的项目名称切换项目或断开连接。切换后，当前草稿和视图关闭，服务器作业继续运行。密钥仅在页面内存中使用；刷新页面或服务拒绝密钥后需要重新连接。
- 认证工作台从服务器作业读取历史。请求、结果和跟踪标识不写入浏览器存储或链接。语言和主题设置可保留。

![Studio 连接页面](assets/studio-access.png)

### 自然语言

在左侧输入结构尺寸、材料、约束区域、载荷大小和方向。预检列出能力、几何和输入诊断。按提示补齐缺项、修正单位或明确有冲突的输入。启用「LLM 辅助」后，报告可附带工程审阅；原始请求仍须满足[执行条件](capabilities.md)。

### 案例文件 {#structured-case}

下载[四步轴向实体案例](assets/axial-solid-multistep.json)，在「输入类型」选择「案例 JSON」，并选择 JSON 文件和求解器。文件可以是 `SimulationCase`，也可以是 `{"case": {...}, "solver": "calculix"}`；后者可指定 `calculix` 或 `abaqus`。示例使用 5 mm 的 `C3D8R` 网格。将 `model.mesh.element_type` 设为 `C3D8` 可选择该单元。工作台预检显示单元类型、预计网格规模和结果帧数、分析步及载荷比例；求解器安装和许可证由执行时检查。

在 `model.mesh` 中设置 `section_divisions` 指定截面基准划分，设置 `section_edge_refinement` 选择两侧需要平分的基准层，设置 `root_refinement` 细化固定端附近的轴向网格。预检显示实际划分、靠外保留的层数、最小层厚、固定端覆盖深度及最小边长比。边长比低于服务阈值时不能提交。参数含义和示例见[矩形实体的结构化网格](solver_mesh.md#structured-hex-layout)。

![矩形实体的网格预检](assets/studio-mesh-layout.png)

入口适用于[参数化矩形实体](capabilities.md#structured-static)，不接收本机 CAD 或网格路径。作业标识用于查询、重试和恢复；提交的案例正文保存在服务端产物 `submitted-case.json`，不保存到浏览器本地存储或分享链接。

从仓库根目录也可以使用相同文件在本机预检和执行：

```powershell
python -m mechagent.cli case inspect docs/assets/axial-solid-multistep.json
python -m mechagent.cli case run docs/assets/axial-solid-multistep.json
```

`case inspect` 输出 JSON。输入无效时返回 `case_input_invalid`、字段诊断和非零退出码。CLI 预检和执行均可通过 `--config` 选择[输出预算](local_setup.md#static-output-budget)所用的配置文件；Studio 使用服务配置和持久队列。

![从恢复库读取的 C3D8 矩形实体再加载步：位移云图、端面位移和反力评价](assets/studio-structured-c3d8.png)

### CAD 文件 {#studio-cad-file}

1. 在「输入类型」选择「CAD 文件」，选择 STEP、IGES 或 BREP。读取摘要中的实体数、面数、体积和执行限制。
2. 对共享拓扑的多实体 BREP，在「实体材料」逐项指定材料。各实体可使用独立参数，也可引用实体 1 的材料。在「共节点连接」核对共享面及两侧实体，再确认连接。
3. 点选曲面，或在「外部面」选择「定位面」，再指定该面的用途为「固定」或「受载」。清单显示面 ID、面积、中心和适用的方向提示；多实体案例也显示面所属实体。没有曲面预览或 WebGL 时可直接使用清单。
4. 在「静力案例」填写全局网格尺寸、载荷和求解器；单实体材料也在此填写。若需加载、卸载或再加载，在「载荷序列」填写各步比例和时长。比例 0 表示卸载，时长用于静力伪时间。未填写序列时执行一个满载步。更换文件会清空面、材料和连接的确认及载荷序列。输入约束见[文件静力案例](geometry_ai.md#cad-file-case)。

![共节点 BREP 的实体材料、共享面和外部载荷面](assets/studio-cad-partition.png)

![STEP 圆筒的 CAD 曲面和受载端面](assets/studio-cad-surface.png)

![共节点 BREP 的四步载荷序列](assets/studio-cad-load-sequence.png)

提交后，在视口的「分析帧」选择分析步和增量；「积分点数据」显示所选帧的求解器原生值。「查看作业结果」可从曲面预览返回当前作业，历史页可重新打开已归档作业。原始 CAD 文件和 `submitted-case.json` 可从「产物」下载。

![从 STEP 导入的贯穿孔零件位移场](assets/studio-cad-result.png)

截图为 CalculiX 的节点位移场。通用 CAD 作业未提供参考解时显示「未验证」；[单实体与分区试件验收](validation.md#verify-studio-cad)分别核对解析位移、固定端反力及归档结果。

## 界面布局

顶栏提供项目、环境诊断、语言和主题控件。紧凑进度条展示输入、预检、执行与结果。左栏包含请求、案例、历史与模型摘要；中间显示视口和报告；右栏显示验收以及流程、Agent、产物、JSON 标签。小屏按区域纵向排列。

中英文切换只调整操作文案、控件名称和已知摘要标签。请求、报告、工具返回的诊断与工程标识保留原文。主题默认深色，可切换浅色或跟随系统，语言和主题分别在浏览器本地保存。

## 视口与证据 {#studio-results}

从服务器作业打开结果后，视口读取求解输入网格。在「结果」中使用「分析帧」选择分析步和增量。选项展示求解器提供的步名、初始帧与累计分析时间；在线弹性静力中，时间用于分析步和输出调度。CAD 的 Abaqus 作业可逐步设置固定增量数和输出间隔，结构化作业从案例 JSON 读取相同字段。默认选中最后一个解帧。历史作业中已内嵌的单个场景可直接打开。

![Abaqus 矩形实体加载步的第 2 增量：节点位移场与帧评价状态](assets/studio-abaqus-increment.png)

![异材 BREP 多步作业的再加载位移场及评价](assets/studio-cad-step-evaluation.png)

- **网格。** 实体显示有限元网格外表面，共享内面不参与绘制。C3D10 的六节点外面使用角点和中边节点划分为四个平面片。
- **节点场。** CalculiX 显示 FRD 节点位移和节点应力；梁轴线与板中面场由对应截面节点归并。Abaqus 显示 ODB 节点位移。
- **积分点。** 有积分点数据时，在选定分析帧下展开「积分点数据」，选择场量并按样本标识筛选。表格读取原生分量、单位、坐标和剪切约定；坐标须来自同一帧中的同一标识。默认显示六位有效数字，可切换到完整精度。该表与节点云图分别呈现。没有积分点索引的作业可从「产物」下载现有场量文件。
- **图例。** 图例显示所选场量的来源、单位和当帧范围，均匀场显示单值。同一任务的各帧共用变形倍率；没有位移时使用原始位置。字段须覆盖网格节点；没有可显示场量的帧保留网格并显示诊断。
- **视角。** 支持旋转、缩放、平移与等轴、俯视、前视、右视预设。切换帧、场量、语言或主题保留视角。交互视口需要 WebGL2；报告和作业产物可独立读取。
- **评价。** 案例状态汇总各分析步。选择结束解帧时，检查器显示该步的计算值、参考解与反力平衡。初始帧和中间解帧只显示结果场，不带入其他帧的校核数值；仅有末步摘要的档案在末帧显示该摘要。完整判定见工程报告及[摘要字段](architecture.md#case-evaluation)。

## 作业与恢复

提交后，工作台展示排队、启动、运行和取消中的状态。取消按钮向服务器登记取消请求，服务器终止已核验身份的执行进程后确认终态。取消不撤销已写入的文件；部分输入、输出和错误证据保留在作业目录。

「历史 → 服务器作业」按项目列出作业，每页 10 项。可从列表或用完整作业标识打开当前项目内的作业。作业标识可在终态作业的「产物」标签复制。有写权限时可重试终态作业。连接中断时可重新连接或停止跟踪；停止跟踪不停止服务器计算。默认单用户工作台还可在同一浏览器恢复正在跟踪的作业。清空本地历史不删除服务器记录。

服务重启后继续查询已有作业。独立 worker 在 API 正常停止后继续执行；进程失联、心跳超时或无法确认身份时保留中断状态，不自动重新求解。worker 已退出且仍由当前调度器持有进程句柄时，作业响应还包含退出码；服务重启后接管的历史 worker 没有该句柄时退出码为空。重试使用当前配置，生成新的标识、目录和关联记录。数据库、运行目录和配置路径须保持可访问。

## 导出与复现

报告可复制或下载为 Markdown，摘要可导出 JSON。交互视口可导出所选帧的 PNG；有静态图形时可导出 SVG。终态作业的「产物」列出归档路径和大小，下载使用当前连接权限。自然语言请求可生成 CLI 命令。默认单用户工作台的分享链接包含请求文本、LLM 辅助开关和视图模式。

## 后端 API

Studio 后端位于 `packages/mechagent/src/mechagent/ui/server.py`。

稳定客户端使用 `/api/v1` 前缀。身份查询 `/api/v1/session` 及 `/api/v1/cases/`、`/api/v1/cad/` 下的专用接口仅在 v1 提供。其余路由保留去掉 `/v1` 的兼容路径。兼容响应包含 `Deprecation: true`、`Sunset: 2027-06-30` 和后继接口链接。

| 接口 | 输入与输出职责 |
| --- | --- |
| `GET /api/v1/health` | 服务、配置与静态资源状态；认证启用时需要凭据 |
| `GET /api/v1/session` | 当前主体、组织、角色和配置项目；提供 `project_id` 时校验作用域并返回 `scope.can_submit`。跨组织管理员选择项目须同时指定 `organization` |
| `GET /api/v1/diagnostics` | 脱敏环境检查；`llm=true` 触发远端连接检查 |
| `GET /api/v1/capabilities` | 已注册能力与工具绑定 |
| `GET /api/v1/examples` | 自然语言案例目录 |
| `POST /api/v1/inspect` | 请求与 `use_llm_agents`；任务、缺项和可执行状态 |
| `POST /api/v1/jobs` | 提交自然语言作业，返回作业标识；跨组织管理员须指定 `organization` |
| `POST /api/v1/cases/inspect` | 校验结构化案例，返回预计网格和输出预算、规范化分析步及输入摘要 |
| `POST /api/v1/cases/jobs` | 提交通过预检的结构化案例，返回 HTTP 202 和作业标识 |
| `POST /api/v1/cad/inspect` | 读取 CAD 字节，返回几何、拓扑、源摘要及限制；可请求曲面三角片，需要预检权限 |
| `POST /api/v1/cad/jobs` | 提交经确认的 CAD 案例及同一份源文件；需要提交权限，成功返回 HTTP 202 |
| `GET /api/v1/jobs/{job_id}` | 作业状态、事件与终态结果；可提供 `organization` 和 `project_id` 限定范围 |
| `GET /api/v1/jobs` | 持久化列表，`limit` 为 1–100、默认 50；使用响应中的 `pagination.next_cursor` 请求下一页；`offset` 为兼容旧客户端保留，不能与 `cursor` 同时使用；不携带完整结果；跨组织管理员可用 `organization` 过滤 |
| `GET /api/v1/audit` | admin 读取当前组织和项目的主体操作审计事件，`limit` 为 1–1000；使用响应中的 `pagination.next_cursor` 请求下一页 |
| `GET /api/v1/metrics` | 受组织和项目权限约束的脱敏作业、结果、证据和 worker 资源指标；admin 不带 `project_id` 时读取相应组织范围 |
| `GET /api/v1/identities` | admin 读取当前组织的主体摘要；跨组织管理员读取全部组织；不返回 API key |
| `POST /api/v1/identities` | admin 创建主体并返回一次性明文 API key；数据库只保存 SHA-256 摘要 |
| `PATCH /api/v1/identities/{subject}` | admin 更新组织范围、角色、项目范围、启用状态和过期时间 |
| `POST /api/v1/identities/{subject}/rotate` | admin 轮换 key 并返回一次性明文 API key |
| `DELETE /api/v1/identities/{subject}` | admin 停用主体并立即拒绝其 key |
| `POST /api/v1/jobs/{job_id}/cancel` | 登记取消；终态请求保持终态 |
| `POST /api/v1/jobs/{job_id}/retry` | 仅允许终态作业，返回新作业及 `parent_job_id` |
| `GET /api/v1/jobs/{job_id}/evidence` | 终态作业的清单与文件完整性校验 |
| `GET /api/v1/jobs/{job_id}/artifacts` | 终态作业对象索引，返回安全相对路径、大小、媒体类型和 SHA-256 |
| `GET /api/v1/jobs/{job_id}/artifacts/{artifact_path}` | 按作业权限下载归档对象；对象相对路径可包含子目录。服务端校验本地副本，必要时从对象存储恢复；响应包含 `X-MechAgent-Artifact-SHA256` 和 ETag |
| `POST /api/v1/run` | 使用同一持久队列等待终态，返回报告、摘要与可视化；长任务建议使用异步作业接口 |

矩形实体接口接收 `case`、`solver`，作业返回 `input_kind="case"`；自然语言作业返回 `input_kind="text"`。CAD 预检接收 `format`（`step`、`iges`、`brep`）和 `content_base64`，提交接收 `case`（`CADCaseInput`）和同一文件的 `content_base64`，作业返回 `input_kind="cad"`。这些接口可指定 `project_id` 和 `organization`。案例与 CAD 专用接口仅提供 `/api/v1` 路径。

CAD 接口使用 `application/json`。请求超过限制返回 413，非 JSON 媒体类型返回 415，非法文件、摘要不符或无效选面返回 422，导入超时或进程不可用返回 503。预览不创建作业或对象。`include_surface: true` 在响应中附加 `surface` 和 `surface_diagnostic`，省略参数时只返回拓扑摘要。`surface` 的版本为 1，`vertices` 为全局毫米坐标，`faces` 将拓扑面 ID 映射为零起始顶点索引三元组。预览最多返回 256 个面、40,000 个顶点、80,000 个三角片；超限或离散失败时返回空曲面和诊断。提交后源文件作为 `inputs/source.<format>` 纳入作业归档。

主体的 `expires_at` 使用带时区的 ISO 8601 时间。创建主体或明确设置过期时间时，该时间必须晚于服务当前时间；认证查询会拒绝已过期主体。更新主体时省略 `expires_at` 保留原值，显式传入 `null` 表示永不过期。

### 网格与分析帧对象 {#result-archive}

`GET /api/v1/jobs/{job_id}` 的 `result.visualizations[]` 可以携带 `archive`。版本 `schema_version=1` 指定以下读取顺序：

1. 用 `mesh_artifact` 下载任务的静态网格，包含按标签升序排列的节点及单元连接。`mesh_sha256` 是网格对象的 SHA-256。
2. 从 `frames` 选择帧。`id` 区分同一任务内的帧；`step`、`step_name`、`increment`、`role` 和 `total_time` 保存求解身份。只提供最终场的适配器使用 `role=final`，不填步号或增量。
3. 用该帧的 `artifact` 下载帧对象。对象包含 `id`、`mesh_sha256`、显示倍率、变形后范围及 `fields`；数值数组和可选 `displacements` 按网格节点顺序排列。`field_keys` 是帧中可显示场量的索引。`artifact=null` 表示该帧没有可显示的场量。

文件经作业对象下载接口读取，使用相同的组织和项目权限。服务端校验对象摘要。`summary.tasks[].solver_result.field_artifact` 指向归档的求解场与映射结果；适配器原生产物可从作业对象清单下载。服务器作业可重新读取网格和帧对象。

分析帧索引的可选 `native_fields` 含归档 `artifact`、UTF-8 字节 `offset`、`length` 和积分点 `field_keys`。Studio 从同一个场量归档用 `Range` 请求当前原生帧，校验 `206`、`Content-Range` 和帧身份。读取超过 32 MiB 的帧请下载完整场量文件。索引不改变原始场量文件或节点帧对象。

### Python SDK 和 HTTP 客户端

本机 SDK 通过 `StructuredCaseInput.from_json_file()` 读取案例，`MechAgent.inspect_case()` 预检，`MechAgent.run_case()` 直接执行。需要权限检查、队列和归档时，使用 `StudioClient.inspect_case()` 和 `StudioClient.create_case_job()`；CAD 文件使用 `StudioClient.inspect_cad()` 和 `StudioClient.create_cad_job()`。

`mechagent.StudioClient` 是 `/api/v1` 的同步客户端。构造时传入带版本前缀的绝对 `base_url`；
客户端拒绝带 query 或 fragment 的地址，并将 `api_key` 作为 `Authorization: Bearer` 请求头发送。
`health()`、`diagnostics()`、`capabilities()`、`examples()`、`inspect()`、`create_job()`、`run()`、
作业查询与操作、`metrics()`、对象索引与主体目录方法分别对应上表接口，返回值保留服务端 JSON 结构。
`download_artifact()` 返回经过服务端摘要校验的对象字节；对象路径只能是作业清单中的安全相对路径。

`create_job()`、`create_case_job()`、`create_cad_job()`、`run()` 和 `retry_job()` 在未传入 `idempotency_key` 时生成随机键；传入的键按原值发送，
长度必须为 1–128 个非空白字符。客户端不自动重试，调用方需要在重试可安全执行时复用幂等键。
`list_jobs()` 支持 `cursor` 或兼容的 `offset`，两者不能同时使用；`list_audit()` 使用稳定游标。
后续页面通过响应中的 `pagination.next_cursor` 读取，游标为空表示没有后续页面。

HTTP 非 2xx 响应抛出 `StudioClientError`，字段 `status_code`、`code`、`detail` 和 `request_url`
分别表示 HTTP 状态、机器可读错误码、服务端诊断和请求地址。无法建立 HTTP 请求时，错误码为
`transport_error`、状态码为 `0`，服务端没有可用的 `request_url`。客户端不打印 API key，也不会把
服务端错误转换为成功结果。

```python
from mechagent import StudioClient, StudioClientError

try:
    with StudioClient("http://127.0.0.1:8765/api/v1", api_key="<api-key>") as studio:
        page = studio.list_jobs(project_id="default", limit=50)
        while page["pagination"]["next_cursor"]:
            page = studio.list_jobs(cursor=page["pagination"]["next_cursor"])
except StudioClientError as exc:
    print(exc.code, exc.status_code, exc.detail)
```

`POST /api/v1/jobs`、`POST /api/v1/cases/jobs`、`POST /api/v1/cad/jobs`、`POST /api/v1/run` 和重试接口接受 `Idempotency-Key` 请求头（1–128 字符）。同一作用域下，键、输入、配置路径和重试来源一致时返回同一作业；同键对应不同输入时返回 409。键在数据库保留期间有效。队列满返回 429，调度未启动或已停止返回 503，作业不存在返回 404。事件最多保留最近 256 项。完整结果通过单作业查询取得；读取所需的对象缺失或摘要不符返回 409，远端对象访问或传输失败返回 503。旧 `/api` 入口遵循相同语义。

作业和审计列表使用稳定游标分页。作业游标绑定最后一条记录的 `created_at` 与 `job_id`，审计游标绑定递减的 `sequence`；游标只在相同项目、组织和主体可见范围内继续有效。后续写入记录不会改变已经读取页面的边界，服务端每页响应包含 `pagination.limit`、`pagination.has_more` 和 `pagination.next_cursor`。游标格式错误、与筛选条件冲突或同时提交 `offset` 与 `cursor` 返回 400。旧客户端可以继续使用作业列表的 `offset`，但新集成应使用游标。

作业列表按组织和项目筛选。非管理员只列出自己提交的作业；按标识读取作业及其归档时，服务端校验该作业所属组织和项目。部署约束见[部署与数据安全](MechAgent-threat-model.md)，视觉与交互规则见[设计系统](design_system.md)。
