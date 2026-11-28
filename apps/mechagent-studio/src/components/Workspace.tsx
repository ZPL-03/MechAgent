import { useI18n } from "../i18n/LocaleProvider";
import { handleTabKeyDown } from "../lib/tabs";
import { useId, type ReactNode } from "react";
import { Copy, Download, FileText, Layers3 } from "lucide-react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { RENDER_MODES } from "../lib/constants";
import { firstErrorNode } from "../lib/stages";
import {
  taskModelLabel,
  referenceErrorItem,
  taskResultValue,
  taskStatus,
} from "../lib/results";
import type {
  StudioInputMode,
  StudioRunResponse,
  TaskSummary,
  VisualizationFrameIndex,
} from "../types";
import { CompactEmpty } from "./common";

type StepState = "upcoming" | "current" | "done" | "failed";

export function WorkflowStepper({
  request,
  inputMode,
  ready,
  inspectionRunning,
  running,
  result,
}: {
  request: string;
  inputMode: StudioInputMode;
  ready: boolean;
  inspectionRunning: boolean;
  running: boolean;
  result: StudioRunResponse | null;
}) {
  const { t } = useI18n();
  const hasRequest = request.trim().length > 0;
  // 历史作业与当前输入草稿独立；完成的作业不受草稿预检状态影响。
  const errorStage = result?.success === false ? firstErrorNode(result.summary) : null;
  const rejectedInput = errorStage === "planner" || errorStage === "designer";
  let preflight: StepState = "upcoming";
  let execution: StepState = "upcoming";
  if (result) {
    if (result.success) {
      preflight = execution = "done";
    } else if (rejectedInput) {
      preflight = "failed";
    } else {
      execution = "failed";
    }
  } else {
    if (ready) preflight = "done";
    else if (!running && (hasRequest || inspectionRunning)) preflight = "current";
    if (running) execution = "current";
  }
  const steps: Array<{
    key: string;
    label: string;
    hint: string;
    state: StepState;
  }> = [
    {
      key: "input",
      label: t("输入需求"),
      hint: t(inputMode === "cad" ? "CAD 文件" : inputMode === "case" ? "案例 JSON" : "自然语言工程请求"),
      state: hasRequest ? "done" : result || running ? "upcoming" : "current",
    },
    {
      key: "preflight",
      label: t("运行前预检"),
      hint: t(inputMode === "cad" ? "拓扑与面确认" : inputMode === "case" ? "模型、网格与分析步" : "能力识别与缺参诊断"),
      state: preflight,
    },
    {
      key: "run",
      label: t("运行求解"),
      hint: t("网格、求解与后处理"),
      state: execution,
    },
    {
      key: "result",
      label: t("结果与报告"),
      hint: t("3D 场量、验收与报告"),
      state: result ? (result.success ? "done" : "failed") : "upcoming",
    },
  ];
  return (
    <ol className="workflow-stepper" aria-label={t("仿真工作流进度")}>
      {steps.map((step, index) => (
        <li className={`stepper-item is-${step.state}`} key={step.key}
          aria-current={step.state === "current" ? "step" : undefined}>
          <span className="stepper-index" aria-hidden="true">
            {index + 1}
          </span>
          <span className="stepper-copy">
            <strong>{t(step.label)}</strong>
            <small>{step.hint}</small>
          </span>
          {index < steps.length - 1 ? (
            <span className="stepper-line" aria-hidden="true" />
          ) : null}
        </li>
      ))}
    </ol>
  );
}

