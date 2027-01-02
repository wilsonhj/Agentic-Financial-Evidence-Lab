import { NextRequest } from "next/server";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { GET as extract } from "./app/api/extraction/[...path]/route";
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

it("admits a verified Vercel reader in Proxy and resolves the binding only in the web function", () => {
  const request = new NextRequest("https://web.test/");
  expect(proxy(request).headers.get("x-middleware-next")).toBe("1");
  const baseUrl = "https://private-api.vercel.internal";
  vi.stubEnv("FEL_API_SERVICE_URL", baseUrl);
  expect(loadEvidenceRuntimeConfig()).toMatchObject({ mode: "http", baseUrl });
  expect(loadObservatoryRuntimeConfig()).toMatchObject({ mode: "http", baseUrl });
  expect(fetch).not.toHaveBeenCalled();
});

it("still refuses absent bindings in server loaders and direct extraction handlers", async () => {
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
] as const)("refuses invalid %s at the request boundary", (key, value) => {
  vi.stubEnv(key, value);
  const response = proxy(new NextRequest("https://web.test/api/extraction/permissions"));
  expect(response.status).toBe(503);
  expect(response.headers.get("cache-control")).toBe("no-store");
  expect(fetch).not.toHaveBeenCalled();
});
