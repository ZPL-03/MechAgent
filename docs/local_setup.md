# 本地开发配置

## Python

MechAgent 支持 Python 3.10 及以上版本。开发和运行建议使用独立虚拟环境。

Windows `venv`：

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
```

Conda：

```powershell
conda create -n AGENT python=3.10 -y
conda activate AGENT
python -m pip install --upgrade pip
```

命令示例默认在已激活的虚拟环境中执行。

## 项目包

```powershell
python -m pip install -e packages/mechagent-core
python -m pip install -e "packages/mechagent[dev,docs]"
```

## Studio 前端

MechAgent Studio 的后端入口由 Python 包提供。Node.js 只用于构建 `apps/mechagent-studio`
下的 React/TypeScript 前端源码。

```powershell
npm --prefix apps/mechagent-studio ci --no-audit --no-fund
npm --prefix apps/mechagent-studio run build
```

构建产物写入 `packages/mechagent/src/mechagent/ui/static`，随 `mechagent` 包一起发布。

## 外部程序

| 程序 | 配置与依赖 |
| --- | --- |
| CalculiX | 脚本和服务使用 `CALCULIX_CCX` 或从 `PATH` 查找 `ccx`。 |
| Gmsh | 使用项目安装的 Python 包 `gmsh`。 |
| Abaqus/Standard | 使用 `ABAQUS_LAUNCHER` 或从 `PATH` 查找 `abaqus`；需可用许可证。 |

程序不在 `PATH` 时，在 `.env` 中填写实际安装的可执行文件或启动器路径。`MechAgent.from_config()` 按以下优先级展开变量：显式进程环境变量、
配置文件同目录 `.env`、当前工作目录 `.env`。`.env` 内容只参与当前配置解析，不写入进程级环境变量。

Abaqus 的 `solver.abaqus.max_concurrent` 定义许可证槽位容量；未配置
`solver.abaqus.license_queue_path` 时只限制同一 Python 进程。配置共享 SQLite 路径后，多个
进程通过事务租约共同遵守容量，租约带心跳和过期回收；不同进程必须使用相同容量，配置漂移会拒绝
执行。`solver.abaqus.license_lease_seconds` 控制异常进程租约的最长保留时间。
`solver.abaqus.license_probe` 可配置只读命令片段，使用 `{launcher}` 引用启动器。探针返回非零
状态时作业失败并保留诊断。共享队列的适用范围是同一可用文件系统上的进程协调；Abaqus/FLEXnet 集群
许可证服务和跨主机高可用调度需要独立部署。

## LLM

`.env.example` 提供公开模板；本机 `.env` 包含：

```text
URL=OpenAI 兼容接口地址
API_KEY=接口密钥
MODEL_NAME=模型名称
CALCULIX_CCX=CalculiX ccx 可执行文件路径
```

本地 LLM 远端连接检查：

```powershell
python -m mechagent.cli config validate --llm
```

该命令依赖 `.env` 中的私密凭证和远端授权状态。开源质量门禁使用本地配置校验：

```powershell
python -m mechagent.cli config validate
```

LLM 辅助默认关闭。CLI 使用 `--llm-agents`，SDK 单次调用使用 `use_llm_agents=True`。请求数据范围见[部署与数据安全](MechAgent-threat-model.md)，结构化参数和执行条件见[能力与自然语言解析](capabilities.md)，真实连接验收见[验证](validation.md)。

## 环境自检

本机运行环境自检：

```powershell
python -m mechagent.cli doctor
python -m mechagent.cli doctor --json
python -m mechagent.cli doctor --llm
```

`doctor` 检查 Python 版本、Python 依赖、配置解析、CalculiX 路径、求解器/网格器/能力注册表、Studio 静态资源、可选前端开发工具和 Git；`--llm` 使用当前 `.env` 或环境变量调用远端 OpenAI 兼容接口做连接检查。

`scripts/check_env.py` 默认检查 Python、依赖和配置解析后的 CalculiX 可执行文件。
`--config` 可指定运行配置文件；`--require-llm` 要求 `.env` 或环境变量中
`URL`、`API_KEY`、`MODEL_NAME` 均已配置。环境摘要同时报告 `CALCULIX_CCX`
工具路径键是否存在。
`--profile portable` 用于公开 CI 和跨机器环境，校验 Python 版本与 Python 依赖，并跳过本机
`.env` 与 CalculiX 可执行文件存在性检查。

## 自然语言仿真

```powershell
$request = '求解长1000mm、截面20mmx40mm、材料钢的悬臂梁，一端固支，端部向下1000N集中力的静力响应'
python -m mechagent.cli inspect $request --json
python -m mechagent.cli run $request
python -m mechagent.cli examples
```

`inspect` 检查识别到的模型、参数和缺项；`run` 生成网格、调用求解器并输出结果。结构化文件和浏览器操作见[Studio 使用指南](studio_ui.md)。`studio --request` 可预填请求，配合 `--auto-run` 在页面打开后提交；`--view` 选择 `geometry`、`mesh` 或 `result`。绑定 `0.0.0.0` 或 `::` 时，本机浏览器入口仍使用 `127.0.0.1`。

## 文件案例输出预算 {#static-output-budget}

`config/mechagent.yaml` 的 `output.static_node_frame_limit` 限制结构化和 CAD 静力文件案例的「节点数 × 预计结果帧数」。默认值为 100,000，可配置为 1 至 160,000 的整数。帧数包含各步按输出间隔生成的解帧和必需的结束帧；Abaqus 每步另计一个初始帧。例如四个单增量 Abaqus 步共计 8 帧，默认预算允许 12,500 个节点。

结构化案例按计划网格精确计数，同时受 100,000 个节点的网格上限约束。超过任一上限时预检拒绝。CAD 提交时用包围盒和种子尺寸估计规模；网格生成后按实际节点数检查，并将「单元数 × 预计结果帧数」限制为 500,000，超限时不启动求解。结构化预检和文件案例运行清单中的 `output_budget` 记录预计帧数及上限；结构化案例同时记录预计节点帧数。磁盘空间由[Studio 运行配置](#studio-runtime-config)中的存储配额单独约束。

## 验证与清理 {#local-cleanup}

质量门禁、真实算例与隔离安装见[验证与质量门禁](validation.md)。

`python scripts/clean_artifacts.py` 清理可重建的开发缓存、Studio 前端依赖和构建产物，跳过含 `pyvenv.cfg` 或 `conda-meta/history` 的 Python 环境。加上 `--dry-run` 可预览同一组选项的删除路径。

| 额外选项 | 清理范围 |
| --- | --- |
| `--include-runs` | 运行证据、Studio 验收归档和求解产物，保留 `mechagent_output/.studio` |
| `--include-studio-runtime` | `mechagent_output/.studio` 中的作业库、作业文件和对象，保留其他运行证据 |

两个选项可以合用。显式清理前，脚本检查作业状态与求解锁。存在未结束或状态未知的作业、无法读取的作业库或求解锁时，清理停止。所有模式均保留 Git 跟踪文件。

## Abaqus 本机检查

安装 Abaqus/CAE 与 Standard 并具备可用许可后执行独立基准：

```powershell
python scripts/run_abaqus_smoke.py --abaqus 'C:/tools/abaqus/abaqus.bat'
```

启动器路径由 `--abaqus` 指定。检查使用 Abaqus 自带 Python 运行几何、网格、求解与 ODB 提取；外层脚本使用项目 Python。平台适配器通过 `solver.default: abaqus` 和 `solver.abaqus.path` 配置，真实多步运行保存 ODB 场量和跨工具比较证据，范围见[工具说明](solver_mesh.md)。

## Studio 运行配置 {#studio-runtime-config}

`config/mechagent.yaml` 的 `studio` 配置适用于单机队列：

| 字段 | 默认值 | 约束与职责 |
| --- | --- | --- |
| `database` | `mechagent_output/.studio/jobs.sqlite3` | 相对 Studio 启动目录解析；父目录保存数据库及作业文件 |
| `artifact_root` | 数据库旁的 `objects` 目录 | 本地对象存储根目录；S3 后端使用桶和前缀 |
| `artifact_backend` | `filesystem` | `filesystem` 或 `s3` |
| `artifact_s3_bucket` | 空 | `s3` 后端必填；桶须存在 |
| `artifact_s3_prefix` | `mechagent` | 对象键前缀；不同部署使用独立的桶或前缀 |
| `artifact_s3_endpoint_url` | 空 | S3 兼容服务 URL；空值使用 boto3 默认端点 |
| `artifact_s3_region` | 空 | 签名区域；空值使用 boto3 区域配置 |
| `max_workers` | 2 | 1–32，同时处于启动、运行或取消中的作业上限 |
| `max_queued` | 32 | 1–10000，等待领取的作业容量 |
| `max_result_bytes` | 104857600 | 单个公开 `result.json` 的字节上限 |
| `max_storage_bytes` | 空 | 本机工作目录文件总字节上限；空值表示不启用 |
| `rate_limit_requests` | 120 | 单个进程、主体和客户端地址在窗口内允许的 API 请求数；空值表示不启用 |
| `rate_limit_window_seconds` | 60 s | 速率限制窗口，1–3600 s |
| `startup_timeout` | 60 s | 至少 5 s，worker 身份登记期限 |
| `heartbeat_timeout` | 30 s | 至少 5 s，worker 每秒发送心跳 |
| `job_timeout` | 7200 s | 至少 10 s，从领取开始计时，包含初始化、求解和证据写入 |
| `auth_required` | false | v1 API 是否要求 Bearer API key；兼容探针 `/api/health` 可匿名读取 |
| `auth_api_key_sha256` | 空 | 64 位小写 SHA-256；不保存明文密钥 |
| `auth_subject` | `local` | 审计主体标识 |
| `auth_organization` | `local` | 配置主体所属组织；`*` 表示跨组织管理员 |
| `auth_roles` | `admin` | `admin`、`runner` 或 `viewer` |
| `auth_projects` | `default` | 主体可访问的项目标识 |

每个 worker 的求解器 CPU 配置仍由工具配置控制；并发数与每个求解器的核数共同决定资源占用。SDK/CLI 直接运行不受 Studio 并发限制。

#### S3 访问权限 {#s3-permissions}

安装 `mechagent[s3]` 后，各进程使用 boto3 标准凭据链。Studio 和 worker 读写同一桶及前缀。备份、恢复和回收可在不同进程中使用各自的身份。对象范围为 `<artifact_s3_prefix>/objects/*`；空前缀对应 `objects/*`。为 `s3:ListBucket` 设置 `s3:prefix` 条件，匹配该范围内的前缀及完整对象键。

| 用途 | 桶权限 | 对象权限 |
| --- | --- | --- |
| Studio 与 worker 归档、目标端恢复 | `s3:ListBucket`（对象范围内） | `s3:GetObject`、`s3:PutObject`、`s3:AbortMultipartUpload` |
| 冷备份、恢复后的归档读取 | 无 | `s3:GetObject` |
| 归档规则检查 | `s3:GetLifecycleConfiguration` | 无 |
| 对象回收预览 | `s3:ListBucket`（对象范围内） | 无 |
| 对象回收执行 | `s3:ListBucket`（对象范围内） | `s3:DeleteObject` |

写入前若读取返回 `AccessDenied`，系统只按待写入的完整对象键查询。列表确认该键所在前缀为空时才继续；列表被拒绝、响应不完整或已有内容时停止写入。读档遇到拒绝访问时直接报错。所有写入均读回校验内容摘要。验收步骤见 [S3 对象存储](validation.md#s3)和[对象回收](validation.md#artifact-retention)。

worker 使用当前 Python 环境重新导入内置能力和工具。父进程中临时调用注册函数的插件不会自动传播到独立 worker；此类插件可使用 SDK，Studio 插件发现与打包入口尚无发布契约。配置文件在提交后变化会阻止该任务执行，显式重试读取当前配置。运行目录、状态语义与备份要求见[架构](architecture.md)。

数据库启动迁移与快照范围见[架构与数据契约](architecture.md)。备份及恢复的操作见[部署验收](validation.md#studio-recovery)。
