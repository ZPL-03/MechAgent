import { useEffect, useMemo, useRef, useState } from "react";
import type { StudioApi } from "../lib/api";
import type { StudioCaseInspection, StudioCaseSolver, StudioCaseSubmission } from "../types";

const MAX_CASE_FILE_BYTES = 256 * 1024;

function isObject(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

type CheckedCase = { input: StudioCaseSubmission; inspection?: StudioCaseInspection; error?: string };

export function useCaseDraft(api: StudioApi, enabled: boolean) {
  const [caseData, setCaseData] = useState<Record<string, unknown>>();
  const [solver, setSolver] = useState<StudioCaseSolver>("calculix");
  const [fileName, setFileName] = useState("");
  const [fileError, setFileError] = useState("");
  const [checked, setChecked] = useState<CheckedCase>();
  const generation = useRef(0);
  const input = useMemo<StudioCaseSubmission | undefined>(
    () => enabled && caseData ? { case: caseData, solver } : undefined,
    [caseData, enabled, solver],
  );

  useEffect(() => {
    if (!input) return;
    const controller = new AbortController();
    void api.inspectCase(input, controller.signal).then((inspection) => {
      if (!controller.signal.aborted) setChecked({ input, inspection });
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) setChecked({ input, error: error instanceof Error ? error.message : String(error) });
    });
    return () => controller.abort();
  }, [api, input]);

  async function loadFile(file: File | undefined) {
    const requestId = ++generation.current;
    setFileName(file?.name ?? "");
    setFileError("");
    setCaseData(undefined);
    if (!file) return;
    if (file.size > MAX_CASE_FILE_BYTES) {
      setFileError("案例文件超过 256 KiB。");
      return;
    }
    try {
      const parsed: unknown = JSON.parse(await file.text());
      if (requestId !== generation.current) return;
      if (!isObject(parsed)) throw new Error();
      if ("case" in parsed) {
        if (!isObject(parsed.case) || Object.keys(parsed).some((key) => key !== "case" && key !== "solver")) throw new Error();
        if ("solver" in parsed) {
          if (parsed.solver !== "calculix" && parsed.solver !== "abaqus") {
            setFileError("案例文件中的求解器必须是 calculix 或 abaqus。");
            return;
          }
          setSolver(parsed.solver);
        }
        setCaseData(parsed.case);
      } else {
        setCaseData(parsed);
      }
    } catch {
      if (requestId === generation.current) setFileError("请选择包含仿真案例对象的 JSON 文件。");
    }
  }

  const current = checked?.input === input ? checked : undefined;
  return {
    input, solver, setSolver, fileName, loadFile,
    inspection: current?.inspection,
    loading: Boolean(input && !current),
    error: fileError || current?.error || "",
  };
}
