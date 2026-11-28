# 脚本职责目录

`scripts/` 保存可复现的环境检查、证据生成、知识库构建、运维和发布辅助命令。`scripts/registry.json` 是根目录 Python 脚本的机器可读注册表；本页说明职责边界和清理规则。`scripts/abaqus/linear_static_smoke.py.tmpl` 是由独立 smoke 脚本读取的输入模板。正式运行证据保存在独立目录。

## 职责矩阵

| 类别 | 脚本 | 职责和边界 |
| --- | --- | --- |
| 环境 | `check_env.py` | 检查解释器、依赖、Gmsh、CalculiX/Abaqus 配置；真实求解状态由运行证据记录 |
| 环境 | `audit_python_dependencies.py` | 生成 Python 运行时依赖审计；许可证状态由独立审计记录 |
| 知识库 | `build_knowledge.py` | 将原始公开知识源标准化为外部文档产物 |
| 知识库 | `index_knowledge.py` | 将标准化文档写成 JSONL 检索索引 |
| 标准案例 | `natural_language_cases.py` | 提供自然语言案例数据和测试导入，不单独执行求解 |
| 标准案例 | `run_natural_language_cases.py` | 在新的空目录运行自然语言案例，检查解析、求解和参考验收并写入结果清单 |
| 标准案例 | `run_benchmarks.py` | 在独立证据目录运行 core 标准验证和参考公式检查并写入结果清单 |
| LLM | `run_llm_smoke.py` | 在显式配置 LLM 后验证结构化 trace；数值正确性由求解和参考验收记录 |
| 网格 | `run_mesh_convergence.py` | 使用真实 CalculiX 运行多尺寸网格并评估收敛；输出是独立证据 |
| Studio | `run_studio_browser.py` | 运行 [Chromium 界面检查](validation.md#studio-browser-http)，保存截图和来源清单 |
| 网格 | `check_hex_support_reference.py` | 读取结构化双后端归档，校核[同网格离散解、细化反力和单元差异](validation.md#verify-hex-support-reference) |
| CAD | `run_cad_topology_case.py` | 核对 CAD 拓扑、四面体区域与材料分区、静力参考解及双后端场 |
| CAD/网格 | `run_cad_mesh_convergence.py` | 运行多尺寸 CAD 网格的位移参考案例；`sampled` 从已归档结果评价同一求解器相邻网格的共同点单元场 |
| 求解器 | `run_abaqus_smoke.py` | 验证 Abaqus/CAE 几何、网格及求解，保存原生输入输出、参考误差和证据清单 |
| 求解器 | `run_abaqus_multistep.py` | 验证同一 `SimulationCase` 的 Abaqus 多步输入和 ODB 字段 |
| 求解器 | `run_calculix_multistep.py` | 验证 CalculiX 多步输入和 FRD 位移、应力、应变、体积、反力、能量字段 |
| 跨工具比较 | `compare_backends.py` | 对照原生场、工程摘要和共同点；`transfer` 核验 CAD 归档并输出目标节点与积分点的场传递报告 |
| 跨工具比较 | `run_backend_comparison.py` | 在同一 `SimulationCase` 上运行选定适配器，保存结果、统一字段、语义差异、反力平衡和比较清单；两侧提供逐步结果时执行 `step_results` 与 `mapped_step_fields` 的逐帧门禁 |
| 双步验收 | `run_multistep.py` | 运行同一 TC-01 双步案例，核对各后端解析参考、反力和逐帧比较，保存输入、原生输出及清单 |
| Studio | `studio_http_smoke.py` | 验收独立服务的 HTTP 和浏览器权限、矩形实体、贯穿孔 STEP 或共节点 BREP 的双后端作业，以及 CalculiX 作业的 S3 归档与恢复 |
| 运维 | `backup_studio.py` | 创建或校验 Studio 冷备份，包含数据库快照、作业文件与引用对象 |
| 运维 | `restore_studio.py` | 校验清单和内容，将数据库、作业文件与引用对象恢复至指定位置 |
| 运维 | `drill_studio_recovery.py` | 从源作业库或传入的冷备份演练恢复，校验作业状态、对象引用和结果载荷，记录计时范围和数据保全 |
| 运维 | `prune_artifacts.py` | 预览或按作业引用和保留时间回收 Studio 对象；执行使用 `--apply` |
| 清理 | `clean_artifacts.py` | 清理开发和构建产物；可显式选择清理 [Studio 数据或运行证据](local_setup.md#local-cleanup) |
| 对象存储 | `check_s3_storage.py` | 在隔离前缀检查 S3 对象操作，或只读检查归档前缀的过期规则；可输出证据清单 |
| 发布 | `build_release_manifest.py` | 生成版本、文件摘要和发布清单 |
| 发布 | `generate_sbom.py` | 生成 SBOM |
| 发布 | `check_wheel_install.py` | 在隔离目标中安装当前 wheel 并检查公开包导入 |
| 发布 | `check_release_tag.py` | 校验 tag 与版本号一致 |
| 发布 | `sign_release.py` | 在受控 CI 中使用密钥或 OIDC keyless 签名；密钥只存在于受控运行时 |
| 发布 | `verify_release.py` | 独立校验清单、摘要、签名或 attestation |
| 许可证 | `audit_abaqus_license.py` | 记录本机 Abaqus/FlexNet 只读审计结果；集群许可证服务容量单独验收 |

## 接口和证据

脚本调用公开 SDK 或适配器契约。`run_multistep.py` 统一生成双步案例和评价，两条单后端命令复用同一逻辑。分析历史结果时使用 `compare_backends.py`；需要调起两侧工具时使用 `run_backend_comparison.py`。

需要商业求解器、远端模型、外部对象存储或签名工具的命令按部署配置执行。输出、校验及清理命令见[验证与质量门禁](validation.md)。
