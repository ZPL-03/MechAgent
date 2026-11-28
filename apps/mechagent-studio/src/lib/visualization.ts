import type {
  StudioRunResponse, TaskSummary, Visualization, VisualizationFrame,
  VisualizationFrameIndex, VisualizationScene,
} from "../types";
import { RESULT_RENDER_MODE_INDEX } from "./constants";

export function visualizationsForTask(visuals: Visualization[], task: TaskSummary | null) {
  if (!task) {
    return visuals;
  }
  const matched = visuals.filter((visual) => visual.task_id === task.task_id);
  return matched;
}

export function defaultRenderModeIndex(
  runResult: StudioRunResponse | null,
  task: TaskSummary | null = null
) {
  if (!runResult?.success || RESULT_RENDER_MODE_INDEX < 0) {
    return 0;
  }
  const selectedTask = task ?? runResult.summary.tasks?.[0] ?? null;
  const visuals = visualizationsForTask(runResult.visualizations, selectedTask);
  return visuals.some((visual) => visual.scene?.has_real_results ||
    visual.archive?.frames.some((frame) => frame.artifact || frame.native_fields)) ? RESULT_RENDER_MODE_INDEX : 0;
}

export function lastSolutionFrame(frames: VisualizationFrameIndex[]) {
  // 最终帧缺场时保留该帧，不把上一帧当作最终结果。
  return [...frames].reverse().find((frame) => frame.role !== "initial") ?? frames.at(-1);
}

function validVector(vector: unknown): vector is [number, number, number] {
  return Array.isArray(vector) && vector.length === 3 && vector.every(Number.isFinite);
}

export function applyVisualizationFrame(
  mesh: VisualizationScene, frame: VisualizationFrame,
  index: VisualizationFrameIndex, meshDigest: string,
): VisualizationScene {
  const size = mesh.nodes.length;
  if (frame.schema_version !== 1 || frame.id !== index.id || frame.mesh_sha256 !== meshDigest ||
    !Array.isArray(frame.fields) || frame.fields.length === 0 ||
    frame.fields.length !== index.field_keys.length ||
    frame.fields.some((field, i) => field.key !== index.field_keys[i] ||
      !Array.isArray(field.values) || field.values.length !== size ||
      !field.values.every(Number.isFinite) || !Number.isFinite(field.min) ||
      !Number.isFinite(field.max) || field.min > field.max) ||
    (frame.displacements !== null && (!Array.isArray(frame.displacements) ||
      frame.displacements.length !== size || !frame.displacements.every(validVector))) ||
    !Number.isFinite(frame.deformation_scale) || !validVector(frame.deformed_bounds?.min) ||
    !validVector(frame.deformed_bounds?.max)) {
    throw new Error("结果帧与网格索引不一致。");
  }
  const fields = frame.fields.map(({ values: _, ...field }) => field);
  return {
    ...mesh,
    mode: "result",
    nodes: mesh.nodes.map((node, i) => ({
      id: node.id,
      position: node.position,
      displacement: frame.displacements?.[i],
      fields: Object.fromEntries(frame.fields.map((field) => [field.key, field.values[i]])),
    })),
    fields,
    deformation_scale: frame.deformation_scale,
    bounds: { original: mesh.bounds.original, deformed: frame.deformed_bounds },
    has_real_results: true,
  };
}
