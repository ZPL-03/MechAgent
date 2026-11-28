import { useI18n } from "./i18n/LocaleProvider";
import { lazy, Suspense, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { StudioApi } from "./lib/api";
import { Boxes, FileWarning, LoaderCircle } from "lucide-react";
import type { ExampleFilter, RunHistoryItem, SideTab } from "./lib/uiTypes";
import type { StudioInputMode, StudioRunResponse } from "./types";
import {
  HISTORY_UNDO_TIMEOUT_MS,
  MAX_HISTORY_ITEMS,
  RENDER_MODES,
  URL_SYNC_DEBOUNCE_MS,
} from "./lib/constants";
import { writeClipboardText } from "./lib/clipboard";
import { reproducibleCliCommand } from "./lib/cli";
import { runtimeStatus } from "./lib/diagnostics";
import {
  downloadReport,
  downloadSummaryJson,
  downloadVisualization,
} from "./lib/download";
import { displayExamples, filterExamples } from "./lib/examples";
import { recentJobEvents, runError } from "./lib/job";
import {
  artifactPaths,
  inspectorResult,
  runOutcome,
  studyFacts,
} from "./lib/results";
import { buildAgentChain } from "./lib/agentChain";
import { buildStageRows } from "./lib/stages";
import {
  createHistoryItem,
  loadRunHistory,
  saveRunHistory,
} from "./lib/storage";
import {
  initialAutoRunFromUrl,
  initialLlmAgentsFromUrl,
  initialRenderModeIndexFromUrl,
  initialRequestFromUrl,
  removeAutoRunQuery,
  replaceStudioUrl,
  studioWorkspaceLink,
} from "./lib/url";
import {
  defaultRenderModeIndex,
  lastSolutionFrame,
  visualizationsForTask,
} from "./lib/visualization";
import { usePersistentJob } from "./hooks/usePersistentJob";
import { ServerJobs } from "./components/ServerJobs";
import { useInspection } from "./hooks/useInspection";
import { useCaseDraft } from "./hooks/useCaseDraft";
import { CaseControls } from "./components/CaseControls";
import { CADControls } from "./components/CADControls";
import { NativePointPanel } from "./components/NativePointPanel";
import { useCADCaseDraft } from "./hooks/useCADCaseDraft";
import { useStudioBootstrap } from "./hooks/useStudioBootstrap";
import { useToast } from "./hooks/useToast";
import { useViewportResult } from "./hooks/useViewportResult";
import { Composer } from "./components/Composer";
import { EmptyState } from "./components/common";
import { InspectorRail } from "./components/Inspector";
import { SidePanel } from "./components/Sidebar";
import { Topbar } from "./components/Topbar";
import {
  ReportPanel,
  ViewportFrameBar,
  ViewportPanel,
  WorkflowStepper,
} from "./components/Workspace";

const ThreeViewport = lazy(() =>
  import("./ThreeViewport").then((module) => ({
    default: module.ThreeViewport,
  })),
);

export function App({ api, localWorkspace, canSubmit, access }: {
  api: StudioApi; localWorkspace: boolean; canSubmit: boolean; access?: ReactNode;
}) {
  const { t } = useI18n();
  const autoRunRequested = useRef(localWorkspace && initialAutoRunFromUrl());
  const autoRunStarted = useRef(false);
  const [request, setRequest] = useState(() => localWorkspace ? initialRequestFromUrl() : "");
  const [inputMode, setInputMode] = useState<StudioInputMode>("text");
  const caseMode = inputMode !== "text";
  const cadMode = inputMode === "cad";
  const caseDraft = useCaseDraft(api, inputMode === "case");
  const cadDraft = useCADCaseDraft(api);
  const [wantsCADPreview, setWantsCADPreview] = useState(false);
  const showCADPreview = cadMode && wantsCADPreview && Boolean(cadDraft.fileName);
  const cadPreview = showCADPreview ? cadDraft.preview : undefined;
  const cadFaceOrders = useMemo(() => new Map(
    cadDraft.faces.map((face, index) => [face.stable_id, index + 1]),
  ), [cadDraft.faces]);
  const preparedReady = cadMode ? Boolean(cadDraft.submission) : Boolean(caseDraft.inspection?.ready);
  const [useLlmAgents, setUseLlmAgents] = useState(() =>
    localWorkspace && initialLlmAgentsFromUrl(),
  );
  const [monitorTick, setMonitorTick] = useState(0);
  const [result, setResult] = useState<StudioRunResponse | null>(null);
  const [selectedTaskIndex, setSelectedTaskIndex] = useState(0);
  const [selectedVisualIndex, setSelectedVisualIndex] = useState(0);
  const [selectedRenderModeIndex, setSelectedRenderModeIndex] = useState(() =>
    initialRenderModeIndexFromUrl(),
  );
  const [selectedSideTab, setSelectedSideTab] = useState<SideTab>("examples");
  const [exampleFilter, setExampleFilter] = useState<ExampleFilter>("all");
  const [exampleQuery, setExampleQuery] = useState("");
  const [history, setHistory] = useState<RunHistoryItem[]>(() =>
    localWorkspace ? loadRunHistory() : [],
  );
  const [activeHistoryId, setActiveHistoryId] = useState<string | null>(null);
  const [isHistoryView, setIsHistoryView] = useState(false);
  const [recentlyClearedHistory, setRecentlyClearedHistory] = useState<
    RunHistoryItem[] | null
  >(null);

  const jobRuntime = usePersistentJob(api, localWorkspace, (requestText, runResult, kind) => {
    setResult(runResult);
    setSelectedRenderModeIndex(defaultRenderModeIndex(runResult));
    if (!kind || kind === "text") {
      setRequest(requestText);
      if (localWorkspace) recordRun(requestText, runResult);
    }
  });
  const { activeJob, running, setActiveJob } = jobRuntime;
  useEffect(() => {
    if (activeJob?.input_kind === "case" || activeJob?.input_kind === "cad") {
      setInputMode(activeJob.input_kind);
    } else if (activeJob) {
      setInputMode("text");
      setRequest(activeJob.request);
      setUseLlmAgents(activeJob.use_llm_agents);
    }
  }, [activeJob?.job_id]);

  const { health, diagnostics, capabilities, catalogExamples } =
    useStudioBootstrap(api);
  const { inspection, inspectionRunning } = useInspection(api, caseMode ? "" : request);
  const { notice, showNotice } = useToast();

  const activeHistoryItem = useMemo(
    () => history.find((item) => item.id === activeHistoryId) ?? null,
    [activeHistoryId, history],
  );
  const selectedRenderMode =
    RENDER_MODES[selectedRenderModeIndex] ?? RENDER_MODES[0];

  useEffect(() => {
    if (!recentlyClearedHistory) {
      return undefined;
    }
    const timeoutId = window.setTimeout(() => {
      setRecentlyClearedHistory(null);
    }, HISTORY_UNDO_TIMEOUT_MS);
    return () => window.clearTimeout(timeoutId);
  }, [recentlyClearedHistory]);

  useEffect(() => {
    if (!running) {
      return undefined;
    }
    const intervalId = window.setInterval(() => {
      setMonitorTick((current) => current + 1);
    }, 1000);
    return () => window.clearInterval(intervalId);
  }, [running]);

  useEffect(() => {
    if (!localWorkspace) return;
    const timeoutId = window.setTimeout(() => {
      replaceStudioUrl(caseMode ? "" : request, !caseMode && useLlmAgents, selectedRenderMode.key);
    }, URL_SYNC_DEBOUNCE_MS);
    return () => window.clearTimeout(timeoutId);
  }, [caseMode, localWorkspace, request, selectedRenderMode.key, useLlmAgents]);

  useEffect(() => {
    if (
      !autoRunRequested.current ||
      autoRunStarted.current ||
      caseMode ||
      running ||
      result ||
      !request.trim()
    ) {
      return;
    }
    autoRunStarted.current = true;
    removeAutoRunQuery();
    void runSimulation();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [request, result, running]);

  // 更换源文件时，预览不沿用前一次作业的验收或报告。
  const shownResult = showCADPreview ? null : result;
  const shownJob = showCADPreview ? null : activeJob;
  const tasks = shownResult?.summary.tasks ?? [];
  const examples = useMemo(
    () => displayExamples(catalogExamples, capabilities),
    [catalogExamples, capabilities],
  );
  const filteredExamples = useMemo(
    () => filterExamples(examples, exampleFilter, exampleQuery),
    [exampleFilter, exampleQuery, examples],
  );

  const selectedTask = tasks[selectedTaskIndex] ?? tasks[0] ?? null;
  const taskVisualizations = visualizationsForTask(
    shownResult?.visualizations ?? [],
    selectedTask,
  );
  const selectedVisualization = taskVisualizations[selectedVisualIndex] ?? taskVisualizations[0];
  // 消息型结果没有工程图形，使用工作台自身的主题与可访问性样式。
  const activeVisualization = selectedVisualization?.kind === "message" ? undefined : selectedVisualization;
  const isResultMode = selectedRenderMode.key === "result";
  const viewport = useViewportResult(api, activeJob?.job_id, activeVisualization, isResultMode);
  const missingFrame = isResultMode && Boolean(activeVisualization?.archive) && !viewport.frame?.artifact;
  const viewportMessage = viewport.error ?? (viewport.loading
    ? (viewport.topology ? "正在读取分析帧…" : "正在读取求解网格…")
    : viewport.diagnostic ?? (missingFrame ? "此帧没有覆盖网格的节点场。" : undefined));
  const downloadTitle = activeVisualization
    ? viewport.scene
      ? t("下载当前 3D PNG")
      : t("下载当前 SVG")
    : t("下载当前可视化");
  const stages = useMemo(
    () => buildStageRows(shownResult, running, shownJob),
    [shownJob, shownResult, running],
  );
  const agentChain = useMemo(
    () => buildAgentChain(shownResult, selectedTask),
    [shownResult, selectedTask],
  );
  const eventLog = recentJobEvents(shownJob);
  const summaryJson = useMemo(
    () => (shownResult ? JSON.stringify(shownResult.summary, null, 2) : "{}"),
    [shownResult],
  );
  const { metrics, verification } = inspectorResult(
    shownResult,
    selectedTask,
    running,
    shownJob,
    monitorTick,
    viewport.frame,
    lastSolutionFrame(viewport.frames),
  );
  const facts = studyFacts(selectedTask);
  const artifacts = artifactPaths(shownResult?.summary, selectedTask);
  const outcome = shownResult ? runOutcome(shownResult, selectedTask) : null;
  const cliCommand = useMemo(
    () =>
      reproducibleCliCommand(
        request,
        useLlmAgents,
        health?.python_executable,
      ),
    [health?.python_executable, request, useLlmAgents],
  );
  const workspaceLink = useMemo(
    () =>
      localWorkspace ? studioWorkspaceLink(request, useLlmAgents, selectedRenderMode.key) : "",
    [localWorkspace, request, selectedRenderMode.key, useLlmAgents],
  );
  const statusMessage = running
    ? t("仿真运行中…")
    : outcome
      ? t("仿真{0}", outcome.label)
      : t("等待仿真");
  const runtimeStatusInfo = runtimeStatus(diagnostics, health);

  async function runSimulation(requestOverride?: string) {
    if (!canSubmit || running) return;
    if (caseMode && requestOverride === undefined) {
      if (cadMode) {
        if (!cadDraft.submission) return;
        resetRunView();
        await jobRuntime.startCase({ kind: "cad", submission: cadDraft.submission }, cadDraft.submission.case.case_id);
      } else {
        if (!caseDraft.input || !caseDraft.inspection?.ready) return;
        resetRunView();
        await jobRuntime.startCase({ kind: "case", submission: caseDraft.input }, caseDraft.inspection.case_id);
      }
      return;
    }
    const requestText = (requestOverride ?? request).trim();
    if (!requestText) {
      setResult(runError("请输入结构、材料、边界和载荷信息。"));
      return;
    }
    if (requestOverride !== undefined) {
      setInputMode("text");
      setRequest(requestText);
    }
    resetRunView();
    await jobRuntime.start(requestText, useLlmAgents);
  }

  function resetRunView() {
    setWantsCADPreview(false);
    setResult(null);
    setActiveHistoryId(null);
    setIsHistoryView(false);
    setActiveJob(null);
    setMonitorTick(0);
    setSelectedTaskIndex(0);
    setSelectedVisualIndex(0);
    setSelectedRenderModeIndex(0);
  }

  function recordRun(requestText: string, runResult: StudioRunResponse) {
    const item = createHistoryItem(requestText, runResult);
    setActiveHistoryId(item.id);
    setIsHistoryView(false);
    setHistory((current) =>
      saveRunHistory([item, ...current].slice(0, MAX_HISTORY_ITEMS)),
    );
  }

  function selectTask(index: number) {
    setSelectedTaskIndex(index);
    setSelectedVisualIndex(0);
    setSelectedRenderModeIndex(
      defaultRenderModeIndex(result, tasks[index] ?? null),
    );
  }

  function selectHistoryItem(item: RunHistoryItem) {
    if (running) return;
    setInputMode("text");
    setRequest(item.request);
    setResult(item.result);
    setActiveJob(null);
    setActiveHistoryId(item.id);
    setIsHistoryView(true);
    setSelectedTaskIndex(0);
    setSelectedVisualIndex(0);
    setSelectedRenderModeIndex(defaultRenderModeIndex(item.result));
  }

  function rerunHistoryItem(item: RunHistoryItem) {
    setActiveHistoryId(item.id);
    void runSimulation(item.request);
  }

  function clearHistory() {
    if (history.length === 0) {
      return;
    }
    setRecentlyClearedHistory(history);
    setHistory(saveRunHistory([]));
    setActiveHistoryId(null);
    setIsHistoryView(false);
  }

  function restoreHistory() {
    if (!recentlyClearedHistory) {
      return;
    }
    setHistory(saveRunHistory(recentlyClearedHistory));
    setRecentlyClearedHistory(null);
  }

  async function copyTextToClipboard(text: string, label: string) {
    if (!text) {
      return;
    }
    const copied = await writeClipboardText(text);
    if (copied) {
      showNotice(`已复制：${label}。`);
    } else {
      showNotice(`复制失败：${label}。请检查浏览器剪贴板权限。`, "bad");
    }
  }

  return (
    <div className="app-shell">
      <a className="skip-link" href="#main-workbench">
        {t("跳转到工作台")}
      </a>

      <Topbar
        result={shownResult}
        running={running}
        diagnostics={diagnostics}
        health={health}
        runtimeStatusInfo={runtimeStatusInfo}
        statusMessage={statusMessage}
        access={access}
      />

      <div className="toast-region" aria-live="polite" aria-atomic="true">
        {notice && (
          <div className={`toast-message tone-${notice.tone}`} role="status">
            {notice.message}
          </div>
        )}
      </div>

      <WorkflowStepper
        request={shownJob?.request ?? (caseMode ? (cadMode ? cadDraft.fileName : caseDraft.fileName) : request)}
        inputMode={shownJob?.input_kind ?? inputMode}
        ready={caseMode ? preparedReady : Boolean(inspection?.ready)}
        inspectionRunning={caseMode ? (cadMode ? cadDraft.loading : caseDraft.loading) : inspectionRunning}
        running={running}
        result={shownResult}
      />

      <div className="studio-layout">
        <aside className="left-rail" aria-label={t("仿真输入")}>
          <Composer
            inputMode={inputMode}
            onInputModeChange={setInputMode}
            caseControls={<CaseControls draft={caseDraft} running={running} />}
            cadControls={<CADControls draft={cadDraft} running={running} onPreview={() => setWantsCADPreview(true)} />}
            caseReady={preparedReady}
            request={request}
            onRequestChange={setRequest}
            useLlmAgents={useLlmAgents}
            onLlmAgentsChange={setUseLlmAgents}
            inspection={inspection}
            inspectionRunning={inspectionRunning}
            running={running}
            canSubmit={canSubmit}
            onRun={() => void runSimulation()}
            job={shownJob}
            jobError={showCADPreview ? "" : jobRuntime.error}
            disconnected={jobRuntime.disconnected}
            onCancel={() => void jobRuntime.cancel()}
            onReconnect={jobRuntime.reconnect}
            onStopTracking={jobRuntime.stopTracking}
            cliCommand={cliCommand}
            workspaceLink={workspaceLink}
            onCopy={(text, label) => void copyTextToClipboard(text, label)}
          />
          <SidePanel
            selectedSideTab={selectedSideTab}
            onSelectSideTab={setSelectedSideTab}
            examples={filteredExamples}
            totalCount={examples.length}
            exampleFilter={exampleFilter}
            exampleQuery={exampleQuery}
            onFilterChange={setExampleFilter}
            onQueryChange={setExampleQuery}
            onSelectExample={(text) => { setInputMode("text"); setRequest(text); }}
            history={history}
            activeHistoryId={activeHistoryId}
            recentlyClearedCount={recentlyClearedHistory?.length ?? 0}
            onClearHistory={clearHistory}
            onUndoClear={restoreHistory}
            onSelectHistory={selectHistoryItem}
            facts={facts}
            showLocalHistory={localWorkspace}
            serverJobs={<ServerJobs api={api} canSubmit={canSubmit} running={running} onOpen={(job) => {
              setWantsCADPreview(false);
              setResult(null);
              setActiveHistoryId(null);
              setIsHistoryView(false);
              setSelectedTaskIndex(0);
              setSelectedVisualIndex(0);
              void jobRuntime.open(job);
            }} />}
          />
        </aside>

        <main className="workspace" id="main-workbench">
          <ViewportPanel
            cadPreview={showCADPreview}
            cadSelectable={Boolean(cadPreview?.surface && cadFaceOrders.size)}
            onReturnToResult={showCADPreview && result ? () => setWantsCADPreview(false) : undefined}
            selectedTask={selectedTask}
            tasks={tasks}
            selectedTaskIndex={selectedTaskIndex}
            onSelectTask={selectTask}
            renderModeIndex={selectedRenderModeIndex}
            onSelectRenderMode={setSelectedRenderModeIndex}
            downloadDisabled={!activeVisualization || viewport.loading || Boolean(viewport.error) || missingFrame}
            downloadTitle={downloadTitle}
            onDownload={() =>
              downloadVisualization(activeVisualization, selectedRenderMode.key, viewport.frame?.id)
            }
          >
            {showCADPreview ? (
              cadPreview?.surface ? (
                <Suspense fallback={<p className="caption" role="status">{t("3D 视图加载中")}</p>}>
                  <ThreeViewport cad={{
                    surface: cadPreview.surface,
                    geometry: cadPreview.geometry,
                    faceOrders: cadFaceOrders,
                    roles: cadDraft.roles,
                    activeFace: cadDraft.activeFace,
                    onSelectFace: cadDraft.setActiveFace,
                  }} />
                </Suspense>
              ) : (
                <p className="caption" role="status">{t(cadDraft.loading
                  ? "正在读取 CAD 拓扑…"
                  : "没有可显示的 CAD 曲面。")}</p>
              )
            ) : activeVisualization ? (
              <>
                {activeVisualization.archive && (
                  <ViewportFrameBar
                    frames={viewport.frames}
                    frame={isResultMode ? viewport.frame : undefined}
                    onSelect={viewport.selectFrame}
                    message={viewportMessage}
                    retry={viewport.error ? viewport.retry : undefined}
                  />
                )}
                {viewport.scene ? (
                  <Suspense
                    fallback={
                      <div
                        className="three-loading"
                        aria-label={t("3D 视图加载中")}
                      >
                        <LoaderCircle
                          aria-hidden="true"
                          className="spin"
                          size={18}
                        />
                      </div>
                    }
                  >
                    <ThreeViewport
                      scene={viewport.scene}
                      topology={viewport.topology}
                      mode={selectedRenderMode.key}
                    />
                  </Suspense>
                ) : !activeVisualization.archive ? (
                  <div
                    className="svg-stage"
                    role="img"
                    aria-label={`${activeVisualization.title}：${activeVisualization.caption}`}
                    dangerouslySetInnerHTML={{
                      __html: activeVisualization.svg,
                    }}
                  />
                ) : null}
                {isResultMode && activeJob?.job_id && viewport.frame?.native_fields && (
                  <NativePointPanel api={api} jobId={activeJob.job_id} frame={viewport.frame} />
                )}
                {(!activeVisualization.archive || selectedRenderMode.key === "geometry") && (
                  <p className="caption">{t(activeVisualization.caption)}</p>
                )}
              </>
            ) : (
              <EmptyState
                icon={result && !isHistoryView ? <FileWarning size={27} /> : <Boxes size={30} />}
                title={
                  isHistoryView ? t("历史结果已回看") : result ? t("没有可显示的结果") : t("等待结果场")
                }
                text={
                  isHistoryView
                    ? t(
                        "当前历史仅保留摘要和报告。重跑此请求可恢复几何、网格和结果视图。",
                      )
                    : result
                      ? t(selectedVisualization?.caption ?? "诊断见验收状态和工程报告。")
                      : t("运行后展示由求解摘要、网格文件和位移场生成的工程视图。")
                }
                actionLabel={isHistoryView ? t("重跑此请求") : undefined}
                onAction={
                  isHistoryView && activeHistoryItem
                    ? () => rerunHistoryItem(activeHistoryItem)
                    : undefined
                }
              />
            )}
          </ViewportPanel>

          <ReportPanel
            result={shownResult}
            tasks={tasks}
            selectedTaskIndex={selectedTaskIndex}
            onSelectTask={selectTask}
            onDownloadReport={() => downloadReport(result, selectedTask)}
            onCopyReport={() =>
              void copyTextToClipboard(
                result?.report ?? "",
                t("Markdown 工程报告"),
              )
            }
          />
        </main>

        <InspectorRail
          api={api}
          monitorTick={monitorTick}
          activeJob={shownJob}
          result={shownResult}
          running={running}
          selectedTask={selectedTask}
          metrics={metrics}
          verification={verification}
          stages={stages}
          agentChain={agentChain}
          artifacts={artifacts}
          summaryJson={summaryJson}
          eventLog={eventLog}
          onCopyArtifact={(artifact, label) =>
            void copyTextToClipboard(artifact, t("{0}产物路径", label))
          }
          onCopyJobId={(id) => void copyTextToClipboard(id, t("作业标识"))}
          onDownloadJson={() =>
            downloadSummaryJson(result, selectedTask, summaryJson)
          }
          onCopyJson={() =>
            void copyTextToClipboard(summaryJson, t("摘要 JSON"))
          }
        />
      </div>
    </div>
  );
}
