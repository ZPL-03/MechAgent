# 验证与质量门禁

验证分为便携检查、真实算例、部署验收和发布校验。便携检查覆盖接口与软件行为；真实算例核对物理量、参考误差、网格或跨工具一致性；部署验收依赖目标环境；发布校验核对分发文件及签名身份。

## 工程验收范围 {#evidence-scope}

| 能力 | 已验证范围 | 独立验收范围 |
| --- | --- | --- |
| 参数化结构静力 | CalculiX 标准算例、自然语言案例和 B31 梁网格收敛 | 部分开孔和槽孔模型的独立参考解 |
| CAD 实体静力 | C3D4/C3D10 区域映射、曲面受压、共节点材料分区；Studio 提交单实体 STEP 和共节点 BREP，验证双后端执行与本机恢复 | 复杂薄壁、独立网格连接和接触 |
| 求解与结果场 | Abaqus/Standard ODB、CalculiX DAT/FRD；多步节点位移、同网格双后端支承反力（零泊松比六面体及指定 CAD 四面体）、正泊松比矩形实体的各后端六面体离散解复现、四面体积分点校核、异材实体双向整网格传递及内壁加密圆筒双向积分点与表面位移对照 | 外部许可证服务、曲面独立网格的严格同坐标位移全覆盖、守恒映射、非零泊松比六面体局部反力超限工况的单元与网格验收、梁与壳展开场 |
| Studio 与存储 | 本地 API key、项目权限、终态数据库恢复、同主机 S3 对象迁移、回环 S3 角色与前缀隔离、本地及回环 S3 对象回收 | 目标部署的角色权限、生命周期规则的到期执行和跨主机恢复 |
| 分发 | wheel、源码包、SBOM 和独立安装检查 | 标签对应的正式构建证明、签名和分发资产独立验收 |

## 证据与判定

求解脚本在独立目录保存案例、可用的原生输入输出、评价结果和 `manifest.json`。命令退出码报告脚本是否满足验收条件；清单中的 `passed`、`failed` 和 `unverified` 分别表示通过、失败和缺少必要工程证据。自然语言案例批次允许无参考解的案例以 `unverified` 保留，需分别读取每个案例的 `verification_status`。

```powershell
python -m mechagent.cli verify-evidence --require-provenance path/to/run/manifest.json
```

校验器检查清单格式、产物相对路径、大小和 SHA-256。`--require-provenance` 检查来源结构，包含 Git 提交、工作树状态、运行时、包版本、显式配置摘要和工具版本。工具版本无法确认时记录 `unavailable`。校验通过只表示所选检查成立；工程判定见清单状态和各项读数。

提交验收使用完整 Git 提交：

```powershell
python -m mechagent.cli verify-evidence path/to/run/manifest.json --expected-commit $commit --require-passed
```

`--expected-commit` 要求清单记录指定提交及干净的工作树；`--require-passed` 要求验收状态为 `passed`。两项均读取清单中的记录，签名身份另行校验。备份清单、浏览器检查报告和恢复报告有各自的判定契约。

## 便携检查

使用 Python 3.10 或以上、Node.js 22 或以上，并按[本地开发配置](local_setup.md)安装两个包及 `dev`、`docs` 依赖。GitHub Actions 的便携检查包含以下命令，无需商业求解器或远端凭据：

```powershell
python scripts/check_env.py --profile portable
python -m ruff format --check packages tests scripts
python -m ruff check packages tests scripts
python -m mypy packages scripts tests
python -m pytest -m "not real_solver"
python scripts/build_knowledge.py
python scripts/index_knowledge.py
python -m mechagent.cli config validate
python scripts/clean_artifacts.py
python -m pip check
npm --prefix apps/mechagent-studio ci --no-audit --no-fund
npm --prefix apps/mechagent-studio test
npm --prefix apps/mechagent-studio run build
npm --prefix apps/mechagent-studio audit --omit=dev --audit-level=high
python scripts/audit_python_dependencies.py --runtime-only --timeout 30 --output dist/mechagent-python-runtime-audit.json
python -m mkdocs build --strict
```

