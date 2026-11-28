import { chromium } from "playwright";
import { spawn } from "node:child_process";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { createServer } from "node:net";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { browserLaunchOptions } from "./browser_options.mjs";

const appDir = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const repoDir = resolve(appDir, "../..");
const evidenceDir = resolve(process.env.MECHAGENT_STUDIO_BROWSER_EVIDENCE ?? resolve(repoDir, "dist/studio-browser-evidence"));
const reportPath = resolve(evidenceDir, "studio-browser.json");
const previewPort = await freePort();
const previewUrl = `http://127.0.0.1:${previewPort}`;
const checks = [];
const nativeResultFile = process.env.MECHAGENT_STUDIO_VIEWPORT_RESULT;
const nativeRequest = "厚壁圆筒扇段 · C3D10";
let nativeResult;
const archiveRequest = "矩形薄板 · 分析帧验收";
const archiveArtifacts = new Map();
const archiveReads = [];
const nativeReads = [];
const pointArtifact = "results/0/fields.json";
const pointFrames = new Map();
const jobs = new Map();
const caseRequests = [];
const caseFixture = { case_id: "AXIAL-CASE", schema_version: 1 };
const refinedCaseFixture = {
  ...caseFixture,
  model: { mesh: { element_type: "C3D8R", seed_size: 5, root_refinement: { size: 2.5, depth: 17 }, section_divisions: { y: 4, z: 8 }, section_edge_refinement: { y_layers: 1, z_layers: 0, y_offset: 1 } } },
};
const cadRequests = [];
const cadFaceIds = Array.from({ length: 7 }, (_, i) => `topology-2d-browser-face-${i + 1}`);
// 盒体的 +X 面划为两个三角面，点击下半部应定位到清单第二页。
const cadVertices = [
  [-10, -8, -6], [10, -8, -6], [10, 8, -6], [-10, 8, -6],
  [-10, -8, 6], [10, -8, 6], [10, 8, 6], [-10, 8, 6],
];
const cadPatches = [
  [[0, 4, 7], [0, 7, 3]], [[3, 7, 6], [3, 6, 2]], [[0, 1, 5], [0, 5, 4]],
  [[0, 3, 2], [0, 2, 1]], [[4, 5, 6], [4, 6, 7]], [[1, 2, 6]], [[1, 6, 5]],
];
const cadSurface = {
  schema_version: 1, vertices: cadVertices,
  faces: Object.fromEntries(cadFaceIds.map((id, index) => [id, cadPatches[index]])),
};
const cadSource = { format: "step", sha256: "1".repeat(64), topology_digest: "2".repeat(64) };
const cadFile = Buffer.from("browser-contract-step");
const changedCAD = Buffer.from("changed-browser-contract-step");
const partitionFiles = [Buffer.from("browser-contract-brep"), Buffer.from("updated-browser-contract-brep")];
const partitionFaceIds = Array.from({ length: 11 }, (_, i) => `topology-2d-brep-${i + 1}`);
const [partitionFixed, partitionLoaded, partitionJoint] = partitionFaceIds;
const partitionParts = [
  { part_id: "left-solid", volume: 1920, face_ids: [partitionFixed, partitionJoint, ...partitionFaceIds.slice(3, 7)] },
  { part_id: "right-solid", volume: 1920, face_ids: [partitionLoaded, partitionJoint, ...partitionFaceIds.slice(7)] },
];
const partitionCenters = [
  [-10, 0, 0], [10, 0, 0], [0, 0, 0],
  [-5, -8, 0], [-5, 8, 0], [-5, 0, -6], [-5, 0, 6],
  [5, -8, 0], [5, 8, 0], [5, 0, -6], [5, 0, 6],
];
const partitionAreas = [192, 192, 192, 120, 120, 160, 160, 120, 120, 160, 160];
let jobSequence = 0;
let preview;

function assertCondition(condition, message) {
  if (!condition) throw new Error(message);
}

async function record(name, check) {
  await check();
  checks.push({ name, status: "passed" });
}

function jsonResponse(route, body, status = 200) {
  return route.fulfill({
    status,
    contentType: "application/json; charset=utf-8",
    body: JSON.stringify(body),
  });
}

function diagnosticPayload() {
  return {
    ok: true,
    config_path: "config/mechagent.yaml",
    checks: [
      {
        key: "python",
        label: "Python",
        ok: true,
        required: true,
        details: { version: "3.13" },
      },
      {
        key: "calculix",
        label: "CalculiX",
        ok: true,
        required: true,
        details: { version: "2.23" },
      },
    ],
    summary: {
      required_passed: 2,
      required_total: 2,
      optional_passed: 0,
      optional_total: 0,
    },
  };
}

function inspectionPayload(request) {
  return {
    success: true,
    ready: true,
    request,
    tasks: [
      {
        task_id: "TASK_01",
        case_id: "TC-BROWSER",
        capability_id: "structural_static",
        title: "矩形薄板 · 浏览器验收",
        analysis_type: "static",
        complete: true,
        missing_fields: [],
        geometry_type: "plate",
        confidence: 0.98,
        source: "deterministic-parser",
      },
    ],
    errors: [],
  };
}

function sceneFor(taskId) {
  return {
    task_id: taskId,
    task_title: "矩形薄板 · 浏览器验收",
    mode: "result",
    geometry_type: "plate",
    dimensions: { length: 100, width: 60, thickness: 4 },
    mesh: {
      element_type: "S4",
      seed_size: 10,
      node_count: 4,
      element_count: 1,
      source: "fixture",
    },
    nodes: [
      { id: 1, position: [0, 0, 0], displacement: [0, 0, 0], scalar: 0 },
      { id: 2, position: [100, 0, 0], displacement: [0, 0, -0.2], scalar: 0.2 },
      { id: 3, position: [100, 60, 0], displacement: [0, 0, -0.3], scalar: 0.3 },
      { id: 4, position: [0, 60, 0], displacement: [0, 0, -0.1], scalar: 0.1 },
    ],
    elements: [{ id: 1, nodes: [1, 2, 3, 4] }],
    scalar: { name: "U", unit: "mm", min: 0, max: 0.3 },
    fields: [{ key: "U", name: "U 位移模量", unit: "mm", kind: "scalar", min: 0, max: 0.3 }],
    loads: [{ type: "pressure", magnitude: 0.01, region: "top", direction: [0, 0, -1] }],
    boundary_conditions: [{ type: "simply_supported", region: "edge", dofs: ["UZ"], values: [0] }],
    deformation_scale: 10,
    bounds: {
      original: { min: [0, 0, 0], max: [100, 60, 0] },
      deformed: { min: [0, 0, -0.3], max: [100, 60, 0] },
    },
    camera: { position: [140, 120, 120], target: [50, 30, 0], up: [0, 0, 1] },
    result: {
      quantity: "center_deflection",
      unit: "mm",
      predicted: 0.3,
      reference: 0.3,
      relative_error: 0,
      tolerance: 0.02,
      passed: true,
      verification_status: "passed",
    },
    has_real_mesh: true,
    has_real_results: true,
  };
}

