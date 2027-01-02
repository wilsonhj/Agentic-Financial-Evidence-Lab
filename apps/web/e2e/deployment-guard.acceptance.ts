import { spawn } from "node:child_process";
import { createServer, type Server } from "node:http";
import { test, expect } from "@playwright/test";
let upstream: Server;
let calls = 0;
test.beforeAll(async () => {
  upstream = createServer((_request, response) => {
    calls++;
    response.writeHead(500).end();
  });
  await new Promise<void>((resolve, reject) => {
    upstream.once("error", reject);
    upstream.listen(8234, "127.0.0.1", resolve);
  });
});
test.afterAll(async () => {
  await new Promise<void>((resolve, reject) =>
    upstream.close((error) => (error ? reject(error) : resolve())),
  );
});

for (const bound of [false, true]) {
  test(`reader readiness and Desk with binding present = ${bound}`, async ({
    request,
    baseURL,
  }) => {
    const port = String(Number(new URL(baseURL!).port) + (bound ? 2 : 1));
    const origin = `http://127.0.0.1:${port}`;
    const env: NodeJS.ProcessEnv = {
      ...process.env,
      VERCEL: "1",
      VERCEL_ENV: "production",
      FEL_DEPLOYMENT_MODE: "reader-smoke",
      FEL_EVIDENCE_SOURCE: "http",
      FEL_AUTH_MODE: "mock",
      FEL_READER_SMOKE_TARGET: "guard-proof",
      FEL_API_BEARER_TOKEN: "invalid",
    };
    delete env.FEL_API_BASE_URL;
    delete env.FEL_API_SERVICE_URL;
    delete env.VERCEL_URL;
    if (bound) env.FEL_API_SERVICE_URL = "https://private-api.vercel.internal";
    const child = spawn(
      process.execPath,
      ["node_modules/next/dist/bin/next", "start", "--hostname", "127.0.0.1", "--port", port],
      { env, stdio: "ignore" },
    );
    try {
      await expect(async () => {
        expect(child.exitCode).toBeNull();
        expect((await request.get(origin + "/api/health")).status()).toBe(200);
      }).toPass({ timeout: 20_000 });
      const check = await request.get(origin + "/api/reader-ready", { maxRedirects: 0 });
      expect(check.status()).toBe(bound ? 204 : 503);
      expect(check.headers()["cache-control"]).toBe("no-store");
      expect(check.headers()["x-fel-reader-ready"]).toBe(bound ? "1" : undefined);
      expect(await check.text()).toBe("");
      const response = await request.get(origin + "/desk");
      expect(response.status()).toBe(bound ? 200 : 503);
      if (!bound) {
        expect(response.headers()["cache-control"]).toBe("no-store");
        expect(await response.text()).toBe("Service unavailable");
      }
      expect(calls).toBe(0);
    } finally {
      child.kill();
    }
  });
}
test("public production HTTP refuses business pages/actions/API/SSE without any upstream call", async ({
  request,
}) => {
  for (const path of [
    "/",
    "/desk",
    "/reader",
    "/reader/id",
    "/observatory",
    "/observatory/runs/id",
    "/extractions",
    "/extraction-runs/id",
    "/approved-extractions/id",
    "/api/extraction/permissions",
    "/api/extraction/runs/id/events",
    "/observatory/",
  ]) {
    const response = await request.get(path);
    expect(response.status(), path).toBe(503);
    expect(response.headers()["cache-control"]).toBe("no-store");
    if (path.startsWith("/api/"))
      expect((await response.json()).error.code).toBe("PUBLIC_AUTH_NOT_READY");
    else expect(await response.text()).toBe("Service unavailable");
  }
  for (const headers of [{ RSC: "1" }, { "Next-Router-Prefetch": "1", RSC: "1" }])
    expect((await request.get("/observatory", { headers })).status()).toBe(503);
  expect(
    (
      await request.post("/observatory", {
        headers: { "Next-Action": "untrusted-action" },
        data: "[]",
      })
    ).status(),
  ).toBe(503);
  expect((await request.post("/api/extraction/runs", { data: {} })).status()).toBe(503);
  expect((await request.delete("/api/extraction/runs/id")).status()).toBe(503);
  expect((await request.get("/api/health")).status()).toBe(200);
  expect(calls).toBe(0);
});
