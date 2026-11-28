import { useId, useState } from "react";
import type { CADMaterialDraft, useCADCaseDraft } from "../hooks/useCADCaseDraft";
import { useI18n } from "../i18n/LocaleProvider";
import { CAD_PAGE_SIZE, CADPagination } from "./CADPagination";

type Draft = ReturnType<typeof useCADCaseDraft>;
const materialFields = [["E", "E (MPa)"], ["nu", "ν"], ["rho", "ρ (t/mm³)"]] as const;

export function CADMaterialInputs({ values, setValue }: {
  values?: CADMaterialDraft;
  setValue: (field: keyof CADMaterialDraft, value: string) => void;
}) {
  return materialFields.map(([key, name]) => (
    <label key={key}>{name}<input type="number" step="any" value={values?.[key] ?? ""}
      onChange={(event) => setValue(key, event.target.value)} /></label>
  ));
}

export function CADPartitionControls({ draft, running }: { draft: Draft; running: boolean }) {
  const { t, locale } = useI18n();
  const fieldId = useId();
  const [partIndex, setPartIndex] = useState(0);
  const [page, setPage] = useState(0);
  const { parts, shared, partitionDrafts } = draft;
  const part = parts[partIndex];
  const partDraft = partitionDrafts[part.part_id];
  const assigned = parts.filter(({ part_id }, index) => draft.isMaterialAssigned(part_id, index)).length;
  const pages = Math.ceil(shared.length / CAD_PAGE_SIZE);
  const numbers = new Intl.NumberFormat(locale, { maximumFractionDigits: 3 });
  return <>
    <fieldset className="cad-section" disabled={running}>
      <legend>{t("实体材料")}</legend>
      <p className="cad-help" aria-live="polite">{t("已指定材料 {0} / {1}", assigned, parts.length)}</p>
      <div className="case-fields">
        <label><span id={`${fieldId}-solid`}>{t("编辑实体")}</span>
          <select aria-labelledby={`${fieldId}-solid`} value={partIndex} onChange={(event) => setPartIndex(Number(event.target.value))}>
          {parts.map(({ part_id }, index) => <option key={part_id} value={index}>
            {t("实体 {0} · {1}", index + 1, t(draft.isMaterialAssigned(part_id, index) ? "已指定" : "待指定"))}
          </option>)}
        </select></label>
      </div>
      <div className="cad-entity-description">
        <code>{part.part_id}</code><span>{numbers.format(part.volume)} mm³</span>
      </div>
      {partIndex > 0 && <div className="case-fields">
        <label><span id={`${fieldId}-material`}>{t("材料来源")}</span>
          <select aria-labelledby={`${fieldId}-material`} value={partDraft?.useBase ? "base" : "own"}
          onChange={(event) => draft.updatePart(part.part_id, { useBase: event.target.value === "base" })}>
          <option value="own">{t("独立材料")}</option>
          <option value="base">{t("使用实体 1 的材料")}</option>
        </select></label>
      </div>}
      {(!partIndex || !partDraft?.useBase) && <div className="case-fields cad-parameters">
        <CADMaterialInputs values={partIndex === 0 ? draft.values : partDraft}
          setValue={(key, value) => partIndex === 0 ? draft.setValue(key, value) : draft.updatePart(part.part_id, { [key]: value })} />
      </div>}
    </fieldset>
    <fieldset className="cad-section" disabled={running}>
      <legend>{t("共节点连接")}</legend>
      <ul className="cad-faces">
        {shared.slice(page * CAD_PAGE_SIZE, (page + 1) * CAD_PAGE_SIZE).map(({ face, parts: owners }) => (
          <li key={face.stable_id}>
            <div className="cad-face-row"><b>{t("实体 {0} ↔ 实体 {1}", owners[0], owners[1])}</b>
              <small>{numbers.format(face.measure)} mm²</small></div>
            <code>{face.stable_id}</code>
          </li>
        ))}
      </ul>
      <CADPagination page={page} pages={pages} onChange={setPage} />
      <label className="cad-connection-confirm">
        <input type="checkbox" checked={draft.sharedConfirmed} onChange={(event) => draft.setSharedConfirmed(event.target.checked)} />
        <span>{t("确认所列共享面采用共节点连接")}</span>
      </label>
    </fieldset>
  </>;
}
