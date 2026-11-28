import { useI18n } from "../i18n/LocaleProvider";

export const CAD_PAGE_SIZE = 6;

export function CADPagination({ page, pages, onChange }: {
  page: number; pages: number; onChange: (page: number) => void;
}) {
  const { t } = useI18n();
  if (pages <= 1) return null;
  return <div className="cad-pagination">
    <button type="button" className="secondary-action" disabled={page === 0}
      onClick={() => onChange(page - 1)}>{t("上一页")}</button>
    <span aria-live="polite">{page + 1} / {pages}</span>
    <button type="button" className="secondary-action" disabled={page === pages - 1}
      onClick={() => onChange(page + 1)}>{t("下一页")}</button>
  </div>;
}
