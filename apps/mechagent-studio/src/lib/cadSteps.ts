import type { StaticLoadStep, StudioCaseSolver } from "../types";

export const MAX_CAD_STEPS = 16;
export const MAX_STATIC_INCREMENTS = 100;
export type CADStepDraft = {
  key: number; name: string; scale: string; duration: string; increments: string; outputInterval: string;
};

export function readCADSteps(rows: CADStepDraft[], magnitude: number, solver: StudioCaseSolver):
    { steps: StaticLoadStep[] } | { issue: string; row: number } {
  const ids = new Set<string>();
  const steps: StaticLoadStep[] = [];
  let time = 0;
  for (const [index, draft] of rows.entries()) {
    const row = index + 1;
    const id = draft.name.toLowerCase();
    if (!/^[A-Za-z][A-Za-z0-9_.-]{0,63}$/.test(draft.name)) {
      return { row, issue: "第 {0} 步的名称须以字母开头，可用字母、数字、点、下划线和连字符。" };
    }
    if (ids.has(id)) return { row, issue: "第 {0} 步的名称与前面的分析步重复。" };
    const loadScale = Number(draft.scale);
    if (!draft.scale.trim() || !Number.isFinite(loadScale) || loadScale < 0 ||
        (Number.isFinite(magnitude) && !Number.isFinite(magnitude * loadScale))) {
      return { row, issue: "第 {0} 步的载荷比例须为非负数，缩放后的载荷须为有限数。" };
    }
    const duration = Number(draft.duration);
    const end = time + duration;
    if (!Number.isFinite(end) || end <= time) {
      return { row, issue: "第 {0} 步的时长须大于零，累计时间须严格递增。" };
    }
    const increments = Number(draft.increments);
    const outputInterval = Number(draft.outputInterval);
    if (!Number.isInteger(increments) || increments < 1 || increments > MAX_STATIC_INCREMENTS) {
      return { row, issue: "第 {0} 步的增量数须为 1 至 100 的整数。" };
    }
    if (!Number.isInteger(outputInterval) || outputInterval < 1 || outputInterval > increments) {
      return { row, issue: "第 {0} 步的输出间隔须为 1 至增量数之间的整数。" };
    }
    if (solver === "calculix" && increments !== 1) {
      return { row, issue: "第 {0} 步：CalculiX 只接受一个增量。" };
    }
    ids.add(id);
    steps.push({ step_id: draft.name, sequence: row, load_scale: loadScale, duration,
      ...(increments !== 1 && { increments, output_interval: outputInterval }),
    });
    time = end;
  }
  return { steps };
}
