# 前端架构

Studio 位于 `apps/mechagent-studio`，使用 React 19、TypeScript、Vite、Three.js 和 lucide-react。后端发布目录为 `packages/mechagent/src/mechagent/ui/static`；源码和构建产物共同进入发布检查。

## 模块职责

| 模块 | 职责 |
| --- | --- |
| `Studio.tsx` | 服务连接、项目范围和 API key 生命周期 |
| `App.tsx` | 运行状态、任务与视图选择、历史、导出操作的协调 |
| `components/` | 请求输入、案例与历史、视口外壳、报告、检查器、顶栏与通用状态 |
| `hooks/` | 启动数据、自然语言与文件预检、CAD 选面状态、持久作业跟踪和通知生命周期 |
| `lib/api.ts` | 全部 HTTP 请求与错误处理 |
| `lib/cadViewport.ts` | CAD 面图元、用途着色和可见面定位 |
| `lib/` 其他模块 | URL、存储、剪贴板、下载和公开摘要的展示计算 |
| `i18n/` | 界面文案目录、翻译与插值、语言上下文和持久化 |
| `theme/` | 语义令牌、基础样式和主题状态 |
| `ThreeViewport.tsx` | 懒加载三维渲染、场量、相机、交互与资源释放 |
| `types.ts` | 与 Studio 公开响应对应的 TypeScript 类型 |
| `styles.css` | 分区与组件样式、响应式规则 |
| `e2e/studio_browser_quality.mjs` | 在生产预览服务上验证公开前端契约、状态呈现、键盘入口和多视口布局；使用固定 API 响应，不执行求解 |

界面组件只消费公开摘要，不读取 Agent 内部状态或原始 prompt。报告文本与用户请求属于业务数据，不按 UI 语言替换。纯展示函数不发起网络请求；HTTP 集中在 `api.ts`。

`api.ts` 统一读取 JSON、文件及场量归档字节范围。`ApiError` 保留 HTTP 状态码、稳定错误码和原始 `detail`。作业标识和对象相对路径分段编码；预检和按帧加载使用 `AbortController`。
恢复本地作业标识时，服务端明确返回 404 会清除失效跟踪并允许重新提交；权限拒绝和传输失败保留标识，等待重新连接或权限恢复。

## 生命周期

页面启动读取服务健康、环境诊断、能力与案例。请求变化经过防抖和 AbortController 预检；提交时清空上一项结果，再创建后端作业，轮询状态与阶段事件至终态。任务摘要、可视化和报告由同一个运行响应更新；执行期间不允许重复提交或切换到历史结果。单用户模式在浏览器保留有界历史、提交幂等键与活动作业标识。认证模式从所选项目的服务器作业读取记录，范围切换时取消旧请求并卸载工作台。连接中断后可重新连接；作业的网格、节点帧和积分点数据通过同一组归档权限读取。取消、重试和文件完整性校验由服务器响应确认。CAD 文件在内存中读取。工作台按拓扑归属区分外部面和共享面；材料、连接与外部面用途只绑定当前文件。换文件时取消预检并清空这些状态。浏览器持久化层不写入 CAD 正文。

主题与语言使用独立上下文，各自写入本地存储。语言变化只重新计算界面文案，不重新提交请求。三维视口按需绘制，交互、尺寸、模式、场量和主题变化触发刷新；卸载释放渲染资源。

## 构建与验证

```powershell
npm --prefix apps/mechagent-studio ci --no-audit --no-fund
npm --prefix apps/mechagent-studio run build
```

构建先运行 `tsc -b`，再生成静态文件。[浏览器检查](validation.md#studio-browser-http)在生产预览服务上运行 Chromium，使用固定的公开 API 响应验证中英文、明暗与系统主题、首焦点、通过/未验证/失败状态、报告、作业列表和窄屏布局；该门禁验证浏览器与前端契约，不替代真实求解或 HTTP 权限门禁。真实服务入口由 `scripts/studio_http_smoke.py` 验证；[结构化实体](validation.md#verify-structured-studio)和 [CAD](validation.md#verify-studio-cad) 验收在真实服务读取原生求解档案，分别核对节点帧、逐步评价与积分点数据。设计规则见[设计系统](design_system.md)，API 与用户操作见[Studio 使用指南](studio_ui.md)。