export function ViewportFrameBar({
  frames, frame, onSelect, message, retry,
}: {
  frames: VisualizationFrameIndex[];
  frame: VisualizationFrameIndex | undefined;
  onSelect: (id: number) => void;
  message?: string | null;
  retry?: () => void;
}) {
  const { t } = useI18n();
  const id = useId();
  if (!frame && !message) return null;
  function label(entry: VisualizationFrameIndex) {
    if (entry.role === "final") return t("最终结果");
    const step = entry.step_name
      ? t("分析步 {0}：{1}", entry.step ?? "—", entry.step_name)
      : t("分析步 {0}", entry.step ?? "—");
    const increment = entry.role === "initial" ? t("初始帧") : t("增量 {0}", entry.increment ?? "—");
    const time = entry.total_time == null ? "" : ` · t=${Number(entry.total_time.toPrecision(7))}`;
    return `${step} · ${increment}${time}`;
  }
  return (
    <div className="viewport-frame-bar">
      {frame && (
        <div className="viewport-frame-picker">
          <label htmlFor={id}>{t("分析帧")}</label>
          <select id={id} value={frame.id} onChange={(event) => onSelect(Number(event.target.value))}>
            {frames.map((entry) => <option value={entry.id} key={entry.id}>{label(entry)}</option>)}
          </select>
        </div>
      )}
      {message && <span className="viewport-frame-status" role="status">{t(message)}</span>}
      {retry && <button type="button" className="secondary-action" onClick={retry}>{t("重试")}</button>}
    </div>
  );
}

export function ViewportPanel({
  cadPreview,
  cadSelectable,
  onReturnToResult,
  selectedTask,
  tasks,
  selectedTaskIndex,
  onSelectTask,
  renderModeIndex,
  onSelectRenderMode,
  downloadDisabled,
  downloadTitle,
  onDownload,
  children,
}: {
  cadPreview: boolean;
  cadSelectable: boolean;
  onReturnToResult?: () => void;
  selectedTask: TaskSummary | null;
  tasks: TaskSummary[];
  selectedTaskIndex: number;
  onSelectTask: (index: number) => void;
  renderModeIndex: number;
  onSelectRenderMode: (index: number) => void;
  downloadDisabled: boolean;
  downloadTitle: string;
  onDownload: () => void;
  children: ReactNode;
}) {
  const { t } = useI18n();
  return (
    <section className="panel visual-panel">
      <div className="panel-header">
        <div className="panel-header-copy">
          <div className="panel-title-head">
            <span className="panel-title-icon" aria-hidden="true">
              <Layers3 size={18} />
            </span>
            <h2 id="viewport-title">{t(cadPreview ? "CAD 曲面预览" : "结果视口")}</h2>
          </div>
          {!cadPreview && <p>{t(selectedTask?.title ?? "等待仿真任务")}</p>}
        </div>
        {onReturnToResult && <button type="button" className="secondary-action" onClick={onReturnToResult}>
          {t("查看作业结果")}
        </button>}
        {!cadPreview && <TaskTabs
          tasks={tasks}
          selectedIndex={selectedTaskIndex}
          onSelect={onSelectTask}
        />}
      </div>

      {cadPreview ? (
        cadSelectable && <p className="cad-preview-help">{t("点选面，或在面清单中定位并指定用途。")}</p>
      ) : <div className="viewport-toolbar">
        <div
          className="view-tabs"
          role="tablist"
          aria-label={t("三维视图模式")}
          onKeyDown={handleTabKeyDown}
        >
          {RENDER_MODES.map((mode, index) => {
            const Icon = mode.icon;
            return (
              <button
                key={mode.key}
                className={index === renderModeIndex ? "active" : ""}
                type="button"
                role="tab"
                id={`view-tab-${mode.key}`}
                aria-controls="viewport-tabpanel"
                tabIndex={index === renderModeIndex ? 0 : -1}
                aria-selected={index === renderModeIndex}
                title={t(mode.caption)}
                onClick={() => onSelectRenderMode(index)}
              >
                <Icon aria-hidden="true" size={15} />
                {t(mode.label)}
              </button>
            );
          })}
        </div>
        <button
          className="icon-button"
          title={downloadTitle}
          type="button"
          aria-label={downloadTitle}
          disabled={downloadDisabled}
          onClick={onDownload}
        >
          <Download aria-hidden="true" size={17} />
        </button>
      </div>}

      <div
        className="visual-canvas"
        role={cadPreview ? "region" : "tabpanel"}
        id="viewport-tabpanel"
        aria-labelledby={cadPreview ? "viewport-title" : `view-tab-${RENDER_MODES[renderModeIndex]?.key ?? "geometry"}`}
      >
        {children}
      </div>
    </section>
  );
}

