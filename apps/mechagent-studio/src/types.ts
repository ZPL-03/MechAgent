export type StageKey =
  | "planner"
  | "designer"
  | "mesh"
  | "solver"
  | "postproc"
  | "analyst"
  | "reporter";

export type StageState = "idle" | "pending" | "running" | "complete" | "failed";

export interface StudioHealth {
  ok: boolean;
  product: string;
  config: string;
  python_executable: string;
  static_ready: boolean;
}

export type StudioRole = "admin" | "runner" | "viewer";

export interface StudioScope {
  organization: string;
  project_id: string;
}

export interface StudioSession {
  auth_required: boolean;
  subject: string;
  organization: string;
  roles: StudioRole[];
  projects: string[];
  scope: (StudioScope & { can_submit: boolean }) | null;
}

export interface StudioArtifact {
  path: string;
  size: number;
  sha256: string;
  media_type: string;
}

export interface StudioDiagnosticCheck {
  key: string;
  label: string;
  ok: boolean;
  required: boolean;
  details: Record<string, unknown>;
}

export interface StudioDiagnosticsResponse {
  ok: boolean;
  config_path: string;
  checks: StudioDiagnosticCheck[];
  summary: {
    required_passed: number;
    required_total: number;
    optional_passed: number;
    optional_total: number;
  };
}

export interface StudioCapability {
  capability_id: string;
  task_case_id: string;
  title: string;
  analysis_type: string;
  physics_domain: string;
  solver_name: string;
  mesher_name: string;
  model_case_ids: string[];
  example_requests: string[];
  planner_description: string;
}

export interface StudioCapabilitiesResponse {
  capabilities: StudioCapability[];
}

export interface StudioExample {
  example_id: string;
  case_id: string;
  title: string;
  request: string;
  capability_id: string;
  geometry_type: string;
  load_type: string;
  model_case_id: string;
  tags: string[];
}

export interface StudioExamplesResponse {
  examples: StudioExample[];
}

export interface StudioInspectionTask {
  task_id: string;
  case_id: string;
  capability_id: string;
  title: string;
  analysis_type: string;
  complete: boolean;
  missing_fields: string[];
  geometry_type: string | null;
  confidence: number | null;
  source: string;
}

export interface StudioInspectionResponse {
  success: boolean;
  ready: boolean;
  request: string;
  tasks: StudioInspectionTask[];
  errors: TaskError[];
}

export interface AgentTrace {
  agent: string;
  used: boolean;
  error: string | null;
  prompt_chars: number;
  response_chars: number;
}

export interface EquilibriumReport {
  status: "passed" | "failed" | "unverified";
  load_types?: string[];
  applied_resultant?: [number, number, number] | null;
  reaction_resultant?: [number, number, number] | null;
  residual?: [number, number, number] | null;
  max_absolute_error?: number;
  max_relative_error?: number;
  tolerance?: {
    relative: number;
    absolute: number;
    coordinate?: number;
  };
  source?: string;
  reason?: string | null;
}

export type VerificationStatus = "passed" | "failed" | "unverified";

export interface ReferenceEvaluation {
  quantity?: string;
  unit?: string;
  predicted?: number | null;
  reference?: number | null;
  relative_error?: number | null;
  tolerance?: number | null;
  absolute_error?: number | null;
  absolute_tolerance?: number | null;
  verification_status?: VerificationStatus;
  reference_reason?: string | null;
}

export interface StepEvaluation extends ReferenceEvaluation {
  step_id: string;
  sequence: number;
  increment: number;
  total_time: number | null;
  equilibrium: EquilibriumReport;
}

export interface SolverResult extends ReferenceEvaluation {
  success?: boolean;
  model_case_id?: string;
  verification_step?: string | null;
  passed?: boolean;
  equilibrium?: EquilibriumReport | null;
  case_verification_status?: VerificationStatus | null;
  step_evaluations?: StepEvaluation[];
  solver?: string;
  solver_llm_trace?: AgentTrace | null;
  output_files?: string[];
  mesh_file?: string | null;
  mesh_metadata?: Record<string, unknown>;
  values?: Record<string, unknown>;
}