function resultPayload(kind, request) {
  const taskId = "TASK_01";
  const unverified = kind === "unverified";
  return {
    success: true,
    report: `# 工程报告\n\n请求：${request}\n\n状态：${unverified ? "未验证" : "通过"}`,
    summary: {
      success: true,
      work_dir: "jobs/browser-fixture",
      report_path: "jobs/browser-fixture/report.md",
      tasks: [
        {
          task_id: taskId,
          case_id: "TC-BROWSER",
          capability_id: "structural_static",
          title: "矩形薄板 · 浏览器验收",
          analysis_type: "static",
          model_params: {
            geometry: { type: "plate", dimensions: { length: 100, width: 60, thickness: 4 } },
            material: { name: "steel" },
            loads: [{ type: "pressure", magnitude: 0.01 }],
            bcs: [{ type: "simply_supported" }],
            mesh: { element_type: "S4", seed_size: 10 },
          },
          mesh_result: {
            success: true,
            mesh_file: "jobs/browser-fixture/plate_mesh.inp",
            element_count: 1,
            node_count: 4,
            quality: { min_sicn: 0.91 },
            metadata: { quality_gate: { status: "passed" } },
          },
          solver_result: {
            success: true,
            model_case_id: "TC-BROWSER",
            quantity: "center_deflection",
            unit: "mm",
            predicted: 0.3,
            reference: unverified ? null : 0.3,
            relative_error: unverified ? null : 0,
            tolerance: unverified ? null : 0.02,
            passed: unverified ? false : true,
            verification_status: unverified ? "unverified" : "passed",
            solver: "CalculiX",
            mesh_file: "jobs/browser-fixture/plate_mesh.inp",
            output_files: ["jobs/browser-fixture/plate.frd"],
            equilibrium: { status: "unverified", reason: "fixture" },
          },
          post_summary: { field_count: 1 },
        },
      ],
      errors: [],
    },
    visualizations: [
      {
        task_id: taskId,
        title: "矩形薄板 · 浏览器验收",
        kind: "scene",
        svg: '<svg viewBox="0 0 240 140" role="img" aria-label="fixture plate"><rect x="20" y="20" width="200" height="100" fill="#245fc0" fill-opacity="0.25" stroke="#82aaf0" stroke-width="2" /></svg>',
        caption: "位移云图",
        scene: sceneFor(taskId),
      },
    ],
    metadata: { duration_ms: 120 },
  };
}

function archivedResult(request) {
  const result = resultPayload("passed", request);
  const visual = result.visualizations[0];
  const mesh = visual.scene;
  const prefix = "results/0";
  const digest = "a".repeat(64);
  const stepEnds = [
    { id: 0, step: 1, step_name: "full", increment: 2, role: "solution", total_time: 1, maximum: 0.3 },
    { id: 1, step: 2, step_name: "half", increment: 1, role: "solution", total_time: 2, maximum: 0.15 },
    { id: 2, step: 3, step_name: "unload", increment: 1, role: "solution", total_time: 3, maximum: 0 },
    { id: 3, step: 4, step_name: "unavailable", increment: 1, role: "solution", total_time: 4 },
  ];
  const frameSpecs = [
    { id: 4, step: 1, step_name: "full", increment: 0, role: "initial", total_time: 0 },
    { id: 5, step: 1, step_name: "full", increment: 1, role: "solution", total_time: 0.5, maximum: 0.12 },
    ...stepEnds,
  ];
  const solver = result.summary.tasks[0].solver_result;
  const rows = stepEnds.map(({ step, step_name, increment, total_time, maximum }) => ({
    step_id: step_name, sequence: step, increment, total_time,
    quantity: "center_deflection", unit: "mm", predicted: maximum ?? null,
    reference: step === 1 ? 0.2 : maximum ?? null,
    relative_error: step === 1 ? 0.5 : step === 2 ? 0 : null,
    tolerance: step <= 2 ? 0.02 : null,
    absolute_error: step === 3 ? 0 : null,
    absolute_tolerance: step === 3 ? 1e-9 : null,
    verification_status: step === 1 ? "failed" : step === 4 ? "unverified" : "passed",
    equilibrium: { status: step === 4 ? "unverified" : "passed" },
  }));
  Object.assign(solver, rows.at(-1), {
    solver: "abaqus", case_verification_status: "failed", step_evaluations: rows, verification_step: "unavailable", passed: false,
  });
  let offset = 40;
  for (const { id, step, step_name, increment, role } of frameSpecs.filter(({ id }) => [1, 3].includes(id))) {
    const samples = Object.fromEntries(Array.from({ length: 12 }, (_, index) => [
      `${index + 1}@ip1`, [id === 1 ? -1.25 : -9.75, 0],
    ]));
    const body = JSON.stringify({
      step_index: step, step_name, frame_index: increment, frame_role: role,
      stress: { location: "integration_point", unit: "MPa", basis: "global_cartesian", source: "应力 S",
        components: ["S11", "S22"], values: samples },
      coordinates_ip: { location: "integration_point", unit: "mm", basis: "global_cartesian", values: { "12@ip1": [1, 2, 3] } },
    });
    const length = Buffer.byteLength(body);
    pointFrames.set(id, { offset, length, body });
    offset += length + 1;
  }
  visual.archive = {
    schema_version: 1,
    mesh_artifact: `${prefix}/mesh.json`,
    mesh_sha256: digest,
    diagnostic: null,
    frames: frameSpecs.map(({ maximum, ...frame }) => {
      const pointFrame = pointFrames.get(frame.id);
      return {
        ...frame,
        artifact: maximum === undefined ? null : `${prefix}/frames/${frame.id}.json`,
        field_keys: maximum === undefined ? [] : ["u_mag"],
        ...(pointFrame && { native_fields: {
          artifact: pointArtifact, offset: pointFrame.offset, length: pointFrame.length, field_keys: ["stress"],
        }}),
      };
    }),
  };
  archiveArtifacts.set(visual.archive.mesh_artifact, {
    ...mesh,
    mode: "geometry",
    nodes: mesh.nodes.map(({ id, position }) => ({ id, position })),
    scalar: undefined,
    fields: [],
    has_real_results: false,
  });
  for (const { id, maximum } of frameSpecs.filter((entry) => entry.maximum !== undefined)) {
    const values = [0, maximum / 2, maximum, maximum / 2];
    archiveArtifacts.set(`${prefix}/frames/${id}.json`, {
      schema_version: 1, id, mesh_sha256: digest,
      displacements: values.map((value) => [0, 0, -value]),
      fields: [{ key: "u_mag", name: "U 位移模量", kind: "displacement", unit: "mm",
        min: 0, max: maximum, values, source: "frd_node" }],
      deformation_scale: 10,
      deformed_bounds: { min: [0, 0, -10 * maximum], max: [100, 60, 0] },
    });
  }
  delete visual.scene;
  return result;
}

