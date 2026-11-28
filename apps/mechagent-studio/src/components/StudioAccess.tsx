import { Eye, EyeOff, FolderOpen, KeyRound, LoaderCircle } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useI18n } from "../i18n/LocaleProvider";
import type { StudioScope, StudioSession } from "../types";
import { StudioHeader } from "./Topbar";

export type AccessView =
  | { kind: "loading" }
  | { kind: "unavailable"; message: string }
  | { kind: "credential"; message?: string }
  | { kind: "scope"; identity: StudioSession; preferred?: StudioScope; message?: string };

const PROJECT_PATTERN = "[A-Za-z0-9][A-Za-z0-9_.:\\-]*";

export function StudioAccess({ view, busy, onConnect, onRetry, onSelect, onDisconnect }: {
  view: AccessView;
  busy: boolean;
  onConnect: (apiKey: string) => void;
  onRetry: () => void;
  onSelect: (scope: StudioScope) => void;
  onDisconnect: () => void;
}) {
  const { t } = useI18n();
  const keyField = useRef<HTMLInputElement>(null);
  const [visible, setVisible] = useState(false);
  const identity = view.kind === "scope" ? view.identity : null;
  const global = identity?.organization === "*";
  const roleLabels = { viewer: "只读", runner: "运行者", admin: "管理员" } as const;
  const preferred = view.kind === "scope" ? view.preferred : undefined;
  const firstProject = preferred?.project_id ?? identity?.projects.find((item) => item === "default") ?? identity?.projects[0];
  const message = "message" in view ? view.message : undefined;
  useEffect(() => {
    if (view.kind === "credential" && !busy) keyField.current?.focus();
  }, [view.kind, busy]);
  return (
    <div className="app-shell">
      <StudioHeader />
      <main className="access-workspace">
        <section className="access-panel" aria-labelledby="access-title" aria-busy={busy}>
          <h2 id="access-title">
            {identity ? <FolderOpen aria-hidden="true" size={21} /> : <KeyRound aria-hidden="true" size={21} />}
            {t(identity ? "选择项目" : "连接 Studio")}
          </h2>
          {view.kind === "loading" && <p role="status">{t("正在连接 Studio…")}</p>}
          {view.kind === "unavailable" && <>
            <p role="alert" className="access-error">{t(view.message)}</p>
            <button type="button" className="secondary-action" disabled={busy} onClick={onRetry}>{t("重试")}</button>
          </>}
          {view.kind === "credential" && (
            <form className="access-form" onSubmit={(event) => {
              event.preventDefault();
              const key = keyField.current?.value.trim() ?? "";
              if (keyField.current) keyField.current.value = "";
              setVisible(false);
              onConnect(key);
            }}>
              <label htmlFor="studio-api-key">API key</label>
              <div className="access-key-field">
                <input autoComplete="off" type={visible ? "text" : "password"} id="studio-api-key"
                  disabled={busy} required ref={keyField} spellCheck={false} aria-describedby="access-key-note" />
                <button type="button" className="secondary-action icon-action" disabled={busy}
                  aria-label={t(visible ? "隐藏 API key" : "显示 API key")} onClick={() => setVisible(!visible)}>
                  {visible ? <EyeOff aria-hidden="true" size={17} /> : <Eye aria-hidden="true" size={17} />}
                </button>
              </div>
              <p id="access-key-note">{t("使用管理员分配的 API key。刷新页面后需重新输入。")}</p>
              {message && <p role="alert" className="access-error">{t(message)}</p>}
              <button type="submit" className="primary-action" disabled={busy}>
                {busy && <LoaderCircle aria-hidden="true" size={17} className="spin" />}{t("连接")}
              </button>
            </form>
          )}
          {identity && (
            <form className="access-form" onSubmit={(event) => {
              event.preventDefault();
              const data = new FormData(event.currentTarget);
              onSelect({
                organization: global ? String(data.get("organization") ?? "").trim() : identity.organization,
                project_id: String(data.get("project") ?? "").trim(),
              });
            }}>
              <p className="access-identity">
                {identity.subject} · {identity.roles.map((role) => t(roleLabels[role])).join(" / ")}
              </p>
              {global ? <>
                <label htmlFor="studio-organization">{t("组织")}</label>
                <input name="organization" id="studio-organization" required maxLength={128}
                  autoComplete="off" defaultValue={preferred?.organization} disabled={busy} />
              </> : (
                <dl className="access-organization"><dt>{t("组织")}</dt><dd>{identity.organization}</dd></dl>
              )}
              <label htmlFor="studio-project">{t("项目标识")}</label>
              {identity.roles.includes("admin") ? <>
                <input name="project" id="studio-project" list="studio-project-options" pattern={PROJECT_PATTERN}
                  maxLength={128} required autoComplete="off" defaultValue={firstProject} disabled={busy} />
                <datalist id="studio-project-options">
                  {identity.projects.map((project) => <option value={project} key={project} />)}
                </datalist>
              </> : (
                <select name="project" id="studio-project" defaultValue={firstProject} disabled={busy} required>
                  {identity.projects.map((project) => <option value={project} key={project}>{project}</option>)}
                </select>
              )}
              {preferred && <p>{t("服务器上的作业继续运行，可在对应项目中打开。")}</p>}
              {message && <p role="alert" className="access-error">{t(message)}</p>}
              <div className="access-actions">
                <button className="primary-action" type="submit" disabled={busy}>{t("打开工作台")}</button>
                {identity.auth_required && <button className="secondary-action" type="button" onClick={onDisconnect}>
                  {t("断开连接")}
                </button>}
              </div>
            </form>
          )}
        </section>
      </main>
    </div>
  );
}
