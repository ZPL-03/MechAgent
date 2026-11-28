import type {
  ReferenceEvaluation,
  SolverResult,
  StudioJobResponse,
  StudioRunResponse,
  TaskSummary,
  VerificationStatus,
  VisualizationFrameIndex,
  WorkflowSummary
} from "../types";
import { PERCENT_FORMATTER } from "./constants";
import { arrayValue, formatDuration, formatNumber, isRecord, recordValue, textValue } from "./format";
import { jobElapsedLabel } from "./job";
import { boundaryLabel, geometryLabel, loadLabel, materialLabel, meshLabel, solverLabel } from "./labels";
import type { DisplayItem, MetricItem } from "./uiTypes";

export type StatusTone = "neutral" | "ok" | "warn" | "bad";

export function taskStatus(task: TaskSummary): { label: string; tone: StatusTone } {
  const solver = task.solver_result;
  if (task.error || solver?.success === false) {
    return { label: "失败", tone: "bad" };
  }
  const reference = solver?.verification_status;
  const status = solver?.case_verification_status ??
    (solver?.verification_step && reference !== "failed" ? "unverified" : reference);
  if (status === "failed") {
    return { label: "未通过", tone: "bad" };
  }
  if (status === "passed" || (status == null && solver?.passed === true)) {
    return { label: "通过", tone: "ok" };
  }
  if (status === "unverified") {
    return { label: "未验证", tone: "warn" };
  }
  if (solver?.success === true) {
    return { label: "已求解", tone: "warn" };
  }
  return { label: "待求解", tone: "neutral" };
}

export function runOutcome(result: StudioRunResponse, task: TaskSummary | null = null) {
  if (!result.success) {
    return {
      label: "失败",
      message: task?.error?.message ?? result.error ?? result.summary.errors?.[0]?.message ?? "检查错误摘要。",
      title: "作业失败",
      tone: "bad" as const
    };
  }

  const states = task
    ? [taskStatus(task)]
    : (result.summary.tasks ?? []).map((item) => taskStatus(item));
  if (states.length > 0 && states.every((state) => state.tone === "ok")) {
    return {
      label: "通过",
      title: "结果满足验收",
      tone: "ok" as const
    };
  }
  if (states.some((state) => state.tone === "bad")) {
    return {
      label: "未通过",
      message: "至少一项工程校核未达到阈值。",
      title: "结果未通过",
      tone: "bad" as const
    };
  }
  if (states.some((state) => state.tone === "warn")) {
    return {
      label: "未验证",
      title: "求解完成，评价未验证",
      tone: "warn" as const
    };
  }
  return {
    label: "已完成",
    title: "仿真已完成",
    tone: "neutral" as const
  };
}

function evaluationForFrame(
  solver: SolverResult | null | undefined,
  frame: VisualizationFrameIndex | undefined,
  finalFrame: VisualizationFrameIndex | undefined,
) {
  if (!solver) return null;
  if (!frame) return solver;
  if (frame.role === "initial") return null;
  if (solver.step_evaluations?.length) {
    // 时间证据随同一作业序列化，可直接比较；起始帧不会共享结束帧的评价。
    return frame.role === "solution" ? solver.step_evaluations.find((step) =>
      step.sequence === frame.step && step.increment === frame.increment &&
      step.total_time === (frame.total_time ?? null) &&
      (frame.step_name == null || step.step_id === frame.step_name)
    ) ?? null : null;
  }
  // 旧档案仅在可识别的末帧上显示末步摘要。
  return frame.id === finalFrame?.id &&
    (!solver.verification_step || !frame.step_name || solver.verification_step === frame.step_name)
    ? solver : null;
}

export function inspectorResult(
  result: StudioRunResponse | null,
  task: TaskSummary | null,
  running: boolean,
  job: StudioJobResponse | null,
  clockTick: number,
  frame?: VisualizationFrameIndex,
  finalFrame?: VisualizationFrameIndex,
): { metrics: MetricItem[]; verification: DisplayItem[] } {
  const solver = task?.solver_result;
  const selected = evaluationForFrame(solver, frame, finalFrame);
  const status = task ? taskStatus(task) : result ? runOutcome(result) : null;
  const metrics: MetricItem[] = [
    {
      label: "案例状态",
      value: running ? "运行中" : status ? status.label : "待运行",
      tone: running ? "warn" : (status?.tone ?? "neutral")
    },
    {
      label: resultQuantityLabel(selected?.quantity),
      value: selected?.predicted != null ? formatMeasurement(selected.predicted, selected.unit) : "N/A"
    },
    {
      ...referenceErrorItem(selected),
      tone: selected?.verification_status === "passed" ? "ok"
        : selected?.verification_status === "failed" ? "bad" : "neutral"
    },
    {
      label: "耗时",
      value: running && job ? jobElapsedLabel(job, running, clockTick)
        : result?.metadata?.duration_ms !== undefined ? formatDuration(result.metadata.duration_ms) : "N/A"
    }
  ];
  const verification: DisplayItem[] = [];
  if (solver) {
    const step = frame ? frame.step_name ?? (frame.step != null ? String(frame.step) : undefined)
      : solver.verification_step;
    verification.push({ label: "算例", value: solver.model_case_id || task?.case_id || "N/A" });
    if (step) verification.push({ label: "分析步", value: step });
    if (frame && frame.role === "initial") {
      verification.push({ label: "帧评价", value: "初始帧" });
    } else if (frame && !selected) {
      verification.push({ label: "帧评价", value: "无逐帧评价" });
    }
    if (selected) {
      verification.push({ label: "参考解", value: verificationLabel(selected.verification_status ?? "unverified") });
      if (selected.reference != null) {
        verification.push({ label: "参考值", value: formatMeasurement(selected.reference, selected.unit) });
      }
      const tolerance = referenceToleranceItem(selected);
      if (tolerance.value !== "N/A") verification.push(tolerance);
      const equilibrium = selected.equilibrium;
      if (equilibrium) {
        verification.push({ label: "反力平衡", value: verificationLabel(equilibrium.status) });
        if (typeof equilibrium.max_absolute_error === "number" && Number.isFinite(equilibrium.max_absolute_error)) {
          verification.push({ label: "反力残差", value: formatMeasurement(equilibrium.max_absolute_error, "N") });
        }
      }
    }
    verification.push({ label: "求解器", value: solverLabel(solver.solver) || "N/A" });
  }
  return { metrics, verification };
}

