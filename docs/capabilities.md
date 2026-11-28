# 能力与自然语言解析

本文描述能力注册、自然语言任务解析、LLM 抽取契约与知识库。编排与通信见 [编排与 Agent 通信](orchestration.md)，几何建模边界见 [CAD 导入、区域和网格](geometry_ai.md)，求解与网格见 [求解器、网格与后处理](solver_mesh.md)。

## 自然语言任务解析

Planner 通过能力注册表识别任务类型，不绑定测试案例。结构静力需求生成：

```text
SimulationIntent(capability_id="structural_static")
TaskItem(case_id="STATIC-STRUCTURAL", capability_id="structural_static")
```

`TaskItem.intent` 保存标准化意图与原始请求，`TaskItem.planner_llm_trace` 保存 Planner 识别记录。`TaskItem.case_id` 和 `TaskItem.title` 来自 `SimulationCapability` 声明。`SimulationCapability` 同时声明 Planner 描述、关键词、示例请求、默认网格器、默认求解器、请求分段器、请求匹配器、几何识别函数、缺参诊断函数、`ModelParams` 解析器、能力执行契约、LLM 抽取补充契约、模型编号、模型归一化函数和结果评价器。

扩展能力通过 `register_capability()` 注册。Planner 按注册顺序对候选文本片段调用能力匹配器。结构静力请求可用分号、句号或换行分成独立任务，每段应单独写明工程输入；无法归属的片段保留在原请求中。同一任务包含多种几何且无法拆分时，返回 `ambiguous_request`。本地匹配未命中且启用 LLM 辅助时，LLM 可以在已注册能力中选择候选；几何识别和缺项由该能力的确定性规则给出。

SDK、CLI 和 Studio 的预检与运行使用同一套校验。`complete` 表示没有缺项，`execution_ready` 表示解析、参数范围、能力执行契约和案例置信度均通过。`ready` 要求所有任务可执行。`execution_blockers` 给出各任务的阻止原因，`errors` 记录错误码和缺项。预检不生成网格，也不启动求解。

Designer 使用能力的 `parser` 从原始请求生成 `ModelParams`，再检查 `model_case_ids`、参数范围和 `execution_validator`。启用 LLM 辅助时，Designer 记录结构化候选及其诊断；候选不补写尺寸、材料、约束或载荷，也不提高执行置信度。解析失败时保留原始原因：`missing_required_inputs` 表示缺项，`invalid_required_inputs` 表示无效单位或参数，`ambiguous_request` 表示存在多种解释。Sequential 和 LangGraph 均在网格前停止该任务。已有案例文件按其结构化输入契约提交。

### 单位与别名归一化

文本尺寸和载荷归一为 mm、N、N/mm、MPa；明确写出的单位须完整匹配。紧凑尺寸组可共用一种长度单位，例如 `300×200×5 mm`；全组省略单位时按 mm 解释。组内使用不同单位时须逐项标注。相同字段的重述按换算后的数值核对，冲突时需要明确取值。带孔或槽的板在未给出坐标时使用板中心；指定中心时须同时给出 X、Y，偏心圆孔必须给出坐标。

Designer 在校验 LLM 候选时将已知工程别名归一到 `ModelParams`：例如 `point_force` 转为 `force`，`clamped` 转为 `fixed`，自由度编号 `1..6` 转为 `ux/uy/uz/rx/ry/rz`。单位和布尔值按明确语义解释，单一载荷或边界对象转换为数组。错误保存在 Designer 审计记录中。

SolverAgent 按同一 `capability_id` 获取结果评价器，将求解器输出转换为带参考值、误差和验收状态的 `SolverRunSummary`。

### 解析范围

| 几何 | 支持参数 | 载荷 | 边界 | 单元 |
| --- | --- | --- | --- | --- |
| 梁 | 长度、矩形截面、材料目录或 E/ν、横向载荷方向 | 端部集中力、全跨均布线载荷 | 一端固支 | B31 |
| 矩形板 | 长、宽、厚、材料目录或 E/ν | 均布压力 | 四边简支 | S4 |
| 开孔薄板 | 长、宽、厚、圆孔半径/孔径、孔心坐标、槽孔长度、槽孔宽度、槽孔中心、材料目录或 E/ν | 均布压力 | 外边界四边简支，开孔边界自由 | S3/S4 |
| 矩形实体块 | 长、宽、高、材料目录或 E/ν、轴向载荷方向 | 端面压力、端面合力 | 一端固定 | C3D8R |

