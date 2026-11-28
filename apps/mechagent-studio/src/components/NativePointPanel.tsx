import { useEffect, useId, useMemo, useState } from "react";
import { useI18n } from "../i18n/LocaleProvider";
import type { StudioApi } from "../lib/api";
import type { VisualizationFrameIndex } from "../types";

const PAGE_SIZE = 10;
const nativeFieldNames: Record<string, string> = {
  stress: "积分点应力", stress_ip: "积分点应力",
  strain: "积分点应变", strain_ip: "积分点应变",
  strain_energy_density: "应变能密度", strain_energy_density_ip: "应变能密度",
};

type JsonRecord = Record<string, unknown>;
type PointField = {
  key: string;
  values: JsonRecord;
  components: string[];
  unit?: string;
  source?: string;
  basis?: string;
  shear?: string;
};
type FrameData = { fields: PointField[]; coordinates?: JsonRecord };

type ReadState = { key: string; data: FrameData } | { key: string; error: string };

function asRecord(value: unknown): JsonRecord | undefined {
  return value && typeof value === "object" && !Array.isArray(value) ? value as JsonRecord : undefined;
}

function readPointFrame(raw: unknown, frame: VisualizationFrameIndex): FrameData {
  const record = asRecord(raw);
  if (!record || (frame.role !== "final" && (
    record.frame_role !== frame.role || record.frame_index !== frame.increment ||
    (record.step_name != null && record.step_name !== frame.step_name) ||
    (record.step_index != null && record.step_index !== frame.step)
  ))) throw new Error("积分点数据与分析帧索引不一致。");
  const fields = (frame.native_fields?.field_keys ?? []).map((key): PointField => {
    const field = asRecord(record[key]);
    const values = asRecord(field?.values);
    if (!field || field.location !== "integration_point" || !values) {
      throw new Error("积分点数据与分析帧索引不一致。");
    }
    return {
      key, values,
      components: Array.isArray(field.components) && field.components.every((label) => typeof label === "string")
        ? field.components : [],
      unit: typeof field.unit === "string" ? field.unit : undefined,
      source: typeof field.source === "string" ? field.source : undefined,
      basis: typeof field.basis === "string" ? field.basis : undefined,
      shear: typeof field.shear_convention === "string" ? field.shear_convention : undefined,
    };
  });
  const coordinates = asRecord(record.coordinates_ip);
  // 只使用同帧、同标签的已归档坐标，缺值时不以单元中心代替。
  const coordinateValues = coordinates?.location === "integration_point" &&
    coordinates.unit === "mm" && coordinates.basis === "global_cartesian" ? asRecord(coordinates.values) : undefined;
  return { fields, coordinates: coordinateValues };
}

function asNumbers(value: unknown): number[] | undefined {
  if (typeof value === "number" && Number.isFinite(value)) return [value];
  if (Array.isArray(value) && value.length && value.every(Number.isFinite)) return value;
  return undefined;
}

export function NativePointPanel({ api, jobId, frame }: {
  api: StudioApi; jobId: string; frame: VisualizationFrameIndex;
}) {
  const { t } = useI18n();
  const slice = frame.native_fields;
  const [open, setOpen] = useState(false);
  const [read, setRead] = useState<ReadState>();
  const [attempt, setAttempt] = useState(0);
  const key = slice ? `${jobId}:${frame.id}:${slice.artifact}:${slice.offset}:${slice.length}` : "";
  const current = read?.key === key ? read : undefined;

  useEffect(() => {
    if (!open || !slice || !key) return;
    const controller = new AbortController();
    void api.fetchNativeFrame(jobId, slice, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) setRead({ key, data: readPointFrame(value, frame) });
      })
      .catch((failure: unknown) => {
        if (!controller.signal.aborted) setRead({ key, error: failure instanceof Error ? failure.message : String(failure) });
      });
    return () => controller.abort();
  }, [api, attempt, frame, jobId, key, open, slice]);

  if (!slice) return null;
  return (
    <details className="native-point-panel" onToggle={(event) => {
      const expanded = event.currentTarget.open;
      setOpen(expanded);
      if (!expanded) setRead(undefined);
    }}>
      <summary>{t("积分点数据")}</summary>
      {open && (
        <div className="native-point-body">
          <p>{t("读取所选分析帧中由求解器输出的积分点值。")}</p>
          {!current ? <p role="status">{t("正在读取积分点数据…")}</p>
            : "error" in current ? <div className="native-point-error">
              <p role="status">{t(current.error)}</p>
              <button type="button" className="secondary-action" onClick={() => {
                setRead(undefined);
                setAttempt((value) => value + 1);
              }}>{t("重试")}</button>
            </div>
            : <PointFields key={key} data={current.data} />}
        </div>
      )}
    </details>
  );
}

