import type { ReactNode } from "react";
import { useI18n } from "../i18n/LocaleProvider";
import { ClipboardList, Copy, LoaderCircle, Play, Share2 } from "lucide-react";
import { summaryLabel, uniqueStrings } from "../lib/format";
import { jobStatusLabel } from "../lib/job";
import type { DisplayItem } from "../lib/uiTypes";
import type { StudioInputMode, StudioInspectionResponse, StudioJobResponse } from "../types";

export function Composer({
  inputMode, onInputModeChange, caseControls, cadControls, caseReady,
  request,
  onRequestChange,
  useLlmAgents,
  onLlmAgentsChange,
  inspection,
  inspectionRunning,
  running,
  canSubmit,
  onRun,
  cliCommand,
  workspaceLink,
  onCopy,
  job, jobError, disconnected, onCancel, onReconnect, onStopTracking,
}: {
  inputMode: StudioInputMode;
  onInputModeChange: (mode: StudioInputMode) => void;
  caseControls: ReactNode;
  cadControls: ReactNode;
  caseReady: boolean;
  request: string;
  onRequestChange: (value: string) => void;
  useLlmAgents: boolean;
  onLlmAgentsChange: (value: boolean) => void;
  inspection: StudioInspectionResponse | null;
  inspectionRunning: boolean;
  running: boolean;
  canSubmit: boolean;
  onRun: () => void;
  cliCommand: string;
  workspaceLink: string;
  onCopy: (text: string, label: string) => void;
  job: StudioJobResponse | null;
  jobError: string;
  disconnected: boolean;
  onCancel: () => void;
  onReconnect: () => void;
  onStopTracking: () => void;
}) {
  const { t } = useI18n();
  const trimmed = request.trim();
  const isText = inputMode === "text";
  return (
    <section className="panel composer-panel">
      <div className="panel-title">
        <div className="panel-title-head">
          <span className="panel-title-icon" aria-hidden="true">
            <ClipboardList size={18} />
          </span>
          <h2>{t("工程请求")}</h2>
        </div>
        <select className="composer-mode" aria-label={t("输入类型")} disabled={running}
          value={inputMode} onChange={(event) => onInputModeChange(event.target.value as StudioInputMode)}>
          <option value="text">{t("文字请求")}</option>
          <option value="case">{t("案例 JSON")}</option>
          <option value="cad">{t("CAD 文件")}</option>
        </select>
      </div>
      <div hidden={inputMode !== "case"}>{caseControls}</div>
      <div hidden={inputMode !== "cad"}>{cadControls}</div>
      {isText && <>
      <textarea
        disabled={running}
        value={request}
        onChange={(event) => onRequestChange(event.target.value)}
        name="simulation-request"
        autoComplete="off"
        inputMode="text"
        placeholder={t("例如：长1000mm悬臂梁，一端固支，端部向下1000N集中力…")}
        spellCheck={false}
        aria-label={t("自然语言仿真请求")}
      />
      <div className="composer-controls">
        <label className="switch-control">
          <input
            disabled={running}
            type="checkbox"
            checked={useLlmAgents}
            onChange={(event) =>
              onLlmAgentsChange(event.target.checked)
            }
          />
          <span className="switch-track" aria-hidden="true">
            <span className="switch-thumb" />
          </span>
          <span>{t("LLM 辅助")}</span>
        </label>
        <span className="text-counter">
          {trimmed.length} {t("字符")}
        </span>
      </div>
      <PreflightPanel inspection={inspection} loading={inspectionRunning} />
      </>}
      {job && <p className="job-status" role="status">
        {job.job_id.slice(0, 8)} · {t(jobStatusLabel(job.status))}
      </p>}
      {jobError && <p className="preflight-error" role="status">{t(jobError)}</p>}
      {disconnected && <div className="server-job-actions"><button type="button" className="secondary-action" onClick={onReconnect}>
        {t("重新连接作业")}
      </button><button type="button" className="secondary-action" onClick={onStopTracking}>
        {t("停止跟踪")}
      </button></div>}
      {!canSubmit && <p className="job-status">{t("只读权限，可预检和查看作业。")}</p>}
      <div className="composer-actions">
        <button
          className="primary-action"
          type="button"
          disabled={!canSubmit || running || (!isText && !caseReady)}
          onClick={onRun}
        >
          {running ? (
            <LoaderCircle aria-hidden="true" className="spin" size={18} />
          ) : (
            <Play aria-hidden="true" size={18} />
          )}
          <span>{running ? (job ? t(jobStatusLabel(job.status)) : t("提交中…")) : t("运行仿真")}</span>
        </button>
        {canSubmit && running && job && <button className="secondary-action" type="button"
          disabled={job.status === "cancelling"} onClick={onCancel}>
          {t("取消")}
        </button>}
        {isText && <>
        <button
          className="secondary-action"
          title={t("复制当前请求的 CLI 复现命令")}
          type="button"
          aria-label={t("复制 CLI 复现命令")}
          disabled={!trimmed}
          onClick={() => onCopy(cliCommand, t("CLI 复现命令"))}
        >
          <Copy aria-hidden="true" size={16} />
          <span>CLI</span>
        </button>
        {workspaceLink && <button
          className="secondary-action icon-action"
          title={t("复制当前工作台链接")}
          type="button"
          aria-label={t("复制当前工作台链接")}
          disabled={!trimmed}
          onClick={() => onCopy(workspaceLink, t("工作台链接"))}
        >
          <Share2 aria-hidden="true" size={16} />
        </button>}
        </>}
      </div>
    </section>
  );
}

