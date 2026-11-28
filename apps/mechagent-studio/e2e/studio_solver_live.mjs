import assert from "node:assert/strict";
import { resolve } from "node:path";
import { chromium } from "playwright";
import { browserLaunchOptions } from "./browser_options.mjs";

// 由 HTTP 验收进程提供一次性配置；密钥只在标准输入和回环请求中使用。
const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const { baseUrl, apiKey, source, outputDir, submission, restoredJobId, structured } = JSON.parse(Buffer.concat(chunks));
const origin = new URL(baseUrl);
assert.equal(origin.hostname, "127.0.0.1");
assert.equal(origin.protocol, "http:");

const browser = await chromium.launch(browserLaunchOptions());
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 }, colorScheme: "dark" });
  await page.goto(origin.origin);
  await page.getByLabel("API key", { exact: true }).fill(apiKey);
  await page.getByRole("button", { name: "连接", exact: true }).click();
  if (structured) {
    const checked = {};
    for (const [backend, record] of Object.entries(structured)) {
      const job = await openArchivedJob(page, record.job_id);
      checked[backend] = await verifyStructuredResult(page, backend, job, record);
    }
    process.stdout.write(JSON.stringify(checked));
  } else if (restoredJobId) {
    await openArchivedJob(page, restoredJobId);
    const steps = submission.load_steps ?? [{ step_id: "step-1", sequence: 1, load_scale: 1, duration: 1 }];
    const checked = [];
    let elapsed = 0;
    for (const step of steps) {
      elapsed += step.duration;
      checked.push(await verifyNativeFields(page, origin.origin, restoredJobId, step, elapsed));
    }
    if (submission.solver === "abaqus") {
      const picker = page.getByLabel("分析帧", { exact: true });
      const end = await picker.inputValue();
      const first = steps[0];
      await picker.selectOption({ label: `分析步 1：${first.step_id} · 初始帧 · t=0` });
      const checks = page.locator(".verification-list");
      await checks.getByText("初始帧", { exact: true }).waitFor();
      assert.equal(await checks.getByText("参考解", { exact: true }).count(), 0);
      assert.equal(await checks.getByText("反力平衡", { exact: true }).count(), 0);
      await picker.selectOption(end);
      await checks.getByText("反力平衡", { exact: true }).waitFor();
    }
    const image = `browser-cad-${submission.solver}-integration-points.png`;
    await page.locator(".native-point-panel").screenshot({ path: resolve(outputDir, image) });
    process.stdout.write(JSON.stringify({ job_id: restoredJobId, native_fields: checked, screenshot: image }));
  } else {
    await submit(page);
  }
} finally {
  await browser.close();
}

async function openArchivedJob(page, jobId) {
  await page.getByRole("tab", { name: "历史", exact: true }).click();
  const lookup = page.locator(".job-lookup");
  if (!(await lookup.evaluate((element) => element.open))) {
    await lookup.locator("summary").click();
  }
  await lookup.getByLabel("作业标识", { exact: true }).fill(jobId);
  const [response] = await Promise.all([
    page.waitForResponse((item) => new URL(item.url()).pathname === `/api/v1/jobs/${jobId}`),
    lookup.getByRole("button", { name: "打开作业", exact: true }).click(),
  ]);
  assert.equal(response.status(), 200);
  const job = await response.json();
  assert.equal(job.job_id, jobId);
  assert.equal(job.status, "succeeded");
  return job;
}

