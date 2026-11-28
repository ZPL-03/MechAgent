import { useEffect, useId, useState } from "react";
import type { CADFaceRole, useCADCaseDraft } from "../hooks/useCADCaseDraft";
import { useI18n } from "../i18n/LocaleProvider";
import { CAD_PAGE_SIZE, CADPagination } from "./CADPagination";
import type { CADPreview, StudioCaseSolver } from "../types";
import { CADMaterialInputs, CADPartitionControls } from "./CADPartitionControls";
import { CADStepControls } from "./CADStepControls";
import { FilePicker } from "./FilePicker";

type Draft = ReturnType<typeof useCADCaseDraft>;

function FaceSelection({ preview, draft, running, onPreview }: {
  preview: CADPreview; draft: Draft; running: boolean; onPreview: () => void;
}) {
  const { t, locale } = useI18n();
  const [page, setPage] = useState(0);
  const { faces, activeFace } = draft;
  useEffect(() => {
    const index = faces.findIndex((face) => face.stable_id === activeFace);
    if (index >= 0) setPage(Math.floor(index / CAD_PAGE_SIZE));
  }, [activeFace, faces]);
  const totalPages = Math.ceil(faces.length / CAD_PAGE_SIZE);
  const roles = Object.values(draft.roles);
  const numbers = new Intl.NumberFormat(locale, { maximumFractionDigits: 3 });
  return (
    <fieldset className="cad-section" disabled={running}>
      <legend>{t("外部面")}</legend>
      <p className="cad-help">{t("固定 {0} · 受载 {1}", roles.filter((v) => v === "fixed").length, roles.filter((v) => v === "loaded").length)}</p>
      <ul className="cad-faces">
        {faces.slice(page * CAD_PAGE_SIZE, (page + 1) * CAD_PAGE_SIZE).map((face, index) => {
          const id = face.stable_id;
          const order = page * CAD_PAGE_SIZE + index + 1;
          const candidates = preview.geometry.region_candidates.filter((c) =>
            c.status === "mapped" && c.topology_ids.length === 1 && c.topology_ids[0] === id,
          ).map((c) => c.name);
          return <li key={id} data-located={id === activeFace || undefined}>
            <div className="cad-face-row">
              <span>{preview.surface ? (
                <button type="button" className="cad-face-locate" aria-pressed={id === activeFace}
                  aria-label={t("定位面 {0}", order)} onClick={() => { draft.setActiveFace(id); onPreview(); }}>
                  {t("面 {0}", order)}
                </button>
              ) : <b>{t("面 {0}", order)}</b>} {candidates.join(" · ")}</span>
              <select aria-label={t("面 {0} 的用途", order)} value={draft.roles[id] ?? "unused"}
                onChange={(event) => draft.setRole(id, event.target.value as CADFaceRole)}>
                <option value="unused">{t("未使用")}</option>
                <option value="fixed">{t("固定")}</option>
                <option value="loaded">{t("受载")}</option>
              </select>
            </div>
            <code>{id}</code>
            <small>{draft.parts.length > 1 && `${t("实体 {0}", draft.exterior.get(id)!)} · `}{numbers.format(face.measure)} mm² · ({face.center.map((value) => numbers.format(value)).join(", ")}) mm</small>
          </li>;
        })}
      </ul>
      <CADPagination page={page} pages={totalPages} onChange={setPage} />
    </fieldset>
  );
}

