import { spawn, type ChildProcess } from "node:child_process";
import { expect, test, type Page } from "@playwright/test";

import { RUN_PATH } from "./constants";

// The suite's own server opts in to fixture writes. This one serves the same
// build as Vercel would, and must refuse them even with that opt-in present.
const run = "eeeeeeee-0000-4000-8000-000000000002";
const record = "eeeeeeee-0000-4000-8000-000000000007";
let server: ChildProcess;
let base: string;

test.describe.configure({ mode: "serial" });
test.beforeAll(async ({ baseURL }) => {
  const port = String(Number(new URL(baseURL!).port) + 1);
  base = `http://127.0.0.1:${port}`;
  server = spawn(
    process.execPath,
    ["node_modules/next/dist/bin/next", "start", "--hostname", "127.0.0.1", "--port", port],
    {
      stdio: "ignore",
      env: {
        ...process.env,
        FEL_DEPLOYMENT_MODE: "fixture",
        FEL_EVIDENCE_SOURCE: "fixture",
        FEL_API_BEARER_TOKEN: "",
        FEL_FIXTURE_WRITES: "1",
        VERCEL: "1",
      },
    },
  );
  await expect(async () => {
    expect(server.exitCode).toBeNull();
    expect((await fetch(`${base}/api/health`)).ok).toBe(true);
  }).toPass({ timeout: 20_000 });
});
test.afterAll(() => {
  server.kill();
});

const post = (page: Page, path: string, body: unknown, etag?: string) =>
  page.evaluate(
    async ([path, body, etag]) =>
      (
        await fetch(`/api/extraction/${path}`, {
          method: "POST",
          body,
          headers: {
            "content-type": "application/json",
            "idempotency-key": crypto.randomUUID(),
            ...(etag ? { "if-match": etag } : {}),
          },
        })
      ).status,
    [path, JSON.stringify(body), etag] as const,
  );

test("one visitor's writes are refused and never reach another visitor", async ({ browser }) => {
  const [first, second] = await Promise.all([browser.newContext(), browser.newContext()]);
  const a = await first.newPage();
  const b = await second.newPage();
  const marker = "text typed by visitor A";
  await b.goto(`${base}/approved-extractions/${record}`);
  const before = await b.locator("main").innerText();
  const runs = await (await second.request.get(`${base}/api/extraction/runs`)).text();

  await a.goto(`${base}/approved-extractions/${record}`);
  const current = await first.request.get(`${base}/api/extraction/approved/${record}`);
  const { payload, evidence } = await current.json();
  expect(
    await post(a, `approved/${record}/corrections`, { reason: marker, payload, evidence }, '"1"'),
  ).toBe(403);
  for (let attempt = 0; attempt < 20; attempt += 1)
    expect(await post(a, `runs/${run}/rerun`, { reason: marker })).toBe(403);

  await b.reload();
  expect(await b.locator("main").innerText()).toBe(before);
  expect(await (await second.request.get(`${base}/api/extraction/runs`)).text()).toBe(runs);
  await first.close();
  await second.close();
});

test("the event stream ends instead of holding a connection per visitor", async ({ request }) => {
  const response = await request.get(`${base}/api/extraction/runs/${run}/events`, {
    timeout: 5_000,
  });
  expect(await response.text()).toContain("review_waiting");
});

test("feedback is not reported as recorded", async ({ page }) => {
  await page.goto(base + RUN_PATH);
  await page.getByRole("button", { name: /^Send/ }).first().click();
  await expect(page.getByRole("status")).toContainText("your feedback was not saved");
});

for (const width of [390, 1440])
  test(`every section says the data is fictional and fits at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    for (const path of [
      "/",
      "/desk",
      "/extractions",
      `/extraction-runs/${run}`,
      "/observatory",
      "/no-such-page",
    ]) {
      await page.goto(base + path);
      const notice = page.getByRole("complementary", { name: "Demo notice" });
      await expect(notice, path).toContainText("are fictional");
      await expect(notice, path).toContainText("read-only");
      const box = (await notice.boundingBox())!;
      expect(box.x + box.width, path).toBeLessThanOrEqual(width);
      expect(await page.locator('a[href*="example.test"]').count(), path).toBe(0);
    }
  });

test("site files ask not to be indexed and responses do not name the framework", async ({
  request,
}) => {
  const robots = await request.get(`${base}/robots.txt`);
  expect(await robots.text()).toContain("Disallow: /");
  expect(robots.headers()["x-powered-by"]).toBeUndefined();
  const missing = await request.get(`${base}/no-such-page`);
  expect(missing.status()).toBe(404);
  expect(await missing.text()).toContain("Page not found");
});
