import { useId } from "react";
import type { useCaseDraft } from "../hooks/useCaseDraft";
import { useI18n } from "../i18n/LocaleProvider";
import { formatNumber } from "../lib/format";
import type { StudioCaseSolver } from "../types";
import { FilePicker } from "./FilePicker";

export function CaseControls({ draft, running }: { draft: ReturnType<typeof useCaseDraft>; running: boolean }) {
  const { t } = useI18n();
  const solverId = useId();
  const { inspection, loading, error } = draft;
  const refinement = inspection?.mesh.root_refinement;
  const section = inspection?.mesh.section_divisions;
  const sectionRefinement = inspection?.mesh.section_edge_refinement;
  const yOffset = sectionRefinement?.y_offset ?? 0;
  const zOffset = sectionRefinement?.z_offset ?? 0;
  const quality = inspection?.mesh.quality;
  return (
    <>
      <div className="case-fields">
        <FilePicker label={t("案例文件")} accept=".json,application/json"
          disabled={running} fileName={draft.fileName} onPick={(file) => void draft.loadFile(file)} />
        <div>
          <label htmlFor={solverId}>{t("求解器")}</label>
          <select id={solverId} value={draft.solver} disabled={running}
            onChange={(event) => draft.setSolver(event.target.value as StudioCaseSolver)}>
            <option value="calculix">CalculiX</option>
            <option value="abaqus">Abaqus</option>
          </select>
        </div>
      </div>
      <div className="preflight-card" aria-live="polite">
        {error ? <p className="preflight-error">{t(error)}</p> : inspection ? (
          <>
            <div className="preflight-head"><span>{inspection.case_id}</span><strong>{t("可执行")}</strong></div>
            <div className="preflight-grid">
              <span><small>{t("单元类型")}</small><b>{inspection.mesh.element_type}</b></span>
              <span><small>{t("预计网格")}</small><b>{t("{0} 个节点，{1} 个单元", inspection.mesh.node_count, inspection.mesh.element_count)}</b></span>
              {inspection.output_budget && (
                <span><small>{t("预计结果帧数")}</small><b>{formatNumber(inspection.output_budget.estimated_frames)}</b></span>
              )}
              {quality && (
                <span><small>{t("最小边长比 / 阈值")}</small><b>{formatNumber(quality.min_edge_ratio)} / {formatNumber(quality.threshold)}</b></span>
              )}
              {section && (
                <span><small>{t("截面划分（Y × Z）")}</small><b>{formatNumber(section.y)} × {formatNumber(section.z)}</b></span>
              )}
              {sectionRefinement && <>
                <span><small>{t("每侧加密层数（Y × Z）")}</small><b>{formatNumber(sectionRefinement.y_layers)} × {formatNumber(sectionRefinement.z_layers)}</b></span>
                {(yOffset > 0 || zOffset > 0) && (
                  <span><small>{t("边缘保留层数（Y × Z）")}</small><b>{formatNumber(yOffset)} × {formatNumber(zOffset)}</b></span>
                )}
                <span><small>{t("截面最小层厚（Y × Z）")}</small><b>{formatNumber(sectionRefinement.min_y_layer_size_mm)} × {formatNumber(sectionRefinement.min_z_layer_size_mm)} mm</b></span>
              </>}
              {refinement && <>
                <span><small>{t("固定端加密深度")}</small><b>{formatNumber(refinement.refined_depth_mm)} mm</b></span>
                <span><small>{t("加密层厚")}</small><b>{formatNumber(refinement.refined_layer_size_mm)} mm</b></span>
              </>}
            </div>
            <ol className="case-steps" aria-label={t("分析步")}>{inspection.steps.map((step) => (
              <li key={step.step_id}>
                <span>{step.step_id}</span><span>{t("载荷 ×{0}", step.load_scale)}</span>
                {step.increments !== undefined && step.increments > 1 && <span>{t("{0} 个增量，间隔 {1}", step.increments, step.output_interval ?? 1)}</span>}
              </li>
            ))}</ol>
          </>
        ) : <div className="preflight-head"><span>{t(loading ? "正在预检案例…" : "选择 SimulationCase JSON")}</span></div>}
      </div>
    </>
  );
}
