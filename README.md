# MechAgent

MechAgent 是开源 CAE/FEA 多智能体编排框架。通过本地 Studio、CLI 或 Python SDK 提交自然语言请求、案例 JSON 或 CAD 文件，生成网格、求解结果、校核数据和工程报告。

框架通过能力注册、工具注册和 Pydantic 数据契约连接工程任务与外部工具。求解器和网格器属于可替换后端，专用求解格式和编译逻辑由适配器管理。内置执行能力为结构线弹性静力。Gmsh 生成网格；自然语言工况使用 CalculiX，结构化矩形实体和符合条件的 CAD 案例可选择 CalculiX 或 Abaqus/Standard。

## Studio

Studio 采用工程工作台布局：左侧输入与工况库，中间几何、网格和结果视口，右侧验收与执行证据，下方工程报告。界面支持中英文、深色、浅色与跟随系统主题。语言切换保留工程请求、报告和工具诊断的来源语言。

![槽孔薄板的求解输入网格外表面](docs/assets/studio-geometry.png)

![槽孔薄板的位移云图、反力校核与工程报告](docs/assets/studio-workbench.png)

## 安装与启动

需要 Python 3.10 及以上版本。以下命令在已激活的虚拟环境运行。

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e packages/mechagent-core
python -m pip install -e "packages/mechagent[dev,docs]"
```

将 `.env.example` 复制为本地 `.env`，按需设置 `CALCULIX_CCX`。LLM 通过 `URL`、`API_KEY`、`MODEL_NAME` 配置，默认不参与执行；确定性解析可用时，无须 LLM 凭证。

```powershell
python -m mechagent.cli doctor
python -m mechagent.cli studio --open-browser
python -m mechagent.cli demo
python -m mechagent.cli examples
python -m mechagent.cli inspect "求解长1000mm、截面20mmx40mm、材料钢的悬臂梁，一端固支，端部向下1000N集中力的静力响应" --json
python -m mechagent.cli run "求解长1000mm、截面20mmx40mm、材料钢的悬臂梁，一端固支，端部向下1000N集中力的静力响应"
```

Studio 默认地址为 `http://127.0.0.1:8765`。`--llm-agents` 启用候选建议和工程审阅；执行参数仍由确定性契约校验。安装、配置优先级和故障排查见[本地开发配置](docs/local_setup.md)。

在「输入类型」选择[案例 JSON](docs/studio_ui.md#structured-case)可执行矩形实体多步静力；选择 [CAD 文件](docs/studio_ui.md#studio-cad-file)可为单实体或共节点 BREP 分区确认外部面并提交多步静力作业。

Studio 的稳定 API 路径为 `/api/v1`，旧 `/api` 路径保留兼容响应。服务默认监听回环地址，支持 API key、主体角色与项目范围。部署配置和数据保护见[部署与数据安全](docs/MechAgent-threat-model.md)。

## 支持范围

- 结构线弹性静力覆盖悬臂梁、四边简支矩形薄板、参数化开孔薄板和矩形实体块。支持的材料、载荷与边界条件见[能力与自然语言解析](docs/capabilities.md)。
- STEP、IGES 和 BREP 可用于几何分析。CalculiX 和 Abaqus/Standard 在直接 CAD 实体网格上执行区域合力、定向牵引和面法向压力。单元类型与已有算例见 [验证与质量门禁](docs/validation.md)。保留共享面的 BREP 可通过显式材料分区执行共节点实体静力。见 [CAD 导入、区域和网格](docs/geometry_ai.md)。
- 线弹性静力支持多个分析步。CalculiX 每步一个增量；Abaqus/Standard 每步支持 1 至 100 个固定增量，按指定间隔及末增量输出。字段位置及映射范围见[求解器、网格与后处理](docs/solver_mesh.md)。
- Studio 使用 SQLite 队列和独立 worker，支持取消、幂等、并发限制和重试。终态结果写入内容寻址对象存储；本地与 S3 配置分别验收。见[架构与数据契约](docs/architecture.md)。

求解成功、参考解、反力平衡、网格收敛和跨后端对照分别判定。文件作业保留每个结束解帧的校核结果，案例评价汇总各步判定。

## 验证与贡献

[验证与质量门禁](docs/validation.md)提供便携检查、真实算例、部署演练和发布校验。贡献流程见[贡献指南](CONTRIBUTING.md)，其他专题见[文档目录](docs/index.md)。

## 代码与文档

| 位置 | 职责 |
| --- | --- |
| `packages/mechagent-core` | 数据模型、材料目录、CAD、网格、求解、执行器、后处理与验证参考 |
| `packages/mechagent` | SDK、CLI、Studio 服务、编排、LLM 与知识层 |
| `apps/mechagent-studio` | React/TypeScript 工作台与 Three.js 视口 |
| `knowledge/sources` | 可随仓库发布的公开知识源 |
| `scripts` / `tests` | 环境检查、验证、构建、清理与自动化测试；脚本职责见[脚本职责目录](docs/script_catalog.md) |
| [架构](docs/architecture.md) | 模块依赖、注册 API、数据与状态契约 |
| [开发计划](docs/development_plan.md) | 能力成熟度、工具接入、依赖顺序和发布条件 |
| [验证与质量门禁](docs/validation.md) | 工程验收范围、验证命令和结果 |
| [CAD 导入、区域和网格](docs/geometry_ai.md) | 几何校验、案例区域和实体面片映射 |

项目采用 Apache License 2.0。外部求解器与 CAD 软件的安装和许可由其各自条款管理。
