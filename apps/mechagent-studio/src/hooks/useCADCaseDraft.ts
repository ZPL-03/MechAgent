import { useEffect, useMemo, useRef, useState } from "react";
import type { StudioApi } from "../lib/api";
import { MAX_CAD_STEPS, readCADSteps } from "../lib/cadSteps";
import type { CADStepDraft } from "../lib/cadSteps";
import type { CADFormat, CADJobSubmission, StaticLoadStep, CADMaterial, CADPreview, StudioCaseSolver } from "../types";

const MAX_BYTES = 8 * 1024 * 1024;
const formats: Record<string, CADFormat> = { step: "step", stp: "step", iges: "iges", igs: "iges", brep: "brep" };
export type CADFaceRole = "unused" | "fixed" | "loaded";
const emptyMaterial = { E: "", nu: "", rho: "" };
export type CADMaterialDraft = typeof emptyMaterial;
type PartitionDrafts = Record<string, CADMaterialDraft & { useBase: boolean }>;
const initialValues = {
  caseId: "CAD-STATIC", solver: "calculix" as StudioCaseSolver,
  element: "C3D10" as "C3D4" | "C3D10", size: "5", ...emptyMaterial,
  loadType: "normal_pressure" as "force" | "normal_pressure", magnitude: "", x: "1", y: "0", z: "0",
};

type ImportedCAD = { preview: CADPreview; content: string };

function encode(bytes: Uint8Array) {
  const chunks: string[] = [];
  for (let offset = 0; offset < bytes.length; offset += 16_384) {
    chunks.push(String.fromCharCode(...bytes.subarray(offset, offset + 16_384)));
  }
  return btoa(chunks.join(""));
}

function number(text: string) {
  return text.trim() ? Number(text) : Number.NaN;
}

function enteredMaterial(draft: CADMaterialDraft): CADMaterial | undefined {
  const [E, nu, rho] = [draft.E, draft.nu, draft.rho].map(number);
  return [E, nu, rho].every(Number.isFinite) && E > 0 && nu > -1 && nu < 0.5 && rho > 0
    ? { E, nu, rho } : undefined;
}

function faceGroups(preview?: CADPreview) {
  const parts = preview?.geometry.parts ?? [];
  const owners = new Map<string, number[]>();
  parts.forEach((part, index) => {
    for (const face of part.face_ids) {
      const existing = owners.get(face);
      if (existing) existing.push(index + 1);
      else owners.set(face, [index + 1]);
    }
  });
  const topology = preview && !preview.solve_blockers.length ? preview.geometry.topology_entities : [];
  const exterior = new Map<string, number>();
  const faces = topology.filter((face) => {
    const parts = owners.get(face.stable_id);
    if (face.dimension !== 2 || parts?.length !== 1) return false;
    exterior.set(face.stable_id, parts[0]);
    return true;
  });
  const shared = topology.flatMap((face) => {
    const parts = owners.get(face.stable_id);
    return face.dimension === 2 && parts?.length === 2 ? [{ face, parts }] : [];
  });
  return { parts, faces, exterior, shared };
}

function buildSubmission(
  imported: ImportedCAD, groups: ReturnType<typeof faceGroups>, values: typeof initialValues,
  roles: Record<string, CADFaceRole>, partitionDrafts: PartitionDrafts, sharedConfirmed: boolean,
  steps: StaticLoadStep[],
): CADJobSubmission | undefined {
  if (imported.preview.solve_blockers.length) return undefined;
  const fixed = Object.keys(roles).filter((id) => roles[id] === "fixed" && groups.exterior.has(id));
  const loaded = Object.keys(roles).filter((id) => roles[id] === "loaded" && groups.exterior.has(id));
  const [size, magnitude] = [values.size, values.magnitude].map(number);
  const material = enteredMaterial(values);
  if (!/^[A-Za-z][A-Za-z0-9_-]{0,63}$/.test(values.caseId) || !fixed.length || !loaded.length ||
      fixed.length > 256 || loaded.length > 256 || !material ||
      ![size, magnitude].every(Number.isFinite) || !(size > 0 && Math.abs(magnitude) > 1e-12)) return undefined;
  const direction: [number, number, number] = [number(values.x), number(values.y), number(values.z)];
  if (values.loadType === "force" && (!direction.every(Number.isFinite) || !direction.some((v) => Math.abs(v) > 1e-12))) {
    return undefined;
  }
  let cadPartition: CADJobSubmission["case"]["cad_partition"];
  if (groups.parts.length > 1) {
    if (!sharedConfirmed || !groups.shared.length) return undefined;
    const materials: Record<string, CADMaterial | null> = { [groups.parts[0].part_id]: null };
    for (const { part_id } of groups.parts.slice(1)) {
      const draft = partitionDrafts[part_id];
      if (!draft) return undefined;
      const selected = draft.useBase ? null : enteredMaterial(draft);
      if (selected === undefined) return undefined;
      materials[part_id] = selected;
    }
    cadPartition = { materials, shared_face_ids: groups.shared.map(({ face }) => face.stable_id) };
  }
  return {
    content_base64: imported.content,
    case: {
      case_id: values.caseId, source: imported.preview.source, solver: values.solver,
      material, ...(cadPartition && { cad_partition: cadPartition }), seed_size: size, element_type: values.element,
      fixed_faces: fixed, loaded_faces: loaded,
      ...(steps.length && { load_steps: steps }),
      load: { type: values.loadType, magnitude, ...(values.loadType === "force" && { direction }) },
    },
  };
}