function jobPayload(id, request, kind) {
  const failed = kind === "failed";
  return {
    job_id: id,
    status: failed ? "failed" : "succeeded",
    request,
    use_llm_agents: false,
    created_at: "2026-11-14T00:00:00+00:00",
    started_at: "2026-11-14T00:00:00+00:00",
    finished_at: "2026-11-14T00:00:01+00:00",
    duration_ms: 120,
    result: failed ? null : kind === "native" ? nativeResult
      : kind === "archive" ? archivedResult(request) : resultPayload(kind, request),
    error: failed ? "求解器返回失败：fixture" : null,
    error_code: failed ? "solver_failed" : null,
    worker_exit_code: failed ? 1 : 0,
    events: [
      { stage: "planner", status: "complete", message: "任务识别", timestamp: "2026-11-14T00:00:00+00:00" },
      { stage: "solver", status: failed ? "failed" : "complete", message: failed ? "求解执行失败" : "求解执行", timestamp: "2026-11-14T00:00:01+00:00" },
    ],
  };
}

async function installApiRoutes(page) {
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    if (path.endsWith("/session")) {
      const project = url.searchParams.get("project_id");
      return jsonResponse(route, {
        auth_required: false, subject: "local", organization: "local", roles: ["admin"], projects: ["default"],
        scope: project ? { organization: "local", project_id: project, can_submit: true } : null,
      });
    }
    if (path.endsWith("/health")) {
      return jsonResponse(route, {
        ok: true,
        product: "MechAgent Studio",
        config: "config/mechagent.yaml",
        python_executable: "python",
        static_ready: true,
      });
    }
    if (path.endsWith("/diagnostics")) return jsonResponse(route, diagnosticPayload());
    if (path.endsWith("/capabilities")) {
      return jsonResponse(route, {
        capabilities: [{
          capability_id: "structural_static",
          task_case_id: "TC-BROWSER",
          title: "结构线弹性静力",
          analysis_type: "static",
          physics_domain: "structural",
          solver_name: "CalculiX",
          mesher_name: "Gmsh",
          model_case_ids: ["TC-BROWSER"],
          example_requests: ["矩形薄板静力分析"],
          planner_description: "fixture",
        }],
      });
    }
    if (path.endsWith("/examples")) {
      return jsonResponse(route, {
        examples: [{
          example_id: "browser-fixture",
          case_id: "TC-BROWSER",
          title: "矩形板 · 均布压力",
          request: "长100mm、宽60mm、厚4mm钢板，四边简支，承受0.01MPa向下均布压力的静力响应",
          capability_id: "structural_static",
          geometry_type: "plate",
          load_type: "pressure",
          model_case_id: "TC-BROWSER",
          tags: ["plate"],
        }],
      });
    }
    if (path.endsWith("/cad/inspect") && request.method() === "POST") {
      const { format, content_base64, include_surface } = JSON.parse(request.postData() ?? "{}");
      const content = Buffer.from(content_base64, "base64");
      assertCondition(include_surface === true, "CAD 预检未请求曲面预览。");
      if (format === "brep") {
        const index = partitionFiles.findIndex((file) => file.equals(content));
        assertCondition(index >= 0, "CAD 预检未收到 BREP 文件字节。");
        // 两份文件共用拓扑标识，用不同源摘要检验表单状态隔离。
        return jsonResponse(route, {
          source: { format, sha256: String(4 + index).repeat(64), topology_digest: "6".repeat(64) },
          solve_blockers: [],
          geometry: {
            bbox_min: [-10, -8, -6], bbox_max: [10, 8, 6],
            solid_count: 2, face_count: 11, volume: 3840,
            parts: partitionParts,
            topology_entities: partitionFaceIds.map((stable_id, i) => ({
              stable_id, dimension: 2, center: partitionCenters[i], measure: partitionAreas[i],
            })),
            region_candidates: [],
          },
        });
      }
      assertCondition(format === "step" && (content.equals(cadFile) || content.equals(changedCAD)),
        "CAD 预检未收到 STEP 文件字节或正确格式。");
      const source = content.equals(cadFile) ? cadSource : { ...cadSource, sha256: "3".repeat(64) };
      return jsonResponse(route, {
        source, solve_blockers: [], surface: content.equals(cadFile) ? cadSurface : null,
        surface_diagnostic: content.equals(cadFile) ? null : "CAD 曲面离散失败。",
        geometry: {
          bbox_min: [-10, -8, -6], bbox_max: [10, 8, 6],
          solid_count: 1, face_count: cadFaceIds.length, volume: 3015.93,
          parts: [{ part_id: "part", face_ids: cadFaceIds }],
          topology_entities: cadFaceIds.map((stable_id, i) => ({ stable_id, dimension: 2, center: [i, 2, 0], measure: 50 + i })),
          region_candidates: [{ name: "x_min", status: "mapped", topology_ids: cadFaceIds.slice(0, 1) }],
        },
      });
    }
    if (path.endsWith("/cad/jobs") && request.method() === "POST") {
      const body = JSON.parse(request.postData() ?? "{}");
      cadRequests.push({ body, idempotencyKey: request.headers()["idempotency-key"] });
      const id = `browser-${String(++jobSequence).padStart(3, "0")}`;
      const job = { ...jobPayload(id, body.case.case_id, "passed"), input_kind: "cad" };
      jobs.set(id, job);
      return jsonResponse(route, job, 202);
    }
    if (path.endsWith("/cases/inspect") && request.method() === "POST") {
      const body = JSON.parse(request.postData() ?? "{}");
      assertCondition(body.case?.case_id === caseFixture.case_id, "预检未使用导入的结构化案例。");
      const mesh = body.case.model?.mesh?.root_refinement
        ? { element_type: "C3D8R", node_count: 2835, element_count: 2112,
            section_divisions: { y: 6, z: 8 },
            section_edge_refinement: { y_layers: 1, z_layers: 0, y_offset: 1, min_y_layer_size_mm: 2.5, min_z_layer_size_mm: 2.5 },
            quality: { min_edge_ratio: 0.5, threshold: 0.3 },
            root_refinement: { refined_depth_mm: 20, refined_layer_size_mm: 2.5 } }
        : { element_type: "C3D8R", node_count: 189, element_count: 80 };
      const frameCount = body.solver === "abaqus" ? 4 : 2;
      return jsonResponse(route, { ready: true, case_id: body.case.case_id, solver: body.solver,
        mesh, output_budget: { estimated_frames: frameCount, node_frame_limit: 100000,
          estimated_node_frames: frameCount * mesh.node_count },
        steps: [ { step_id: "load", sequence: 1, load_scale: 1, duration: 1 },
          { step_id: "unload", sequence: 2, load_scale: 0, duration: 1 } ],
      });
    }
    if (path.endsWith("/cases/jobs") && request.method() === "POST") {
      const body = JSON.parse(request.postData() ?? "{}");
      caseRequests.push({ body, idempotencyKey: request.headers()["idempotency-key"] });
      const id = `browser-${String(++jobSequence).padStart(3, "0")}`;
      const job = { ...jobPayload(id, body.case.case_id, "passed"), input_kind: "case" };
      jobs.set(id, job);
      return jsonResponse(route, job, 202);
    }
    if (path.endsWith("/inspect") && request.method() === "POST") {
      const body = JSON.parse(request.postData() ?? "{}");
      return jsonResponse(route, inspectionPayload(String(body.request ?? "")));
    }
    if (path.endsWith("/jobs") && request.method() === "POST") {
      const body = JSON.parse(request.postData() ?? "{}");
      const text = String(body.request ?? "");
      const kind = nativeResult && text === nativeRequest
        ? "native"
        : text === archiveRequest ? "archive"
        : text.includes("失败") ? "failed" : text.includes("未验证") ? "unverified" : "passed";
      const id = `browser-${String(++jobSequence).padStart(3, "0")}`;
      const job = jobPayload(id, text, kind);
      jobs.set(id, job);
      return jsonResponse(route, job, 202);
    }
    if (path.endsWith("/jobs") && request.method() === "GET") {
      return jsonResponse(route, {
        jobs: [...jobs.values()],
        pagination: { limit: 10, next_cursor: null, has_more: false },
      });
    }
    const artifactMatch = path.match(/\/jobs\/([^/]+)\/artifacts\/(.+)$/);
    if (artifactMatch) {
      const job = jobs.get(artifactMatch[1]);
      const artifactPath = artifactMatch[2];
      if (job?.request === archiveRequest && artifactPath === pointArtifact) {
        const range = request.headers().range;
        for (const [id, { offset, length, body }] of pointFrames.entries()) {
          const end = offset + length - 1;
          if (range !== `bytes=${offset}-${end}`) continue;
          nativeReads.push(id);
          return route.fulfill({ status: 206, body, headers: {
            "content-type": "application/json", "content-range": `bytes ${offset}-${end}/10000`,
          }});
        }
        throw new Error("积分点数据未使用当前帧对应的字节范围。");
      }
      if (job?.request === archiveRequest && archiveArtifacts.has(artifactPath)) {
        archiveReads.push(artifactPath);
        return jsonResponse(route, archiveArtifacts.get(artifactPath));
      }
      return jsonResponse(route, { detail: "作业对象不存在。" }, 404);
    }
    const jobMatch = path.match(/\/jobs\/([^/]+)(?:\/(cancel|retry|evidence))?$/);
    if (jobMatch) {
      const job = jobs.get(jobMatch[1]);
      if (!job) return jsonResponse(route, { code: "not_found", detail: "作业不存在。" }, 404);
      const action = jobMatch[2];
      if (action === "evidence") return jsonResponse(route, { valid: true, errors: [] });
      if (action === "retry") {
        const retryId = `browser-${String(++jobSequence).padStart(3, "0")}`;
        const retry = jobPayload(retryId, job.request, "passed");
        jobs.set(retryId, retry);
        return jsonResponse(route, retry, 202);
      }
      return jsonResponse(route, job);
    }
    return route.continue();
  });
}

