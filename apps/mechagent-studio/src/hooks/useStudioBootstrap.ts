import { useEffect, useState } from "react";
import type { StudioApi } from "../lib/api";
import type {
  StudioCapability,
  StudioDiagnosticsResponse,
  StudioExample,
  StudioHealth
} from "../types";

/** 启动时拉取 health / diagnostics / capabilities / examples。 */
export function useStudioBootstrap(api: StudioApi) {
  const [health, setHealth] = useState<StudioHealth | null>(null);
  const [diagnostics, setDiagnostics] = useState<StudioDiagnosticsResponse | null>(null);
  const [capabilities, setCapabilities] = useState<StudioCapability[]>([]);
  const [catalogExamples, setCatalogExamples] = useState<StudioExample[]>([]);

  useEffect(() => {
    void api.fetchHealth()
      .then(setHealth)
      .catch(() => setHealth(null));
  }, [api]);

  useEffect(() => {
    void api.fetchDiagnostics()
      .then((data) => setDiagnostics(data as StudioDiagnosticsResponse))
      .catch(() => setDiagnostics(null));
  }, [api]);

  useEffect(() => {
    void api.fetchCapabilities()
      .then(setCapabilities)
      .catch(() => setCapabilities([]));
  }, [api]);

  useEffect(() => {
    void api.fetchExamples()
      .then(setCatalogExamples)
      .catch(() => setCatalogExamples([]));
  }, [api]);

  return { health, diagnostics, capabilities, catalogExamples };
}