export function useCADCaseDraft(api: StudioApi) {
  const pending = useRef<AbortController | undefined>(undefined);
  const [imported, setImported] = useState<ImportedCAD>();
  const [fileName, setFileName] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [values, setValues] = useState(initialValues);
  const [activeFace, setActiveFace] = useState<string>();
  const groups = useMemo(() => faceGroups(imported?.preview), [imported]);
  const [roles, setRoles] = useState<Record<string, CADFaceRole>>({});
  const [partitionDrafts, setPartitionDrafts] = useState<PartitionDrafts>({});
  const [sharedConfirmed, setSharedConfirmed] = useState(false);
  const [stepRows, setStepRows] = useState<CADStepDraft[]>([]);
  const nextStepKey = useRef(1);
  const sequence = readCADSteps(stepRows, number(values.magnitude), values.solver);
  useEffect(() => () => pending.current?.abort(), []);

  async function loadFile(file: File | undefined) {
    pending.current?.abort();
    setFileName(file?.name ?? "");
    setImported(undefined);
    // 材料和连接确认只属于同一份源文件的拓扑。
    setRoles({});
    setPartitionDrafts({});
    setSharedConfirmed(false);
    setStepRows([]);
    nextStepKey.current = 1;
    setValues((current) => ({ ...current, ...emptyMaterial }));
    setActiveFace(undefined);
    setError("");
    setLoading(false);
    if (!file) return;
    const format = formats[file.name.toLowerCase().split(".").at(-1) ?? ""];
    if (!format) { setError("请选择 STEP、IGES 或 BREP 文件。"); return; }
    if (!file.size || file.size > MAX_BYTES) { setError("CAD 文件必须为 1 字节至 8 MiB。"); return; }
    const controller = new AbortController();
    pending.current = controller;
    setLoading(true);
    try {
      const content = encode(new Uint8Array(await file.arrayBuffer()));
      if (controller.signal.aborted) return;
      const preview = await api.inspectCAD(format, content, controller.signal);
      if (!controller.signal.aborted) setImported({ preview, content });
    } catch (failure) {
      if (!controller.signal.aborted) setError(failure instanceof Error ? failure.message : String(failure));
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }

  return {
    fileName, loadFile, loading, error, values, roles, ...groups, activeFace, setActiveFace, preview: imported?.preview,
    partitionDrafts, sharedConfirmed, setSharedConfirmed,
    stepRows, stepIssue: "issue" in sequence ? sequence : undefined,
    submission: imported && "steps" in sequence
      ? buildSubmission(imported, groups, values, roles, partitionDrafts, sharedConfirmed, sequence.steps)
      : undefined,
    addStep() {
      const key = nextStepKey.current++;
      setStepRows((current) => {
        if (current.length >= MAX_CAD_STEPS) return current;
        const names = new Set(current.map((row) => row.name.toLowerCase()));
        let index = current.length + 1;
        while (names.has(`step-${index}`)) index++;
        return [...current, { key, name: `step-${index}`, scale: "1", duration: "1", increments: "1", outputInterval: "1" }];
      });
    },
    updateStep(key: number, field: Exclude<keyof CADStepDraft, "key">, value: string) {
      setStepRows((current) => current.map((row) => row.key === key ? { ...row, [field]: value } : row));
    },
    removeStep(key: number) {
      setStepRows((current) => current.filter((row) => row.key !== key));
    },
    isMaterialAssigned(id: string, index: number) {
      if (index === 0 || partitionDrafts[id]?.useBase) return Boolean(enteredMaterial(values));
      const draft = partitionDrafts[id];
      return Boolean(draft && enteredMaterial(draft));
    },
    updatePart(id: string, update: Partial<PartitionDrafts[string]>) {
      setPartitionDrafts((current) => ({
        ...current,
        [id]: { ...(current[id] ?? { ...emptyMaterial, useBase: false }), ...update },
      }));
    },
    setValue<K extends keyof typeof initialValues>(key: K, value: typeof initialValues[K]) {
      setValues((current) => ({ ...current, [key]: value }));
    },
    setRole(id: string, role: CADFaceRole) {
      setRoles((current) => ({ ...current, [id]: role }));
      setActiveFace(id);
    },
  };
}