async function verifyStructuredResult(page, backend, job, record) {
  const archive = job.result.visualizations[0].archive;
  const picker = page.getByLabel("分析帧", { exact: true });
  const viewport = page.locator(".three-viewport");
  const canvas = viewport.locator("canvas.three-canvas");
  const legend = viewport.getByRole("group", { name: "场量图例" });
  const checks = page.locator(".verification-list");
  const metric = page.locator(".metric-card").filter({ hasText: "端面轴向位移" });
  const images = [];
  const solverName = backend === "abaqus" ? "Abaqus/Standard" : "CalculiX";
  const stages = page.getByRole("list", { name: "求解流程阶段", exact: true });
  await stages.locator("li").filter({ hasText: "求解执行" }).getByText(solverName).waitFor();
  assert.equal(archive.frames.length, record.frames);
  await canvas.waitFor();
  for (const observation of record.solutions) {
    const frame = archive.frames.find(({ role, step_name }) => role === "solution" && step_name === observation.step);
    assert.ok(frame?.artifact, `缺少 ${observation.step} 的位移帧`);
    assert.equal(frame.total_time, observation.time);
    const value = String(frame.id);
    if (await picker.inputValue() !== value) {
      const [response] = await Promise.all([
        page.waitForResponse((item) => new URL(item.url()).pathname === `/api/v1/jobs/${job.job_id}/artifacts/${frame.artifact}`),
        picker.selectOption(value),
      ]);
      assert.equal(response.status(), 200);
    }
    const { element_type, node_count, element_count } = record.mesh;
    await viewport.getByText(`${element_type} · 求解网格 · ${node_count} 节点 / ${element_count} 单元`, { exact: true }).waitFor();
    await legend.getByText("U 位移模量 (mm)", { exact: true }).waitFor();
    await metric.getByText(`${formatDisplacement(observation.axial_mm)} mm`, { exact: true }).waitFor();
    await checks.getByText(observation.step, { exact: true }).waitFor();
    assert.equal(await verificationValue(checks, "参考解").innerText(), "通过");
    assert.equal(await verificationValue(checks, "反力平衡").innerText(), "通过");
  }
  // 在同一作业和分析帧切换视图，核对真实六面体网格与位移绘制。
  const result = await canvas.evaluate((element) => element.toDataURL());
  const screenshot = `browser-${backend}-structured-result.png`;
  await page.screenshot({ path: resolve(outputDir, screenshot), fullPage: true });
  images.push(screenshot);
  await page.getByRole("tab", { name: "网格", exact: true }).click();
  await viewport.getByText("网格拓扑 · solid", { exact: true }).waitFor();
  const mesh = await canvas.evaluate((element) => element.toDataURL());
  assert.notEqual(mesh, result);
  const meshScreenshot = `browser-${backend}-structured-mesh.png`;
  await viewport.screenshot({ path: resolve(outputDir, meshScreenshot) });
  images.push(meshScreenshot);
  await page.getByRole("tab", { name: "结果", exact: true }).click();
  return { job_id: job.job_id, solution_frames: record.solutions.map(({ step }) => step), screenshots: images };
}

function verificationValue(checks, label) {
  return checks.locator("div").filter({ has: checks.page().getByText(label, { exact: true }) }).locator("dd");
}

function formatDisplacement(value) {
  return value !== 0 && value < 0.0001
    ? value.toExponential(3)
    : new Intl.NumberFormat(undefined, { maximumSignificantDigits: 6 }).format(value);
}

