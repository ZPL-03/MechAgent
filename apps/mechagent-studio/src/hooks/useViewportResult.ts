import { useEffect, useState } from "react";
import type { StudioApi } from "../lib/api";
import { applyVisualizationFrame, lastSolutionFrame } from "../lib/visualization";
import type { Visualization, VisualizationFrame, VisualizationScene } from "../types";

type LoadedScene = { key: string; scene?: VisualizationScene; error?: string };

export function useViewportResult(
  api: StudioApi, jobId: string | undefined, visual: Visualization | undefined, showResult: boolean,
) {
  const archive = visual?.archive;
  const meshPath = archive?.mesh_artifact;
  const meshKey = jobId && meshPath && archive ? `${jobId}:${meshPath}:${archive.mesh_sha256}` : "";
  const [meshState, setMeshState] = useState<LoadedScene>();
  const [frameState, setFrameState] = useState<LoadedScene>();
  const [selection, setSelection] = useState<{ key: string; id: number }>();
  const [meshAttempt, setMeshAttempt] = useState(0);
  const [frameAttempt, setFrameAttempt] = useState(0);
  const mesh = meshState?.key === meshKey ? meshState.scene : undefined;
  const frame = (selection?.key === meshKey
    ? archive?.frames.find((entry) => entry.id === selection.id) : undefined) ??
    lastSolutionFrame(archive?.frames ?? []);
  const framePath = showResult ? frame?.artifact : null;
  const frameKey = meshKey && framePath ? `${meshKey}:${framePath}` : "";

  useEffect(() => {
    if (!jobId || !meshPath || !meshKey || archive?.schema_version !== 1) return;
    const controller = new AbortController();
    void api.fetchJobArtifact<VisualizationScene>(jobId, meshPath, controller.signal)
      .then((scene) => {
        if (!scene.has_real_mesh || !Array.isArray(scene.nodes) || !Array.isArray(scene.elements) ||
          scene.nodes.length === 0 || scene.elements.length === 0) {
          throw new Error("作业网格对象无效。");
        }
        if (!controller.signal.aborted) setMeshState({ key: meshKey, scene });
      })
      .catch((error: unknown) => {
        if (!controller.signal.aborted) setMeshState({ key: meshKey, error: String(error instanceof Error ? error.message : error) });
      });
    return () => controller.abort();
  }, [api, jobId, meshPath, meshKey, archive?.schema_version, meshAttempt]);

  useEffect(() => {
    if (!jobId || !mesh || !frame || !framePath || !frameKey || !archive) return;
    const controller = new AbortController();
    void api.fetchJobArtifact<VisualizationFrame>(jobId, framePath, controller.signal)
      .then((values) => {
        if (controller.signal.aborted) return;
        const scene = applyVisualizationFrame(mesh, values, frame, archive.mesh_sha256);
        setFrameState({ key: frameKey, scene });
      })
      .catch((error: unknown) => {
        if (!controller.signal.aborted) setFrameState({ key: frameKey, error: String(error instanceof Error ? error.message : error) });
      });
    return () => controller.abort();
  }, [api, jobId, mesh, frame, framePath, frameKey, archive, frameAttempt]);

  const error = (archive && archive.schema_version !== 1 ? "视口对象版本不受支持。" : undefined) ??
    (archive && !jobId ? "缺少结果所属作业。" : undefined) ??
    (meshState?.key === meshKey ? meshState.error : undefined) ??
    (frameState?.key === frameKey ? frameState.error : undefined);
  const framed = frameState?.key === frameKey ? frameState.scene : undefined;
  return {
    scene: archive ? framed ?? mesh : visual?.scene ?? undefined,
    topology: mesh,
    frames: archive?.frames ?? [],
    frame,
    loading: Boolean(archive && !error && (!mesh || (framePath && !framed))),
    error,
    diagnostic: archive?.diagnostic,
    selectFrame: (id: number) => setSelection({ key: meshKey, id }),
    retry: () => {
      if (!mesh) {
        setMeshState(undefined);
        setMeshAttempt((count) => count + 1);
      } else {
        setFrameState(undefined);
        setFrameAttempt((count) => count + 1);
      }
    },
  };
}