async function waitForServer(url) {
  const deadline = Date.now() + 15_000;
  while (Date.now() < deadline) {
    try {
      const response = await fetch(url);
      if (response.ok) return;
    } catch {
      // The preview process may still be binding its port.
    }
    await new Promise((resolvePromise) => setTimeout(resolvePromise, 100));
  }
  throw new Error(`Studio preview 未在限定时间内启动：${url}`);
}

function startPreview() {
  const viteCli = resolve(appDir, "node_modules/vite/bin/vite.js");
  preview = spawn(process.execPath, [viteCli, "preview", "--host", "127.0.0.1", "--port", String(previewPort)], {
    cwd: appDir,
    stdio: ["ignore", "pipe", "pipe"],
    windowsHide: true,
  });
  preview.stdout.on("data", (chunk) => process.stdout.write(chunk));
  preview.stderr.on("data", (chunk) => process.stderr.write(chunk));
  preview.on("exit", (code) => {
    if (code && !process.exitCode) process.exitCode = code;
  });
}

async function freePort() {
  const server = createServer();
  await new Promise((resolvePromise, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolvePromise);
  });
  const address = server.address();
  const port = typeof address === "object" && address ? address.port : 0;
  await new Promise((resolvePromise) => server.close(resolvePromise));
  return port;
}