async function submit(page) {
  await page.getByLabel("输入类型", { exact: true }).selectOption("cad");
  const run = page.getByRole("button", { name: "运行仿真", exact: true });
  assert.equal(await run.isEnabled(), false);
  const [inspection] = await Promise.all([
    page.waitForResponse((response) => response.url().endsWith("/cad/inspect") &&
      response.request().method() === "POST"),
    page.getByLabel("CAD 文件", { exact: true }).setInputFiles(source),
  ]);
  assert.equal(inspection.status(), 200);
  const preview = await inspection.json();
  assert.deepEqual(preview.source, submission.source);
  assert.equal(preview.surface.schema_version, 1);
  const allFaces = new Set(preview.geometry.parts.flatMap((part) => part.face_ids));
  assert.deepEqual(Object.keys(preview.surface.faces).sort(), [...allFaces].sort());
  const partition = submission.cad_partition;
  const checks = ["keyboard_locate", "end_face_pick", "confirmed_role_binding"];
  await page.getByRole("heading", { name: "CAD 曲面预览" }).waitFor();
  const cadView = page.getByRole("region", { name: "CAD 曲面预览" });
  const canvas = cadView.locator("canvas.three-canvas");
  await canvas.waitFor();
  const exterior = page.getByRole("group", { name: "外部面", exact: true });
  const rows = exterior.locator(".cad-faces li");
  const row = (id) => rows.filter({ has: page.locator("code", { hasText: id }) });
  const located = rows.filter({ has: page.getByRole("button", { pressed: true, name: /定位面/ }) });
  assert.equal(submission.fixed_faces.length, 1);
  assert.equal(submission.loaded_faces.length, 1);
  const fixed = row(submission.fixed_faces[0]);
  const loaded = row(submission.loaded_faces[0]);
  while (!(await fixed.count())) {
    const next = exterior.getByRole("button", { name: "下一页", exact: true });
    assert.ok(await next.isEnabled(), "外部面清单缺少固定端面");
    await next.click();
  }
  const locate = fixed.getByRole("button", { name: /定位面/ });
  await locate.focus();
  await page.keyboard.press("Enter");
  await fixed.locator('button[aria-pressed="true"]').waitFor();
  assert.equal(await fixed.getByRole("combobox").inputValue(), "unused");
  await fixed.getByRole("combobox").selectOption("fixed");
  await cadView.getByRole("button", { name: "RIGHT", exact: true }).click();
  const rect = await canvas.boundingBox();
  assert.ok(rect);
  const dx = Math.round(Math.min(rect.width, rect.height) * 0.20);
  const center = { x: Math.round(rect.width / 2), y: Math.round(rect.height / 2) };
  if (partition) {
    await canvas.click({ position: center });
  } else {
    // 端视图中心是贯穿孔；偏移约五分之一视口高度命中 x_max 环面。
    await canvas.click({ position: center });
    assert.equal(await located.locator("code").innerText(), submission.fixed_faces[0]);
    await canvas.click({ position: { x: center.x, y: center.y + dx } });
    checks.push("bore_clear");
  }
  await loaded.locator('button[aria-pressed="true"]').waitFor();
  assert.equal(await loaded.getByRole("combobox").inputValue(), "unused");
  await loaded.getByRole("combobox").selectOption("loaded");
  await cadView.getByRole("button", { name: "ISO", exact: true }).click();
  assert.equal(await loaded.locator('button[aria-pressed="true"]').count(), 1);
  await page.getByRole("combobox", { name: "求解器", exact: true }).selectOption(submission.solver);
  await page.getByRole("combobox", { name: "单元类型", exact: true }).selectOption(submission.element_type);
  await page.getByRole("combobox", { name: "载荷类型", exact: true }).selectOption(submission.load.type);
  for (const [label, value] of [
    ["案例标识", submission.case_id], ["网格尺寸 (mm)", submission.seed_size],
    ["压力 (MPa)", submission.load.magnitude],
  ]) await page.getByLabel(label, { exact: true }).fill(String(value));
  if (partition) {
    checks.push(...await bindPartition(page, preview, run));
  } else {
    await fillMaterial(page, submission.material);
  }
  const inputImage = "browser-cad-input.png";
  const resultImage = "browser-cad-result.png";
  if (submission.load_steps?.length) {
    const sequence = page.getByRole("group", { name: "载荷序列", exact: true });
    const add = sequence.getByRole("button", { name: "添加分析步", exact: true });
    for (const step of submission.load_steps) {
      await add.focus();
      await page.keyboard.press("Enter");
      const row = sequence.getByRole("group", { name: `分析步 ${step.sequence}`, exact: true });
      await row.getByLabel("步名称", { exact: true }).fill(step.step_id);
      await row.getByLabel("载荷比例", { exact: true }).fill(String(step.load_scale));
      await row.getByLabel("步时长", { exact: true }).fill(String(step.duration));
    }
    await page.getByRole("button", { name: "切换为英文", exact: true }).click();
    const localized = page.getByRole("group", { name: "Load sequence", exact: true });
    await localized.getByLabel("Step duration", { exact: true }).last().waitFor();
    await page.setViewportSize({ width: 390, height: 844 });
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
    await page.setViewportSize({ width: 1440, height: 1000 });
    await page.getByRole("button", { name: "Switch to Chinese", exact: true }).click();
    await sequence.screenshot({ path: resolve(outputDir, "browser-cad-load-sequence.png") });
    checks.push("ordered_load_steps", "localized_load_steps", "load_steps_narrow_layout");
  }
  await page.getByLabel("CAD 文件", { exact: true }).scrollIntoViewIfNeeded();
  await page.screenshot({ path: resolve(outputDir, inputImage) });
  const [queued] = await Promise.all([
    page.waitForResponse((response) => response.url() === `${origin.origin}/api/v1/cad/jobs` &&
      response.request().method() === "POST"),
    run.click(),
  ]);
  assert.equal(queued.status(), 202);
  const submitted = queued.request().postDataJSON().case;
  assert.deepEqual(submitted.fixed_faces, submission.fixed_faces);
  assert.deepEqual(submitted.loaded_faces, submission.loaded_faces);
  assert.deepEqual(submitted.source, submission.source);
  assert.deepEqual(submitted.material, materialValues(submission.material));
  assert.deepEqual(submitted.load_steps, submission.load_steps?.map(({ step_id, sequence, load_scale, duration }) => (
    { step_id, sequence, load_scale, duration }
  )));
  if (partition) {
    assert.deepEqual(submitted.cad_partition, {
      shared_face_ids: partition.shared_face_ids,
      materials: Object.fromEntries(Object.entries(partition.materials).map(
        ([id, material]) => [id, material === null ? null : materialValues(material)],
      )),
    });
  } else assert.equal(submitted.cad_partition, undefined);
  const job = await queued.json();
  assert.equal(job.input_kind, "cad");
  const objectRoot = `${origin.origin}/api/v1/jobs/${job.job_id}/artifacts/results/`;
  const mesh = page.waitForResponse((response) => response.url().startsWith(objectRoot) &&
    response.url().endsWith("/mesh.json"), { timeout: 240_000 });
  const frame = page.waitForResponse((response) => response.url().startsWith(objectRoot) &&
    response.url().includes("/frames/"), { timeout: 240_000 });
  for (const response of await Promise.all([mesh, frame])) assert.equal(response.status(), 200);
  const viewport = page.locator(".three-viewport");
  await viewport.locator(".three-overlay").getByText(/C3D10 ·/).waitFor();
  await viewport.getByRole("group", { name: "场量图例" }).waitFor();
  await viewport.locator("canvas.three-canvas").waitFor();
  await page.screenshot({ path: resolve(outputDir, resultImage) });
  process.stdout.write(JSON.stringify({
    job_id: job.job_id,
    idempotency_key: await queued.request().headerValue("idempotency-key"),
    surface: {
      faces: Object.keys(preview.surface.faces).length,
      vertices: preview.surface.vertices.length,
      triangles: Object.values(preview.surface.faces).reduce((count, patch) => count + patch.length, 0),
      checks,
    },
    screenshots: [inputImage, resultImage, ...(submission.load_steps ? ["browser-cad-load-sequence.png"] : [])],
  }));
}