开孔薄板使用统一的 `ModelParams.geometry.dimensions` 字段：圆孔使用 `hole_count`、`hole_radius`、`hole_center_x/y` 与编号字段；槽孔使用 `slot_count`、`slot_length`、`slot_width`、`slot_center_x/y` 与编号字段。本地自然语言解析支持“槽长/槽宽”“槽孔长/槽孔宽”“长圆槽孔长/长圆槽孔宽”等工程表达。LLM JSON 可使用 `hole`、`holes`、`opening`、`openings`、`slot`、`slots`、`slotted_hole` 或 `obround_slot`，Designer 在进入 Pydantic schema 前归一到同一字段集合。

内置材料目录位于 `mechagent.core.materials`，包含钢和铝合金，可通过别名匹配。同一模型匹配到不同目录材料时须明确选材。混凝土、钢筋混凝土、复合材料和碳纤维等材料名称不会按内置钢/铝别名自动匹配；这类请求需要显式给出 `E` 和 `nu` 作为等效各向同性线弹性参数，或由扩展能力提供专用材料模型。自然语言解析支持中文尺寸名以及 `length`、`width`、`height`、`thickness`、`section` 等英文尺寸表达。梁的上、下对应全局 Y 轴，实体的拉伸、压缩对应全局 X 轴，板的上、下对应全局 Z 轴。梁和实体需要显式方向或拉压语义；板压力未指定方向时沿 −Z。多端固定、非四边简支或非线性等不同于表中模型的条件须另选相符的建模入口。

示例请求：

```powershell
python -m mechagent.cli run "求解长1000mm、截面20mmx40mm、材料钢的悬臂梁，一端固支，沿梁竖向向下1kN/m均布线载荷的静力响应"
python -m mechagent.cli run "求解长300mm、宽200mm、厚5mm、材料铝的矩形板，四边简支，承受0.01MPa均布压力的静力响应"
python -m mechagent.cli run "求解长400mm、宽240mm、厚6mm、中心圆孔孔径60mm、材料钢的开孔薄板，四边简支，承受0.004MPa向下均布压力的静力响应"
python -m mechagent.cli run "求解长480mm、宽280mm、厚6mm、材料钢的长圆槽孔薄板，槽孔中心x=240mm、槽孔中心y=140mm、槽长160mm、槽宽40mm，四边简支，承受0.003MPa向下均布压力的静力响应"
python -m mechagent.cli run "长方体实体200mmx20mmx20mm，材料钢，左端固定，右端承受10MPa轴向拉伸静力分析"
python -m mechagent.cli run "solve a steel beam length 1000mm, section 20mm x 40mm, cantilever fixed at one end, downward 1000N tip force static analysis" --json
```

模型归一化、参数范围与执行契约的 Schema 细节见 [架构与数据契约](architecture.md)。

## 结构化矩形实体静力 {#structured-static}

`StructuredCaseInput` 封装 `SimulationCase` 和后端注册名。CLI、Python SDK 和 Studio 复用 `prepare_structured_case()`。它将几何、材料与载荷换算到 N、mm、MPa 基线，验证字段来源、命名区域和求解范围后，给出求解器、网格器及预计规模。