function resultQuantityLabel(quantity?: string) {
  switch (quantity) {
    case "axial_displacement": return "端面轴向位移";
    case "center_deflection": return "板中心挠度";
    case "tip_deflection": return "梁端挠度";
    case "max_displacement": return "最大位移";
    default: return "主结果";
  }
}

function verificationLabel(status: VerificationStatus) {
  return { passed: "通过", failed: "未通过", unverified: "未验证" }[status];
}

export function taskModelLabel(task: TaskSummary) {
  const model = recordValue(task.model_params);
  const caseId = task.solver_result?.model_case_id || task.case_id || textValue(model?.case_id, "");
  const geometry = recordValue(model?.geometry);
  const geometryType = textValue(geometry?.type, "");
  if (caseId && geometryType) {
    return `${caseId} · ${geometryType}`;
  }
  return caseId || geometryType || task.title || "N/A";
}

export function taskResultValue(task: TaskSummary) {
  const solver = task.solver_result;
  if (solver?.predicted === undefined || solver.predicted === null) {
    return "N/A";
  }
  return formatMeasurement(solver.predicted, solver.unit);
}

export function referenceToleranceItem(solver?: ReferenceEvaluation | null): DisplayItem {
  return {
    label: "阈值",
    value: solver?.absolute_tolerance != null ? formatMeasurement(solver.absolute_tolerance, solver.unit)
      : solver?.tolerance != null ? PERCENT_FORMATTER.format(solver.tolerance) : "N/A"
  };
}

export function referenceErrorItem(solver?: ReferenceEvaluation | null): DisplayItem {
  if (solver?.absolute_error != null) {
    return { label: "绝对误差", value: formatMeasurement(solver.absolute_error, solver.unit) };
  }
  return {
    label: "相对误差",
    value: solver?.relative_error != null ? PERCENT_FORMATTER.format(solver.relative_error) : "N/A"
  };
}

function formatMeasurement(value: number, unit = "") {
  const formatted = value !== 0 && Math.abs(value) < 0.0001
    ? value.toExponential(3)
    : formatNumber(value);
  return `${formatted} ${unit}`.trim();
}

export function studyFacts(task: TaskSummary | null): DisplayItem[] {
  const model = recordValue(task?.model_params);
  if (!model) {
    return [];
  }
  const geometry = recordValue(model.geometry);
  const dimensions = recordValue(geometry?.dimensions);
  const material = recordValue(model.material);
  const mesh = recordValue(model.mesh);
  const loads = arrayValue(model.loads).map(recordValue).filter(isRecord);
  const bcs = arrayValue(model.bcs).map(recordValue).filter(isRecord);
  return [
    { label: "几何", value: geometryLabel(geometry, dimensions) },
    { label: "材料", value: materialLabel(material) },
    { label: "载荷", value: loadLabel(loads[0]) },
    { label: "边界", value: boundaryLabel(bcs[0], bcs.length) },
    { label: "网格", value: meshLabel(mesh, task?.mesh_result ?? null) }
  ];
}

export function artifactPaths(summary: WorkflowSummary | undefined, task: TaskSummary | null) {
  const paths = new Set<string>();
  if (summary?.work_dir) {
    paths.add(summary.work_dir);
  }
  if (summary?.report_path) {
    paths.add(summary.report_path);
  }
  if (task?.mesh_result?.mesh_file) {
    paths.add(task.mesh_result.mesh_file);
  }
  if (task?.solver_result?.mesh_file) {
    paths.add(task.solver_result.mesh_file);
  }
  for (const file of task?.solver_result?.output_files ?? []) {
    paths.add(file);
  }
  return [...paths];
}

export function artifactLabel(path: string) {
  const normalized = path.toLowerCase();
  if (normalized.endsWith("report.md")) {
    return "报告";
  }
  if (normalized.endsWith("_mesh.inp")) {
    return "网格";
  }
  if (normalized.endsWith(".frd")) {
    return "结果场";
  }
  if (normalized.endsWith(".inp")) {
    return "求解输入";
  }
  if (normalized.endsWith(".dat")) {
    return "求解数据";
  }
  if (normalized.endsWith(".sta")) {
    return "状态";
  }
  if (normalized.endsWith(".cvg")) {
    return "收敛";
  }
  if (normalized.endsWith(".12d")) {
    return "求解中间";
  }
  return "目录";
}
