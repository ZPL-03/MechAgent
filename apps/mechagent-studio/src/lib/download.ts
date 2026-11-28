import type { StudioRunResponse, TaskSummary, Visualization } from "../types";

export function downloadVisualization(
  visual: Visualization | undefined,
  renderMode: "geometry" | "mesh" | "result",
  frameId?: number,
) {
  if (!visual) {
    return;
  }
  if (visual.scene || visual.archive) {
    const canvas = document.querySelector<HTMLCanvasElement>(".three-stage canvas");
    if (canvas) {
      const url = canvas.toDataURL("image/png");
      const link = document.createElement("a");
      link.href = url;
      const frame = renderMode === "result" && frameId !== undefined ? `-frame-${frameId}` : "";
      link.download = `${visual.task_id || "mechagent"}-${visual.kind}-${renderMode}${frame}.png`;
      link.click();
      return;
    }
  }
  const blob = new Blob([visual.svg], { type: "image/svg+xml;charset=utf-8" });
  downloadBlob(blob, `${visual.task_id || "mechagent"}-${visual.kind}.svg`);
}

export function downloadReport(runResult: StudioRunResponse | null, task: TaskSummary | null) {
  if (!runResult?.report) {
    return;
  }
  const taskName = safeFileSegment(task?.task_id || runResult.summary.tasks?.[0]?.task_id || "report");
  const statusName = runResult.success ? "passed" : "failed";
  const blob = new Blob([runResult.report], { type: "text/markdown;charset=utf-8" });
  downloadBlob(blob, `mechagent-${taskName}-${statusName}.md`);
}

export function downloadSummaryJson(
  runResult: StudioRunResponse | null,
  task: TaskSummary | null,
  summaryJson: string
) {
  if (!runResult) {
    return;
  }
  const taskName = safeFileSegment(
    task?.task_id || runResult.summary.tasks?.[0]?.task_id || "summary"
  );
  const statusName = runResult.success ? "passed" : "failed";
  const blob = new Blob([summaryJson], { type: "application/json;charset=utf-8" });
  downloadBlob(blob, `mechagent-${taskName}-${statusName}.json`);
}

/** 通过临时同源 Blob 地址保存对象；下载链接不携带凭据。 */
export function downloadBlob(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 0);
}

function safeFileSegment(value: string) {
  const normalized = value
    .trim()
    .replace(/[^A-Za-z0-9._-]+/g, "-")
    .replace(/^-+|-+$/g, "");
  return normalized || "report";
}