| 项目 | 输入约束 |
| --- | --- |
| 几何与坐标 | `length`、`width`、`height` 定义的矩形实体；全局 XYZ、原点为零 |
| 材料和边界 | 各向同性线弹性；根端 `ux`、`uy`、`uz` 位移均为零 |
| 载荷 | 一个轴向端面合力或端面压力；各步按 `load_scale` 调整，零比例卸载 |
| 网格 | `C3D8` 或 `C3D8R`，[全局尺寸、截面划分、截面边缘和固定端加密](solver_mesh.md#structured-hex-layout)；满足[文件案例输出预算](local_setup.md#static-output-budget) |
| 分析步 | 最多 16 个线弹性静力步；CalculiX 每步一个增量，Abaqus 每步 1 至 100 个固定增量，按间隔和末帧输出 |
| 结果请求 | mm 单位的节点位移向量、分量或模长 |

在 `model.mesh.element_type` 声明单元类型；自然语言矩形实体使用 `C3D8R`。预检返回所选类型、预计节点数、单元数和输出帧数，以及显式划分与加密的实际尺寸。[双后端真实算例](validation.md#verify-structured-studio)给出各离散方式的验收范围。

案例文件上限为 256 KiB。`mesh_file`、`metadata` 与 `cad_partition` 必须为空，因此该入口不接收外部 CAD、网格或求解器文件。适配器支持范围见[求解器、网格与后处理](solver_mesh.md)，示例和提交方式见[案例文件](studio_ui.md#structured-case)。

## CAD 几何到求解

[CAD 文件入口](geometry_ai.md#cad-file-case)通过 `CADCaseInput` 将源摘要、外部固定及受载面、材料和有序载荷步转换成 `SimulationCase`，不依赖 LLM 解析。多实体 BREP 必须具有共享拓扑，并显式确认材料与连接。操作见 [Studio CAD 文件](studio_ui.md#studio-cad-file)，真实算例见[双后端验收](validation.md#verify-studio-cad)。

在编排层，`parse_static_model_params_from_geometry(candidate, completion)` 将 CAD 候选与材料、载荷和约束转换成 `ModelParams`。`GeometryCandidate.to_model_metadata()` 携带 CAD 来源，`SimulationCase.regions` 绑定命名区域；不能唯一映射时保留诊断。底层实体路径还支持多载荷区域、定向牵引和边区域局部加密，适用条件见[几何与网格](geometry_ai.md)。

离线后处理支持在 CAD 四面体结果间按[共同点或整网格传递](solver_mesh.md#cad-mesh-field-transfer)对照位移和原生积分点场。适用范围和限制以[真实算例](validation.md#verify-cad-mesh-transfer)为准。

## LLM 接入

- 文本生成：`httpx` 直连 OpenAI 兼容 Chat Completions JSON 接口。
- 连接健康检查：执行最小 Chat Completions 调用。
- JSON 输出：LLM 后端优先使用 Chat Completions JSON mode，请求 4096 token 输出预算；当后端不支持 `response_format` 时重试普通 Chat Completions。
- LLM HTTP 调用只处理 JSON 字典响应，不引入 provider 对象序列化副作用。
- 本地前置校验：空 prompt 或缺少 `base_url`、`api_key`、`model` 时不进入 provider 调用。
- 默认配置：`orchestrator.use_llm_agents: false`，生产求解使用确定性 schema 与工具链闭环。远端 LLM 结构化抽取与审阅通过 CLI `--llm-agents`、SDK `use_llm_agents=True` 或配置项显式开启。
- 调用策略：Planner 和 Designer 的结构化输出保留默认 HTTP 超时和重试；非关键工程审阅使用短超时和单次尝试，远端慢响应不会长时间阻塞网格、求解、后处理和报告主链路。
- 本地参数优先：能力 parser 生成验证通过的本地 `ModelParams` 时，Designer 不用 LLM 输出覆盖用户已解析参数。
- 模型编号契约：能力声明 `model_case_ids` 时，Designer 拒绝执行声明范围外的 `ModelParams.case_id`，并记录候选模型编号错误。扩展的 `parser` 必须独立从输入构造案例；仅能生成候选的扩展需要在其结构化入口接受用户确认的数据。

### 脱敏与公开摘要

- SDK/CLI JSON 摘要输出 trace 元数据、错误状态和 prompt/response 字符数，不输出原始 prompt 或 response；Markdown 报告展示执行链路摘要和可解析的 LLM 工程解释。
- 插件扩展字段和后处理标量中的嵌套 LLM trace 递归转换为公开摘要；Reporter 工程解释上下文在进入 LLM 前递归剥离 `*_llm_trace` 审计字段，`Path` 类型转换为字符串，保证公开 JSON 摘要可序列化。
- `SolverRunSummary.to_mapping()` 和 `PostProcessingSummary.to_mapping()` 导出同一类公开映射，供后处理、插件和脚本复用。
- 后续 Agent 的 advisory payload 对已有 LLM trace 执行同样的公开摘要转换，保留 `agent`、`used`、`error` 和字符数，不递归传递上游 prompt/response；部分 trace 映射使用显式布尔解析，避免 `"false"` 被解释为真。
- LLM HTTP 后端、Provider 和 Agent 异常消息进入连接检查、trace 与 `ErrorRecord` 前会脱敏 `api_key`、环境变量 `API_KEY`、Bearer token 和常见 provider token。
- SDK/CLI 公开摘要、Markdown 报告执行链路摘要和后续 advisory payload 中的 trace `error` 字段使用同一脱敏规则。
- 私密字段与本机外部程序路径：`.env` 注入，不进入 Git。

## 知识库

- 默认输入：`knowledge/sources` 下的公开 Markdown 种子文档。
- 可选输入：Markdown、TXT、JSON，可通过 `knowledge.raw_dir` 指向本地目录。
- 索引：本地 JSONL。
- 检索：中英文 token/ngram 切分、BM25、TF-IDF 余弦相似度、归一化融合。
- 脚本与 CLI：`scripts/build_knowledge.py`、`scripts/index_knowledge.py` 和 `knowledge build` 均按配置执行文档标准化和 JSONL 索引构建。
- 空源门禁：知识源目录不存在、无可标准化文档或无可索引文本块时直接失败，不生成空索引作为有效知识库。
- 索引校验：检索时校验 JSONL 行格式、对象类型、空索引状态以及 `doc_id/source/text` 必需字段和非空字段值。

知识库公开检索函数 `query_index()` 在入口处拒绝非有限 BM25/TF-IDF 融合权重。
