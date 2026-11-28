import { useEffect, useState } from "react";
import type { StudioApi } from "../lib/api";
import { INSPECTION_DEBOUNCE_MS } from "../lib/constants";
import type { StudioInspectionResponse } from "../types";

/** 输入变化后防抖触发运行前预检。 */
export function useInspection(api: StudioApi, request: string) {
  const requestText = request.trim();
  const [checked, setChecked] = useState<{
    api: StudioApi; request: string; response: StudioInspectionResponse;
  }>();

  useEffect(() => {
    if (!requestText) {
      setChecked(undefined);
      return;
    }
    const controller = new AbortController();
    function record(response: StudioInspectionResponse) {
      if (!controller.signal.aborted) setChecked({ api, request: requestText, response });
    }
    const timeoutId = window.setTimeout(() => {
      void api.inspectRequest(requestText, controller.signal)
        .then(record)
        .catch(() => record({
          success: false,
          ready: false,
          request: requestText,
          tasks: [],
          errors: [{ node: "studio", code: "unknown_error", message: "预检服务不可用。" }],
        }));
    }, INSPECTION_DEBOUNCE_MS);

    return () => {
      controller.abort();
      window.clearTimeout(timeoutId);
    };
  }, [api, requestText]);

  // 预检结果只用于同一 API 作用域下的相同请求。
  const inspection = checked?.api === api && checked.request === requestText ? checked.response : null;
  return { inspection, inspectionRunning: Boolean(requestText && !inspection) };
}