async function main() {
  await mkdir(evidenceDir, { recursive: true });
  if (nativeResultFile) {
    nativeResult = JSON.parse(await readFile(nativeResultFile, "utf8"));
    const scene = nativeResult.visualizations?.[0]?.scene;
    assertCondition(scene?.mesh?.element_type === "C3D10" && scene.has_real_mesh && scene.has_real_results,
      "视口复核要求包含 C3D10 网格及最终帧场量的作业结果 JSON。");
  }
  startPreview();
  await waitForServer(previewUrl);

  const browser = await chromium.launch(browserLaunchOptions());
  const chromiumVersion = browser.version();
  const context = await browser.newContext({
    viewport: { width: 1440, height: 1000 },
    colorScheme: "light",
  });
  await context.addInitScript(() => localStorage.clear());
  const page = await context.newPage();
  await installApiRoutes(page);

  try {
    await page.goto(previewUrl, { waitUntil: "networkidle" });
    await page.locator('textarea[name="simulation-request"]').waitFor();

    await record("initial-language-and-skip-link", async () => {
      assertCondition(await page.locator("html").getAttribute("lang") === "zh-CN", "初始语言不是 zh-CN。");
      await page.keyboard.press("Tab");
      assertCondition(await page.locator(".skip-link").evaluate((node) => node === document.activeElement), "首个焦点未落在跳转链接。");
    });

    await record("language-switch", async () => {
      await page.getByRole("button", { name: "切换为英文" }).click();
      assertCondition(await page.locator("html").getAttribute("lang") === "en", "英文切换未更新 html lang。");
      assertCondition(await page.getByLabel("Engineering request in natural language").count() === 1, "英文文案未更新请求输入标签。");
      await page.getByRole("button", { name: "Switch to Chinese" }).click();
    });

    await record("theme-cycle", async () => {
      const theme = page.getByRole("button", { name: /主题：/ });
      await page.waitForFunction(() => Boolean(document.documentElement.dataset.themePreference));
      const initial = await page.locator("html").getAttribute("data-theme-preference");
      await theme.click();
      const second = await page.locator("html").getAttribute("data-theme-preference");
      await theme.click();
      const third = await page.locator("html").getAttribute("data-theme-preference");
      assertCondition(initial === "dark" && second === "system" && third === "light", `主题循环顺序不符合 light/dark/system 契约：${initial} -> ${second} -> ${third}`);
      await theme.click();
    });

    const readyRequest = "长100mm、宽60mm、厚4mm钢板，四边简支，承受0.01MPa向下均布压力的静力响应";
    await page.getByLabel("自然语言仿真请求").fill(readyRequest);
    await page.getByText("可执行", { exact: true }).waitFor();

    await record("desktop-layout", async () => {
      const dimensions = await page.evaluate(() => ({
        viewport: window.innerWidth,
        scrollWidth: document.documentElement.scrollWidth,
      }));
      assertCondition(dimensions.scrollWidth <= dimensions.viewport + 1, `桌面布局出现横向溢出：${JSON.stringify(dimensions)}`);
    });

    await record("passed-result-and-report", async () => {
      await page.getByRole("button", { name: "运行仿真" }).click();
      await page.getByText("结果满足验收", { exact: true }).waitFor();
      await page.locator("canvas.three-canvas").waitFor({ state: "visible" });
      assertCondition((await page.locator(".markdown-body").innerText()).includes("工程报告"), "通过结果缺少工程报告。");
      await page.screenshot({ path: resolve(evidenceDir, "desktop-passed-state.png"), fullPage: true });
    });

    await record("archive-identity-and-frame-evaluation", async () => {
      await page.getByLabel("自然语言仿真请求").fill(archiveRequest);
      await page.getByText("可执行", { exact: true }).waitFor();
      await page.getByRole("button", { name: "运行仿真" }).click();
      const picker = page.getByLabel("分析帧", { exact: true });
      await picker.waitFor();
      assertCondition(await picker.inputValue() === "3", "最终帧缺场时不能自动显示上一帧。");
      await page.getByRole("status").filter({ hasText: "此帧没有覆盖网格的节点场。" }).waitFor();
      const legend = page.getByRole("group", { name: "场量图例" });
      assertCondition(await legend.count() === 0, "缺场帧显示了云图图例。");
      const stages = page.getByRole("list", { name: "求解流程阶段", exact: true });
      await stages.getByText("Abaqus/Standard").waitFor();
      await picker.selectOption("5");
      await legend.getByText("1.200e-1", { exact: true }).waitFor();
      const evaluations = page.locator(".verification-list");
      await evaluations.getByText("无逐帧评价", { exact: true }).waitFor();
      assertCondition(await evaluations.getByText("参考解", { exact: true }).count() === 0 &&
        await evaluations.getByText("反力平衡", { exact: true }).count() === 0,
        "中间帧不能继承结束帧的工程判定。");
      await picker.selectOption("0");
      await legend.getByText("3.000e-1", { exact: true }).waitFor();
      await picker.focus();
      await picker.press("ArrowDown");
      await legend.getByText("1.500e-1", { exact: true }).waitFor();
      const verdict = page.locator(".verification-panel");
      const checks = verdict.locator(".verification-list");
      await checks.getByText("分析步", { exact: true }).waitFor();
      await checks.getByText("half", { exact: true }).waitFor();
      await checks.locator("div", { hasText: "参考值" }).getByText("0.15 mm", { exact: true }).waitFor();
      await verdict.getByText("结果未通过", { exact: true }).waitFor();
      await page.getByRole("button", { name: "切换为英文" }).click();
      await page.getByLabel("Analysis frame", { exact: true }).waitFor();
      await checks.getByText("Reference check", { exact: true }).waitFor();
      const button = page.getByRole("button", { name: /Theme:/ });
      await button.click();
      await button.click();
      await page.locator(".three-viewport").screenshot({ path: resolve(evidenceDir, "archive-half-load.png") });
      await button.click();
      await page.getByRole("button", { name: "Switch to Chinese" }).click();
      assertCondition(await picker.inputValue() === "1", "切换主题与语言时改变了分析帧。");
      await picker.selectOption("2");
      await legend.getByText("0", { exact: true }).waitFor();
      await checks.getByText("unload", { exact: true }).waitFor();
      await verdict.getByText("绝对误差", { exact: true }).waitFor();
      await checks.getByText("1.000e-9 mm", { exact: true }).waitFor();
      await picker.selectOption("4");
      await checks.getByText("初始帧", { exact: true }).waitFor();
      assertCondition(await checks.getByText("参考解", { exact: true }).count() === 0,
        "初始帧显示了同一步的结束帧判定。");
      assertCondition(await checks.getByText("反力平衡", { exact: true }).count() === 0,
        "初始帧显示了支撑反力平衡。");
      assertCondition(archiveReads.filter((path) => path.endsWith("mesh.json")).length === 1,
        `更换分析帧重复读取了网格：${archiveReads.join(",")}`);
      assertCondition(!archiveReads.includes("results/0/frames/3.json"), "请求了缺场帧的对象。");
    });

    await record("native-point-read-by-frame", async () => {
      const picker = page.getByLabel("分析帧", { exact: true });
      const details = page.locator(".native-point-panel");
      await picker.selectOption("1");
      assertCondition(nativeReads.length === 0, "未展开积分点数据时发起了读取。");
      await details.locator("summary").press("Enter");
      const table = details.getByRole("table");
      await table.getByText("-1.25", { exact: true }).first().waitFor();
      await details.getByRole("button", { name: "下一页", exact: true }).click();
      const sample = table.getByRole("row").filter({ hasText: "12@ip1" });
      await sample.getByText("1, 2, 3", { exact: true }).waitFor();
      await details.getByRole("searchbox").fill("does-not-exist");
      await details.getByText("没有匹配的样本。", { exact: true }).waitFor();
      await picker.selectOption("3");
      await table.getByText("-9.75", { exact: true }).first().waitFor();
      assertCondition(await table.getByText("-1.25", { exact: true }).count() === 0,
        "切换分析帧后沿用了旧积分点数值。");
      assertCondition(await page.getByRole("group", { name: "场量图例" }).count() === 0,
        "积分点场不能作为节点场绘制。");
      await page.getByRole("button", { name: "切换为英文" }).click();
      await details.locator("summary").getByText("Integration point data", { exact: true }).waitFor();
      await page.setViewportSize({ width: 390, height: 844 });
      assertCondition(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1),
        "积分点表在窄屏超出了页面。");
      assertCondition(JSON.stringify(nativeReads) === "[1,3]", "只应读取展开后查看的两帧。");
      await page.setViewportSize({ width: 1440, height: 1000 });
      await page.getByRole("button", { name: "Switch to Chinese" }).click();
      await details.locator("summary").click();
    });

    if (nativeResult) {
      await record("native-tetrahedral-viewport", async () => {
        await page.getByLabel("自然语言仿真请求").fill(nativeRequest);
        await page.getByText("可执行", { exact: true }).waitFor();
        await page.getByRole("button", { name: "运行仿真" }).click();
        const viewport = page.locator(".three-viewport");
        const canvas = viewport.locator("canvas.three-canvas");
        await page.getByText(/C3D10 · 求解网格/).waitFor();
        await canvas.waitFor({ state: "visible" });
        await page.getByLabel("场量", { exact: true }).selectOption("s_mises");
        const legend = viewport.getByRole("group", { name: "场量图例" });
        await legend.getByText("S Mises (MPa)", { exact: true }).waitFor();
        const field = nativeResult.visualizations[0].scene.fields.find(({ key }) => key === "s_mises");
        if (field.min === field.max) {
          assertCondition(await legend.locator(":scope > div > small").count() === 1, "均匀场的图例应显示单一数值。");
        }
        await viewport.screenshot({ path: resolve(evidenceDir, "native-tetrahedral-result.png") });
        const resultImage = await canvas.evaluate((node) => node.toDataURL());
        await page.getByRole("tab", { name: "网格", exact: true }).click();
        await viewport.getByText(/外表面网格 · solid/).waitFor();
        const meshImage = await canvas.evaluate((node) => node.toDataURL());
        assertCondition(meshImage !== resultImage, "网格与云图模式未更新渲染。");
        await viewport.screenshot({ path: resolve(evidenceDir, "native-tetrahedral-mesh.png") });
        await page.getByRole("tab", { name: "几何", exact: true }).click();
        await viewport.getByText(/网格外表面 · solid/).waitFor();
        await page.getByRole("button", { name: "切换为英文" }).click();
        await viewport.getByText(/Mesh exterior · solid/).waitFor();
        const theme = page.getByRole("button", { name: /Theme:/ });
        await theme.click();
        await theme.click();
        await viewport.screenshot({ path: resolve(evidenceDir, "native-tetrahedral-geometry.png") });
        await theme.click();
        await page.getByRole("button", { name: "Switch to Chinese" }).click();
      });
    }

    await record("unverified-result", async () => {
      await page.getByLabel("自然语言仿真请求").fill(`${readyRequest} 未验证`);
      await page.getByText("可执行", { exact: true }).waitFor();
      await page.getByRole("button", { name: "运行仿真" }).click();
      await page.getByText("求解完成，评价未验证", { exact: true }).waitFor();
    });

    await record("failed-result", async () => {
      await page.getByLabel("自然语言仿真请求").fill(`${readyRequest} 失败`);
      await page.getByText("可执行", { exact: true }).waitFor();
      await page.getByRole("button", { name: "运行仿真" }).click();
      await page.getByText("作业失败", { exact: true }).waitFor();
      await page.getByText("没有可显示的结果", { exact: true }).waitFor();
      assertCondition((await page.locator(".verdict-card").innerText()).includes("求解器返回失败"), "失败结果未保留服务端诊断。");
    });

    await record("mobile-layout", async () => {
      await page.setViewportSize({ width: 390, height: 844 });
      const dimensions = await page.evaluate(() => ({
        viewport: window.innerWidth,
        scrollWidth: document.documentElement.scrollWidth,
        grid: getComputedStyle(document.querySelector(".studio-layout")).gridTemplateColumns,
      }));
      assertCondition(dimensions.scrollWidth <= dimensions.viewport + 1, `窄屏布局出现横向溢出：${JSON.stringify(dimensions)}`);
      assertCondition(dimensions.grid.trim().split(/\s+/).length === 1, `窄屏未切换为单列布局：${dimensions.grid}`);
      await page.screenshot({ path: resolve(evidenceDir, "mobile-failed-state.png"), fullPage: true });
    });

    await page.setViewportSize({ width: 1440, height: 1000 });
    await page.screenshot({ path: resolve(evidenceDir, "desktop-failed-state.png"), fullPage: true });

    await record("structured-case-preflight-and-submit", async () => {
      const mode = page.getByLabel("输入类型", { exact: true });
      await mode.selectOption("case");
      const file = page.getByLabel("案例文件", { exact: true });
      const fileControl = page.locator(".file-picker:visible");
      await fileControl.getByText("未选择文件", { exact: true }).waitFor();
      const [chooser] = await Promise.all([
        page.waitForEvent("filechooser"),
        (async () => {
          await mode.press("Tab");
          assertCondition(await file.evaluate((node) => node === document.activeElement && node.matches(":focus-visible")),
            "Tab 未将可见焦点移到案例文件输入。");
          await page.keyboard.press("Enter");
        })(),
      ]);
      await chooser.setFiles({ name: "invalid.json", mimeType: "application/json", buffer: Buffer.from("[") });
      const action = page.getByRole("button", { name: "运行仿真", exact: true });
      assertCondition(!(await action.isEnabled()), "缺少案例文件时启用了运行按钮。");
      await page.getByText("请选择包含仿真案例对象的 JSON 文件。", { exact: true }).waitFor();
      await file.setInputFiles({ name: "unknown-solver.json", mimeType: "application/json", buffer: Buffer.from(JSON.stringify({ case: caseFixture, solver: "unknown" })) });
      await page.getByText("案例文件中的求解器必须是 calculix 或 abaqus。", { exact: true }).waitFor();
      assertCondition(!(await action.isEnabled()), "求解器无法识别时启用了运行按钮。");
      await file.setInputFiles({ name: "axial.json", mimeType: "application/json", buffer: Buffer.from(JSON.stringify(caseFixture)) });
      await page.getByText("189 个节点，80 个单元", { exact: true }).waitFor();
      assertCondition(await page.getByText("固定端加密深度", { exact: true }).count() === 0,
        "未加密的案例显示了加密参数。");
      await file.setInputFiles({ name: "graded.json", mimeType: "application/json", buffer: Buffer.from(JSON.stringify(refinedCaseFixture)) });
      const preflight = page.locator(".preflight-card:visible");
      await preflight.getByText("固定端加密深度", { exact: true }).waitFor();
      await preflight.getByText("20 mm", { exact: true }).waitFor();
      await preflight.getByText("2.5 mm", { exact: true }).waitFor();
      await preflight.getByText("截面划分（Y × Z）", { exact: true }).waitFor();
      await preflight.getByText("6 × 8", { exact: true }).waitFor();
      await preflight.locator(".preflight-grid span").filter({ hasText: "每侧加密层数（Y × Z）" })
        .getByText("1 × 0", { exact: true }).waitFor();
      await preflight.locator(".preflight-grid span").filter({ hasText: "边缘保留层数（Y × Z）" })
        .getByText("1 × 0", { exact: true }).waitFor();
      await preflight.locator(".preflight-grid span").filter({ hasText: "最小边长比 / 阈值" })
        .getByText("0.5 / 0.3", { exact: true }).waitFor();
      await preflight.getByText("截面最小层厚（Y × Z）", { exact: true }).waitFor();
      await preflight.getByText("2.5 × 2.5 mm", { exact: true }).waitFor();
      await page.getByRole("list", { name: "分析步", exact: true }).getByText("unload", { exact: true }).waitFor();
      await Promise.all([
        page.waitForResponse((response) => response.url().endsWith("/cases/inspect") &&
          response.request().postDataJSON().solver === "abaqus"),
        page.getByRole("combobox", { name: "求解器", exact: true }).selectOption("abaqus"),
      ]);
      await page.getByRole("button", { name: "切换为英文" }).click();
      await page.getByText("2835 nodes, 2112 elements", { exact: true }).waitFor();
      await preflight.locator("span").filter({ has: page.getByText("Estimated result frames", { exact: true }) })
        .getByText("4", { exact: true }).waitFor();
      await preflight.getByText("Base layers split per side (Y × Z)", { exact: true }).waitFor();
      await preflight.getByText("Unsplit edge layers (Y × Z)", { exact: true }).waitFor();
      await preflight.getByText("Min. edge ratio / threshold", { exact: true }).waitFor();
      await preflight.getByText("Minimum section layer thickness (Y × Z)", { exact: true }).waitFor();
      await preflight.getByText("Fixed-end refinement depth", { exact: true }).waitFor();
      await preflight.getByText("Refined layer thickness", { exact: true }).waitFor();
      await preflight.getByText("Section divisions (Y × Z)", { exact: true }).waitFor();
      await page.setViewportSize({ width: 390, height: 844 });
      assertCondition(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1),
        "固定端加密预检在窄屏出现横向溢出。");
      await preflight.screenshot({ path: resolve(evidenceDir, "structured-mesh-layout.png") });
      await page.setViewportSize({ width: 1440, height: 1000 });
      await page.getByLabel("Case file", { exact: true }).waitFor();
      await fileControl.getByText("Choose file", { exact: true }).waitFor();
      await fileControl.getByText("graded.json", { exact: true }).waitFor();
      await page.getByRole("button", { name: "Run simulation", exact: true }).click();
      await page.locator(".markdown-body").getByText("工程报告", { exact: true }).waitFor();
      assertCondition(caseRequests.length === 1 && caseRequests[0].body.solver === "abaqus" &&
        caseRequests[0].body.case.case_id === caseFixture.case_id &&
        caseRequests[0].body.case.model.mesh.root_refinement.depth === 17 &&
        caseRequests[0].body.case.model.mesh.section_divisions.z === 8 &&
        caseRequests[0].body.case.model.mesh.section_edge_refinement.y_layers === 1 &&
        caseRequests[0].body.case.model.mesh.section_edge_refinement.y_offset === 1 && caseRequests[0].idempotencyKey,
        "提交未保留案例、求解器或幂等键。");
      assertCondition(!(await page.evaluate((key) => Object.values(localStorage).some((value) => value.includes(key)), caseFixture.case_id)),
        "浏览器保存了案例正文或历史记录。");
      await page.getByRole("button", { name: "Switch to Chinese", exact: true }).click();
      await page.getByLabel("输入类型", { exact: true }).selectOption("text");
    });

    await record("cad-file-face-confirmation-and-load-sequence", async () => {
      const mode = page.getByLabel("输入类型", { exact: true });
      const action = page.getByRole("button", { name: "运行仿真", exact: true });
      await mode.selectOption("cad");
      const file = page.getByLabel("CAD 文件", { exact: true });
      assertCondition(!(await action.isEnabled()), "没有几何和面确认时可提交 CAD 作业。");
      await file.setInputFiles({ name: "fixture.step", mimeType: "application/octet-stream", buffer: changedCAD });
      await page.getByText("CAD 曲面离散失败。", { exact: true }).waitFor();
      await page.getByLabel("面 1 的用途", { exact: true }).selectOption("fixed");
      await page.getByRole("button", { name: "添加分析步", exact: true }).click();
      await page.getByLabel("步名称", { exact: true }).fill("old-source");
      await file.setInputFiles({ name: "fixture.step", mimeType: "application/octet-stream", buffer: cadFile });
      await page.getByLabel("面 1 的用途", { exact: true }).waitFor();
      assertCondition(await page.getByLabel("面 1 的用途", { exact: true }).inputValue() === "unused",
        "更换 CAD 文件后沿用了旧面确认。");
      await page.getByText("默认执行一个满载分析步，时长为 1。", { exact: true }).waitFor();
      assertCondition(await page.getByLabel("步名称", { exact: true }).count() === 0,
        "更换源文件后未清除载荷序列。");
      const locate = page.getByRole("button", { name: "定位面 1", exact: true });
      await locate.focus();
      await page.keyboard.press("Enter");
      assertCondition(await locate.getAttribute("aria-pressed") === "true", "键盘未定位 CAD 面。");
      await page.getByLabel("面 1 的用途", { exact: true }).selectOption("fixed");
      const view = page.getByRole("region", { name: "CAD 曲面预览" });
      const canvas = view.locator("canvas.three-canvas");
      await view.getByRole("button", { name: "RIGHT", exact: true }).click();
      const bounds = await canvas.boundingBox();
      assertCondition(bounds, "曲面预览未创建 WebGL 画布。");
      await canvas.click({ position: { x: Math.round(bounds.width / 2), y: Math.round(bounds.height * 0.6) } });
      await page.getByRole("button", { name: "定位面 7", pressed: true, exact: true }).waitFor();
      assertCondition(await page.getByLabel("面 7 的用途", { exact: true }).inputValue() === "unused",
        "点选行为不能自动确认面用途。");
      await page.getByLabel("面 7 的用途", { exact: true }).selectOption("loaded");
      await page.getByRole("button", { name: "切换为英文", exact: true }).click();
      await page.getByRole("group", { name: "Exterior faces", exact: true }).waitFor();
      await page.getByRole("region", { name: "CAD surface preview" }).waitFor();
      await page.getByRole("button", { name: "Locate face 7", pressed: true, exact: true }).waitFor();
      await page.getByLabel("Case ID", { exact: true }).fill("BROWSER-CAD");
      await page.getByLabel("E (MPa)", { exact: true }).fill("200000");
      await page.getByLabel("ν", { exact: true }).fill("0");
      await page.getByLabel("ρ (t/mm³)", { exact: true }).fill("7.85e-9");
      await page.getByLabel("Pressure (MPa)", { exact: true }).fill("10");
      const sequence = page.getByRole("group", { name: "Load sequence", exact: true });
      const add = sequence.getByRole("button", { name: "Add step", exact: true });
      const submit = page.getByRole("button", { name: "Run simulation", exact: true });
      await add.focus();
      await page.keyboard.press("Enter");
      await add.click();
      await add.click();
      const remove = sequence.getByRole("button", { name: "Remove step 3", exact: true });
      await remove.focus();
      await page.keyboard.press("Enter");
      const unload = sequence.getByRole("group", { name: "Step 2", exact: true });
      const name = unload.getByLabel("Step name", { exact: true });
      const duration = unload.getByLabel("Step duration", { exact: true });
      await name.fill("STEP-1");
      await sequence.getByText("Step 2: this name is already in use.", { exact: true }).waitFor();
      assertCondition(!(await submit.isEnabled()), "重名分析步可入队。");
      await name.fill("release");
      await duration.fill("0");
      assertCondition(!(await submit.isEnabled()), "零时长分析步可入队。");
      await duration.fill("0.375");
      await unload.getByLabel("Load scale", { exact: true }).fill("0");
      const solver = page.getByRole("combobox", { name: "Solver", exact: true });
      await solver.selectOption("abaqus");
      await unload.getByLabel("Fixed increments", { exact: true }).fill("5");
      const interval = unload.getByLabel("Output interval", { exact: true });
      await interval.fill("6");
      assertCondition(!(await submit.isEnabled()), "输出间隔大于增量数时可入队。");
      await interval.fill("2");
      await solver.selectOption("calculix");
      await sequence.getByText("Step 2: CalculiX accepts one increment per step.", { exact: true }).waitFor();
      assertCondition(!(await submit.isEnabled()), "CalculiX 丢弃不兼容的增量配置后可入队。");
      await solver.selectOption("abaqus");
      await page.setViewportSize({ width: 390, height: 844 });
      assertCondition(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1),
        "CAD 面确认表单在窄屏横向溢出。");
      await page.getByRole("button", { name: "Run simulation", exact: true }).click();
      await page.getByText("browser-", { exact: false }).first().waitFor();
      assertCondition(cadRequests.length === 1 && cadRequests[0].idempotencyKey, "CAD 提交缺少幂等键。");
      const { body } = cadRequests[0];
      assertCondition(body.content_base64 === cadFile.toString("base64") &&
        body.case.case_id === "BROWSER-CAD" && body.case.solver === "abaqus" && body.case.source.sha256 === cadSource.sha256 &&
        body.case.source.topology_digest === cadSource.topology_digest && !Object.hasOwn(body.case, "cad_partition") &&
        JSON.stringify(body.case.fixed_faces) === JSON.stringify([cadFaceIds[0]]) &&
        JSON.stringify(body.case.loaded_faces) === JSON.stringify([cadFaceIds[6]]) &&
        JSON.stringify(body.case.load_steps) === JSON.stringify([
          { step_id: "step-1", sequence: 1, load_scale: 1, duration: 1 },
          { step_id: "release", sequence: 2, load_scale: 0, duration: 0.375, increments: 5, output_interval: 2 },
        ]),
      "CAD 提交的文件、面确认或分析步与表单不一致。");
      assertCondition(!await page.evaluate((bytes) => Object.values(localStorage).some((value) => value.includes(bytes)),
        body.content_base64), "浏览器持久化了 CAD 文件内容。");
      await page.setViewportSize({ width: 1440, height: 1000 });
      await page.getByRole("button", { name: "Switch to Chinese", exact: true }).click();
      await mode.selectOption("text");
    });

    await record("cad-partition-materials-connection-and-file-reset", async () => {
      const mode = page.getByLabel("输入类型", { exact: true });
      const action = page.getByRole("button", { name: "运行仿真", exact: true });
      await mode.selectOption("cad");
      const file = page.getByLabel("CAD 文件", { exact: true });
      const selectFile = (buffer) => file.setInputFiles({
        name: "partition.brep", mimeType: "application/octet-stream", buffer,
      });
      await selectFile(partitionFiles[0]);
      const materials = page.getByRole("group", { name: "实体材料", exact: true });
      const joint = page.getByRole("checkbox", { name: "确认所列共享面采用共节点连接", exact: true });
      const exterior = page.getByRole("group", { name: "外部面", exact: true });
      const part = materials.getByLabel("编辑实体", { exact: true });
      await materials.getByText("已指定材料 0 / 2", { exact: true }).waitFor();
      assertCondition(!(await exterior.locator("code").allTextContents()).includes(partitionJoint),
        "共享面不能分配固定或受载用途。");
      const fixed = exterior.getByLabel("面 1 的用途", { exact: true });
      const loaded = exterior.getByLabel("面 2 的用途", { exact: true });
      await fixed.selectOption("fixed");
      await loaded.selectOption("loaded");
      await page.getByLabel("案例标识", { exact: true }).fill("BROWSER-BREP");
      await page.getByLabel("压力 (MPa)", { exact: true }).fill("10");
      async function setMaterial(E) {
        await materials.getByLabel("E (MPa)", { exact: true }).fill(String(E));
        await materials.getByLabel("ν", { exact: true }).fill("0");
        await materials.getByLabel("ρ (t/mm³)", { exact: true }).fill("7.85e-9");
      }
      await setMaterial(200000);
      await joint.check();
      assertCondition(!(await action.isEnabled()), "缺少分区材料时可提交作业。");
      await joint.uncheck();
      await part.selectOption("1");
      await setMaterial(80000);
      assertCondition(!(await action.isEnabled()), "未确认共享面时可提交作业。");
      await joint.check();
      const [response] = await Promise.all([
        page.waitForResponse((reply) => reply.url().endsWith("/cad/jobs") && reply.request().method() === "POST"),
        action.click(),
      ]);
      const payload = response.request().postDataJSON();
      assertCondition(response.status() === 202 && payload.content_base64 === partitionFiles[0].toString("base64") &&
        payload.case.source.sha256 === "4".repeat(64) && payload.case.source.topology_digest === "6".repeat(64) &&
        payload.case.fixed_faces.join() === partitionFixed && payload.case.loaded_faces.join() === partitionLoaded &&
        payload.case.material.E === 200000 && payload.case.cad_partition.materials["left-solid"] === null &&
        payload.case.cad_partition.materials["right-solid"].E === 80000 &&
        payload.case.cad_partition.shared_face_ids.join() === partitionJoint,
      "BREP 提交未保留源文件、外部面、分区材料和共享面确认。");
      await selectFile(partitionFiles[1]);
      await materials.getByText("已指定材料 0 / 2", { exact: true }).waitFor();
      assertCondition(await part.inputValue() === "0" && !(await joint.isChecked()) &&
        await fixed.inputValue() === "unused" && await loaded.inputValue() === "unused" && !(await action.isEnabled()),
      "更换 BREP 后未清空材料、共享面确认和外部面用途。");
      await mode.selectOption("text");
    });

    await record("webgl-unavailable-keeps-report", async () => {
      const fallback = await context.newPage();
      try {
        await fallback.addInitScript(() => {
          const original = HTMLCanvasElement.prototype.getContext;
          HTMLCanvasElement.prototype.getContext = function (type, ...args) {
            return type === "webgl2" ? null : original.call(this, type, ...args);
          };
        });
        await installApiRoutes(fallback);
        await fallback.goto(previewUrl, { waitUntil: "networkidle" });
        await fallback.getByLabel("自然语言仿真请求").fill(readyRequest);
        await fallback.getByText("可执行", { exact: true }).waitFor();
        await fallback.getByRole("button", { name: "运行仿真" }).click();
        await fallback.getByText(/无法创建 WebGL 视图/).waitFor();
        assertCondition((await fallback.locator(".markdown-body").innerText()).includes("工程报告"),
          "WebGL 不可用时仍须保留报告。");
      } finally {
        await fallback.close();
      }
    });
  } finally {
    await browser.close();
  }

  await writeFile(
    reportPath,
    JSON.stringify({
      schema: "mechagent.studio-browser-evidence.v1",
      status: "passed",
      chromium_version: chromiumVersion,
      base_url: previewUrl,
      viewport_checks: ["1440x1000", "390x844"],
      api_mode: nativeResult ? "contract-fixture-with-native-viewport-result" : "deterministic-contract-fixture",
      checks,
    }, null, 2) + "\n",
    "utf8",
  );
}

try {
  await main();
  console.log(`Studio browser quality gate passed: ${checks.length} checks.`);
} catch (error) {
  const message = error instanceof Error ? error.stack ?? error.message : String(error);
  await writeFile(
    reportPath,
    JSON.stringify({ schema: "mechagent.studio-browser-evidence.v1", status: "failed", error: message, checks }, null, 2) + "\n",
    "utf8",
  ).catch(() => undefined);
  console.error(message);
  process.exitCode = 1;
} finally {
  if (preview && !preview.killed) preview.kill();
}