export interface MeshResult {
  success?: boolean;
  mesh_file?: string | null;
  element_count?: number;
  node_count?: number;
  quality?: Record<string, number>;
  metadata?: Record<string, unknown>;
  error_message?: string | null;
}

export interface TaskError {
  node: string;
  code?: string;
  message: string;
  missing_fields?: string[];
}

export interface TaskSummary {
  task_id: string;
  case_id: string;
  capability_id?: string;
  title: string;
  analysis_type?: string;
  intent?: Record<string, unknown> | null;
  planner_llm_trace?: AgentTrace | null;
  designer_llm_trace?: AgentTrace | null;
  model_params?: Record<string, unknown> | null;
  mesh_llm_trace?: AgentTrace | null;
  mesh_result?: MeshResult | null;
  solver_result?: SolverResult | null;
  post_summary?: Record<string, unknown> | null;
  analysis_text?: string;
  error?: TaskError | null;
}

export interface WorkflowSummary {
  success?: boolean;
  work_dir?: string | null;
  report_path?: string | null;
  reporter_llm_trace?: AgentTrace | null;
  tasks?: TaskSummary[];
  errors?: TaskError[];
}

export interface Visualization {
  task_id: string;
  title: string;
  kind: string;
  svg: string;
  caption: string;
  scene?: VisualizationScene | null;
  archive?: VisualizationArchive;
}

export interface NativeFrameSlice {
  artifact: string;
  offset: number;
  length: number;
  field_keys: string[];
}

export interface VisualizationFrameIndex {
  id: number;
  step?: number;
  step_name?: string | null;
  increment?: number;
  role: "initial" | "solution" | "final";
  total_time?: number | null;
  artifact: string | null;
  field_keys: string[];
  native_fields?: NativeFrameSlice;
}

export interface VisualizationArchive {
  schema_version: number;
  mesh_artifact: string;
  mesh_sha256: string;
  frames: VisualizationFrameIndex[];
  diagnostic: string | null;
}

export interface VisualizationSceneField {
  key: string;
  name: string;
  unit: string;
  kind: string;
  min: number;
  max: number;
  source?: "frd_node" | "frd_section" | "odb_node" | "solver_node";
}

export interface VisualizationFrame {
  schema_version: number;
  id: number;
  mesh_sha256: string;
  displacements: Array<[number, number, number]> | null;
  fields: Array<VisualizationSceneField & { values: number[] }>;
  deformation_scale: number;
  deformed_bounds: VisualizationScene["bounds"]["deformed"];
}

export interface VisualizationSceneNode {
  id: number;
  position: [number, number, number];
  displacement?: [number, number, number];
  scalar?: number;
  fields?: Record<string, number>;
}

export interface VisualizationSceneElement {
  id: number;
  type?: string;
  nodes: number[];
}

export interface VisualizationLoad {
  type: string;
  magnitude: number | null;
  region: string;
  direction: [number, number, number];
}

export interface VisualizationBoundaryCondition {
  type: string;
  region: string;
  dofs: string[];
  values: number[];
}

export interface VisualizationScene {
  task_id: string;
  task_title: string;
  mode: "geometry" | "mesh" | "result";
  geometry_type: string;
  dimensions: Record<string, number>;
  mesh: {
    element_type: string;
    seed_size: number | null;
    node_count: number;
    element_count: number;
    source: string;
    quality?: Record<string, unknown>;
  };
  nodes: VisualizationSceneNode[];
  elements: VisualizationSceneElement[];
  scalar?: Pick<VisualizationSceneField, "name" | "unit" | "min" | "max">;
  fields?: VisualizationSceneField[];
  loads?: VisualizationLoad[];
  boundary_conditions?: VisualizationBoundaryCondition[];
  deformation_scale: number;
  bounds: {
    original: {
      min: [number, number, number];
      max: [number, number, number];
    };
    deformed: {
      min: [number, number, number];
      max: [number, number, number];
    };
  };
  camera: {
    position: [number, number, number];
    target: [number, number, number];
    up: [number, number, number];
  };
  result: {
    quantity: string;
    unit: string;
    predicted: number | null;
    reference: number | null;
    relative_error: number | null;
    tolerance: number | null;
    absolute_error?: number | null;
    absolute_tolerance?: number | null;
    passed: boolean;
    verification_status: string;
  };
  has_real_mesh: boolean;
  has_real_results: boolean;
}

