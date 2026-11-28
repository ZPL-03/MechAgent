import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { resolve } from "node:path";
import { chromium } from "playwright";
import { browserLaunchOptions } from "./browser_options.mjs";

// 通过一次性标准输入接收本机验收凭据；异常和证据只保留脱敏信息。
const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const { baseUrl, runnerKey, otherKey, adminKey, outputDir } = JSON.parse(Buffer.concat(chunks));
const origin = new URL(baseUrl);
assert.equal(origin.hostname, "127.0.0.1");
assert.equal(origin.protocol, "http:");
const evidence = { checks: {}, screenshots: [] };
const url = (path) => `${origin.origin}/api/v1/${path}`;
const auth = (key) => ({ Authorization: `Bearer ${key}` });
const browser = await chromium.launch(browserLaunchOptions());
let updatedKey = "";
try {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 }, colorScheme: "dark" });
  const engineeringInput = page.getByLabel("自然语言仿真请求", { exact: true });
  const keyField = page.getByLabel("API key", { exact: true });
  const connect = page.getByRole("button", { name: "连接", exact: true });
  const invalidRequest = "模态分析：求第一阶固有频率";
  const localOnly = "URL 中的工程请求";
  const postRequests = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && new URL(request.url()).pathname === "/api/v1/jobs") {
      postRequests.push(request.postDataJSON());
    }
  });

  await page.goto(`${origin.origin}/?${new URLSearchParams({ request: localOnly, run: "1" })}`);
  await keyField.waitFor();
  assert.equal(await engineeringInput.count(), 0);
  assert.equal(new URL(page.url()).searchParams.has("request"), false);
  assert.equal(new URL(page.url()).searchParams.has("run"), false);
  assert.equal(await keyField.evaluate((element) => document.activeElement === element), true);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  await page.getByRole("button", { name: "切换为英文" }).click();
  await page.getByRole("heading", { name: "Connect to Studio" }).waitFor();
  await page.getByRole("button", { name: "Switch to Chinese" }).click();
  const loginScreenshot = "browser-studio-access.png";
  await page.screenshot({ path: resolve(outputDir, loginScreenshot) });
  evidence.screenshots.push(loginScreenshot);
  evidence.checks.protected_entry_and_localization = true;

  await keyField.fill("invalid-fixture-key");
  await connect.click();
  await page.getByRole("alert").filter({ hasText: "API key 无效或已失效。" }).waitFor();
  assert.equal(await keyField.inputValue(), "");
  evidence.checks.invalid_key_rejected = true;

  async function openProject(project) {
    await page.getByLabel("项目标识").selectOption(project);
    await page.getByRole("button", { name: "打开工作台" }).click();
    await engineeringInput.waitFor();
    await page.getByRole("button", { name: `切换项目：engineering / ${project}` }).waitFor();
  }
  await keyField.fill(runnerKey);
  await connect.click();
  await openProject("bracket");
  await page.setViewportSize({ width: 1440, height: 1000 });
  assert.equal(await engineeringInput.inputValue(), "");
  assert.equal(postRequests.length, 0);
  await engineeringInput.fill(invalidRequest);
  const [queued] = await Promise.all([
    page.waitForResponse((response) => response.url() === url("jobs") && response.request().method() === "POST"),
    page.getByRole("button", { name: "运行仿真" }).click(),
  ]);
  assert.equal(queued.status(), 202);
  assert.equal(await queued.request().headerValue("Authorization") === `Bearer ${runnerKey}`, true);
  const job = await queued.json();
  assert.equal(job.organization, "engineering");
  assert.equal(job.project_id, "bracket");
  assert.equal(postRequests.length, 1);
  await page.getByRole("tab", { name: "产物" }).click();
  await page.getByRole("heading", { name: "作业归档" }).waitFor();
  await page.getByText("没有可显示的结果", { exact: true }).waitFor();
  await page.getByText("作业失败", { exact: true }).waitFor();
  assert.equal(await page.locator(".svg-stage").count(), 0);
  evidence.checks.scoped_submission = true;

  const manifestEndpoint = `jobs/${job.job_id}/artifacts/manifest.json`;
  async function checkArchive() {
    const [response, item] = await Promise.all([
      page.waitForResponse((response) => response.url() === url(manifestEndpoint)),
      page.waitForEvent("download"),
      page.getByRole("button", { name: "下载作业文件：manifest.json" }).click(),
    ]);
    assert.equal(response.status(), 200);
    assert.equal(response.headers()["cache-control"], "no-store");
    const data = await readFile(await item.path());
    assert.equal(JSON.parse(data).status, "failed");
    assert.equal(createHash("sha256").update(data).digest("hex"), response.headers()["x-mechagent-artifact-sha256"]);
  }
  await checkArchive();
  evidence.checks.archive_download = true;

  await page.getByRole("button", { name: "切换项目：engineering / bracket" }).click();
  await openProject("housing");
  assert.equal(await engineeringInput.inputValue(), "");
  assert.equal(await page.getByText("作业归档", { exact: true }).count(), 0);
  const history = page.getByRole("region", { name: "服务器作业" });
  async function openHistory() {
    const [response] = await Promise.all([
      page.waitForResponse((response) => new URL(response.url()).pathname === "/api/v1/jobs" &&
        response.request().method() === "GET"),
      page.getByRole("tab", { name: "历史" }).click(),
    ]);
    assert.equal(response.status(), 200);
    return (await response.json()).jobs;
  }
  assert.equal((await openHistory()).length, 0);
  assert.equal(await history.getByText(invalidRequest, { exact: true }).count(), 0);
  async function lookup() {
    await history.getByText("按作业标识打开", { exact: true }).click();
    await history.getByLabel("作业标识", { exact: true }).fill(job.job_id);
    const [response] = await Promise.all([
      page.waitForResponse((item) => new URL(item.url()).pathname === `/api/v1/jobs/${job.job_id}`),
      history.getByRole("button", { name: "打开作业", exact: true }).click(),
    ]);
    return response.status();
  }
  assert.equal(await lookup(), 404);
  await history.getByText("当前项目中没有该作业。", { exact: true }).waitFor();
  evidence.checks.project_switch_clears_previous_workspace = true;
  assert.equal((await page.request.get(url(manifestEndpoint), { headers: auth(otherKey) })).status(), 403);
  assert.equal((await page.request.get(url("session?project_id=housing&organization=other-team"),
    { headers: auth(otherKey) })).status(), 403);
  evidence.checks.cross_scope_denied = true;

  const identityPath = url("identities/studio-browser-runner");
  assert.equal((await page.request.patch(identityPath, {
    headers: auth(adminKey), data: { organization: "engineering", roles: ["viewer"] },
  })).status(), 200);
  const rotation = await page.request.post(`${identityPath}/rotate`, { headers: auth(adminKey) });
  assert.equal(rotation.status(), 200);
  updatedKey = (await rotation.json()).api_key;
  assert.equal(Boolean(updatedKey), true);
  await history.getByRole("button", { name: "刷新" }).click();
  await page.getByRole("alert").filter({ hasText: "API key 已失效，请重新连接。" }).waitFor();
  assert.equal(await engineeringInput.count(), 0);
  evidence.checks.rotation_locks_workspace = true;

  await keyField.fill(updatedKey);
  await connect.click();
  await openProject("bracket");
  assert.equal(await page.getByRole("button", { name: "运行仿真" }).isDisabled(), true);
  const [archivedJob] = await openHistory();
  assert.equal(archivedJob.job_id, job.job_id);
  await history.getByText(invalidRequest, { exact: true }).click();
  await page.getByRole("tab", { name: "产物" }).click();
  await checkArchive();
  assert.equal(await history.getByRole("button", { name: "重试" }).count(), 0);
  evidence.checks.viewer_reopens_archive_without_write_controls = true;
  const workspaceScreenshot = "browser-studio-project.png";
  await page.screenshot({ path: resolve(outputDir, workspaceScreenshot) });
  evidence.screenshots.push(workspaceScreenshot);

  assert.equal(await page.evaluate(({ values }) => {
    const browserData = [location.href, ...Object.values(localStorage), ...Object.values(sessionStorage)];
    return browserData.some((item) => values.some((value) => item.includes(value))) ||
      localStorage.getItem("mechagent.studio.runHistory") !== null ||
      localStorage.getItem("mechagent.activeJob.v1") !== null;
  }, { values: [updatedKey, adminKey, runnerKey, invalidRequest] }), false);
  await page.getByRole("button", { name: "切换项目：engineering / bracket" }).click();
  await page.getByRole("button", { name: "断开连接" }).click();
  await keyField.waitFor();
  await keyField.fill(otherKey);
  await connect.click();
  await engineeringInput.waitFor();
  assert.equal(await engineeringInput.inputValue(), "");
  assert.equal((await openHistory()).length, 0);
  await page.reload();
  await keyField.waitFor();
  assert.equal(await engineeringInput.count(), 0);
  evidence.checks.identity_switch_and_no_persistence = true;

  assert.equal((await page.request.patch(url("identities/studio-browser-viewer"), {
    headers: auth(adminKey), data: { organization: "engineering", projects: ["bracket"] },
  })).status(), 200);
  await keyField.fill(otherKey);
  await connect.click();
  await engineeringInput.waitFor();
  assert.equal((await openHistory()).length, 0);
  assert.equal(await lookup(), 200);
  await page.getByRole("tab", { name: "产物" }).click();
  await checkArchive();
  evidence.checks.assigned_viewer_opens_project_job_by_id = true;
  process.stdout.write(JSON.stringify({ ...evidence, job_id: job.job_id }));
} catch (failure) {
  let message = failure instanceof Error ? failure.stack ?? failure.message : String(failure);
  for (const key of [runnerKey, otherKey, adminKey, updatedKey]) if (key) message = message.replaceAll(key, "***");
  process.stderr.write(message);
  process.exitCode = 1;
} finally {
  await browser.close();
}