function materialValues({ E, nu, rho }) {
  return { E, nu, rho };
}

async function fillMaterial(scope, material) {
  for (const [label, value] of [["E (MPa)", material.E], ["ν", material.nu], ["ρ (t/mm³)", material.rho]]) {
    await scope.getByLabel(label, { exact: true }).fill(String(value));
  }
}

async function bindPartition(page, preview, run) {
  const partition = submission.cad_partition;
  const editor = page.getByRole("group", { name: "实体材料", exact: true });
  const selector = editor.getByLabel("编辑实体", { exact: true });
  const joins = page.getByRole("group", { name: "共节点连接", exact: true });
  assert.deepEqual(await joins.locator("code").allTextContents(), partition.shared_face_ids);
  const confirm = joins.getByRole("checkbox", { name: "确认所列共享面采用共节点连接", exact: true });
  assert.equal(await confirm.isChecked(), false);
  assert.equal(await run.isEnabled(), false);
  await fillMaterial(editor, submission.material);
  assert.equal(await run.isEnabled(), false);
  for (const [index, part] of preview.geometry.parts.entries()) {
    if (!index) continue;
    await selector.selectOption(String(index));
    const material = partition.materials[part.part_id];
    const source = editor.getByLabel("材料来源", { exact: true });
    await source.selectOption("base");
    assert.equal(await editor.getByLabel("E (MPa)", { exact: true }).count(), 0);
    if (material) {
      await source.selectOption("own");
      await fillMaterial(editor, material);
    }
  }
  await editor.getByText(`已指定材料 ${preview.geometry.solid_count} / ${preview.geometry.solid_count}`, { exact: true }).waitFor();
  assert.equal(await run.isEnabled(), false);
  await confirm.focus();
  await page.keyboard.press("Space");
  assert.equal(await confirm.isChecked(), true);
  assert.equal(await run.isEnabled(), true);

  await page.getByRole("button", { name: "切换为英文", exact: true }).click();
  await page.getByRole("group", { name: "Solid materials", exact: true }).waitFor();
  assert.equal(await page.getByRole("checkbox", { name: "Confirm shared nodes at the listed interfaces" }).isChecked(), true);
  const theme = page.getByRole("button", { name: /Theme:/ });
  await theme.click();
  await theme.click();
  assert.equal(await page.locator("html").getAttribute("data-theme-preference"), "light");
  await page.setViewportSize({ width: 390, height: 844 });
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
  await page.setViewportSize({ width: 1440, height: 1000 });
  await theme.click();
  await page.getByRole("button", { name: "Switch to Chinese", exact: true }).click();
  return ["per_solid_materials", "confirmed_shared_faces", "localized_partition_form", "partition_form_narrow_layout"];
}

