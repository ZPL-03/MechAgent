import { useI18n } from "../i18n/LocaleProvider";

export function FilePicker({ label, accept, disabled, fileName, onPick }: {
  label: string;
  accept: string;
  disabled: boolean;
  fileName: string;
  onPick: (file?: File) => void;
}) {
  const { t } = useI18n();
  return (
    <label>
      {label}
      <span className="file-picker" data-disabled={disabled || undefined}>
        {/* 原生输入负责文件对话框和键盘操作；可见文案使用工作台语言。 */}
        <input type="file" accept={accept} disabled={disabled} aria-label={label}
          onChange={(event) => onPick(event.target.files?.[0])} />
        <span className="file-picker-action" aria-hidden="true">{t("选择文件")}</span>
        <span className="file-picker-name" aria-hidden="true" title={fileName || undefined}>
          {fileName || t("未选择文件")}
        </span>
      </span>
    </label>
  );
}