export function TaskTabs({
  tasks,
  selectedIndex,
  onSelect,
}: {
  tasks: TaskSummary[];
  selectedIndex: number;
  onSelect: (index: number) => void;
}) {
  const { t } = useI18n();
  if (tasks.length === 0) {
    return <div className="task-tabs empty-tabs">{t("无任务")}</div>;
  }
  return (
    <div className="task-tabs" role="group" aria-label={t("仿真任务")}>
      {tasks.map((task, index) => (
        <button
          key={task.task_id}
          className={index === selectedIndex ? "active" : ""}
          type="button"
          aria-pressed={index === selectedIndex}
          onClick={() => onSelect(index)}
        >
          {task.task_id}
        </button>
      ))}
    </div>
  );
}

export function ReportPanel({
  result,
  tasks,
  selectedTaskIndex,
  onSelectTask,
  onDownloadReport,
  onCopyReport,
}: {
  result: StudioRunResponse | null;
  tasks: TaskSummary[];
  selectedTaskIndex: number;
  onSelectTask: (index: number) => void;
  onDownloadReport: () => void;
  onCopyReport: () => void;
}) {
  const { t } = useI18n();
  return (
    <section className="panel report-panel">
      <div className="panel-title">
        <div className="panel-title-head">
          <span className="panel-title-icon" aria-hidden="true">
            <FileText size={18} />
          </span>
          <h2>{t("工程报告")}</h2>
        </div>
        <div className="panel-actions">
          <button
            className="icon-button"
            title={t("下载报告")}
            type="button"
            aria-label={t("下载 Markdown 工程报告")}
            disabled={!result?.report}
            onClick={onDownloadReport}
          >
            <Download aria-hidden="true" size={17} />
          </button>
          <button
            className="icon-button"
            title={t("复制报告")}
            type="button"
            aria-label={t("复制 Markdown 工程报告")}
            disabled={!result?.report}
            onClick={onCopyReport}
          >
            <Copy aria-hidden="true" size={17} />
          </button>
        </div>
      </div>
      <ResultMatrix
        tasks={tasks}
        selectedIndex={selectedTaskIndex}
        onSelect={onSelectTask}
      />
      <div className="markdown-body">
        {result?.report ? (
          <ReactMarkdown remarkPlugins={[remarkGfm]}>
            {result.report}
          </ReactMarkdown>
        ) : (
          <CompactEmpty text={t("运行后显示工程报告。")} />
        )}
      </div>
    </section>
  );
}

function ResultMatrix({
  tasks,
  selectedIndex,
  onSelect,
}: {
  tasks: TaskSummary[];
  selectedIndex: number;
  onSelect: (index: number) => void;
}) {
  const { t } = useI18n();
  if (tasks.length <= 1) {
    return <div className="result-matrix is-empty" aria-hidden="true" />;
  }
  return (
    <section className="result-matrix" aria-label={t("多任务结果矩阵")}>
      <div className="result-matrix-head" aria-hidden="true">
        <span>{t("任务")}</span>
        <span>{t("模型")}</span>
        <span>{t("主结果")}</span>
        <span>{t("参考误差")}</span>
        <span>{t("状态")}</span>
      </div>
      <div className="result-matrix-rows">
        {tasks.map((task, index) => {
          const status = taskStatus(task);
          return (
            <button
              className={`result-row tone-${status.tone} ${index === selectedIndex ? "active" : ""}`}
              key={task.task_id || `${task.case_id}-${index}`}
              type="button"
              title={task.title}
              aria-current={index === selectedIndex ? "true" : undefined}
              onClick={() => onSelect(index)}
            >
              <span>{task.task_id || `TASK_${index + 1}`}</span>
              <span>{taskModelLabel(task)}</span>
              <span>{taskResultValue(task)}</span>
              <span>{referenceErrorItem(task.solver_result).value}</span>
              <strong>{t(status.label)}</strong>
            </button>
          );
        })}
      </div>
    </section>
  );
}