function PreflightPanel({
  inspection,
  loading,
}: {
  inspection: StudioInspectionResponse | null;
  loading: boolean;
}) {
  const { t } = useI18n();
  const firstTask = inspection?.tasks[0];
  const missingFields =
    inspection?.tasks.flatMap((task) => task.missing_fields) ?? [];
  const capabilitySummary = summaryLabel(
    inspection?.tasks.map((task) => task.capability_id).filter(Boolean) ?? [],
  );
  const geometrySummary = summaryLabel(
    inspection?.tasks.map((task) => task.geometry_type ?? "").filter(Boolean) ??
      [],
  );
  const errors = inspection?.errors ?? [];
  const tone = loading ? "running" : inspection?.ready ? "ok" : "warn";
  const statusText = loading
    ? t("识别中")
    : inspection?.ready
      ? t("可执行")
      : inspection?.success && missingFields.length > 0
        ? t("需补充")
        : inspection
          ? t("待修正")
          : t("待输入");

  return (
    <section
      className={`preflight-card tone-${tone}`}
      aria-label={t("任务预检")}
      aria-live="polite"
    >
      <div className="preflight-head">
        <span>{t("任务预检")}</span>
        <strong>
          {loading && (
            <LoaderCircle aria-hidden="true" className="spin" size={13} />
          )}
          {statusText}
        </strong>
      </div>
      <div className="preflight-grid">
        <PreflightItem
          label={t("任务")}
          value={String(inspection?.tasks.length ?? 0)}
        />
        <PreflightItem
          label={t("能力")}
          value={capabilitySummary || firstTask?.capability_id || "-"}
        />
        <PreflightItem
          label={t("几何")}
          value={geometrySummary || firstTask?.geometry_type || "-"}
        />
        <PreflightItem
          label={t("缺项")}
          value={
            missingFields.length > 0
              ? uniqueStrings(missingFields).join("、")
              : "-"
          }
        />
      </div>
      {uniqueStrings(errors.map((error) => error.message)).map((message) => (
        <p key={message} className="preflight-error">{t(message)}</p>
      ))}
    </section>
  );
}

function PreflightItem({ label, value }: DisplayItem) {
  const { t } = useI18n();
  return (
    <span>
      <small>{label}</small>
      <b>{value}</b>
    </span>
  );
}
