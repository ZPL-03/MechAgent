import { useEffect, useRef, useState } from "react";
import { FolderKey } from "lucide-react";
import { App } from "./App";
import { StudioAccess, type AccessView } from "./components/StudioAccess";
import { useI18n } from "./i18n/LocaleProvider";
import { ApiError, createStudioApi, fetchSession, type StudioApi } from "./lib/api";
import { clearWorkspaceQuery } from "./lib/url";
import type { StudioScope, StudioSession } from "./types";

type Connection = { identity: StudioSession; apiKey: string };
type OpenWorkspace = {
  kind: "workspace";
  connection: Connection;
  scope: NonNullable<StudioSession["scope"]>;
  api: StudioApi;
};
type View = Exclude<AccessView, { kind: "scope" }> | (Extract<AccessView, { kind: "scope" }> & Connection) | OpenWorkspace;

function isLocalWorkspace(identity: StudioSession, scope: StudioScope) {
  return !identity.auth_required && identity.subject === "local" &&
    scope.organization === "local" && scope.project_id === "default";
}

function connectionError(error: unknown, fallback: string): string {
  if (error instanceof ApiError && error.status === 429) return "请求过于频繁，请稍后重试。";
  return fallback;
}

export function Studio() {
  const { t } = useI18n();
  const [view, setView] = useState<View>({ kind: "loading" });
  const [busy, setBusy] = useState(false);
  const attempt = useRef<AbortController | null>(null);
  const workspace = useRef<AbortController | null>(null);

  function startAttempt() {
    attempt.current?.abort();
    const next = new AbortController();
    attempt.current = next;
    setBusy(true);
    return next.signal;
  }

  function lock(message?: string) {
    attempt.current?.abort();
    workspace.current?.abort();
    workspace.current = null;
    clearWorkspaceQuery();
    setBusy(false);
    setView({ kind: "credential", message });
  }

  async function selectScope(connection: Connection, preferred: StudioScope, signal: AbortSignal) {
    try {
      const identity = await fetchSession(connection.apiKey, signal, preferred);
      if (!identity.scope) throw new Error("工作台未返回项目范围。");
      signal.throwIfAborted();
      workspace.current?.abort();
      const lifetime = new AbortController();
      workspace.current = lifetime;
      const scope = identity.scope;
      if (!isLocalWorkspace(identity, scope)) clearWorkspaceQuery();
      const api = createStudioApi({ organization: scope.organization, project_id: scope.project_id }, {
        apiKey: connection.apiKey,
        signal: lifetime.signal,
        onUnauthorized: () => {
          if (!lifetime.signal.aborted) lock("API key 已失效，请重新连接。");
        },
      });
      setView({ kind: "workspace", connection: { identity, apiKey: connection.apiKey }, scope, api });
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof ApiError && error.status === 401) lock("API key 已失效，请重新连接。");
      else setView({
        kind: "scope", ...connection, preferred,
        message: connectionError(error, error instanceof ApiError && error.status === 403
          ? "当前主体无法访问该项目。" : "无法打开项目。请检查组织和项目标识。"),
      });
    } finally {
      if (!signal.aborted) setBusy(false);
    }
  }

  async function connect(apiKey = "") {
    if (apiKey && !window.isSecureContext) {
      lock("请输入本机回环地址，或通过 HTTPS 连接 Studio。");
      return;
    }
    if (apiKey && !/^[!-~]+$/.test(apiKey)) {
      lock("API key 格式无效。");
      return;
    }
    if (!apiKey) setView({ kind: "loading" });
    const signal = startAttempt();
    try {
      const identity = await fetchSession(apiKey, signal);
      signal.throwIfAborted();
      const connection = { identity, apiKey };
      const project = identity.projects[0];
      if (identity.auth_required) clearWorkspaceQuery();
      if (identity.organization !== "*" && identity.projects.length === 1 && project) {
        await selectScope(connection, { organization: identity.organization, project_id: project }, signal);
      } else {
        setView({ kind: "scope", ...connection });
      }
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof ApiError && error.status === 401) {
        lock(apiKey ? "API key 无效或已失效。" : undefined);
      } else if (apiKey) {
        setView({ kind: "credential", message: connectionError(error, "无法连接 Studio 服务。") });
      } else {
        setView({ kind: "unavailable", message: connectionError(error, "无法连接 Studio 服务。") });
      }
    } finally {
      if (!signal.aborted) setBusy(false);
    }
  }

  useEffect(() => {
    void connect();
    return () => {
      attempt.current?.abort();
      workspace.current?.abort();
    };
  }, []);

  if (view.kind !== "workspace") {
    return <StudioAccess view={view} busy={busy} onConnect={(key) => {
      if (key) void connect(key);
      else lock("请输入 API key。");
    }} onRetry={() => void connect()} onSelect={(scope) => {
      if (view.kind === "scope") void selectScope(view, scope, startAttempt());
    }} onDisconnect={() => lock()} />;
  }

  const { api, connection, scope } = view;
  const localWorkspace = isLocalWorkspace(connection.identity, scope);
  const hasScopeControl = connection.identity.auth_required || !localWorkspace || connection.identity.projects.length > 1;
  return <App api={api} canSubmit={scope.can_submit} localWorkspace={localWorkspace}
    access={hasScopeControl ? <button type="button" className="utility-pill scope-button"
      aria-label={t("切换项目：{0} / {1}", scope.organization, scope.project_id)}
      title={`${connection.identity.subject} · ${scope.organization} / ${scope.project_id}`}
      onClick={() => {
        // 关闭旧请求后卸载工作台，独立清除草稿、分页游标和可视化状态。
        workspace.current?.abort();
        workspace.current = null;
        clearWorkspaceQuery();
        setView({ kind: "scope", ...connection, preferred: scope });
      }}>
      <FolderKey aria-hidden="true" size={16} />
      <span>{scope.organization} / {scope.project_id}</span>
    </button> : undefined} />;
}