async function verifyNativeFields(page, baseUrl, jobId, step, time) {
  const details = page.locator(".native-point-panel");
  const frame = page.getByLabel("分析帧", { exact: true });
  const label = `分析步 ${step.sequence}：${step.step_id} · 增量 1 · t=${time}`;
  await details.waitFor();
  if (await details.evaluate((item) => item.open)) await details.locator("summary").click();
  await frame.selectOption({ label });
  const [response] = await Promise.all([
    page.waitForResponse((item) => item.url() === `${baseUrl}/api/v1/jobs/${jobId}/artifacts/results/0/fields.json`),
    details.locator("summary").click(),
  ]);
  assert.equal(response.status(), 206);
  const native = await response.json();
  assert.equal(native.frame_role, "solution");
  assert.equal(native.frame_index, 1);
  assert.equal(native.total_time, time);
  const checks = page.locator(".verification-list");
  assert.equal(await verificationValue(checks, "分析步").innerText(), step.step_id);
  assert.equal(await verificationValue(checks, "参考解").innerText(), "未验证");
  assert.equal(await verificationValue(checks, "反力平衡").innerText(), "通过");
  const peak = Math.max(...Object.values(native.displacement.values).map((value) => Math.hypot(...value)));
  const metric = page.locator(".metric-card").filter({ hasText: "最大位移" }).locator("strong");
  assert.equal(await metric.innerText(), `${formatDisplacement(peak)} mm`);
  if (submission.solver === "abaqus") assert.equal(native.step_name, step.step_id);
  else assert.equal(native.step_index, step.sequence);
  const table = details.getByRole("table");
  const stressKey = submission.solver === "abaqus" ? "stress" : "stress_ip";
  const strainKey = submission.solver === "abaqus" ? "strain" : "strain_ip";
  await details.getByLabel("场量", { exact: true }).selectOption(stressKey);
  const stress = native[stressKey];
  assert.equal(stress.location, "integration_point");
  const sample = Object.keys(stress.values)[0];
  await details.getByRole("searchbox").fill(sample);
  const row = table.getByRole("row").filter({ has: page.getByRole("rowheader", { name: sample, exact: true }) });
  await row.waitFor();
  const precision = details.getByLabel("显示完整精度", { exact: true });
  await precision.check();
  assert.deepEqual(await row.locator("td").allTextContents(), [
    native.coordinates_ip.values[sample].join(", "), ...stress.values[sample].map(String),
  ]);
  assert.ok(Math.abs(stress.values[sample][0] + submission.load.magnitude * step.load_scale) < 0.002);
  await details.getByText(`求解器字段：${stress.source}`, { exact: true }).waitFor();
  await details.getByLabel("场量", { exact: true }).selectOption(strainKey);
  await details.getByText(submission.solver === "abaqus" ? "剪切分量：工程剪切应变" : "剪切分量：张量剪切应变", { exact: true }).waitFor();
  await details.getByLabel("场量", { exact: true }).selectOption(stressKey);
  await details.getByRole("searchbox").fill(sample);
  await row.waitFor();
  return {
    step_id: step.step_id, total_time: time, reference_check: "unverified", reaction_balance: "passed",
    predicted_mm: peak, field: stressKey, source: stress.source,
    samples: Object.keys(stress.values).length, sample,
  };
}
