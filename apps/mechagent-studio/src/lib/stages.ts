import type {
  StageKey,
  StageState,
  StudioJobResponse,
  StudioProgressEvent,
  StudioRunResponse,
  TaskError,
  WorkflowSummary
} from "../types";
import { NODE_ORDER, STAGES } from "./constants";
import { formatEventTime } from "./format";
import { solverLabel } from "./labels";
import type { StageRow } from "./uiTypes";

export function buildStageRows(
  result: StudioRunResponse | null,
  running: boolean,
  job: StudioJobResponse | null
): StageRow[] {
  // 流程是作业级视图。没有后端执行记录时显示阶段职责。
  const solvers = new Set<string>();
  for (const task of result?.summary.tasks ?? []) {
    const name = solverLabel(task.solver_result?.solver);
    if (name) solvers.add(name);
  }
  const solverCaption = [...solvers].join(" · ");
  return STAGES.map((stage) => {
    const event = latestStageEvent(stage.key, job);
    return {
      ...stage,
      caption: stage.key === "solver" && solverCaption ? solverCaption : stage.caption,
      state: stageState(stage.key, result, running, job, event),
      eventMessage: event?.message ?? "",
      eventTime: event ? formatEventTime(event.timestamp) : ""
    };
  });
}

export function stageState(
  key: StageKey,
  result: StudioRunResponse | null,
  running: boolean,
  job: StudioJobResponse | null,
  event: StudioProgressEvent | null = latestStageEvent(key, job)
): StageState {
  const eventState = stageEventState(event);
  if (eventState) {
    return eventState;
  }
  if (running) {
    return "pending";
  }
  if (!result) {
    return "idle";
  }
  const errorNode = firstErrorNode(result.summary);
  if (!errorNode) {
    return result.summary.tasks?.length ? "complete" : "idle";
  }
  if (key === "reporter" && result.report) {
    return "complete";
  }
  const errorIndex = NODE_ORDER.indexOf(errorNode);
  const currentIndex = NODE_ORDER.indexOf(key);
  if (errorNode === key) {
    return "failed";
  }
  if (errorIndex >= 0 && currentIndex > errorIndex) {
    return "idle";
  }
  return result.summary.tasks?.length ? "complete" : "idle";
}

export function stageStateLabel(state: StageState) {
  if (state === "complete") {
    return "完成";
  }
  if (state === "pending") {
    return "等待";
  }
  if (state === "running") {
    return "运行";
  }
  if (state === "failed") {
    return "失败";
  }
  return "等待";
}

export function firstErrorNode(summary: WorkflowSummary): StageKey | null {
  const error = summary.errors?.[0] ?? summary.tasks?.find((task) => task.error)?.error;
  return normalizeErrorNode(error);
}

export function normalizeErrorNode(error?: TaskError | null): StageKey | null {
  const node = error?.node;
  if (!node) {
    return null;
  }
  if (NODE_ORDER.includes(node as StageKey)) {
    return node as StageKey;
  }
  return null;
}

export function latestStageEvent(
  key: StageKey,
  job: StudioJobResponse | null
): StudioProgressEvent | null {
  if (!job?.events?.length) {
    return null;
  }
  const event = [...job.events].reverse().find((item) => item.stage === key);
  if (!event) {
    return null;
  }
  return event;
}

export function stageEventState(event: StudioProgressEvent | null): StageState | null {
  if (!event) {
    return null;
  }
  if (event.status === "running") {
    return "running";
  }
  if (event.status === "complete") {
    return "complete";
  }
  return "failed";
}
