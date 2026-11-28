import { X } from "lucide-react";
import type { useCADCaseDraft } from "../hooks/useCADCaseDraft";
import { useI18n } from "../i18n/LocaleProvider";
import { MAX_CAD_STEPS, MAX_STATIC_INCREMENTS } from "../lib/cadSteps";

export function CADStepControls({ draft, running }: {
  draft: ReturnType<typeof useCADCaseDraft>; running: boolean;
}) {
  const { t } = useI18n();
  const { stepRows, stepIssue } = draft;
  return (
    <fieldset className="cad-section" disabled={running}>
      <legend>{t("载荷序列")}</legend>
      <p className="cad-help">{t(stepRows.length
        ? "按列表顺序执行。比例 0 表示卸载；时长使用静力伪时间。"
        : "默认执行一个满载分析步，时长为 1。")}</p>
      {stepRows.length > 0 && <ol className="cad-step-list">
        {stepRows.map((step, index) => (
          <li key={step.key}>
            <fieldset className="cad-step-row">
              <legend>{t("分析步 {0}", index + 1)}</legend>
              <div className="case-fields cad-step-fields">
                <label>{t("步名称")}<input value={step.name} maxLength={64}
                  onChange={(event) => draft.updateStep(step.key, "name", event.target.value)} /></label>
                <label>{t("载荷比例")}<input type="number" step="any" min="0" value={step.scale}
                  onChange={(event) => draft.updateStep(step.key, "scale", event.target.value)} /></label>
                <label>{t("步时长")}<input type="number" step="any" min="0" value={step.duration}
                  onChange={(event) => draft.updateStep(step.key, "duration", event.target.value)} /></label>
                <button type="button" className="icon-button" aria-label={t("移除分析步 {0}", index + 1)}
                  title={t("移除分析步 {0}", index + 1)} onClick={() => draft.removeStep(step.key)}>
                  <X aria-hidden="true" size={14} />
                </button>
              </div>
              {(draft.values.solver === "abaqus" || step.increments !== "1" || step.outputInterval !== "1") && (
                <div className="case-fields cad-step-output">
                  <label>{t("固定增量数")}<input type="number" min="1" max={MAX_STATIC_INCREMENTS} step="1"
                    value={step.increments} onChange={(event) => draft.updateStep(step.key, "increments", event.target.value)} />
                  </label>
                  <label>{t("输出间隔")}<input type="number" min="1" max={step.increments} step="1"
                    value={step.outputInterval} onChange={(event) => draft.updateStep(step.key, "outputInterval", event.target.value)} />
                  </label>
                </div>
              )}
            </fieldset>
          </li>
        ))}
      </ol>}
      {stepIssue && <p className="preflight-error" role="status">{t(stepIssue.issue, stepIssue.row)}</p>}
      <button type="button" className="secondary-action cad-step-add" disabled={stepRows.length >= MAX_CAD_STEPS}
        onClick={draft.addStep}>{t("添加分析步")}</button>
    </fieldset>
  );
}
