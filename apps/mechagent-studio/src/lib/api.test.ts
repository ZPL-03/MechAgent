import { afterEach, describe, expect, it, vi } from "vitest";
import { createStudioApi, fetchSession } from "./api";

const scope = { organization: "engineering-team", project_id: "bracket-v2" };
const fixtureKey = "browser-fixture-key";

afterEach(() => vi.unstubAllGlobals());

describe("scoped Studio transport", () => {
  it("attaches the selected scope and bearer only to same-origin, non-cached requests", async () => {
    const fetch = vi.fn(async () => Response.json({}));
    vi.stubGlobal("fetch", fetch);
    const api = createStudioApi(scope, { apiKey: fixtureKey });
    const signal = new AbortController().signal;
    await api.inspectRequest("test input", signal);
    await api.inspectCase({ case: {}, solver: "calculix" }, signal);
    await api.inspectCAD("step", "test-cad-bytes", signal);
    await api.createJob("test input", false, "idempotent-submit");
    await api.createCaseJob({ case: {}, solver: "abaqus" }, "idempotent-case");
    await api.createCADJob({ case: {} } as Parameters<typeof api.createCADJob>[0], "idempotent-cad");
    await api.fetchJobs("cursor");
    const calls = fetch.mock.calls as unknown as Array<[string, RequestInit]>;
    for (const [path, init] of calls) {
      expect(path).toMatch(/^\/api\/v1\//);
      expect(path).not.toContain(fixtureKey);
      expect(init).toMatchObject({ cache: "no-store", mode: "same-origin", redirect: "error" });
      expect(new Headers(init.headers).get("Authorization")).toBe(`Bearer ${fixtureKey}`);
      if (typeof init.body === "string") expect(JSON.parse(init.body)).toMatchObject(scope);
    }
    expect(calls.at(-1)?.[0]).toBe("/api/v1/jobs?limit=10&organization=engineering-team&project_id=bracket-v2&cursor=cursor");
  });

  it("rejects results that arrive after leaving the workspace", async () => {
    const controller = new AbortController();
    const fetch = vi.fn(async () => {
      controller.abort();
      return Response.json({ jobs: [] });
    });
    vi.stubGlobal("fetch", fetch);
    const unauthenticated = vi.fn();
    const api = createStudioApi(scope, { apiKey: fixtureKey, signal: controller.signal, onUnauthorized: unauthenticated });
    await expect(api.fetchJobs()).rejects.toMatchObject({ name: "AbortError" });
    await expect(api.fetchJob("old-job")).rejects.toMatchObject({ name: "AbortError" });
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(unauthenticated).not.toHaveBeenCalled();
  });

  it("locks the workspace on invalid credentials and preserves a project denial", async () => {
    const onUnauthorized = vi.fn();
    const api = createStudioApi(scope, { apiKey: fixtureKey, onUnauthorized });
    const fetch = vi.fn()
      .mockResolvedValueOnce(Response.json({ code: "forbidden" }, { status: 403 }))
      .mockResolvedValueOnce(Response.json({ code: "authentication_required" }, { status: 401 }));
    vi.stubGlobal("fetch", fetch);
    await expect(api.fetchJob("other-project-job")).rejects.toMatchObject({ status: 403 });
    expect(onUnauthorized).not.toHaveBeenCalled();
    await expect(api.fetchJobs()).rejects.toMatchObject({ status: 401 });
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
  });

  it("does not use credentials for initial discovery and authorizes file fetches", async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(Response.json({}))
      .mockResolvedValueOnce(new Response("test bytes"));
    vi.stubGlobal("fetch", fetch);
    const signal = new AbortController().signal;
    await fetchSession("", signal);
    expect((fetch.mock.calls[0][1].headers as Headers).has("Authorization")).toBe(false);
    const api = createStudioApi(scope, { apiKey: fixtureKey });
    expect(await (await api.downloadArtifact("job-id", "out/a #.inp", signal)).text()).toBe("test bytes");
    expect(fetch.mock.calls[1][0]).toBe("/api/v1/jobs/job-id/artifacts/out/a%20%23.inp");
    expect((fetch.mock.calls[1][1].headers as Headers).has("Authorization")).toBe(true);
    expect(() => api.downloadArtifact("job-id", "out/../secret", signal)).toThrow();
    expect(fetch).toHaveBeenCalledTimes(2);
  });
});