export interface StudioRunResponse {
  success: boolean;
  report: string;
  summary: WorkflowSummary;
  visualizations: Visualization[];
  metadata?: { duration_ms?: number };
  error?: string;
}

export type StudioJobStatus = "queued" | "starting" | "running" | "cancelling" |
  "succeeded" | "failed" | "cancelled" | "interrupted";

export interface StudioProgressEvent {
  stage: StageKey;
  status: "running" | "complete" | "failed";
  message: string;
  timestamp: string;
}

export type StudioCaseSolver = "calculix" | "abaqus";
export type StudioInputMode = "text" | "case" | "cad";
export type CADFormat = "step" | "iges" | "brep";
export interface CADSourceIdentity { format: CADFormat; sha256: string; topology_digest: string }

export interface CADSurfacePreview {
  schema_version: 1;
  vertices: Array<[number, number, number]>;
  faces: Record<string, Array<[number, number, number]>>;
}

export interface CADPreview {
  source: CADSourceIdentity;
  geometry: {
    bbox_min: [number, number, number];
    bbox_max: [number, number, number];
    solid_count: number;
    face_count: number;
    volume: number;
    topology_entities: Array<{
      stable_id: string;
      dimension: number;
      center: [number, number, number];
      measure: number;
    }>;
    parts: Array<{ part_id: string; face_ids: string[]; volume: number }>;
    region_candidates: Array<{ name: string; status: string; topology_ids: string[] }>;
  };
  solve_blockers: string[];
  surface?: CADSurfacePreview | null;
  surface_diagnostic?: string | null;
}

export interface CADMaterial { E: number; nu: number; rho: number }

export interface StaticLoadStep {
  step_id: string;
  sequence: number;
  load_scale: number;
  duration: number;
  increments?: number;
  output_interval?: number;
}

export interface CADJobSubmission {
  content_base64: string;
  case: {
    case_id: string;
    source: CADSourceIdentity;
    material: CADMaterial;
    cad_partition?: { materials: Record<string, CADMaterial | null>; shared_face_ids: string[] };
    element_type: "C3D4" | "C3D10";
    seed_size: number;
    fixed_faces: string[];
    loaded_faces: string[];
    load: { type: "force" | "normal_pressure"; magnitude: number; direction?: [number, number, number] };
    load_steps?: StaticLoadStep[];
    solver: StudioCaseSolver;
  };
}

export interface StudioCaseSubmission {
  case: Record<string, unknown>;
  solver: StudioCaseSolver;
}

export interface StudioCaseInspection {
  ready: boolean;
  case_id: string;
  solver: StudioCaseSolver;
  mesh: {
    element_type: string;
    node_count: number;
    element_count: number;
    quality?: { min_edge_ratio: number; threshold: number };
    section_divisions?: { y: number; z: number };
    section_edge_refinement?: {
      y_layers: number;
      z_layers: number;
      y_offset?: number;
      z_offset?: number;
      min_y_layer_size_mm: number;
      min_z_layer_size_mm: number;
    };
    root_refinement?: { refined_depth_mm: number; refined_layer_size_mm: number };
  };
  output_budget?: { estimated_frames: number; node_frame_limit: number; estimated_node_frames: number };
  steps: StaticLoadStep[];
}

export interface StudioJobResponse {
  input_kind?: StudioInputMode;
  job_id: string;
  status: StudioJobStatus;
  request: string;
  use_llm_agents: boolean;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  duration_ms: number | null;
  result: StudioRunResponse | null;
  error: string | null;
  error_code?: string | null;
  worker_exit_code?: number | null;
  artifacts?: StudioArtifact[];
  events: StudioProgressEvent[];
}

export interface StudioPagination {
  limit: number;
  next_cursor: string | null;
  has_more: boolean;
}

export interface StudioJobPage {
  jobs: StudioJobResponse[];
  pagination: StudioPagination;
}