function PointFields({ data }: { data: FrameData }) {
  const { t } = useI18n();
  const fieldId = useId();
  const [selected, setSelected] = useState("");
  const field = data.fields.find((candidate) => candidate.key === selected) ?? data.fields[0];
  if (!field) return <p role="status">{t("没有匹配的样本。")}</p>;
  return <>
    <div className="native-point-selector">
      <label htmlFor={fieldId}>{t("场量")}</label>
      <select id={fieldId} value={field.key} onChange={(event) => setSelected(event.target.value)}>
        {data.fields.map(({ key }) => <option key={key} value={key}>{t(nativeFieldNames[key] ?? key)}</option>)}
      </select>
    </div>
    <ul className="native-point-meta">
      {field.source && <li>{t("求解器字段：{0}", field.source)}</li>}
      {field.unit !== undefined && <li>{t("单位：{0}", field.unit || t("无量纲"))}</li>}
      {field.basis && <li>{field.basis === "global_cartesian" ? t("全局坐标系") : field.basis}</li>}
      {field.shear && <li>{t("剪切分量：{0}", t(
        field.shear === "engineering" ? "工程剪切应变" : field.shear === "tensor" ? "张量剪切应变" : field.shear,
      ))}</li>}
    </ul>
    <PointTable key={field.key} field={field} coordinates={data.coordinates} />
  </>;
}

function PointTable({ field, coordinates }: { field: PointField; coordinates?: JsonRecord }) {
  const { t } = useI18n();
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(0);
  const [fullPrecision, setFullPrecision] = useState(false);
  // 默认使用六位有效数字；完整精度显示归档中的数值，不改变对象内容。
  const format = (value: number) => String(fullPrecision ? value : Number(value.toPrecision(6)));
  const labels = useMemo(() => Object.keys(field.values), [field.values]);
  const matched = useMemo(() => {
    const input = query.trim().toLowerCase();
    if (!input) return labels;
    const exact = labels.find((label) => label.toLowerCase() === input);
    return exact ? [exact] : labels.filter((label) => label.toLowerCase().includes(input));
  }, [labels, query]);
  const start = page * PAGE_SIZE;
  const rows = matched.slice(start, start + PAGE_SIZE);
  const components = field.components.length ? field.components : [t("值")];
  return <>
    <div className="native-point-actions">
      <label className="native-point-selector">{t("按样本标识筛选")}
        <input type="search" value={query} onChange={(event) => { setQuery(event.target.value); setPage(0); }} />
      </label>
      <label className="native-point-precision">
        <input type="checkbox" checked={fullPrecision} onChange={(event) => setFullPrecision(event.target.checked)} />
        {t("显示完整精度")}
      </label>
    </div>
    {rows.length ? <div className="native-point-scroll" role="region" tabIndex={0} aria-label={t("积分点数据")}>
      <table className="native-point-table">
        <thead><tr>
          <th scope="col">{t("样本标识")}</th>
          {coordinates && <th scope="col">{t("坐标 (mm)")}</th>}
          {components.map((component) => <th scope="col" key={component}>{component}</th>)}
        </tr></thead>
        <tbody>{rows.map((label) => {
          const pos = asNumbers(coordinates?.[label]);
          const numbers = asNumbers(field.values[label]);
          return <tr key={label}>
            <th scope="row">{label}</th>
            {coordinates && <td>{pos?.length === 3 ? pos.map(format).join(", ") : "—"}</td>}
            {numbers && (!field.components.length || numbers.length === components.length)
              ? field.components.length ? numbers.map((value, i) => <td key={components[i]}>{format(value)}</td>)
                : <td>{numbers.map(format).join(", ")}</td>
              : <td colSpan={components.length}>{t("样本数据无效")}</td>}
          </tr>;
        })}</tbody>
      </table>
    </div> : <p role="status">{t("没有匹配的样本。")}</p>}
    {rows.length > 0 && <div className="native-point-pagination">
      <span aria-live="polite">{t("{0}–{1} / {2} 个样本", start + 1, start + rows.length, matched.length)}</span>
      {matched.length > PAGE_SIZE && <>
        <button type="button" className="secondary-action" disabled={page === 0}
          onClick={() => setPage(page - 1)}>{t("上一页")}</button>
        <button type="button" className="secondary-action" disabled={start + PAGE_SIZE >= matched.length}
          onClick={() => setPage(page + 1)}>{t("下一页")}</button>
      </>}
    </div>}
  </>;
}
