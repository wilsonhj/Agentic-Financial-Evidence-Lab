import { NextRequest } from "next/server";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { GET as extract } from "./app/api/extraction/[...path]/route";
import { GET as readiness } from "./app/api/reader-ready/route";
import { loadEvidenceRuntimeConfig } from "./lib/data/runtime-config";
import { assertDeploymentMode } from "./lib/deployment-mode";
import { loadObservatoryRuntimeConfig } from "./lib/observatory/runtime-config";
import { proxy } from "./proxy";

const id = "11111111-1111-4111-8111-111111111111";
const bearer =
  "mock." +
  Buffer.from(JSON.stringify({ org_id: id, sub: id, role: "viewer" })).toString("base64url");
const reader = {
  VERCEL: "1",
  VERCEL_ENV: "production",
  VERCEL_URL: "web.vercel.app",
  VERCEL_PROJECT_PRODUCTION_URL: "reader.vercel.app",
  VERCEL_BRANCH_URL: "branch.vercel.app",
  FEL_DEPLOYMENT_MODE: "reader-smoke",
  FEL_AUTH_MODE: "mock",
  FEL_EVIDENCE_SOURCE: "http",
  FEL_READER_SMOKE_TARGET: "unit-reader",
  FEL_API_BEARER_TOKEN: bearer,
  FEL_ENTITY_IDS: id,
  FEL_WORKSPACE_ID: id,
};

beforeEach(() => {
  for (const [key, value] of Object.entries(reader)) vi.stubEnv(key, value);
  vi.stubEnv("FEL_API_BASE_URL", undefined);
  vi.stubEnv("FEL_API_SERVICE_URL", undefined);
  vi.stubGlobal("fetch", vi.fn());
});
afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

it.each(["web.vercel.app", "reader.vercel.app", "branch.vercel.app"])(
  "checks the function on the same trusted host %s without passing the bearer",
  async (host) => {
    vi.mocked(fetch).mockResolvedValue(
      new Response(null, { status: 204, headers: { "x-fel-reader-ready": "1" } }),
    );
    const request = new NextRequest(`https://${host}/desk`, {
      headers: {
        cookie: "sample=one",
        authorization: "Bearer ignored",
        "x-forwarded-host": "example.invalid",
      },
    });
    expect((await proxy(request)).headers.get("x-middleware-next")).toBe("1");
    expect(fetch).toHaveBeenCalledTimes(1);
    const [target, options] = vi.mocked(fetch).mock.calls[0]!;
    expect(target).toBe(`https://${host}/api/reader-ready`);
    expect(options).toMatchObject({
      redirect: "manual",
      cache: "no-store",
      headers: { cookie: "sample=one" },
    });
    expect(JSON.stringify(options)).not.toContain(bearer);
    expect(JSON.stringify(options)).not.toContain("Bearer ignored");
    const baseUrl = "https://private-api.vercel.internal";
    vi.stubEnv("FEL_API_SERVICE_URL", baseUrl);
    expect(loadEvidenceRuntimeConfig()).toMatchObject({ mode: "http", baseUrl });
    expect(loadObservatoryRuntimeConfig()).toMatchObject({ mode: "http", baseUrl });
    expect((await proxy(request)).headers.get("x-middleware-next")).toBe("1");
    expect(fetch).toHaveBeenCalledTimes(1);
  },
);

it.each(["https://other.vercel.app", "http://web.vercel.app", "https://web.vercel.app:8443"])(
  "never forwards cookies to %s",
  async (origin) => {
    const response = await proxy(new NextRequest(origin + "/desk"));
    expect(response.status).toBe(503);
    expect(fetch).not.toHaveBeenCalled();
  },
);

it.each([204, 302, 500, 503, 0])(
  "fails closed on an unconfirmed readiness response %i",
  async (status) => {
    if (status) vi.mocked(fetch).mockResolvedValue(new Response(null, { status }));
    else vi.mocked(fetch).mockRejectedValue(new Error("unavailable"));
    const response = await proxy(new NextRequest("https://web.vercel.app/desk"));
    expect(response.status).toBe(503);
    expect(response.headers.get("cache-control")).toBe("no-store");
    expect(await response.text()).toBe("Service unavailable");
  },
);

it("still refuses absent bindings in server loaders and direct extraction handlers", async () => {
  expect(readiness().status).toBe(503);
  for (const check of [
    assertDeploymentMode,
    loadEvidenceRuntimeConfig,
    loadObservatoryRuntimeConfig,
  ])
    expect(() => check()).toThrow("PUBLIC_AUTH_NOT_READY");
  const response = await extract(new Request("https://web.test/api/extraction/permissions"), {
    params: Promise.resolve({ path: ["permissions"] }),
  });
  expect(response.status).toBe(503);
  expect((await response.json()).error.code).toBe("PUBLIC_AUTH_NOT_READY");
  expect(fetch).not.toHaveBeenCalled();
});

it("returns only an uncached readiness signal from a correctly bound web function", async () => {
  vi.stubEnv("FEL_API_SERVICE_URL", "https://private-api.vercel.internal");
  const response = readiness();
  expect(response.status).toBe(204);
  expect(response.headers.get("x-fel-reader-ready")).toBe("1");
  expect(response.headers.get("cache-control")).toBe("no-store");
  expect(await response.text()).toBe("");
  expect(fetch).not.toHaveBeenCalled();
});

it.each([
  ["VERCEL", undefined],
  ["FEL_DEPLOYMENT_MODE", undefined],
  ["FEL_DEPLOYMENT_MODE", "public"],
  ["FEL_DEPLOYMENT_MODE", "synthetic-http"],
  ["FEL_AUTH_MODE", "supabase"],
  ["FEL_EVIDENCE_SOURCE", "fixture"],
  ["FEL_READER_SMOKE_TARGET", " bad"],
  ["FEL_API_BEARER_TOKEN", "mock.malformed"],
  ["FEL_API_BEARER_TOKEN", undefined],
  ["FEL_API_BASE_URL", "file:///invalid"],
  ["FEL_API_SERVICE_URL", "https://api.test/?invalid=1"],
  ["FEL_API_SERVICE_URL", "  "],
] as const)("refuses invalid %s at the request boundary", async (key, value) => {
  vi.stubEnv(key, value);
  const response = await proxy(
    new NextRequest("https://web.vercel.app/api/extraction/permissions"),
  );
  expect(response.status).toBe(503);
  expect(response.headers.get("cache-control")).toBe("no-store");
  expect(fetch).not.toHaveBeenCalled();
});