构建前的清理范围见[本地开发配置](local_setup.md#local-cleanup)。Studio 构建产物随 wheel 分发。构建后通过 `git diff --exit-code -- packages/mechagent/src/mechagent/ui/static` 检查源码与已跟踪静态资源是否一致。Python 依赖审计读取两个包的运行时依赖；审计服务不可用时命令失败。

自然语言回归核对中英文和等效单位的物理输入。将含缺项、冲突或无效输入的请求分别交给 Sequential 和 LangGraph，确认即使 Designer 收到完整 LLM 候选，预检仍给出相同输入诊断，且网格器和求解器均未调用。

### Studio 浏览器与独立 HTTP {#studio-browser-http}

| 检查 | 条件与证据 |
| --- | --- |
| 浏览器界面 | Chromium 使用约定的测试响应核对语言、主题、键盘焦点、窄屏、结果状态、报告、CAD 选面、分区材料、共享面确认、载荷序列表单、结构化网格预检、按帧评价及积分点读取。`studio-browser.json` 记录检查结果；`manifest.json` 校验报告与截图。 |
| 浏览器作业权限 | Chromium 连接回环 Uvicorn，核对无凭据及无效密钥、项目提交与切换、跨作用域拒绝、查看者按作业标识下载归档、密钥轮换与身份切换。受控失败作业验证归档字节和 SHA-256，无需外部求解器。检查目录包含 `studio-browser-auth.json`、截图和证据清单。 |
| HTTP 协议 | 独立进程和 SQLite 库验证请求预检、API 版本、项目授权、密钥有效期、轮换、停用和审计。检查目录包含 `http-smoke.json` 和证据清单。 |

```powershell
npx --prefix apps/mechagent-studio playwright install chromium
$evidence = "mechagent_output/validation-$(Get-Date -Format yyyyMMdd-HHmmss)"
python scripts/run_studio_browser.py --output-dir "$evidence/studio-browser"
python -m mechagent.cli verify-evidence --require-provenance --require-passed "$evidence/studio-browser/manifest.json"
python scripts/studio_http_smoke.py --browser-auth --output-dir "$evidence/studio-browser-auth"
python scripts/studio_http_smoke.py --output-dir "$evidence/studio-http"
```

CI 的 `studio_browser` 和 `studio_http` 分别归档浏览器与 HTTP 证据。实际求解、worker 取消、超时、重启和持久化由真实算例及运行层集成测试验收。

Studio 的结构化、CAD 和 S3 求解验收使用独立作业库。提交或等待失败时，脚本请求取消库中尚未结束的作业。作业全部进入终态且 SQLite 写入完成后，根目录的 `manifest.json` 记录验收结果和产物摘要。任何作业状态或数据库写入无法确认时，脚本返回失败，`diagnostics/manifest.json` 仅覆盖诊断报告。

C3D10 网格外面检查使用厚壁圆筒扇段的 INP 和 CalculiX FRD 最终解帧，浏览器回放内嵌场景，核对三种视图、节点与单元数量及应力图例。证据位于 `cad-quadratic-contract/studio-viewport/manifest.json`。可设置 `MECHAGENT_STUDIO_VIEWPORT_RESULT` 为该作业结果 JSON 路径，再运行浏览器检查。

多步视口验收使用同一异材 C3D10 组合块的两套原生档案。恢复独立作业库后，通过带权限的 HTTP 下载逐帧核对 1067 个节点的位移分量，并在 Chromium 中从服务器记录打开两项作业。CalculiX 同时核对节点 `Sxx`；Abaqus `S` 仍位于积分点。两端使用各自的三个解帧，Abaqus 另保留三个初始帧。位移模量最大值如下，单位为 mm：

| 后端 | 满载 | 半载 | 卸载 |
| --- | ---: | ---: | ---: |
| CalculiX 2.23 | 0.00171429 | 0.000857143 | 0 |
| Abaqus/Standard 2023 | 0.0017142857 | 0.00085714285 | 9.98 × 10⁻¹⁸ |

同一独立环境另提交悬臂梁自然语言作业，CalculiX worker 生成截面归并的节点位移与帧对象，端点位移参考误差为 0.10112%。该组合块用于归档回放，见[半载帧截图](assets/studio-analysis-frame.png)及 `studio-multistep/manifest.json`。在线提交的矩形实体案例按下节验收。

## 真实算例

沿用上节的 `$evidence`，并将示例路径替换为本机工具路径。每组命令使用独立的空输出目录。

```powershell
$ccx = 'C:/tools/calculix/ccx.exe'
$abaqus = 'C:/tools/abaqus/abaqus.bat'
python -m pytest -m real_solver
python scripts/run_benchmarks.py --work-dir "$evidence/benchmarks/runs" --output-dir "$evidence/benchmarks"
python scripts/run_natural_language_cases.py --output-dir "$evidence/natural-language"
```

### 标准算例与自然语言请求

| 编号 | 主结果 | CalculiX | 解析参考 | 相对误差 | 阈值 |
| --- | --- | ---: | ---: | ---: | ---: |
| TC-01 | 梁端位移 | 14.896 mm | 14.880952 mm | 0.101120% | 1% |
| TC-02 | 板中心位移 | 0.155959 mm | 0.154233 mm | 1.118913% | 2% |
| TC-03 | 实体端面轴向位移 | 0.00949132 mm | 0.00952381 mm | 0.341140% | 8% |
| TC-04 | 梁端位移 | 5.58805 mm | 5.580357 mm | 0.137856% | 2% |
| TC-05 | 实体端面轴向位移 | 0.00949132 mm | 0.00952381 mm | 0.341140% | 8% |

五个标准算例的参考误差和反力平衡均通过，结果见 `benchmarks/benchmark_results.json`。参考公式见[求解器、网格与后处理](solver_mesh.md)。

自然语言验收分别记录解析与求解、参考解、反力平衡。缺少反力证据、反力超限或必需参考解未通过时，脚本返回非零。SC-01 至 SC-28 均成功求解且通过反力平衡，最大反力残差约为 0.001 N；其中 20 个通过参考校核，8 个开孔或槽孔案例的参考解为 `unverified`。SC-27 的槽孔薄板施加 385.0824 N 离散合力，反力残差约为 4.17 × 10⁻⁵ N，最大位移为 0.0596451 mm。逐项证据见 `natural-language/results.json`，可用 `--case SC-27` 单独复算。

`python scripts/run_llm_smoke.py --output-dir "$evidence/llm"` 检查远端模型建议、Agent 调用记录、真实梁求解及报告解释。脚本读取本机配置和凭据，结果只适用于实际记录的模型和端点环境。

### 适配器与双后端对照

```powershell
python scripts/run_multistep.py --calculix $ccx --abaqus $abaqus --output-dir "$evidence/structural-multistep"
python scripts/run_backend_comparison.py --case-id TC-01 --case-id TC-03 --case-id TC-04 --calculix $ccx --abaqus $abaqus --output-dir "$evidence/structural-cross-backend"
```

`scripts/run_calculix_multistep.py` 和 `scripts/run_abaqus_multistep.py` 分别运行同一双步案例的单后端验收，使用对应的 `--calculix` 或 `--abaqus` 参数。`scripts/compare_backends.py` 可比较已有的两个结果文件，输入为 `--left`、`--right`、后端名称 `--left-backend`、`--right-backend` 和输出 `--output`；`--field-source` 选择请求场、原始场、映射场、工程摘要、`integration_point_fields` 或 `sampled_displacement`。`--steps` 按分析步和增量比较；`--coordinate` 指定节点或积分点对齐的坐标距离容差（mm）。

双步 TC-01 采用 1,000 N 和 500 N 端部载荷。Abaqus/Standard 2023 保留每步初始帧及一个求解帧，CalculiX 2.23 保留每步一个求解帧。两步末帧的累计时间在两个后端均为 1 和 2；端部位移和总内能的最大相对误差为 0.122%，峰值轴向应力最大相对误差为 0.544%，两步支撑反力与外载均平衡。`structural-multistep/manifest.json` 关联各后端原生结果及逐帧比较。对应梁中心线位移的最大绝对差为 0.003084 mm；质心应力、应变和体积通过逐帧比较。只有 Abaqus 输出的初始帧记录为未配对基准帧。

TC-01、TC-03、TC-04 的单步对照通过位移、质心映射场、语义摘要及反力平衡检查。请求场及语义摘要的相对容差为 3%，质心映射场为 10%，绝对容差均为 0.005（按各字段声明的单位）。`structural-cross-backend/comparison.json` 分别记录各字段状态。这些标准算例未进行原生积分点、逐节点反力或梁展开场的逐点验收。

### Abaqus 固定增量与结果帧 {#verify-abaqus-increments}

```powershell
python scripts/run_abaqus_multistep.py --abaqus $abaqus --increments 5 --output-interval 2 --output-dir "$evidence/abaqus-increments"
```

TC-01 悬臂梁在第一个分析步由 0 加载至 1,000 N，第二步降至 500 N。Abaqus/Standard 2023 的状态文件记录每步 5 个求解增量。ODB 每步保存初始帧和第 2、4、5 个解帧。六个解帧的梁端位移与总内能最大相对误差均约为 0.122%，峰值轴向应力最大相对误差为 0.500%，支承反力最大残差约为 7.05 × 10⁻¹² N。`abaqus-increments/manifest.json` 记录各帧载荷、误差和原生文件。CalculiX 2.23 的线弹性静力步只生成结束解帧；预检拒绝多增量请求。

在 Studio 中，可用[矩形实体示例](assets/axial-solid-multistep.json)复现固定增量的视口验收。将求解器设为 `abaqus`，`case.model.mesh.seed_size` 设为 10 mm，并把 `case.load_steps` 替换为以下两步：

```json
[
  { "step_id": "load", "sequence": 1, "duration": 1.25, "increments": 5, "output_interval": 2 },
  { "step_id": "unload", "sequence": 2, "duration": 0.6, "increments": 3, "output_interval": 2, "load_scale": 0 }
]
```

回环 Studio 的 Abaqus 作业分别归档 `[0, 2, 4, 5]` 和 `[0, 2, 3]`；零号帧为各步初始帧。加载末帧的端面轴向位移为 0.009508 mm，相对误差为 0.1661%，两步末帧反力平衡均通过。浏览器可读取中间增量的场量；参考解和反力判定仅关联各步结束解帧。图例、帧选择与末帧判定见[Studio 视口与证据](studio_ui.md#studio-results)。

### Studio 结构化多步作业 {#verify-structured-studio}

`200 × 20 × 20 mm` 矩形钢实体以 X=0 端面固定，沿 X 方向依次施加 4000、2000、0、3000 N。CalculiX 2.23 和 Abaqus/Standard 2023 使用相同节点、连接和载荷，每步一个增量。HTTP 验收核对案例与网格摘要，按步号、增量、累计时间和节点编号核对原生文件、各步受载端的最大轴向位移绝对值、参考误差、反力平衡及视口帧。CalculiX 保留 4 个解帧，Abaqus 另保留 4 个初始帧。

#### 同网格支承反力 {#verify-nodal-reactions}

六面体与 CAD 四面体使用同一判据。两侧 INP 的平动约束须与案例区域映射一致；求解结果按同一网格的节点编号、坐标、受约束自由度及分析步结束解帧对应。CalculiX 从同帧 `FORC` 扣除 INP 的节点外力，Abaqus 使用 ODB 的 `RF`，均按全局坐标以 N 计。每个分量的绝对差不得超过 `max(0.005 N, 1% × 两侧分量幅值的较大值)`。缺场、缺节点、无效分量或帧无法对应时，比较不能通过。

`reaction_comparison` 记录各步的覆盖率、超限分量数、最大差值及对应节点、坐标和自由度。`comparison` 记录位移差向量的最大模长，结构化实例的阈值为 `max(1e-9 mm, 2% × CalculiX 帧峰值位移)`。位移参考、支承合力平衡和冷恢复分别判定。下表差值取满载步，状态覆盖四个解帧。

| 单元 | 全局尺寸 | 泊松比 | 节点 / 单元 | 最大位移差（mm） | 位移对照 | 最大反力分量差（N） | 反力对照 |
| --- | ---: | ---: | ---: | ---: | --- | ---: | --- |
| C3D8R | 10 mm | 0.30 | 189 / 80 | 2.3490 × 10⁻⁴ | 未通过 | 75.572 | 未通过 |
| C3D8R | 5 mm | 0.30 | 1025 / 640 | 6.5003 × 10⁻⁵ | 通过 | 13.897 | 未通过 |
| C3D8R | 2.5 mm | 0.30 | 6561 / 5120 | 2.0268 × 10⁻⁵ | 通过 | 3.120 | 未通过 |
| C3D8 | 10 mm | 0.30 | 189 / 80 | 3.9258 × 10⁻⁵ | 通过 | 51.572 | 未通过 |
| C3D8R | 10 mm | 0 | 189 / 80 | 4.9437 × 10⁻⁹ | 通过 | 1.802 × 10⁻¹² | 通过 |
| C3D8 | 10 mm | 0 | 189 / 80 | 4.9437 × 10⁻⁹ | 通过 | 3.786 × 10⁻¹² | 通过 |

四步的支承合力平衡均通过。泊松比 0.30 的四组网格在所有带载步均有反力分量超限，卸载步通过；10 mm C3D8 满载的最大反力差位于 `(0, 10, 0) mm` 的 Z 分量；四个解帧的 27 个受约束分量均与各自 FRD `FORC` 和 ODB `RF` 原生读数一致。泊松比为 0 时，两种单元的全节点位移对解析解 `Uₓ(x) = Fx/(EA)` 的最大差值均不超过 `1e-8 mm`，四步反力覆盖全部 27 个支承自由度。该对照适用于给定工况及网格，积分点应力和网格收敛单独验收。

各组本机冷恢复保留两个作业及 46 条对象引用，重启后核对案例、网格、原生字段及帧对象。位移或反力超限时，命令返回 1，保留 `studio-structured.json` 和 `manifest.json`；清单完整性可独立校验。

```powershell
$solverArgs = @('--calculix', $ccx, '--abaqus', $abaqus)
python scripts/studio_http_smoke.py @solverArgs --structured-seed-size 10 --structured-element-type C3D8 --structured-poisson-ratio 0 --output-dir "$evidence/studio-c3d8-10mm"
python -m mechagent.cli verify-evidence --require-provenance --require-passed "$evidence/studio-c3d8-10mm/manifest.json"
```

其他工况按表设置单元、网格尺寸和泊松比，并分别指定输出目录。`--structured-browser` 需要[构建 Studio 并安装 Chromium](#studio-browser-http)，从恢复库按作业标识打开两端结果，核对各步端面位移、参考解和反力平衡，保存网格与位移云图。

`--structured-end-at-unload` 以零载荷步结束。5 mm C3D8R 的末步端面位移绝对误差分别为 0 mm、1.244 × 10⁻¹⁵ mm，均低于 `1e-9 mm`；全网格峰值位移为 0 mm、7.217 × 10⁻¹⁵ mm。末步反力残差为 0 N、4.248 × 10⁻¹⁰ N。恢复保留 2 个作业和 43 条对象引用。末步评价记录相同单位的绝对误差和公差，相对误差为空。

#### 六面体支承反力参考 {#verify-hex-support-reference}

`check_hex_support_reference.py` 读取结构化双后端归档，校验源清单，并核对实际 INP 的网格、材料、固定端、分析步和离散端面载荷。参考问题适用于一端完全固定、另一端均匀承受轴向载荷的各向同性矩形实体。各步以实际载荷比例缩放独立静力解，卸载步使用零载荷解。

- **同网格复现**：按[单元与后端](#verify-structured-same-mesh)选择离散公式，检查全节点位移及固定端反力分量。阈值分别为 `max(1e-8 mm, 1e-5 × 分量幅值)` 和 `max(0.005 N, 1e-5 × 分量幅值)`。`--same-mesh-only` 只计算原网格。C3D8R 公式适用于默认截面控制的 CalculiX 2.23 和 Abaqus/Standard 2023；其他版本的复现状态为 `unverified`。
- **参考稳定性**：在四分之一域使用二次全积分单元，沿固定端加密并逐档减小格距；按对称关系恢复全截面。原支承网格的双线性形函数将细网格反力投影为同一虚位移下的等效节点力。两组最细的相邻档逐分量满足 `max(0.0025 N, 0.5% × 分量幅值)` 时，参考达到稳定性判据。
- **工程比较**：逐帧使用[同网格支承反力阈值](#verify-nodal-reactions)比较原生反力和最细参考。参考未满足稳定性判据时，保留实测差值，工程状态为 `unverified`。投影反力用于校核支承做功，适用范围不包括夹持边缘点应力。

原网格在 Y、Z 两轴均有中点格点，且镜像坐标和的偏差不超过该轴最小层厚的 `10⁻¹⁰` 倍时，独立离散解使用四分之一域。位移和反力按分量镜像恢复，对称面上的支承节点叠加各子域反力，并校核全截面轴向合力。自由残差对应报告记录的求解域。不满足镜像条件时使用完整域。

10 mm C3D8、泊松比 0.30 的四步结果分别复现 CalculiX 全积分解和 Abaqus 体积应变单元均值解。满载时，两侧与各自参考的最大反力分量误差为 `4.374e-4 N` 和 `1.330e-5 N`，最大位移分量误差为 `4.650e-9 mm` 和 `4.449e-10 mm`。交换参考后，满载反力分量误差约 51.57 N。该案例的差异与体积项积分方式一致。

下表记录泊松比 0.30 的满载步。各组在带载步的工程比较均未通过，卸载步均通过。泊松比为 0 的两种六面体在四步的比较均通过。

| 单元与尺寸 | 参考稳定性 | CalculiX 最大差值 / 超限分量 | Abaqus 最大差值 / 超限分量 | 工程判定 |
| --- | --- | ---: | ---: | --- |
| C3D8，10 mm | 通过 | 85.360 N / 17 | 33.788 N / 17 | 未通过 |
| C3D8R，10 mm | 通过 | 15.219 N / 12 | 73.458 N / 17 | 未通过 |
| C3D8R，5 mm | 通过 | 7.671 N / 49 | 19.451 N / 53 | 未通过 |
| C3D8R，2.5 mm | 通过 | 2.034 N / 180 | 4.197 N / 205 | 未通过 |

2.5 mm C3D8R 使用 16、32、64 三档细分；最细四分之一域为 `28 × 256 × 256` 个二次单元。两对相邻网格满载投影的最大分量变化为 0.02030 N 和 0.007593 N，全部 243 个支承分量满足稳定性判据。

```powershell
python scripts/check_hex_support_reference.py $archive1 $archive2 --output-dir "$evidence/hex-support-reference"
python -m mechagent.cli verify-evidence --require-provenance "$evidence/hex-support-reference/manifest.json"
```

使用[开发依赖](local_setup.md)中的 NumPy 和 SciPy。输入可为一个或多个归档根目录，同一材料、几何和载荷的案例共用截面断点和细化参考。默认细分数为 8、16、32，可重复指定 `--divisions` 设置逐档翻倍的序列。`hex-support-reference.json` 保存源清单和网格摘要、各档格数和残差、逐帧参考值、误差位置、覆盖率、阈值及判定。完整性校验与工程判定分别读取。

#### 固定端轴向加密对照 {#verify-structured-root-refinement}

`200 × 20 × 20 mm` 矩形实体、`E = 210000 MPa`、`ν = 0.30`。全局种子为 5 mm，轴向加密覆盖固定端前 20 mm，层厚 2.5 mm。四组案例的 25 个支承节点坐标一致，采用相同的端面载荷离散和四步载荷序列。CalculiX 2.23 和 Abaqus 2023 分别使用各组相同的 INP 网格；所有作业均通过端面位移参考、逐步反力合力平衡和本机恢复校验。

二次参考使用 16、32、64 三档细分，最细四分之一域为 `26 × 128 × 128` 个单元。满载时两对相邻档的投影反力最大分量变化为 0.06579 N 和 0.02462 N，全部 75 个支承分量满足稳定性判据。下表列出满载反力与最细参考的最大分量差及超限计数。

| 单元 | 固定端网格 | 节点 / 单元 | 最小边长比 | CalculiX 最大差值 / 超限分量 | Abaqus 最大差值 / 超限分量 |
| --- | --- | ---: | ---: | ---: | ---: |
| C3D8 | 均匀 | 1025 / 640 | 1.00 | 22.116 N / 65 | 11.273 N / 65 |
| C3D8 | 加密 | 1125 / 704 | 0.50 | 11.451 N / 65 | 8.270 N / 57 |
| C3D8R | 均匀 | 1025 / 640 | 1.00 | 7.671 N / 49 | 19.451 N / 53 |
| C3D8R | 加密 | 1125 / 704 | 0.50 | 10.159 N / 49 | 19.344 N / 53 |

带载步均未通过工程反力阈值，卸载步均通过。仅轴向加密降低了 C3D8 的最大偏差，CalculiX 的 C3D8R 最大偏差升高。此对照不判定截面网格收敛。

```powershell
$archives = foreach ($element in "C3D8", "C3D8R") {
  $uniform = "$evidence/$element-uniform-5mm"
  $graded = "$evidence/$element-graded-5mm"
  $caseArgs = @("--calculix", $ccx, "--abaqus", $abaqus, "--structured-element-type", $element, "--structured-seed-size", 5)
  python scripts/studio_http_smoke.py @caseArgs --output-dir $uniform | Out-Host
  python scripts/studio_http_smoke.py @caseArgs --structured-root-refinement 2.5 20 --output-dir $graded | Out-Host
  $uniform
  $graded
}
python scripts/check_hex_support_reference.py @archives --divisions 16 --divisions 32 --divisions 64 --output-dir "$evidence/root-support-reference"
python -m mechagent.cli verify-evidence --require-provenance "$evidence/root-support-reference/manifest.json"
```

#### 矩形实体网格对照 {#verify-structured-mesh-study}

使用[固定端轴向加密对照](#verify-structured-root-refinement)的试件、材料及后端版本，各档采用 `4000、2000、0、3000 N` 四步载荷。按由疏到密的顺序提交至少三档归档，同组的单元类型和载荷历史须一致。`--mesh-study` 指定划分方式：`section` 固定 X 向断点；`axial` 固定 Y/Z 断点；`combined` 同时增加 X 向层数和截面划分。截面细化至少增加一个方向的划分数，两个方向均不得减少。轴向细化要求增加层数，实际 INP 中各位置的层厚不得增大。

每组取首档的固定端为公共支承面。各档网格须覆盖同一范围并包含公共面断点。原生反力与独立二次参考均用公共面的双线性形函数转换为等效节点力，逐步核对覆盖、合力和试位移虚功。用[反力分量阈值](#verify-nodal-reactions)判定最细两档的相邻差值和最细档对参考的误差。参考的最后两对相邻档均须满足半阈值，否则参考误差为 `unverified`。投影结论只适用于公共面可表达的反力分布。

下表记录满载步最细网格与独立参考的最大分量差及超限分量数。表中参考均采用 16、32、64 三档细分。各档合力平衡、投影和参考稳定性检查均通过，卸载步无分量超限。

| 控制方向 | 单元 | X×Y×Z 划分序列 | 公共自由度 | CalculiX 2.23 最大差值 / 超限分量 | Abaqus/Standard 2023 最大差值 / 超限分量 |
| --- | --- | --- | ---: | ---: | ---: |
| Y/Z | C3D8 | 40×2×2、40×4×4、40×8×8 | 27 | 30.162 N / 17 | 12.632 N / 17 |
| Y/Z | C3D8R | 40×4×4、40×8×8、40×12×12 | 75 | 5.981 N / 52 | 0.773 N / 0 |
| X | C3D8 | 20×4×4、40×4×4、44×4×4 | 75 | 11.451 N / 65 | 8.270 N / 57 |
| X | C3D8R | 20×4×4、40×4×4、44×4×4 | 75 | 10.159 N / 49 | 19.344 N / 53 |
| X、Y/Z | C3D8R | 40×4×4、44×8×8、53×12×12 | 75 | 1.235 N / 40 | 0.650 N / 0 |

C3D8R 只细化截面时，CalculiX 最细两档的相邻差值通过，最细档仍偏离参考；Abaqus 最细档通过参考比较，满载相邻档仍有 40 个分量超限。联合细化时，Abaqus 在三个带载步的最细档参考误差及相邻差值均通过；CalculiX 满载相邻差值和参考误差各有 40 个分量超限。

在[固定端轴向加密对照](#verify-structured-root-refinement)的均匀与加密归档基础上，可按下列命令生成独立划分和对照报告。反力超限时命令以非零状态退出，完整归档可用于误差分析；所需输入证据由对照脚本校验。

```powershell
foreach ($element in "C3D8", "C3D8R") {
  $caseArgs = @("--calculix", $ccx, "--abaqus", $abaqus, "--structured-element-type", $element)
  $uniform = "$evidence/$element-uniform-5mm"
  $graded = "$evidence/$element-graded-5mm"
  $axialCoarse = "$evidence/$element-axial-20"
  python scripts/studio_http_smoke.py @caseArgs --structured-seed-size 10 --structured-section-divisions 4 4 --output-dir $axialCoarse
  $counts = if ($element -eq "C3D8") { 2, 4, 8 } else { 4, 8, 12 }
  $section = foreach ($n in $counts) {
    if ($n -eq 4) { $uniform; continue }
    $out = "$evidence/$element-section-$n"
    python scripts/studio_http_smoke.py @caseArgs --structured-seed-size 5 --structured-section-divisions $n $n --output-dir $out | Out-Host
    $out
  }
  $levels = @("--divisions", 16, "--divisions", 32, "--divisions", 64)
  python scripts/check_hex_support_reference.py @section --mesh-study section @levels --output-dir "$evidence/$element-section-study"
  python scripts/check_hex_support_reference.py $axialCoarse $uniform $graded --mesh-study axial @levels --output-dir "$evidence/$element-axial-study"
  python -m mechagent.cli verify-evidence --require-provenance "$evidence/$element-section-study/manifest.json"
  python -m mechagent.cli verify-evidence --require-provenance "$evidence/$element-axial-study/manifest.json"
}
```

在 5 mm 全局种子下，固定端沿 X 向前 20 mm 分别采用 2.5 mm 和 1.25 mm 层厚。两档加密与均匀网格组成固定 `12×12` 截面的轴向序列；联合序列采用 `4×4` 均匀、`8×8` 加密、`12×12` 加密三档。

```powershell
$caseArgs = @("--calculix", $ccx, "--abaqus", $abaqus, "--structured-element-type", "C3D8R", "--structured-seed-size", 5)
$root25 = "$evidence/c3d8r-root-2.5-20"
$root125 = "$evidence/c3d8r-root-1.25-20"
$section8root25 = "$evidence/c3d8r-section8-root-2.5-20"
python scripts/studio_http_smoke.py @caseArgs --structured-section-divisions 12 12 --structured-root-refinement 2.5 20 --output-dir $root25
python scripts/studio_http_smoke.py @caseArgs --structured-section-divisions 12 12 --structured-root-refinement 1.25 20 --output-dir $root125
python scripts/studio_http_smoke.py @caseArgs --structured-section-divisions 8 8 --structured-root-refinement 2.5 20 --output-dir $section8root25
python scripts/check_hex_support_reference.py "$evidence/c3d8r-section-12" $root25 $root125 --mesh-study axial --divisions 12 --divisions 24 --divisions 48 --output-dir "$evidence/axial-reference-12-24-48"
python scripts/check_hex_support_reference.py "$evidence/c3d8r-uniform-5mm" $section8root25 $root125 --mesh-study combined --divisions 16 --divisions 32 --divisions 64 --output-dir "$evidence/combined-reference"
foreach ($report in "axial-reference-12-24-48", "combined-reference") {
  python -m mechagent.cli verify-evidence --require-provenance "$evidence/$report/manifest.json"
}
```

同一求解输入由 INP 网格摘要、节点坐标和单元连接核对。FRD 与 ODB 各自的原生网格摘要记录实际输出精度。对照报告记录各档源清单摘要、求解器版本、公共面断点、各步反力及最大差值位置。`12×12` 轴向与联合细化的本机证据位于 `mechagent_output/structured-root-section12-20261128-121050/` 下的 `axial-reference-12-24-48/manifest.json` 和 `combined-reference/manifest.json`。

#### 同网格单元对照 {#verify-structured-elements}

`--compare-elements` 对照两组 C3D8、C3D8R 归档，每组至少三档并由疏到密排列。对应档须使用相同的连续模型、载荷步和求解器版本；节点编号、坐标和单元连接以实际 INP 的网格指纹核对。每种单元独立评价相邻网格差值及参考误差。`element_comparison` 给出同一后端、同档网格、同一结束解帧的原生支承反力差值，按[反力分量阈值](#verify-nodal-reactions)记录覆盖、超限和最大差值。报告分别记录两种单元的参考判定及直接差值；任一项失败时命令以非零状态退出。

`--mesh-study` 将名义载荷下的各档公共面反力写入 `hex-support-basis.json`。`--reference-manifest` 从生成该文件的清单读取参考。连续模型、公共面断点、细分序列、计算源码摘要和 NumPy/SciPy 版本须一致。校核器按实际各步载荷复算参考稳定性，并核对合力、虚功和自由残差；报告保留参考来源清单的 SHA-256。

两种单元均采用 `40×12×12`、`44×12×12`、`53×12×12` 三档网格；公共支承面有 169 个节点和 507 个反力分量。参考使用 12、24、48 三档细分，最细四分之一域为 `28×288×288` 个二次单元。4000 N 载荷下，参考的两对相邻网格最大分量差分别为 0.015481 N 和 0.0057975 N；各步参考稳定性均通过。

表中每项为最大分量差（N）／超限分量数。各带载步在两种单元和两个后端上的最细相邻档差值及最细档参考误差均超限。

| 单元 | 后端 | 载荷（N） | 40→44 层 | 44→53 层 | 53 层与参考 |
| --- | --- | ---: | ---: | ---: | ---: |
| C3D8 | CalculiX | 4000 | 5.54520 / 400 | 2.44726 / 316 | 2.44444 / 404 |
| C3D8 | Abaqus | 4000 | 2.24700 / 400 | 0.97432 / 288 | 1.64550 / 316 |
| C3D8 | CalculiX | 2000 | 2.77256 / 400 | 1.22365 / 316 | 1.22222 / 404 |
| C3D8 | Abaqus | 2000 | 1.12350 / 400 | 0.48716 / 288 | 0.82275 / 308 |
| C3D8 | CalculiX | 3000 | 4.15882 / 400 | 1.83548 / 316 | 1.83332 / 404 |
| C3D8 | Abaqus | 3000 | 1.68525 / 400 | 0.73074 / 288 | 1.23413 / 316 |
| C3D8R | CalculiX | 4000 | 1.87478 / 384 | 0.87900 / 276 | 0.95389 / 288 |
| C3D8R | Abaqus | 4000 | 0.29253 / 312 | 0.12628 / 312 | 2.19723 / 409 |
| C3D8R | CalculiX | 2000 | 0.93740 / 384 | 0.43950 / 276 | 0.47694 / 288 |
| C3D8R | Abaqus | 2000 | 0.14627 / 312 | 0.06314 / 304 | 1.09862 / 397 |
| C3D8R | CalculiX | 3000 | 1.40609 / 384 | 0.65930 / 276 | 0.71541 / 288 |
| C3D8R | Abaqus | 3000 | 0.21940 / 312 | 0.09471 / 312 | 1.64792 / 409 |

53 层网格上，直接比较两种单元的原生支承反力，结果如下。

| 载荷（N） | CalculiX 最大分量差（N）／超限分量数 | Abaqus 最大分量差（N）／超限分量数 |
| ---: | ---: | ---: |
| 4000 | 1.98020 / 348 | 2.29687 / 397 |
| 2000 | 0.99010 / 348 | 1.14844 / 397 |
| 3000 | 1.48520 / 348 | 1.72265 / 397 |

两个后端的三档各步合力平衡均通过，残差的最大分量为 0.00186 N。卸载步的相邻网格差值、最细档参考误差和同网格单元差值均通过，最大分量差为 2.76×10⁻¹¹ N。

本机对照清单位于 `mechagent_output/structured-element-section12-20261128-123951/matched-axial-series/manifest.json`，包含六份源归档及参考清单的摘要。工程状态为 `failed`，文件完整性及来源校验通过。

C3D8R 归档和公共面参考使用[矩形实体网格对照](#verify-structured-mesh-study)中的生成命令。

```powershell
$full = @("$evidence/c3d8-uniform", "$evidence/c3d8-root-2.5-20", "$evidence/c3d8-root-1.25-20")
$reduced = @("$evidence/c3d8r-section-12", $root25, $root125)
$gridArgs = @("--calculix", $ccx, "--abaqus", $abaqus, "--structured-element-type", "C3D8", "--structured-seed-size", 5, "--structured-section-divisions", 12, 12)
python scripts/studio_http_smoke.py @gridArgs --output-dir $full[0]
python scripts/studio_http_smoke.py @gridArgs --structured-root-refinement 2.5 20 --output-dir $full[1]
python scripts/studio_http_smoke.py @gridArgs --structured-root-refinement 1.25 20 --output-dir $full[2]
python scripts/check_hex_support_reference.py @full @reduced --mesh-study axial --compare-elements --divisions 12 --divisions 24 --divisions 48 --reference-manifest "$evidence/axial-reference-12-24-48/manifest.json" --output-dir "$evidence/element-comparison"
python -m mechagent.cli verify-evidence --require-provenance "$evidence/element-comparison/manifest.json"
```

#### 同截面基准的轴向与截面联合细化 {#verify-structured-combined}

使用[同网格单元对照](#verify-structured-elements)的试件、载荷和公共支承面。各档保持 12 × 12 的截面基准断点，在两侧平分指定基准层；X 向使用全局划分和固定端加密。六份归档对应两种单元各三档。每一档的两个后端使用相同 INP 网格；相邻档从实际坐标检查三个方向的层厚均未增大。

| 网格（X × Y × Z） | 节点数 | 单元数 | 种子尺寸（mm） | 固定端最大层厚／覆盖深度（mm） | Y／Z 每侧加密层数 | 最小边长比 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 40 × 12 × 12 | 6,929 | 5,760 | 5 | — | 0／0 | 0.3333 |
| 79 × 14 × 12 | 15,600 | 13,272 | 2.74 | 1.50／16 | 1／0 | 0.3042 |
| 87 × 14 × 14 | 19,800 | 17,052 | 2.53 | 1.27／20 | 1／1 | 0.3292 |

四步作业分别保留 CalculiX 的 4 个解帧和 Abaqus 的 4 个初始帧、4 个解帧。中档和细档的 Abaqus 作业需要 124,800 和 158,400 节点帧；验收服务的[输出预算](local_setup.md#static-output-budget)为 160,000。`--structured-scope solve` 验收求解、原生结果和归档，不包含冷恢复。两组共用 12、24、48 档细分的独立参考；分辨率保持为公共支承面上的 169 个节点、507 个反力分量。

按[矩形实体网格对照](#verify-structured-mesh-study)和[同网格单元对照](#verify-structured-elements)生成两种单元的均匀基准及公共面参考清单：

```powershell
$combined = "$evidence/structured-combined"
$grid = @("--calculix", $ccx, "--abaqus", $abaqus, "--structured-section-divisions", 12, 12, "--structured-node-frame-limit", 160000, "--structured-scope", "solve")
foreach ($element in "C3D8", "C3D8R") {
  $name = $element.ToLowerInvariant()
  python scripts/studio_http_smoke.py @grid --structured-element-type $element --structured-seed-size 2.74 --structured-root-refinement 1.50 16 --structured-section-edge-refinement 1 0 --output-dir "$combined/$name-medium"
  python scripts/studio_http_smoke.py @grid --structured-element-type $element --structured-seed-size 2.53 --structured-root-refinement 1.27 20 --structured-section-edge-refinement 1 1 --output-dir "$combined/$name-fine"
}
$c3d8 = @($full[0], "$combined/c3d8-medium", "$combined/c3d8-fine")
$c3d8r = @($reduced[0], "$combined/c3d8r-medium", "$combined/c3d8r-fine")
$basis = "$evidence/axial-reference-12-24-48/manifest.json"
python scripts/check_hex_support_reference.py @c3d8 @c3d8r --mesh-study combined --compare-elements --divisions 12 --divisions 24 --divisions 48 --reference-manifest $basis --output-dir "$combined/reference"
python -m mechagent.cli verify-evidence --require-provenance "$combined/reference/manifest.json"
python scripts/check_hex_support_reference.py @c3d8 @c3d8r --same-mesh-only --output-dir "$combined/same-mesh"
python -m mechagent.cli verify-evidence --require-provenance --require-passed "$combined/same-mesh/manifest.json"
```

四份中、细档归档的帧末位移对照均通过，双后端最大节点位移差为 1.445 × 10⁻⁵ mm。各档各步的支承合力平衡及反力投影检查均通过，合力残差的最大绝对分量为 0.00152 N。独立参考在公共支承面上满足稳定性判据。

表中每项为公共支承面上最大反力分量差（N）／超限分量数。三个带载步在两种单元和两个后端上的中档至细档差值及细档参考误差均超限。

| 单元 | 后端 | 载荷（N） | 基准至中档 | 中档至细档 | 细档与参考 |
| --- | --- | ---: | ---: | ---: | ---: |
| C3D8 | CalculiX | 4000 | 8.20927 / 400 | 0.61431 / 204 | 2.04127 / 400 |
| C3D8 | Abaqus | 4000 | 3.58298 / 412 | 0.52500 / 166 | 1.06284 / 368 |
| C3D8 | CalculiX | 2000 | 4.10461 / 400 | 0.30715 / 200 | 1.02064 / 392 |
| C3D8 | Abaqus | 2000 | 1.79149 / 412 | 0.26250 / 144 | 0.53142 / 340 |
| C3D8 | CalculiX | 3000 | 6.15690 / 400 | 0.46072 / 200 | 1.53096 / 400 |
| C3D8 | Abaqus | 3000 | 2.68724 / 412 | 0.39375 / 162 | 0.79713 / 368 |
| C3D8R | CalculiX | 4000 | 2.87087 / 400 | 0.62635 / 222 | 0.58137 / 160 |
| C3D8R | Abaqus | 4000 | 1.28737 / 421 | 1.25419 / 274 | 0.35491 / 108 |
| C3D8R | CalculiX | 2000 | 1.43544 / 396 | 0.31311 / 218 | 0.29069 / 160 |
| C3D8R | Abaqus | 2000 | 0.64369 / 421 | 0.62709 / 274 | 0.17745 / 108 |
| C3D8R | CalculiX | 3000 | 2.15316 / 400 | 0.46975 / 222 | 0.43602 / 160 |
| C3D8R | Abaqus | 3000 | 0.96553 / 421 | 0.94064 / 274 | 0.26618 / 108 |

同一网格的原生支承反力对照按后端比较 C3D8 与 C3D8R。基准、中档、细档分别覆盖 507、585、675 个反力分量。表中每项为最大分量差（N）／超限分量数。

| 载荷（N） | 基准 CalculiX | 基准 Abaqus | 中档 CalculiX | 中档 Abaqus | 细档 CalculiX | 细档 Abaqus |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 4000 | 6.92607 / 376 | 4.70498 / 453 | 2.14186 / 438 | 1.81333 / 458 | 1.86025 / 524 | 1.60344 / 524 |
| 2000 | 3.46301 / 376 | 2.35249 / 453 | 1.07093 / 422 | 0.90667 / 454 | 0.93013 / 508 | 0.80172 / 500 |
| 3000 | 5.19450 / 376 | 3.52873 / 453 | 1.60640 / 434 | 1.36000 / 458 | 1.39519 / 516 | 1.20258 / 508 |

卸载步的相邻档差值、参考误差和同网格单元差值均通过，最大分量差为 2.84 × 10⁻¹¹ N。

本机清单 `mechagent_output/hex-discretization-20261128-150044/engineering/manifest.json` 包含公共面二次参考、六份源归档的 SHA-256 和工程判定。工程状态为 `failed`，文件完整性与来源校验通过。

#### C3D8 与 C3D8R 原网格离散解 {#verify-structured-same-mesh}

独立校核器按执行网格组装刚度矩阵，求解全节点位移，并用约束自由度的方程残差计算支承反力。生效公式对应各向同性线弹性、轴对齐直角砖单元及默认截面控制。

| 单元 | CalculiX 2.23 | Abaqus/Standard 2023 |
| --- | --- | --- |
| C3D8 | `2×2×2` 全积分 | `2×2×2` 积分，只有体积应变使用单元均值 |
| C3D8R | 单元平均应变；各位移方向的沙漏模态刚度相同，均为 `0.02 E V (1/hx² + 1/hy² + 1/hz²)` | 单元平均应变；第 `i` 个位移方向的沙漏模态刚度为 `0.9428 × 0.005 G V/hi²` |

表中 `E`、`G` 为杨氏模量和剪切模量，`V` 为单元体积，`hi` 为对应轴向边长。C3D8R 使用四个与线性位移正交的节点符号模式；表中的刚度对应单位范数模式。CalculiX 公式依据[2.23 源码](https://www.dhondt.de/ccx_2.23.src.tar.bz2)中的 `shape8hr.f`、`hgstiffness.f` 和 `e_c3d.f`。Abaqus/Standard 2023 手册 *Solid isoparametric quadrilaterals and hexahedra* 和 *Section controls* 定义平均应变、正交模式和默认模量项 `0.005 G`；原生单元刚度矩阵确定方向项与系数 `0.9428`。该关系的验证范围限于表中的版本和单元条件。

两端在 `2 × 3 × 5 mm` 单元上分别施加四种非仿射位移，幅值为 `0.001 mm`。原生位移及反力与离散解的最大分量差分别为 `4.750 × 10⁻¹¹ mm` 和 `8.833 × 10⁻⁸ N`。Abaqus 原生矩阵对照覆盖 8 个材料、尺寸或控制组合，包括显式默认模量项及刚度缩放，矩阵分量最大误差为 `1.747 × 10⁻¹⁰ N/mm`。输入、FRD、ODB、原生矩阵和计算依据保存在 `mechagent_output/c3d8r-native-modes-20261128-144849/manifest.json` 所列产物中。

三档实体网格的截面坐标镜像偏差不超过 `3.30 × 10⁻¹¹ mm`。四分之一域结果恢复到各档原网格后，两个后端在四个载荷步均通过各自公式的位移与反力对照。各档每步分别覆盖 20,787、46,800、59,400 个位移分量及 507、585、675 个反力分量。表中为四步的最大绝对分量误差。

| 单元 | 网格 | CalculiX 位移（mm） | CalculiX 反力（N） | Abaqus 位移（mm） | Abaqus 反力（N） |
| --- | --- | ---: | ---: | ---: | ---: |
| C3D8 | 40 × 12 × 12 | 5.205 × 10⁻⁹ | 5.022 × 10⁻⁵ | 4.309 × 10⁻¹⁰ | 9.147 × 10⁻⁷ |
| C3D8 | 79 × 14 × 12 | 5.044 × 10⁻⁹ | 5.010 × 10⁻⁵ | 4.420 × 10⁻¹⁰ | 9.474 × 10⁻⁷ |
| C3D8 | 87 × 14 × 14 | 5.123 × 10⁻⁹ | 4.907 × 10⁻⁵ | 4.619 × 10⁻¹⁰ | 9.380 × 10⁻⁷ |
| C3D8R | 40 × 12 × 12 | 5.042 × 10⁻⁹ | 4.951 × 10⁻⁵ | 4.655 × 10⁻¹⁰ | 1.188 × 10⁻⁶ |
| C3D8R | 79 × 14 × 12 | 5.111 × 10⁻⁹ | 5.056 × 10⁻⁵ | 4.654 × 10⁻¹⁰ | 9.518 × 10⁻⁷ |
| C3D8R | 87 × 14 × 14 | 5.112 × 10⁻⁹ | 4.881 × 10⁻⁵ | 4.654 × 10⁻¹⁰ | 9.398 × 10⁻⁷ |

交换两个后端的公式时，细档满载的最大反力分量误差约为 1.05130 N（C3D8）和 0.79125 N（C3D8R）。本机清单 `mechagent_output/hex-discretization-20261128-150044/same-mesh/manifest.json` 记录原网格、分析步、公式和误差。工程判定见[联合细化](#verify-structured-combined)。

#### 固定端加密位置对照 {#verify-structured-support-density}

比较 `200 × 20 × 20 mm` 的 C3D8R 轴向拉伸实体，杨氏模量 210 GPa，泊松比 0.3。固定端三个平移自由度约束，另一端合力依次为 4000、2000、0、3000 N。全局种子为 2.74 mm，截面基准为 12 × 12；两种求解器在每组使用相同 INP 网格。先比较固定端 X 向两档加密，再固定 X 向细档，对照贴边平分与保留外侧一层后的平分。

表内反力为满载时公共支承面 507 个分量相对 12、24、48 档二次参考解的最大绝对差（N）／超限分量数。容差为 `max(0.005 N, 1% × 两侧分量幅值较大者)`。

| 网格布局 | X × Y × Z | 最小边长比 | CalculiX | Abaqus |
| --- | --- | ---: | ---: | ---: |
| 均匀 | 73 × 12 × 12 | 0.6083 | 1.80900 / 340 | 2.19100 / 293 |
| X 向 1.37 mm | 77 × 12 × 12 | 0.6083 | 0.88508 / 296 | 2.19691 / 377 |
| X 向 0.69 mm | 86 × 12 × 12 | 0.4110 | 1.27059 / 356 | 2.19915 / 449 |
| Y 贴边 | 86 × 14 × 12 | 0.3042 | 0.74836 / 252 | 1.31255 / 312 |
| Y/Z 贴边 | 86 × 14 × 14 | 0.3042 | 0.32074 / 104 | 0.34734 / 108 |
| Y 向内一层 | 86 × 14 × 12 | 0.3042 | 1.21999 / 316 | 2.07770 / 356 |
| Y/Z 向内一层 | 86 × 14 × 14 | 0.3042 | 1.18234 / 276 | 1.95636 / 268 |

X 向两档的实际覆盖深度均为 10.959 mm。Y/Z 两种加密各含 19,575 个节点、16,856 个单元，Abaqus 各写入 156,600 节点帧。贴边方案的满载参考误差更小；按角点、Y 边、Z 边、面内统计，CalculiX 超限数分别为 8、26、26、44，Abaqus 为 0、8、8、92。

七组在四步均通过原网格离散解复现、双后端位移对照及合力平衡。带载步的双后端局部反力和细档参考校核均未通过，卸载步通过。相邻两档的收敛判定单列：满载时轴向细化的 Abaqus 差值通过，CalculiX 和两种截面序列的两端差值未通过。归档中的 `regional_exceedances` 按区域和分量记录超限数量及位置；覆盖不足时对照为 `unverified`。

复算沿用[联合细化](#verify-structured-combined)的 `$grid` 和 `$basis`。以下三组分别检验轴向层厚、贴边加密、向内偏移一层；`--structured-scope solve` 保留求解与归档证据。脚本在局部反力超限时写入 `failed` 清单并返回非零。

```powershell
$density = "$evidence/structured-support-density"
$options = $grid + @("--structured-element-type", "C3D8R", "--structured-seed-size", 2.74)
python scripts/studio_http_smoke.py @options --output-dir "$density/x-uniform"
python scripts/studio_http_smoke.py @options --structured-root-refinement 1.37 10 --output-dir "$density/x-1p37"
$refined = $options + @("--structured-root-refinement", 0.69, 10)
python scripts/studio_http_smoke.py @refined --output-dir "$density/x-0p69"
foreach ($offset in 0, 1) {
  $label = if ($offset -eq 0) { "edge" } else { "inboard" }
  python scripts/studio_http_smoke.py @refined --structured-section-edge-refinement 1 0 --structured-section-edge-offset $offset 0 --output-dir "$density/$label-y"
  python scripts/studio_http_smoke.py @refined --structured-section-edge-refinement 1 1 --structured-section-edge-offset $offset $offset --output-dir "$density/$label-yz"
}
$reference = @("--divisions", 12, "--divisions", 24, "--divisions", 48, "--reference-manifest", $basis)
python scripts/check_hex_support_reference.py "$density/x-uniform" "$density/x-1p37" "$density/x-0p69" --mesh-study axial @reference --output-dir "$density/axial"
foreach ($label in "edge", "inboard") {
  python scripts/check_hex_support_reference.py "$density/x-0p69" "$density/$label-y" "$density/$label-yz" --mesh-study section @reference --output-dir "$density/$label"
}
```

### Studio CAD 文件作业 {#verify-studio-cad}

先构建 Studio 并安装 Chromium，方法见[便携检查](#studio-browser-http)。`--cad-browser` 通过浏览器确认输入并提交 CalculiX 作业，Abaqus 作业由 HTTP 客户端提交。两端使用同一份网格，并在本机冷恢复后按作业标识打开原生场。每个目录包含 `studio-cad.json`、截图、求解档案和证据清单。

#### 单实体贯穿孔 STEP {#verify-studio-cad-single}

```powershell
python scripts/studio_http_smoke.py --cad --cad-browser --calculix $ccx --abaqus $abaqus --output-dir "$evidence/studio-cad-single-workbench"
python -m mechagent.cli verify-evidence --require-provenance "$evidence/studio-cad-single-workbench/manifest.json"
```

贯穿孔试件为长 20 mm、外半径 8 mm、内半径 4 mm 的圆筒。固定一端环面，在另一端施加 10 MPa 压力；弹性模量为 200,000 MPa，泊松比为 0。检查 STEP 回读的实体、体积、包围盒和端面面积，核对文件摘要与端面映射。两个求解器使用同一 C3D10 网格：1,628 个节点、782 个单元、最小 `minSICN` 为 0.33579，保留 294 个孔壁内点。

| 检查 | 判据 | 实测 |
| --- | --- | --- |
| 逐节点位移参考 | 相对解析位移向量的最大绝对误差 ≤ 10⁻⁶ mm | CalculiX 2.23：1.863 × 10⁻⁷ mm；Abaqus/Standard 2023：1.860 × 10⁻⁷ mm |
| 双后端位移 | 同标签节点位移差向量的最大模长 ≤ 10⁻⁶ mm | 4.996 × 10⁻⁹ mm |
| 固定端反力 | 轴向合力相对解析值 1,507.964 N 的误差 ≤ 1% | CalculiX：1,508.1317 N；Abaqus：1,508.1318 N |
| 本机冷恢复 | 作业及引用无丢失，源文件、选面、原生结果和归档字段一致 | 2 个作业、41 条引用；摘要与清单校验通过 |

同一贯穿孔网格使用 `--cad-multistep` 运行满载、半载、卸载和再加载。四个解帧均覆盖 146 个固定节点的 438 个平动自由度，[逐节点反力对照](#verify-nodal-reactions)的最大分量差为 4.987 × 10⁻⁵ N。

浏览器使用 4 个面、1,966 个预览顶点和 3,932 个三角片，核对键盘定位、端面点选、孔中心留空和用途确认。恢复后通过浏览器读取每个作业的 3,128 个原生应力样本，核对 CalculiX `DAT stresses EALL` 和 Abaqus ODB `S` 的样本坐标、分量及剪切约定。该检查独立于节点位移对照。

#### 共节点异材 BREP 多步静力 {#verify-studio-cad-partition}

```powershell
python scripts/studio_http_smoke.py --cad-partition --cad-multistep --cad-browser --calculix $ccx --abaqus $abaqus --output-dir "$evidence/studio-cad-load-history"
python -m mechagent.cli verify-evidence --require-provenance "$evidence/studio-cad-load-history/manifest.json"
```

沿 X 轴连接长 12 mm 和 8 mm 的两个实体，截面均为 8 mm × 8 mm。两段弹性模量分别为 200,000 MPa 和 80,000 MPa，泊松比为 0。起端固定，末端基准面压力为 10 MPa。两后端的物理案例和网格摘要一致。C3D10 网格含 1,815 个节点、944 个单元和 105 个界面共用节点，最小 `minSICN` 为 0.30632。归档包含每步解帧，Abaqus 同时保存各步初始帧。

| 分析步 | 载荷比例 | 累计伪时间 | 端面位移参考值（mm） | 反力参考值（N） | 双后端最大节点位移差（mm） |
| --- | ---: | ---: | ---: | ---: | ---: |
| `load` | 1 | 0.25 | −0.0016 | 640 | 4.987 × 10⁻⁹ |
| `half` | 0.5 | 0.75 | −0.0008 | 320 | 4.999 × 10⁻¹⁰ |
| `unload` | 0 | 0.875 | 0 | 0 | 2.668 × 10⁻¹⁷ |
| `reload` | 0.75 | 1.5 | −0.0012 | 480 | 4.992 × 10⁻⁹ |

CalculiX 2.23 和 Abaqus/Standard 2023 的全节点位移向量对解析场的最大误差分别为 5.013 × 10⁻⁹ mm 和 5.804 × 10⁻¹¹ mm，公差为 2 × 10⁻⁸ mm；双后端位移差采用同一公差。支撑合反力误差以参考合力的 1% 和 10⁻⁶ N 中的较大值为限。每个解帧各有 3,776 个原生积分点，按归属实体与解析场比较六分量；应力和应变误差上限分别为 0.002 MPa 和 2 × 10⁻⁸，实测最大误差为 2.707 × 10⁻¹¹ MPa 和 5.937 × 10⁻¹²。

支承反力对照覆盖 105 个固定节点的 315 个平动自由度，四步均通过，最大分量差为 4.833 × 10⁻⁵ N。

浏览器完成面、材料、连接和载荷序列确认。本机冷恢复保留 2 个终态作业、50 条对象引用及对应的 43 个唯一对象。恢复后，HTTP 接口和浏览器分别核对各步的位移、原生积分点和工程评价。各结束帧的生产反力平衡通过，通用参考解为未验证；试件解析场的误差单独记录。Abaqus 初始帧不显示校核数值。

### Abaqus 独立工具检查

```powershell
$check = python scripts/run_abaqus_smoke.py --abaqus $abaqus --output-dir "$evidence/abaqus-independent" | Out-String | ConvertFrom-Json
python -m mechagent.cli verify-evidence --require-provenance $check.manifest
python scripts/audit_abaqus_license.py --abaqus $abaqus --output "$evidence/abaqus-license-audit/manifest.json"
```

每个 `abaqus-independent/RUN_*/` 独立保存 CAE 建模脚本、INP、ODB、STA、日志、原生读数 `native-result.json` 和参考校核 `result.json`。`manifest.json` 关联原生输入输出、ODB 记录的求解器版本与校核状态。进程失败或必需文件缺失时保留诊断并返回非零退出码。本机 Abaqus 2023 使用 189 个节点和 80 个单元，轴向位移 0.000476190471 mm，相对误差约 1.071×10⁻⁸，平均 S11 为 1 MPa。完成判定使用 STA 成功标记、锁释放及有效 ODB 字段。许可证审计只记录只读探针状态及摘要；本机 FlexNet 服务与 vendor daemon 的状态检查通过，跨主机可用性和集群容量需在部署环境验收。

### CAD 区域、网格质量与收敛

```powershell
python scripts/run_cad_topology_case.py --generate-box --calculix $ccx --output-dir "$evidence/cad-box"
python scripts/run_cad_topology_case.py --generate-hole-box --calculix $ccx --output-dir "$evidence/cad-hole"
python scripts/run_mesh_convergence.py --case-id TC-01 --calculix $ccx --output-dir "$evidence/beam-convergence"
python scripts/run_cad_mesh_convergence.py --generate-box --calculix $ccx --output-dir "$evidence/cad-convergence" --seed-size 20 --seed-size 10 --seed-size 5 --reference 0.0047619048 --reference-tolerance 0.03
python scripts/run_cad_mesh_convergence.py --generate-box --calculix $ccx --output-dir "$evidence/cad-local-reference" --seed-size 20 --seed-size 10 --local-size-field root:4:12 --stabilization-tolerance 0.02 --reference 0.0047619048 --reference-tolerance 0.03
```

各档单元数须随网格加密严格递增。CAD 位移算例核对各档网格文件的 SHA-256，重复网格判为失败。各档使用相同的质量指标、阈值和区域名称，区域内的节点数可随加密变化。导入的 CAD 源文件随算例归档，各档共用几何、拓扑、区域及局部尺寸约定。

实体块的评价量是端面全体节点在全局 x 方向的位移算术平均值，单位为 mm。节点标签重复、缺少位移或分量无效时，该档失败。收敛报告分别核对末两档平均值的相对变化和末档对参考值的误差。实体块参考位移为 `pL/E`，其中 `p=10 MPa`、`L=100 mm`、`E=210000 MPa`。

| 案例 | 网格尺寸（mm） | 末档节点/单元 | 末两档相对变化 | 末档参考误差 | 状态 |
| --- | --- | ---: | ---: | ---: | --- |
| TC-01 梁 | 40、20、10、5 | 201/200 | 0.002014% | 0.1031% | 通过 |
| CAD 实体块 | 20、10、5 | 1222/4866 | 0.4306% | 1.3726% | 通过 |
| CAD 实体块，根部局部加密 | 20、10 | 453/1423 | 0.009543% | 1.3323% | 通过 |
| CAD 实体块，粗网格 | 200、199 | 30/64 | 0.0000433% | 3.0232% | 失败：两档均为 64 个单元，参考误差超过 3% |

贯穿孔报告可用 `--generate-hole-box` 评估网格稳定性；未提供独立参考值时，收敛结论为 `unverified`。复杂装配和不同网格器的质量指标需要分别验收。

### CAD 多区域静力

```powershell
python scripts/run_cad_topology_case.py --generate-box --verify-face-boundaries --calculix $ccx --abaqus $abaqus --output-dir "$evidence/cad-boundaries/biaxial"
python scripts/run_cad_topology_case.py --generate-hole-box --verify-face-boundaries --calculix $ccx --abaqus $abaqus --output-dir "$evidence/cad-boundaries/perforated"
```

两个算例采用 100×40×30 mm 矩形外形和三个面上的独立法向零位移约束。双向拉伸在 X+ 面施加 10 MPa 牵引，在 Y+ 面施加 15,000 N 合力。贯穿孔算例在 Z+ 面施加 10 MPa 牵引，孔半径为 8 mm。两者都使用满载、半载、卸载三个静力步。独立参考采用均匀应力的线弹性解，分别核对节点位移、应力、总内能和输入合力；支撑反力另与离散荷载平衡。

CalculiX 2.23 与 Abaqus 2023 分别通过三个分析步的参考值检查，两个后端的逐步节点位移幅值对照通过。满载结果如下，误差取双后端中较大值：

| 算例 | C3D4 节点/单元 | CAD / 网格受载面积（mm²） | 最大位移误差（mm） | 最大相对合力残差 |
| --- | ---: | --- | ---: | ---: |
| 双向拉伸 | 200 / 560 | X+: 1200 / 1200；Y+: 3000 / 3000 | 6.67×10⁻⁹ | 4.00×10⁻⁷ |
| 贯穿孔轴向加载 | 439 / 1377 | Z+: 3798.938 / 3824.870 | 1.51×10⁻⁵ | 6.48×10⁻⁸ |

贯穿孔网格的受载面积比精确 CAD 面积大 0.683%，满载 INP 的 Z 向合力为 38,248.697 N。反力平衡以该离散合力为基准，CAD 面积和理论合力单独校核。清单位于 `cad-boundaries/biaxial/manifest.json` 和 `cad-boundaries/perforated/manifest.json`。应力按两端各自的原生字段核对参考解；逐步位移对照不证明积分点等价。

### 厚壁圆筒内压

```powershell
python scripts/run_cad_topology_case.py --generate-pressure-sector --seed-size 1.75 --calculix $ccx --abaqus $abaqus --output-dir "$evidence/native-integration-points/pressure-sector"
```

四分之一圆筒的内径为 30 mm，外径为 60 mm，轴向长度为 12 mm；两切面施加对称位移约束，两端限制轴向位移。内壁压力依次为 10 MPa、5 MPa 和 0。Lamé 平面应变解给出满载内壁径向位移 0.001361905 mm、总内能 1.9253475 N·mm；几何投影给出 X、Y 向各 1,800 N 的满载合力。

| 网格尺寸（mm） | 节点 / C3D4 单元 | 满载最大节点位移误差（mm） | CalculiX 节点应力 RMS（MPa） | Abaqus 积分点应力 RMS（MPa） | 判定 |
| --- | ---: | ---: | ---: | ---: | --- |
| 2.5 | 631 / 2252 | 3.77×10⁻⁵ | 0.4261 | 0.6322 | 积分点应力超过阈值 |
| 1.75 | 1478 / 6049 | 1.96×10⁻⁵ | 0.2875 | 0.4711 | 两个后端通过 |

应力 RMS 指六个全局应力分量对解析解的均方根误差，满载阈值为 0.5 MPa。位移阈值为内壁参考位移的 4%，内能相对误差阈值为 5%。1.75 mm 网格的两端总内能均约为 1.905329 N·mm，满载最大合力残差为 2.73×10⁻⁴ N。三步节点位移幅值逐点对照通过，满载最大绝对差为 4.93×10⁻⁹ mm。清单位于 `cad-boundaries/pressure-sector-1p75mm/manifest.json` 和 `cad-boundaries/pressure-sector/manifest.json`；判定适用于所记录的线弹性 C3D4 网格、边界条件和工具版本。

### 共节点材料分区 {#verify-cad-material-partition}

```powershell
python scripts/run_cad_topology_case.py --generate-material-partition --seed-size 1.8 --calculix $ccx --abaqus $abaqus --output-dir "$evidence/native-integration-points/material-partition"
```

参考几何由长 12 mm 和 8 mm 的两个实体串联，截面均为 5×5 mm。两段弹性模量为 210,000 MPa 和 70,000 MPa，泊松比均为 0。端面施加 10 MPa 轴向牵引；满载合力为 250 N，界面与受载端的轴向位移分别为 0.000571429 mm 和 0.001714286 mm，总内能为 0.214285714 N·mm。半载和卸载使用同一网格与约束。

Gmsh 4.15.2 的 1.8 mm 和 2.4 mm 网格分别含 252/702 和 193/504 个节点/单元，两档均保留 20 个共享面节点。CalculiX 2.23 和 Abaqus 2023 在两档网格上均通过三个分析步。下表为各步中的最大误差：

| 网格尺寸（mm） | 后端 | 节点位移（mm） | 分区应力（MPa） | 总内能（N·mm） | 反力合力残差（N） |
| ---: | --- | ---: | ---: | ---: | ---: |
| 1.8 | CalculiX 2.23 | 4.48×10⁻⁹ | 9.35×10⁻¹² | 1.43×10⁻⁸ | 8.00×10⁻⁵ |
| 1.8 | Abaqus 2023 | 5.39×10⁻¹¹ | 1.10×10⁻¹¹ | 2.13×10⁻⁹ | 1.91×10⁻⁶ |
| 2.4 | CalculiX 2.23 | 4.84×10⁻⁹ | 9.48×10⁻¹² | 1.43×10⁻⁸ | 2.00×10⁻⁵ |
| 2.4 | Abaqus 2023 | 5.73×10⁻¹¹ | 1.12×10⁻¹¹ | 2.13×10⁻⁹ | 4.00×10⁻¹¹ |

位移、应力和总内能的绝对误差阈值分别为 2×10⁻⁸ mm、2×10⁻³ MPa 和 2×10⁻⁶ N·mm。应力误差使用六分量差的范数；CalculiX 读取各段独有节点，Abaqus 读取各段 C3D4 积分点。FRD 和 ODB 的单元连接与输入网格一致，FRD 的材料编号与 INP 分区一致。三步节点位移幅值对照通过。清单位于 `cad-material-partition-1p8mm/manifest.json` 和 `cad-material-partition-2p4mm/manifest.json`；第二档使用 `--seed-size 2.4`。

### 原生积分点对照

以上两条圆筒与材料分区命令分别在同一 C3D4 网格上运行 CalculiX 2.23 和 Abaqus/Standard 2023。满载、半载和卸载各含一个求解帧。`integration_point_comparison` 比较同一帧的全局应力、张量应变和应变能密度；坐标距离容差为 10⁻⁴ mm，场量相对容差为 5×10⁻⁵，绝对容差为 2×10⁻⁷（按字段声明的单位）。表中差值取三个求解帧的最大绝对值。

| 算例 | 每帧积分点数 | 坐标差（mm） | 应力分量差（MPa） | 应变分量差 | 应变能密度差（N/mm²） |
| --- | ---: | ---: | ---: | ---: | ---: |
| 厚壁圆筒，1.75 mm | 6049 | 8.78×10⁻⁶ | 5.60×10⁻⁶ | 8.49×10⁻¹² | 5.29×10⁻¹⁰ |
| 共节点材料分区，1.8 mm | 702 | 5.55×10⁻⁶ | 6.27×10⁻¹⁴ | 4.13×10⁻¹¹ | 3.55×10⁻¹¹ |

两个算例的积分点覆盖与逐帧对照均通过。圆筒满载对应 Lamé 解的积分点应力 RMS 在两端均为 0.4711 MPa；材料分区满载的最大积分点应力误差为 1.10×10⁻¹¹ MPa。独立参考校核与跨后端差值分别记录。各算例的 `manifest.json` 关联 INP、FRD、DAT、ODB、提取结果及 SHA-256。验收范围为表中的同网格 C3D4 工况。

### 独立网格共同点比较 {#verify-common-point-displacement}

CalculiX 2.23 与 Abaqus/Standard 2023 对同一个连续模型使用不同尺寸的 Gmsh C3D4 网格。两侧连续模型摘要相同，输入网格 SHA-256 不同。共同点及取值规则见[独立网格的共同点比较](solver_mesh.md#common-point-displacement)。

```powershell
python scripts/run_cad_topology_case.py --generate-material-partition --seed-size 1.8 --abaqus-seed-size 2.4 --calculix $ccx --abaqus $abaqus --output-dir "$evidence/cad-common-points/material-partition"
python scripts/run_cad_topology_case.py --generate-pressure-sector --seed-size 1.75 --abaqus-seed-size 1.4 --calculix $ccx --abaqus $abaqus --output-dir "$evidence/cad-common-points/pressure-sector"
python scripts/run_cad_topology_case.py --generate-pressure-sector --seed-size 1.15 --abaqus-seed-size 1.0 --calculix $ccx --abaqus $abaqus --output-dir "$evidence/cad-common-points/pressure-sector-fine"
```

表内网格尺寸和单元数均按 CalculiX / Abaqus 排列。各值为满载时所选共同点的两端最大绝对差。两侧在满载、半载和卸载均通过位移、反力平衡、全网格应力和总内能校核。单元场表中的通过或失败按三个求解帧、三个物理量以及两侧解析校核判定。

| 算例与网格尺寸（mm） | 单元数 | 配对点 | 位移（mm） | 应力（MPa） | 应变 | 应变能密度（N/mm²） | 共同点单元场 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 共节点材料分区 1.8 / 2.4 | 702 / 504 | 54/54 | 4.44×10⁻⁹ | 1.20×10⁻¹¹ | 4.13×10⁻¹¹ | 3.55×10⁻¹¹ | 通过 |
| 厚壁圆筒 1.75 / 1.4 | 6049 / 11642 | 45/45 | 8.98×10⁻⁶ | 6.40 | 2.06×10⁻⁵ | 1.78×10⁻⁴ | 失败 |
| 厚壁圆筒 1.15 / 1.0 | 20542 / 30658 | 45/45 | 4.82×10⁻⁶ | 2.91 | 1.04×10⁻⁵ | 1.16×10⁻⁴ | 失败 |

| 算例 | 位移（mm；相对） | 应力（MPa；相对） | 应变（绝对；相对） | 应变能密度（N/mm²；相对） |
| --- | --- | --- | --- | --- |
| 共节点材料分区 | 2×10⁻⁸；0.01% | 0.002；0.02% | 2×10⁻⁸；0.02% | 2×10⁻⁷；0.04% |
| 厚壁圆筒 | 3×10⁻⁶；3% | 0.3；12% | 2×10⁻⁶；12% | 8×10⁻⁶；22% |

单元场的坐标校验容差为 10⁻⁴ mm。材料分区以两段线弹性实体的轴向拉伸为参考；厚壁圆筒以 Lamé 平面应变解为参考。两者均在共同点位置用各向同性 Hooke 定律计算应变，按 σ:ε/2 计算应变能密度。圆筒的满载应力最大相对差为 42.6% 和 20.2%；1.15 / 1.0 mm 网格对解析应力的最大相对误差分别为 15.5% 和 10.1%。1.2 mm 的 CalculiX 网格最小 `min_sicn` 为 0.299653，低于 0.3，未进入求解。

`manifest.json` 中的 `common_point_comparison` 记录位移对照，`common_point_element_comparison` 记录每个点的单元、原生积分点坐标和逐场误差，`common_point_element_reference` 记录各侧与解析解的差值。`backends` 保存工具结果及参考校核，`mesh` 和 `abaqus_discretization` 保存离散模型和摘要。

对已有的后端结果对象使用：

```powershell
python scripts/compare_backends.py --left left.json --right right.json --left-backend calculix --right-backend abaqus --field-source sampled_element_fields --steps --points points.json --element-tolerances tolerances.json --output comparison.json
```

后端结果对象位于 `backends.<solver>.result`；使用 `--separate-results` 时读取清单 `result_artifacts` 索引的文件。点集文件为 `{"points": [...]}`，每项包含 `point_id`、`part_id` 和 `xyz`。容差文件包含 `coordinate`（mm）及 `stress`、`strain`、`strain_energy_density` 三个对象，各有 `absolute` 和 `relative`。仅比较位移时选择 `sampled_displacement`，使用 `--absolute` 和 `--relative`，省略 `--element-tolerances`。省略 `--steps` 时只比较最终求解帧。

### 厚壁圆筒加密与边配对 {#verify-cad-local-refinement}

CalculiX 2.23、Abaqus/Standard 2023 和 Gmsh 4.15.2 使用同一份 1/4 圆筒 STEP。在对照组和配对组内，均匀网格与一档加密使用相同的全局尺寸，二档减小全局尺寸并加强内壁加密。各档使用 Netgen 体网格优化及相同的 45 个共同点，采样环半径为 18、22.5 和 27 mm。应力按张量范数比较；同一点同时超过 0.3 MPa 和 12% 时计为超限。最大绝对与相对差分别统计。

```powershell
$unpaired = "$evidence/cad-pressure-local-refinement"
$paired = "$evidence/cad-pressure-matched-edges"
$tools = @('--calculix', $ccx, '--abaqus', $abaqus, '--cad-volume-optimization', 'netgen', '--separate-results')
python scripts/run_cad_topology_case.py --generate-pressure-sector @tools --seed-size 1.35 --abaqus-seed-size 1.25 --output-dir "$unpaired/uniform-control"
$cad = "$unpaired/uniform-control/pressure_sector.step"
New-Item -ItemType Directory -Path $paired | Out-Null
@'
[
  {
    "reference_topology_id": "topology-1d-4552a33e68f25545-0001",
    "target_topology_id": "topology-1d-fc6945d1674535f4-0003",
    "translation": [0, 0, 12]
  }
]
'@ | Set-Content -Encoding ascii -LiteralPath "$paired/curve-pairs.json"
$pair = @('--curve-pairs', "$paired/curve-pairs.json")
python scripts/run_cad_topology_case.py --pressure-sector-cad $cad @tools @pair --seed-size 1.35 --abaqus-seed-size 1.25 --output-dir "$paired/uniform-control"
foreach ($study in $unpaired, $paired) {
    $meshOptions = @()
    if ($study -eq $paired) { $meshOptions = $pair }
    python scripts/run_cad_topology_case.py --pressure-sector-cad $cad @tools @meshOptions --seed-size 1.35 --abaqus-seed-size 1.25 --local-size-field bore:0.70:12 --abaqus-local-size-field bore:0.65:15 --output-dir "$study/level-1"
    python scripts/run_cad_topology_case.py --pressure-sector-cad $cad @tools @meshOptions --seed-size 1.15 --abaqus-seed-size 1.10 --local-size-field bore:0.55:14 --abaqus-local-size-field bore:0.50:15 --output-dir "$study/level-2"
    foreach ($backend in 'calculix', 'abaqus') {
        python scripts/run_cad_mesh_convergence.py sampled --backend $backend `
            --run-manifest "$study/uniform-control/manifest.json" --run-manifest "$study/level-1/manifest.json" --run-manifest "$study/level-2/manifest.json" `
            --points "$study/uniform-control/points.json" --element-tolerances "$study/uniform-control/element-tolerances.json" --output-dir "$study/sampled-$backend"
    }
}
```

`curve-pairs.json` 中的 ID 对应此 STEP 的底部和顶部内圆弧。配对规则见[网格生成与质量门禁](solver_mesh.md)。以下网格和解析误差按 CalculiX / Abaqus 排列。数值取满载帧。

| 网格档位 | 内圆弧配对 | 单元数 | 最小 `minSICN` | 双后端应力最大差（MPa；相对） | 超限点 / 45 | 共同点解析应力最大相对误差 |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| 均匀 | 无 | 12770 / 15217 | 0.517 / 0.488 | 4.122；28.44% | 11 | 18.36% / 14.50% |
| 一档 | 无 | 26189 / 35809 | 0.482 / 0.432 | 1.736；15.15% | 1 | 9.43% / 9.37% |
| 二档 | 无 | 48785 / 62558 | 0.435 / 0.451 | 1.754；12.007% | 1 | 8.17% / 7.19% |
| 均匀 | 有 | 12650 / 15178 | 0.464 / 0.451 | 3.176；22.38% | 11 | 14.95% / 14.46% |
| 一档 | 有 | 25985 / 35955 | 0.438 / 0.492 | 2.242；15.72% | 5 | 9.47% / 10.01% |
| 二档 | 有 | 48557 / 62252 | 0.441 / 0.465 | 1.636；11.04% | 0 | 8.69% / 6.91% |

**离散载荷。** 圆筒内压由内壁三角片的法向面积向量积分为节点力。上下内圆弧分段不一致时，两端折线的投影面积差形成轴向合力。未配对的一档、二档满载轴向合力分别为 −0.128 / −0.098 N 和 −0.085 / −0.078 N，超过 0.005 N 绝对阈值。配对三档的节点对数为 19 / 20、32 / 35、40 / 44，最大坐标平移偏差小于 4×10⁻¹⁵ mm，轴向合力绝对值均小于 10⁻¹² N。两组各档的反力平衡与共同点位移对照均通过。

**双后端场量。** 两组的一档、二档均通过共同点解析校核。未配对各档和配对均匀、一档的满载、半载应力对照失败；未配对二档的唯一超限点 `p13` 位于半径 18 mm 采样环。配对二档的 45 个点在满载、半载和卸载均通过位移、应力、应变和应变能密度对照。配对一档比未配对一档的超限点更多，场量误差需独立于载荷校核判定。

| 内圆弧配对 | 同后端相邻网格 | CalculiX 满载应力最大差（MPa；相对） | Abaqus 满载应力最大差（MPa；相对） |
| --- | --- | ---: | ---: |
| 无 | 均匀 → 一档 | 2.816；19.42% | 2.919；19.87% |
| 无 | 一档 → 二档 | 1.898；13.09% | 1.667；14.17% |
| 有 | 均匀 → 一档 | 2.412；16.93% | 3.014；19.89% |
| 有 | 一档 → 二档 | 1.941；13.61% | 1.718；12.26% |

**同后端稳定性。** 两组的相邻网格在满载、半载均有应力超限。配对一档与二档之间，CalculiX 超限点 `p12`、`p32` 位于半径 18、27 mm，Abaqus 超限点 `p07` 位于半径 18 mm，三个点的最大差值分量均为 σₓₓ。逐帧差值、容纳单元和原生积分点坐标保存在各组 `sampled-calculix/convergence.json` 和 `sampled-abaqus/convergence.json`。各档清单可用 `mechagent verify-evidence <manifest> --require-provenance` 复核；文件完整性与数值评价分别判定。

#### 配对均匀尺寸序列

以配对组的 `uniform-control` 为粗档，全局尺寸逐档乘以 0.75，两侧均不使用局部尺寸场。CAD、边配对、体网格优化和点集保持一致。

```powershell
$study = "$paired/uniform-series"
python scripts/run_cad_topology_case.py --pressure-sector-cad $cad @tools @pair --seed-size 1.0125 --abaqus-seed-size 0.9375 --output-dir "$study/level-2"
python scripts/run_cad_topology_case.py --pressure-sector-cad $cad @tools @pair --seed-size 0.759375 --abaqus-seed-size 0.703125 --output-dir "$study/level-3"
foreach ($backend in 'calculix', 'abaqus') {
    python scripts/run_cad_mesh_convergence.py sampled --backend $backend `
        --run-manifest "$paired/uniform-control/manifest.json" --run-manifest "$study/level-2/manifest.json" --run-manifest "$study/level-3/manifest.json" `
        --points "$paired/uniform-control/points.json" --element-tolerances "$paired/uniform-control/element-tolerances.json" --output-dir "$study/sampled-$backend"
}
```

| 网格档位 | 单元数（CalculiX / Abaqus） | 最小 `minSICN` | 双后端满载应力最大差（MPa；相对） | 超限点 / 45 | 共同点解析应力最大相对误差 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 中档 | 27984 / 34776 | 0.479 / 0.485 | 2.648；18.39% | 5 | 13.36% / 8.35% |
| 细档 | 63744 / 79556 | 0.472 / 0.465 | 1.652；11.34% | 0 | 9.94% / 7.63% |

中档、细档的满载轴向合力绝对值均小于 10⁻¹² N，反力平衡在三个载荷状态均通过。中档的共同点解析校核和双后端应力对照失败；细档的共同点解析校核和双后端场量对照通过。

| 同后端相邻网格 | CalculiX 满载应力最大差（MPa；相对） | Abaqus 满载应力最大差（MPa；相对） |
| --- | ---: | ---: |
| 粗 → 中 | 3.492；24.25% | 2.137；14.78% |
| 中 → 细 | 2.861；18.94% | 2.064；13.89% |

两组相邻比较在满载、半载均超限。中档到细档之间，CalculiX 在半径 18、22.5 mm 的采样环有 5 点超限，Abaqus 在半径 18 mm 的采样环有 2 点超限，最大差值分量为 σₓₓ 或 σᵧᵧ。局部加密和均匀加密的细档均可通过双后端对照，两个序列的同后端应力稳定性均未通过。

对两个配对序列的最后一组相邻网格，取满载各超限点差值最大的应力分量。在两侧原生积分点分别计算该分量的 Lamé 解，坐标变化对应的差值绝对值不超过 0.15 MPa；求解值差的绝对值为 0.74–1.94 MPa，扣除解析位置差后的绝对残差为 0.64–1.97 MPa。原生积分点的位置差不能解释这些点的网格差值。

#### C3D4 原生积分点应力 {#verify-cad-native-stress}

沿用配对组的 STEP、内圆弧配对和均匀尺寸序列。试件内、外半径为 15、30 mm，高 12 mm；三步压力为 10、5、0 MPa。两档内壁加密均在 5 mm 影响距离内设置局部尺寸，CalculiX 2.23 和 Abaqus/Standard 2023 在各档共用同一份 C3D4 网格。原生应力按[参考评价契约](solver_mesh.md#cad-native-stress-reference)核对，每档覆盖全部单元积分点。内壁带外缘为 18 mm，坐标容差为 10⁻⁴ mm，全域等权 RMS 上限取内压的 5% 与 10⁻⁵ MPa 中的较大值。

```powershell
$stress = "$evidence/cad-pressure-native-stress"
$uniform = "$paired/uniform-series"
python scripts/run_cad_topology_case.py --pressure-sector-cad $cad @tools @pair --seed-size 0.759375 --local-size-field bore:0.42:5 --timeout 900 --output-dir "$stress/cases/bore-refined"
python scripts/run_cad_topology_case.py --pressure-sector-cad $cad @tools @pair --seed-size 0.6 --local-size-field bore:0.34:5 --timeout 900 --output-dir "$stress/cases/bore-fine"
$fineLevels = @('--run-manifest', "$uniform/level-3/manifest.json", '--run-manifest', "$stress/cases/bore-refined/manifest.json", '--run-manifest', "$stress/cases/bore-fine/manifest.json")
python scripts/run_cad_mesh_convergence.py native-stress --backend calculix --run-manifest "$paired/uniform-control/manifest.json" --run-manifest "$uniform/level-2/manifest.json" @fineLevels --output-dir "$stress/analytic-c3d4"
python scripts/run_cad_mesh_convergence.py sampled --backend calculix @fineLevels --points "$paired/uniform-control/points.json" --element-tolerances "$paired/uniform-control/element-tolerances.json" --output-dir "$stress/sampled-c3d4"
python -m mechagent.cli verify-evidence --require-provenance "$stress/analytic-c3d4/manifest.json"
python -m mechagent.cli verify-evidence --require-provenance "$stress/sampled-c3d4/manifest.json"
```

满载 CalculiX 原生积分点误差如下。RMS 使用体积权重；P95 和峰值为每点六分量绝对误差中最大值的统计。三步的积分点覆盖均完整，全域等权 RMS 均符合参考上限。

| 全局 / 内壁局部尺寸 (mm) | 单元 = 每帧积分点 | 最小 `minSICN` | 全域 RMS (MPa) | 内壁带 RMS (MPa) | 全域 P95 / 峰值 (MPa) |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1.35 / — | 12,650 | 0.4637 | 0.3289 | 0.6285 | 1.2851 / 2.5636 |
| 1.0125 / — | 27,984 | 0.4787 | 0.2440 | 0.4678 | 0.9462 / 2.1792 |
| 0.759375 / — | 63,744 | 0.4717 | 0.1874 | 0.3631 | 0.7262 / 1.7261 |
| 0.759375 / 0.42 | 98,050 | 0.3674 | 0.1449 | 0.2483 | 0.5188 / 1.3669 |
| 0.6 / 0.34 | 185,810 | 0.4815 | 0.1165 | 0.1979 | 0.4161 / 0.9378 |

两档加密网格的满载离散合力均约为 `(1800, 1800, 0)` N，反力平衡及同网格原生应力、应变和应变能密度对照在三步均通过。满载双后端最大应力分量差分别为 5.84×10⁻⁶、5.82×10⁻⁶ MPa。最细档的满载全域等权 RMS 两端均为 0.1384 MPa。

CalculiX 的 0.759375 mm 均匀档和两档内壁加密组成三档序列。同一 45 点上，两对相邻网格的满载最大应力张量差分别为 1.717 MPa（11.69%）和 1.222 MPa（8.61%）；应力、应变和应变能密度均在三个求解步满足原容差。稳定性结论适用于该序列的指定点集和帧；曲面跨单元族的严格全域覆盖见[整网格场传递](#verify-cad-mesh-transfer)。

### C3D10 曲面实体 {#verify-cad-quadratic}

二次单元的解析探针在同一个十节点四面体上施加二次位移。CalculiX 与 Abaqus 的四个原生积分点应力对解析解的最大六分量向量误差分别为 1.38×10⁻⁴ MPa 和 2.70×10⁻⁵ MPa，限值为 0.001 MPa。节点连接从 FRD 与 ODB 核对，坐标分别取自 DAT 与 ODB。原始输入及结果位于 `cad-quadratic-contract/native-point-probe`，复核记录位于 `cad-quadratic-contract/native-point-verification/manifest.json`。

厚壁圆筒的四分之一模型用[配对均匀序列](#verify-cad-local-refinement)的 STEP、内壁平移配对、载荷、45 点及容差。每档由两端共用一份二次网格，三个求解步分别为满载、半载和卸载。清单分别记录曲面离散载荷、反力平衡、Lamé 参考误差、同网格积分点及共同点差值。每个后端另按粗到细评估相邻网格的共同点场量。

```powershell
$study = "$evidence/cad-quadratic-contract/round-cylinder"
$cad = "$paired/uniform-control/pressure_sector.step"
$levels = @(
    @{name='coarse'; size=1.35},
    @{name='level-2'; size=1.0125},
    @{name='level-3'; size=0.759375}
)
foreach ($level in $levels) {
    python scripts/run_cad_topology_case.py --pressure-sector-cad $cad @tools @pair --element-type C3D10 --seed-size $level.size --output-dir "$study/$($level.name)"
}
foreach ($backend in 'calculix', 'abaqus') {
    python scripts/run_cad_mesh_convergence.py sampled --backend $backend `
        --run-manifest "$study/coarse/manifest.json" --run-manifest "$study/level-2/manifest.json" --run-manifest "$study/level-3/manifest.json" `
        --points "$paired/uniform-control/points.json" --element-tolerances "$paired/uniform-control/element-tolerances.json" --output-dir "$study/sampled-$backend"
}
```

同一档的 CalculiX 2.23 与 Abaqus/Standard 2023 使用相同网格。下表的 Lamé 应力误差取满载原生积分点上所有应力分量差的均方根；两端的误差在表中精度下相同。双后端最大应力差按三个求解帧取最大分量差。

| 尺寸设定 (mm) | 节点 / 单元 | 每帧积分点 | minSICN | 最小 Jacobian 行列式 (mm³) | Lamé 应力 RMS (MPa) | 双后端积分点应力差 (MPa) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1.35 | 20,164 / 12,650 | 50,600 | 0.46368 | 0.36270 | 0.009605 | 5.65×10⁻⁶ |
| 1.0125 | 42,953 / 27,984 | 111,936 | 0.47865 | 0.20703 | 0.005677 | 5.67×10⁻⁶ |
| 0.759375 | 94,983 / 63,744 | 254,976 | 0.47104 | 0.07824 | 0.003309 | 5.93×10⁻⁶ |

满载名义合力为 `(1800, 1800, 0) N`，三档轴向离散合力绝对值均小于 7×10⁻¹⁶ N。两端三个求解步的位移与内能参考校核、反力平衡、原生积分点和 45 点场量对照均通过。三档清单保存在 `cad-quadratic-contract/round-cylinder/{coarse,level-2,level-3}/manifest.json`，严格来源校验通过。

**相邻网格稳定性。** 每组相邻网格在三个求解帧对同一组 45 点检查应力、应变和能量密度，两个求解器的覆盖率均为 100%，无超限点。应力分量绝对差超过 0.3 MPa 且相对差超过 12% 时记为超限。

| 求解器 | 粗档至中档最大应力分量差 (MPa) | 中档至细档最大应力分量差 (MPa) |
| --- | ---: | ---: |
| CalculiX | 0.092960 | 0.062902 |
| Abaqus/Standard | 0.092950 | 0.062885 |

结论适用于该案例、两组相邻网格、指定点集和求解帧。逐点取值、差值和容差见 `round-cylinder/sampled-{calculix,abaqus}/convergence.json`；两个比较清单均通过严格校验。

共节点异材实体使用 `--generate-material-partition --element-type C3D10 --seed-size 2.4`，其余工具选项与[共节点材料分区](#verify-cad-material-partition)相同。网格含 1,067 个节点、504 个单元和 65 个界面共用节点。满载端面位移的解析值为 0.00171429 mm；全节点最大位移误差在 CalculiX 和 Abaqus 上分别为 4.97×10⁻⁹ mm 和 5.73×10⁻¹¹ mm。两端三个求解步的反力、分区应力、内能、原生积分点及共同点对照通过。清单位于 `cad-quadratic-contract/material-partition/manifest.json`。

### 分区应变能的跨网格校核 {#verify-partition-energy}

[串联异材实体](#verify-cad-material-partition)各段的单轴解析应变能为 `Vσ²/(2E)`。CalculiX 2.23 使用 1.8 mm 的 C3D4 网格，Abaqus/Standard 2023 使用 2.4 mm 的 C3D10 网格。两份 INP 均按分析步核对了节点载荷。两方向的场传递分别覆盖满载、半载和卸载帧，分区积分采用 2×10⁻⁶ N·mm 的绝对容差和 10⁻⁶ 的相对容差。

| 分区体积（mm³） | 弹性模量（MPa） | 每帧积分点数（CalculiX / Abaqus） | 满载解析应变能（N·mm） | 半载解析应变能（N·mm） |
| ---: | ---: | ---: | ---: | ---: |
| 300 | 210,000 | 384 / 1,136 | 0.0714285714 | 0.0178571429 |
| 200 | 70,000 | 318 / 880 | 0.1428571429 | 0.0357142857 |

两个方向各分区的积分点覆盖均为 100%。传递前后的最大分区能量差为 2.78×10⁻¹⁷ N·mm。三种积分与解析值之间的最大绝对误差为 1.14×10⁻⁸ N·mm。该算例的能量密度在每个材料分区内为常数，界面两侧取值不同。

使用[混合单元算例命令](#verify-mixed-tetrahedra)生成 `material-partition` 后，运行以下命令。报告中各积分与覆盖数的定义见[分区校核](solver_mesh.md#cad-mesh-field-transfer)。

```powershell
$caseDir = "$mixed/material-partition"
foreach ($source in 'calculix', 'abaqus') {
    $target = if ($source -eq 'calculix') { 'abaqus' } else { 'calculix' }
    python scripts/compare_backends.py transfer --source-manifest "$caseDir/manifest.json" --source-backend $source --target-manifest "$caseDir/manifest.json" --target-backend $target --displacement-tolerances "$caseDir/displacement-tolerances.json" --element-tolerances "$caseDir/element-tolerances.json" --energy-tolerance 2e-6 1e-6 --output-dir "$mixed/$source-to-$target"
}
```

同一命令对[厚壁圆筒粗网格](#verify-mixed-tetrahedra)的归档使用 `--summary-only` 复算。两个方向的目标积分点均全部配对。满载时，CalculiX → Abaqus 的映射能量比源积分低 0.001891 N·mm（0.0988%），Abaqus → CalculiX 高 0.002082 N·mm（0.1080%）。半载时能量差降为满载的四分之一。两个方向的带载帧均超出上述分区容差，卸载帧通过。曲面离散体积在两侧分别为 6361.58 和 6361.73 mm³。

### C3D4 与 C3D10 共同点比较 {#verify-mixed-tetrahedra}

CalculiX 2.23 使用 C3D4，Abaqus/Standard 2023 使用 C3D10。每组复用同一 CAD、材料、区域、载荷和分析步，并用 Gmsh 4.15.2 分别生成网格。异材实体每个分区取 27 个内部点；圆筒按[加密与边配对](#verify-cad-local-refinement)的 45 个共同点取值。

```powershell
$mixed = "$evidence/cad-mixed-tetrahedra"
$backends = @('--calculix', $ccx, '--abaqus', $abaqus, '--separate-results')
$elements = @('--element-type', 'C3D4', '--abaqus-element-type', 'C3D10')
python scripts/run_cad_topology_case.py --generate-material-partition @backends @elements --seed-size 1.8 --abaqus-seed-size 2.4 --output-dir "$mixed/material-partition"
$cad = "$evidence/cad-pressure-matched-edges/uniform-control/pressure_sector.step"
$pairs = "$evidence/cad-pressure-matched-edges/curve-pairs.json"
$curved = @('--pressure-sector-cad', $cad, '--curve-pairs', $pairs, '--cad-volume-optimization', 'netgen')
python scripts/run_cad_topology_case.py @curved @backends @elements --seed-size 0.759375 --abaqus-seed-size 1.0125 --output-dir "$mixed/pressure-sector"
python scripts/run_cad_topology_case.py @curved @backends @elements --seed-size 1.35 --output-dir "$mixed/pressure-sector-coarse"
```

下表尺寸和单元数按 CalculiX / Abaqus 排列，误差取满载帧。

| 算例 | 尺寸（mm） | 单元数 | 配对点 | 位移最大差（mm） | 应力最大差（MPa；相对） | 单元场 |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| 共节点异材实体 | 1.8 / 2.4 | 702 / 504 | 54 / 54 | 4.44×10⁻⁹ | 4.06×10⁻¹²；4.06×10⁻¹¹% | 通过 |
| 厚壁圆筒 | 0.759375 / 1.0125 | 63744 / 27984 | 45 / 45 | 2.27×10⁻⁶ | 1.374；9.78% | 通过 |
| 厚壁圆筒粗网格 | 1.35 / 1.35 | 12650 / 12650 | 45 / 45 | 7.05×10⁻⁶ | 2.155；14.94% | 应力失败 |

各组的反力平衡和共同点位移均通过。粗网格在满载和半载各有 6 个应力点超限，满载解析应力的最大相对误差为 14.95% / 0.722%；较细网格为 9.94% / 0.316%。三个载荷状态的应变和应变能密度均符合[共同点容差](#verify-common-point-displacement)。清单记录 CAD 和网格摘要、两侧取值方式、各帧分区覆盖及解析误差；点集、容差和 `results/` 提供复算输入。结论覆盖指定网格和点集。

### CAD 整网格场传递 {#verify-cad-mesh-transfer}

命令从求解归档读取实际 INP 和三步原生结果，按[整网格场传递契约](solver_mesh.md#cad-mesh-field-transfer)对照节点位移、应力、应变和应变能密度。表面位移的对应距离上限为 0.02 mm。以下两个方向使用[内壁加密档](#verify-cad-native-stress)的 185,810 个 C3D4 和[独立圆筒网格](#verify-mixed-tetrahedra)的 27,984 个 C3D10。

```powershell
$archive = "$mixed/pressure-sector"
$linear = "$stress/cases/bore-fine/manifest.json"
$quadratic = "$archive/manifest.json"
$tolerances = @('--displacement-tolerances', "$archive/displacement-tolerances.json", '--element-tolerances', "$archive/element-tolerances.json", '--boundary-distance-mm', '0.02')
$transfer = "$evidence/mesh-transfer"
python scripts/compare_backends.py transfer --source-manifest $linear --source-backend calculix --target-manifest $quadratic --target-backend abaqus @tolerances --output-dir "$transfer/c3d4-to-c3d10"
python scripts/compare_backends.py transfer --source-manifest $quadratic --source-backend abaqus --target-manifest $linear --target-backend calculix @tolerances --output-dir "$transfer/c3d10-to-c3d4"
foreach ($direction in @('c3d4-to-c3d10', 'c3d10-to-c3d4')) {
    python -m mechagent.cli verify-evidence --require-provenance "$transfer/$direction/manifest.json"
}
```

复算其余组合时，两个清单都指向对应的 `$mixed/pressure-sector`、`$mixed/pressure-sector-coarse` 或 `$mixed/material-partition`，并使用该归档的容差和独立输出目录。比较为 `failed` 或 `unverified` 时退出码为 1，仍保存覆盖和原因。清单校验只检查证据完整性。

CalculiX 2.23 和 Abaqus/Standard 2023 的异材实体网格映射 10 个外表面和 1 个共享面，各档圆筒映射 6 个外表面。表中点数为每帧数量；三个单元场均在全部目标积分点配对。圆筒应力的绝对容差为 0.3 MPa、相对容差为 12%，两者同时超限时计为超差。应力超差数按满载 / 半载列出，卸载步无超差。

| 算例 | 源 → 目标 | 同坐标位移配对 / 计划 | 表面位移配对 / 域外；最大距离（mm） | 积分点 | 应力超差 | 整网格判定 |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| 共节点异材实体 | CalculiX → Abaqus | 1067 / 1067 | — | 2016 | 0 / 0 | 通过 |
| 共节点异材实体 | Abaqus → CalculiX | 252 / 252 | — | 702 | 0 / 0 | 通过 |
| 圆筒粗网格 | CalculiX → Abaqus | 18879 / 20164 | 1285 / 1285；0.01033 | 50600 | 3000 / 3000 | 失败 |
| 圆筒粗网格 | Abaqus → CalculiX | 2970 / 2970 | — | 12650 | 549 / 549 | 失败 |
| 圆筒较细网格 | CalculiX → Abaqus | 39796 / 42953 | 3157 / 3157；0.002703 | 111936 | 4 / 4 | 失败 |
| 圆筒较细网格 | Abaqus → CalculiX | 11966 / 13206 | 1240 / 1240；0.00001286 | 63744 | 1 / 1 | 失败 |
| 圆筒内壁加密 | CalculiX → Abaqus | 39786 / 42953 | 3167 / 3167；0.001813 | 111936 | 0 / 0 | 未验证 |
| 圆筒内壁加密 | Abaqus → CalculiX | 34755 / 36682 | 1927 / 1927；0.00001307 | 185810 | 0 / 0 | 未验证 |

各档已配对位移均满足容差。内壁加密档三个求解步的应力、应变和应变能密度全覆盖且无超差；两个方向的满载体积加权应力差 RMS 分别为 0.325 和 0.292 MPa。全部源域外节点通过表面位移对照，严格同坐标位移仍有缺项，整网格判为未验证。

粗档 CalculiX → Abaqus 满载和半载各有 19 个应变点和 1 个能量密度点超差。该方向以 Lamé 解复核满载应力超差点：C3D4 与 C3D10 的最大张量误差在粗档为 3.683 / 0.147 MPa，在较细档为 2.114 / 0.054 MPa。较细档 45 个共同点的通过结论限于该点集。

八个方向合计 2,098,923 条逐点记录。各方向的 `manifest.json` 记录取值的源、目标归档和逐点结果摘要；`samples.jsonl` 提供每个目标位置的坐标、源权重、数值和误差。

## 部署验收

### 备份与恢复 {#studio-recovery}

等待作业和 CAD 上传结束，停止使用该作业库的 Studio 服务及 worker。备份和恢复的目标目录须不存在，且与源目录分开。

```powershell
$database = 'mechagent_output/.studio/jobs.sqlite3'
$backup = "$evidence/studio-backup"
python scripts/backup_studio.py create --database $database --destination $backup
$manifestSha256 = (Get-FileHash -LiteralPath "$backup/backup-manifest.json" -Algorithm SHA256).Hash
```

将完整备份目录复制到恢复端，通过独立可信渠道传递源端记录的清单 SHA-256。在恢复端将 `$backup` 指向收到的目录，`$manifestSha256` 使用源端记录值。

```powershell
python scripts/backup_studio.py verify --backup $backup --expected-manifest-sha256 $manifestSha256
python scripts/restore_studio.py --backup $backup --expected-manifest-sha256 $manifestSha256 --destination "$evidence/studio-restore"
```

创建备份默认读取数据库旁的对象目录。创建和恢复可分别用 `--artifact-root` 指定独立的源、目标对象根目录。启动恢复后的 Studio 时，将 `studio.database` 和对象存储配置指向恢复位置。

恢复演练校验作业 ID、状态、对象引用和结果载荷。在源端使用 `--database`，在恢复端使用 `--backup`，选择与演练范围对应的命令。

```powershell
python scripts/drill_studio_recovery.py --database $database --workspace "$evidence/recovery-drill" --rto-target-seconds 60 --rpo-max-lost-jobs 0
python scripts/drill_studio_recovery.py --backup $backup --expected-manifest-sha256 $manifestSha256 --workspace "$evidence/target-recovery" --rto-target-seconds 60 --rpo-max-lost-jobs 0
```

显式对象目录使用 `--source-artifact-backend filesystem --source-artifact-root $sourceRoot` 和对应的 `--target-*` 参数；`--backup` 模式只接受目标端的存储参数。`recovery-drill.json` 的 `measurement_scope` 定义基准与计时范围：

| 方式 | 丢失作业数的基准 | 计时范围 |
| --- | --- | --- |
| `backup_and_restore` | 源作业库 | 读取源端、创建备份、恢复和校验 |
| `restore_from_backup` | 传入的备份快照 | 校验备份、恢复并核对作业与对象；不含源端停机、创建备份、传输或启动 Studio |

本机 TC-01 的 `backup_and_restore` 演练保留 1 个作业和 12 个唯一对象，丢失作业数为 0，耗时 0.606 秒。报告见 `studio-calculix-recovery/recovery-drill.json`。

在同一台 Windows 主机上，将共节点异材 BREP 冷备份复制到独立目录并执行 `restore_from_backup`。恢复保留 Abaqus 2023 与 CalculiX 2.23 的 2 个作业、50 条对象引用及 43 个唯一对象，丢失作业数为 0，耗时 3.336 秒。恢复后的 Studio 拒绝匿名读取；经授权下载校验 48 条产物记录，四个分析步的位移、原生积分点和工程评价与源作业一致。源证据及传入备份的摘要校验通过。证据见 `target-recovery-20261128-085027/manifest.json`。

### S3 对象存储 {#s3}

按 [S3 访问权限](local_setup.md#s3-permissions)配置归档、备份、恢复与回收的身份。分别检查源端和目标端的归档前缀，再用隔离前缀验证对象操作。HTTP 归档命令用当前 S3 身份读写两端的随机测试前缀，源端和目标端须使用独立的桶或端点。

```powershell
python scripts/check_s3_storage.py --bucket $sourceBucket --endpoint-url $sourceEndpoint --prefix $archivePrefix --check-expiration --output-dir "$evidence/s3-archive-policy"
```

`$archivePrefix` 对应 `artifact_s3_prefix`。检查需要 `s3:GetLifecycleConfiguration`，只读取规则。启用的规则若可按天数或日期删除 `<前缀>/objects/` 中的当前对象，检查失败；标签和对象大小条件按可能匹配处理。规则不存在为通过，拒绝访问或无法解析为失败。引用对象的删除依据见[对象回收](#artifact-retention)。

基础探针检查写入、读取、列举和删除，使用有对应权限的隔离探针身份。`--require-lifecycle-id` 只确认指定规则存在且启用。

```powershell
python scripts/check_s3_storage.py --bucket $sourceBucket --endpoint-url $sourceEndpoint --prefix mechagent/probe --require-lifecycle-id $rule --output-dir "$evidence/s3-storage"
python scripts/studio_http_smoke.py --calculix $env:CALCULIX_CCX --source-bucket $sourceBucket --source-endpoint-url $sourceEndpoint --target-bucket $targetBucket --target-endpoint-url $targetEndpoint --output-dir "$evidence/studio-s3-archive"
python -m mechagent.cli verify-evidence --require-provenance "$evidence/studio-s3-archive/manifest.json"
```

在同一台 Windows 主机的两个独立 SeaweedFS 4.55 实例上，CalculiX 2.23 的 TC-01 经 Studio HTTP 提交、归档和冷恢复。源端和恢复端各校验 15 项 HTTP 下载及对象内容；恢复保留 1 个作业、16 条引用和 15 个唯一对象，丢失作业数为 0，演练用时为 1.257 秒。梁端位移为 14.896 mm，参考值为 14.881 mm，相对误差为 0.101%。恢复证据见 `validation-20261128-upgrade-gates/studio-s3-cross-store/manifest.json`；9 MiB 分段上传读回见 `validation-20261127/studio-s3-object-api/manifest.json`。

回环 SeaweedFS 4.55 的归档规则检查区分无规则、探针前缀规则、覆盖归档前缀的规则和访问拒绝。检查后归档对象仍可校验，桶规则不变。清单位于 `validation-20261128-archive-policy/manifest.json`。

角色验收使用回环 SeaweedFS 4.55 的两个桶。运行身份完成 TC-01 归档，只读备份身份创建冷备份，目标写入身份从独立副本恢复。恢复后的 Studio 使用只读身份，经 HTTP 校验 15 项归档下载；保留 1 个作业和 16 条对象引用，丢失作业数为 0。运行与恢复身份不能删除归档；回收账号仅能在授权前缀删除，预览及执行均只选中未引用的探针对象。证据见 `s3-role-validation-20261128-091452/manifest.json`。回环服务对不存在的键返回 `NoSuchKey`；`AccessDenied` 下的精确键列举行为由回归测试覆盖。

备份和恢复使用 `--artifact-backend s3 --bucket $bucket --prefix $prefix`，可指定 `--endpoint-url` 与 `--region`；演练分别使用 `--source-*` 与 `--target-*` 参数。源、目标使用不同身份时，分别执行[源端备份与目标端恢复](#studio-recovery)。目标部署的角色权限、生命周期规则的到期执行和跨主机恢复须分别验收。

### 对象回收 {#artifact-retention}

在 Studio 的启动目录使用该实例的配置文件。预览输出候选摘要；确认对象范围和候选后，在同一命令加 `--apply`。执行时会重新核对作业和候选。引用规则、执行条件和失败行为见[对象与作业证据](architecture.md#studio-objects)。

```powershell
$studioConfig = 'config/mechagent.yaml'
python scripts/prune_artifacts.py --config $studioConfig --older-than-days 30
```

直接指定作业库时，使用 `--database $database`，自定义本地对象目录用 `--artifact-root`；S3 使用 `--backend s3 --bucket $bucket --prefix $prefix`，可指定端点与区域。预览与执行权限见 [S3 访问权限](local_setup.md#s3-permissions)；命令处理当前对象键，版本化桶的历史版本由桶策略管理。

本地回归使用独立作业库和对象目录。回环 SeaweedFS 4.55 的读写、列举和删除探针通过。回收预览只列出超过保留时间的孤立对象，执行删除该对象，已归档对象、较新的孤立对象和另一前缀下的对象均可读回。空作业库和缺少引用对象的前缀拒绝执行。报告与清单见 `mechagent_output/validation-20261128-runtime-retention/s3-retention/`。

## 构建与签名发布

```powershell
python -m build packages/mechagent-core
python -m build packages/mechagent
python scripts/check_wheel_install.py
python scripts/generate_sbom.py --output dist/mechagent-sbom.spdx.json
python scripts/build_release_manifest.py --output dist/mechagent-release-manifest.json
```

构建使用空的包输出目录。wheel 检查从独立安装目录导入包并核对 Studio 静态资源；发布清单记录构建文件的相对路径、大小、SHA-256 和来源。发布提交与包版本必须匹配标签。签名工作流将 wheel、源码包、SBOM、依赖审计报告和清单集中到分发目录，核对 GitHub 构建证明的工作流、标签和源提交，再用 OIDC 身份签署清单。将全部发布资产下载到同一目录，以标签对应的完整提交、签名 bundle 和工作流身份独立校验：

```powershell
$assets = 'path/to/downloaded-assets'
python scripts/verify_release.py --manifest "$assets/mechagent-release-manifest.json" --layout download --bundle "$assets/mechagent-release-manifest.sigstore.json" --expected-commit $commit --certificate-identity "https://github.com/ORG/REPO/.github/workflows/release.yml@refs/tags/$tag"
```
