# MechAgent 文档

MechAgent 将自然语言请求、结构化案例和 CAD 文件编排为有限元作业。标准自然语言工况使用 CalculiX；结构化矩形实体和符合条件的 CAD 文件可选 CalculiX 或 Abaqus/Standard。

## 阅读入口

| 读者任务 | 文档 |
| --- | --- |
| 安装、配置 Python、CalculiX 与 LLM | [本地开发配置](local_setup.md) |
| 提交请求、操作视口、检查报告与导出 | [Studio 使用指南](studio_ui.md) |
| 判断模型、材料、载荷是否受支持 | [能力与自然语言解析](capabilities.md) |
| 导入 CAD、绑定区域并检查实体网格 | [CAD 导入、区域和网格](geometry_ai.md) |
| 理解包边界、注册 API 和数据模型 | [架构与数据契约](architecture.md) |
| 理解任务状态、Agent 输入输出与错误隔离 | [编排与 Agent 通信](orchestration.md) |
| 理解网格、求解器与后处理 | [求解器、网格与后处理](solver_mesh.md) |
| 查询工程验收范围、运行检查并解读证据 | [验证与质量门禁](validation.md) |
| 查找脚本用途和清理边界 | [脚本职责目录](script_catalog.md) |
| 评估运行、数据、身份和供应链风险 | [部署与数据安全](MechAgent-threat-model.md) |
| 维护前端模块、语言与主题 | [前端架构](frontend_architecture.md)、[设计系统](design_system.md) |
| 规划能力、后端和平台扩展 | [开发计划](development_plan.md) |
