import type {
  StudioCapabilitiesResponse,
  StudioCapability,
  StudioCaseInspection,
  StudioCaseSubmission,
  CADFormat,
  CADJobSubmission,
  CADPreview,
  NativeFrameSlice,
  StudioDiagnosticsResponse,
  StudioExample,
  StudioExamplesResponse,
  StudioHealth,
  StudioInspectionResponse,
  StudioJobPage,
  StudioJobResponse,
  StudioScope,
  StudioSession,
} from "../types";

type JsonObject = Record<string, unknown>;
const MAX_NATIVE_FRAME_BYTES = 32 * 1024 * 1024;

export class ApiError extends Error {
  constructor(
    message: string,
    public status: number,
    public code?: string,
    public detail: unknown = message,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

function isJsonObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function errorMessage(detail: unknown, fallback: string): string {
  if (typeof detail === "string" && detail) return detail;
  if (detail !== undefined && detail !== null) {
    try {
      return JSON.stringify(detail) ?? fallback;
    } catch {
      return fallback;
    }
  }
  return fallback;
}

async function readPayload(response: Response): Promise<unknown> {
  if (typeof response.text === "function") {
    try {
      const text = await response.text();
      if (!text) return {};
      try {
        return JSON.parse(text) as unknown;
      } catch {
        return { detail: text };
      }
    } catch {
      return {};
    }
  }
  try {
    return await response.json();
  } catch {
    return {};
  }
}

function apiError(payload: unknown, status: number, fallback: string): ApiError {
  const body = isJsonObject(payload) ? payload : {};
  const detail = body.detail ?? (typeof payload === "string" ? payload : fallback);
  const code = typeof body.code === "string" ? body.code : undefined;
  return new ApiError(errorMessage(detail, fallback), status, code, detail);
}

interface TransportOptions {
  apiKey?: string;
  signal?: AbortSignal;
  onUnauthorized?: () => void;
}

function studioTransport({ apiKey, signal, onUnauthorized }: TransportOptions) {
  async function request(path: string, fallback: string, init: RequestInit = {}): Promise<Response> {
    const operation = init.signal && signal ? AbortSignal.any([init.signal, signal]) : init.signal ?? signal;
    operation?.throwIfAborted();
    const headers = new Headers(init.headers);
    if (apiKey) headers.set("Authorization", `Bearer ${apiKey}`);
    let response: Response;
    try {
      // 所有调用使用确定的同源 API 路径；拒绝重定向并禁用浏览器缓存。
      response = await fetch(`/api/v1/${path}`, {
        ...init, headers, signal: operation, mode: "same-origin", redirect: "error", cache: "no-store",
      });
    } catch (error) {
      if (error instanceof Error && error.name === "AbortError") throw error;
      const message = error instanceof Error ? error.message : String(error);
      throw new ApiError(message || "Studio 服务连接失败。", 0, "transport_error", error);
    }
    operation?.throwIfAborted();
    if (!response.ok) {
      if (response.status === 401) onUnauthorized?.();
      const payload = await readPayload(response);
      throw apiError(payload, response.status, fallback);
    }
    return response;
  }

  return {
    async json<T>(path: string, fallback: string, init?: RequestInit): Promise<T> {
      const response = await request(path, fallback, init);
      const payload = await readPayload(response);
      signal?.throwIfAborted();
      init?.signal?.throwIfAborted();
      return payload as T;
    },
    async nativeFrame(path: string, slice: NativeFrameSlice, operation: AbortSignal): Promise<unknown> {
      const { offset, length } = slice;
      const end = offset + length - 1;
      if (!Number.isSafeInteger(offset) || offset < 0 || !Number.isSafeInteger(length) ||
          length < 1 || !Number.isSafeInteger(end)) {
        throw new Error("积分点数据索引无效。");
      }
      if (length > MAX_NATIVE_FRAME_BYTES) {
        throw new Error("该帧超过 32 MiB，请从产物下载场量文件。");
      }
      const response = await request(path, "无法读取积分点数据。", {
        headers: { Range: `bytes=${offset}-${end}` }, signal: operation,
      });
      const range = response.headers.get("Content-Range")?.match(/^bytes (\d+)-(\d+)\/(\d+)$/);
      // 范围响应必须对应索引。服务返回完整归档时，不将其解析成当前帧。
      if (response.status !== 206 || !range || Number(range[1]) !== offset ||
          Number(range[2]) !== end || Number(range[3]) <= end) {
        await response.body?.cancel();
        throw new Error("积分点数据与分析帧索引不一致。");
      }
      const buffer = await response.arrayBuffer();
      signal?.throwIfAborted();
      operation.throwIfAborted();
      if (buffer.byteLength !== length) throw new Error("积分点数据与分析帧索引不一致。");
      try {
        return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(buffer)) as unknown;
      } catch {
        throw new Error("积分点数据不是可读取的 JSON。");
      }
    },
    async blob(path: string, fallback: string, operation: AbortSignal): Promise<Blob> {
      const response = await request(path, fallback, { signal: operation });
      const blob = await response.blob();
      signal?.throwIfAborted();
      operation.throwIfAborted();
      return blob;
    },
  };
}

export function fetchSession(apiKey: string, signal: AbortSignal, scope?: StudioScope): Promise<StudioSession> {
  const query = scope ? `?${new URLSearchParams({ ...scope })}` : "";
  return studioTransport({ apiKey, signal }).json<StudioSession>(`session${query}`, "无法读取工作台连接状态。");
}

function jobPath(jobId: string): string {
  if (!jobId || jobId === "." || jobId === "..") throw new Error("作业标识无效。");
  return `jobs/${encodeURIComponent(jobId)}`;
}

function artifactPath(jobId: string, path: string): string {
  const segments = path.split("/");
  if (segments.some((part) => !part || part === "." || part === ".." || part.includes("\\"))) {
    throw new Error("作业结果对象路径无效。");
  }
  return `${jobPath(jobId)}/artifacts/${segments.map(encodeURIComponent).join("/")}`;
}

export function createStudioApi(scope: StudioScope, options: TransportOptions = {}) {
  const { json, blob, nativeFrame } = studioTransport(options);
  const scopeQuery = new URLSearchParams({ ...scope }).toString();

  function submit<T>(path: string, body: object, fallback: string, signal?: AbortSignal, key?: string) {
    return json<T>(path, fallback, {
      method: "POST", signal,
      headers: { "Content-Type": "application/json", ...(key ? { "Idempotency-Key": key } : {}) },
      // 浏览器连接所选的范围覆盖输入中的同名字段。
      body: JSON.stringify({ ...body, ...scope }),
    });
  }

  function jobAction(jobId: string, action: "cancel" | "retry") {
    return json<StudioJobResponse>(`${jobPath(jobId)}/${action}`, "请求失败。", {
      method: "POST", headers: { "Idempotency-Key": crypto.randomUUID() },
    });
  }

  return {
    signal: options.signal,
    fetchHealth: () => json<StudioHealth>("health", "环境状态读取失败。"),
    fetchDiagnostics: () => json<StudioDiagnosticsResponse>("diagnostics", "环境诊断读取失败。"),
    async fetchCapabilities(): Promise<StudioCapability[]> {
      const data = await json<StudioCapabilitiesResponse>("capabilities", "能力目录读取失败。");
      return Array.isArray(data.capabilities) ? data.capabilities : [];
    },
    async fetchExamples(): Promise<StudioExample[]> {
      const data = await json<StudioExamplesResponse>("examples", "案例目录读取失败。");
      return Array.isArray(data.examples) ? data.examples : [];
    },
    inspectRequest: (request: string, signal: AbortSignal) => submit<StudioInspectionResponse>(
      "inspect", { request, use_llm_agents: false }, "预检请求失败。", signal,
    ),
    createJob: (request: string, useLlmAgents: boolean, key: string) => submit<StudioJobResponse>(
      "jobs", { request, use_llm_agents: useLlmAgents }, "请求失败。", undefined, key,
    ),
    inspectCase: (submission: StudioCaseSubmission, signal: AbortSignal) => submit<StudioCaseInspection>(
      "cases/inspect", submission, "案例预检失败。", signal,
    ),
    createCaseJob: (submission: StudioCaseSubmission, key: string) => submit<StudioJobResponse>(
      "cases/jobs", submission, "案例提交失败。", undefined, key,
    ),
    inspectCAD: (format: CADFormat, content: string, signal: AbortSignal) => submit<CADPreview>(
      "cad/inspect", { format, content_base64: content, include_surface: true }, "无法读取 CAD 拓扑。", signal,
    ),
    createCADJob: (submission: CADJobSubmission, key: string) => submit<StudioJobResponse>(
      "cad/jobs", submission, "CAD 作业提交失败。", undefined, key,
    ),
    cancelJob: (jobId: string) => jobAction(jobId, "cancel"),
    retryJob: (jobId: string) => jobAction(jobId, "retry"),
    fetchJobs(cursor?: string): Promise<StudioJobPage> {
      const query = new URLSearchParams({ limit: "10", ...scope });
      if (cursor) query.set("cursor", cursor);
      return json<StudioJobPage>(`jobs?${query}`, "请求失败。");
    },
    fetchJob: (jobId: string) => json<StudioJobResponse>(`${jobPath(jobId)}?${scopeQuery}`, "作业状态读取失败。"),
    fetchEvidence: (jobId: string) => json<{ valid: boolean; errors: string[] }>(
      `${jobPath(jobId)}/evidence`, "请求失败。",
    ),
    fetchJobArtifact: <T>(jobId: string, path: string, signal: AbortSignal) =>
      json<T>(artifactPath(jobId, path), "作业结果对象读取失败。", { signal }),
    fetchNativeFrame: (jobId: string, slice: NativeFrameSlice, signal: AbortSignal) =>
      nativeFrame(artifactPath(jobId, slice.artifact), slice, signal),
    downloadArtifact: (jobId: string, path: string, signal: AbortSignal) =>
      blob(artifactPath(jobId, path), "作业文件下载失败。", signal),
  };
}

export type StudioApi = ReturnType<typeof createStudioApi>;