export function CADControls({ draft, running, onPreview }: { draft: Draft; running: boolean; onPreview: () => void }) {
  const { t, locale } = useI18n();
  const preview = draft.preview;
  const { values, setValue } = draft;
  const partitioned = draft.parts.length > 1;
  const fieldId = useId();
  const numbers = new Intl.NumberFormat(locale, { maximumFractionDigits: 2 });
  const numberField = (name: string, key: "size" | "magnitude" | "x" | "y" | "z") => (
    <label key={key}>{name}<input type="number" step="any" value={values[key]}
      onChange={(event) => setValue(key, event.target.value)} /></label>
  );
  return <div className="cad-controls">
    <div className="case-fields">
      <FilePicker label={t("CAD 文件")} accept=".step,.stp,.iges,.igs,.brep"
        disabled={running} fileName={draft.fileName}
        onPick={(file) => { onPreview(); void draft.loadFile(file); }} />
    </div>
    <div className="preflight-card" aria-live="polite">
      {draft.error ? <p className="preflight-error">{t(draft.error)}</p> : preview ? <>
        <div className="preflight-head"><span>{t("拓扑摘要")}</span><strong>{preview.source.format.toUpperCase()}</strong></div>
        <div className="preflight-grid">
          <span><small>{t("实体 / 面")}</small><b>{preview.geometry.solid_count} / {preview.geometry.face_count}</b></span>
          <span><small>{t("体积")}</small><b>{numbers.format(preview.geometry.volume)} mm³</b></span>
        </div>
        {preview.surface_diagnostic && <p className="cad-help">{t(preview.surface_diagnostic)}</p>}
        {preview.solve_blockers.map((blocker) => <p key={blocker} className="preflight-error">{t(blocker)}</p>)}
      </> : <p className="cad-help">{t(draft.loading ? "正在读取 CAD 拓扑…" : "STEP、IGES 或 BREP，最大 8 MiB")}</p>}
    </div>
    {preview && !preview.solve_blockers.length && <>
      {partitioned && <CADPartitionControls key={`${preview.source.sha256}:${preview.source.topology_digest}`} draft={draft} running={running} />}
      <FaceSelection key={`${preview.source.sha256}:${preview.source.topology_digest}`} preview={preview} draft={draft} running={running} onPreview={onPreview} />
      <fieldset className="cad-section" disabled={running}>
        <legend>{t("静力案例")}</legend>
        <div className="case-fields cad-parameters">
          <label>{t("案例标识")}<input value={values.caseId} maxLength={64}
            onChange={(event) => setValue("caseId", event.target.value)} /></label>
          <label><span id={`${fieldId}-solver`}>{t("求解器")}</span>
            <select aria-labelledby={`${fieldId}-solver`} value={values.solver} onChange={(event) => setValue("solver", event.target.value as StudioCaseSolver)}>
            <option value="calculix">CalculiX</option><option value="abaqus">Abaqus</option>
          </select></label>
          <label><span id={`${fieldId}-element`}>{t("单元类型")}</span>
            <select aria-labelledby={`${fieldId}-element`} value={values.element} onChange={(event) => setValue("element", event.target.value as "C3D4" | "C3D10")}>
            <option>C3D10</option><option>C3D4</option>
          </select></label>
          {numberField(t("网格尺寸 (mm)"), "size")}
          {!partitioned && <CADMaterialInputs values={values} setValue={setValue} />}
          <label><span id={`${fieldId}-loadType`}>{t("载荷类型")}</span>
            <select aria-labelledby={`${fieldId}-loadType`} value={values.loadType} onChange={(event) => setValue("loadType", event.target.value as "force" | "normal_pressure")}>
            <option value="normal_pressure">{t("面法向压力")}</option><option value="force">{t("面合力")}</option>
          </select></label>
          {numberField(values.loadType === "force" ? t("合力 (N)") : t("压力 (MPa)"), "magnitude")}
        </div>
        {values.loadType === "force" ? <div className="case-fields cad-direction">
          {numberField(t("方向 X"), "x")}{numberField(t("方向 Y"), "y")}{numberField(t("方向 Z"), "z")}
        </div> : <p className="cad-help">{t("压力为正时指向实体内部。")}</p>}
        {!draft.submission && <p className="cad-help">{t(partitioned
          ? "指定各实体的材料、确认共享面和外部面用途，并填写静力参数。"
          : "指定固定面、受载面及静力参数后即可提交。")}</p>}
      </fieldset>
      <CADStepControls draft={draft} running={running} />
    </>}
  </div>;
}
