import { spawn, type ChildProcess } from "node:child_process";
import { expect, test, type Page } from "@playwright/test";

import { REVENUE_DOC_ID, REVENUE_SPAN_ID, RUN_PATH } from "./constants";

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
      await expect(notice, path).toContainText("fictional companies and figures");
      await expect(notice, path).toContainText("Read-only");
      const box = (await notice.boundingBox())!;
      expect(box.x + box.width, path).toBeLessThanOrEqual(width);
      expect(await page.locator('a[href*="example.test"]').count(), path).toBe(0);
    }
  });

for (const { width, height } of [
  { width: 390, height: 844 },
  { width: 1440, height: 900 },
])
  test(`the notice stays in view, clear of the citation, after a deep link at ${width} px`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height });
    // Without smooth scrolling every position below is final when measured.
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto(`${base}/reader/${REVENUE_DOC_ID}?span=${REVENUE_SPAN_ID}`);
    await expect.poll(() => page.evaluate(() => window.scrollY)).toBeGreaterThan(100);
    const notice = page.getByRole("complementary", { name: "Demo notice" });
    await expect(notice).toBeInViewport({ ratio: 1 });
    const bar = (await notice.boundingBox())!;
    expect(bar.y).toBeGreaterThanOrEqual(0);
    expect(bar.height).toBeLessThanOrEqual(44);
    const bottom = bar.y + bar.height;

    const cited = page.locator('.span-cite[data-pressed="true"] .span-text');
    await expect(cited).toBeInViewport();
    expect((await cited.boundingBox())!.y).toBeGreaterThanOrEqual(bottom);
    // The section heading is what the deep link scrolls to.
    const heading = page.locator(".document-pane section", { has: cited }).locator("h2,h3,h4");
    expect((await heading.first().boundingBox())!.y).toBeGreaterThanOrEqual(bottom);
    if (width === 1440)
      for (const panel of [page.locator(".outline-nav"), page.locator(".evidence-panel")])
        expect((await panel.boundingBox())!.y).toBeGreaterThanOrEqual(bottom);

    // Tabbing backwards scrolls up: focus must not land underneath the notice.
    await page.locator('button.span-mark[aria-pressed="true"]').focus();
    let checked = 0;
    for (;;) {
      await page.keyboard.press("Shift+Tab");
      const focused = await page.evaluate(() => {
        const element = document.activeElement!;
        if (element === document.body || element.closest(".site-header")) return null;
        const { top } = element.getBoundingClientRect();
        return { top, name: `${element.tagName} ${element.textContent?.slice(0, 40)}` };
      });
      if (!focused) break;
      expect(focused.top, focused.name).toBeGreaterThanOrEqual(bottom);
      checked += 1;
    }
    expect(checked).toBeGreaterThan(3);
  });

test("the notice does not cover the run page's section nav while scrolling", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.goto(`${base}${RUN_PATH}`);
  const nav = page.locator(".obs-section-nav");
  const start = (await nav.boundingBox())!.y;
  await page.evaluate((y) => window.scrollTo(0, y + 200), start);
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBeGreaterThan(start);
  const bar = (await page.getByRole("complementary", { name: "Demo notice" }).boundingBox())!;
  expect((await nav.boundingBox())!.y).toBeGreaterThanOrEqual(bar.y + bar.height);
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

test("an unknown filing shows a visible 404", async ({ page }) => {
  await page.goto(`${base}/reader/00000000-0000-4000-8000-000000000000`);
  await expect(page.getByText("404", { exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "404 Page not found" })).toBeVisible();
});
