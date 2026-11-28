import { describe, expect, it } from "vitest";
import type { SolverResult, TaskSummary, VisualizationFrameIndex } from "../types";
import { inspectorResult } from "./results";

const load: VisualizationFrameIndex = {
  id: 1, step: 1, step_name: "load", role: "solution", increment: 1, total_time: 0.25,
  artifact: "results/0/frames/1.json", field_keys: ["u_mag"],
};
const unload: VisualizationFrameIndex = {
  ...load, id: 3, step: 2, step_name: "unload", total_time: 0.75,
};
const task = (solver_result: SolverResult): TaskSummary => ({
  task_id: "TASK_1", case_id: "axial-solid", title: "轴向实体", solver_result,
});
const legacy: SolverResult = {
  success: true, unit: "mm", predicted: 0, reference: 0, verification_status: "passed",
  verification_step: "unload", absolute_error: 0, absolute_tolerance: 1e-9,
  equilibrium: { status: "passed", max_absolute_error: 0 },
};
const rows: SolverResult = {
  ...legacy, case_verification_status: "failed",
  step_evaluations: [
    {
      step_id: "load", sequence: 1, increment: 1, total_time: 0.25,
      predicted: 0.02, reference: 0.01, unit: "mm", relative_error: 1, tolerance: 0.08,
      verification_status: "failed", equilibrium: { status: "unverified" },
    },
    {
      step_id: "unload", sequence: 2, increment: 1, total_time: 0.75,
      predicted: 0, reference: 0, unit: "mm", absolute_error: 0, absolute_tolerance: 1e-9,
      verification_status: "passed", equilibrium: { status: "passed", max_absolute_error: 0 },
    },
  ],
};
const inspect = (solver: SolverResult, frame: VisualizationFrameIndex) =>
  inspectorResult(null, task(solver), false, null, 0, frame, unload);

// 帧值跟随选择，案例总状态随所有步共同判定。
describe("inspectorResult", () => {
  it("shows the selected ending frame and preserves the failed case status", () => {
    const first = inspect(rows, load);
    expect(first.metrics).toContainEqual({ label: "主结果", value: "0.02 mm" });
    expect(first.verification).toContainEqual({ label: "反力平衡", value: "未验证" });
    const last = inspect(rows, unload);
    expect(last.metrics).toContainEqual({ label: "绝对误差", value: "0 mm", tone: "ok" });
    expect(last.metrics).toContainEqual({ label: "案例状态", value: "未通过", tone: "bad" });
    expect(last.verification).toContainEqual({ label: "参考解", value: "通过" });
  });

  it.each([
    [{ ...load, id: 0, increment: 0, role: "initial" } as const, "初始帧"],
    [{ ...load, total_time: 0.2 }, "无逐帧评价"],
    [{ ...load, step_name: "other" }, "无逐帧评价"],
    [{ ...load, increment: 2 }, "无逐帧评价"],
  ] as const)("leaves unmatched frames without verification values", (frame, status) => {
    const selected = inspect(rows, frame);
    expect(selected.metrics).toContainEqual({ label: "主结果", value: "N/A" });
    expect(selected.verification).toContainEqual({ label: "帧评价", value: status });
    expect(selected.verification.some(({ label }) => label === "参考解" || label === "反力平衡")).toBe(false);
  });

  it("keeps the legacy evaluation on its final frame", () => {
    expect(inspect(legacy, load).verification).toContainEqual({ label: "帧评价", value: "无逐帧评价" });
    expect(inspect(legacy, unload).verification).toContainEqual({ label: "参考解", value: "通过" });
    expect(inspect({ ...legacy, verification_step: "other" }, unload).verification)
      .toContainEqual({ label: "帧评价", value: "无逐帧评价" });
  });
});
