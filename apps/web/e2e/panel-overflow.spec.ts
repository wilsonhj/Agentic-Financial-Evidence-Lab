import { expect, test } from "@playwright/test";

import { REVENUE_DOC_ID } from "./constants";
import { LONG_DIMENSIONED_CONCEPT } from "../src/lib/fixtures/synthetic-filing";

/**
 * The reader's evidence panel is a sticky column that scrolls VERTICALLY
 * (`.evidence-panel { overflow-y: auto }`). It was never meant to scroll
 * horizontally — but per CSS overflow rules, declaring one axis `auto` while
 * the other stays `visible` promotes that other axis to `auto` too. So a
 * single unbreakable token is enough to silently turn the panel into a
 * horizontal scroller, and every block child then stretches to the widened
 * content box, slicing headings and quotes mid-word at the panel edge.
 *
 * The trigger here is the XBRL concept name (`us-gaap:RevenueFrom...`), a
 * ~59-character string with no break opportunity. `.obs-meta dd` already
 * guards the same hazard with `word-break: break-word`; the reader's fact
 * list did not.
 *
 * Asserting scrollWidth <= clientWidth fails on the layout itself, so it
 * cannot be satisfied by a stylesheet edit that does not actually reflow.
 */
test("the reader evidence panel does not overflow horizontally", async ({ page }) => {
  await page.goto(`/reader/${REVENUE_DOC_ID}`);

  const panel = page.locator(".evidence-panel");
  await expect(panel).toBeVisible();

  const { clientWidth, scrollWidth } = await panel.evaluate((el) => ({
    clientWidth: el.clientWidth,
    scrollWidth: el.scrollWidth,
  }));

  expect(scrollWidth).toBeLessThanOrEqual(clientWidth + 1);
});

test("a long XBRL concept name wraps instead of widening the panel", async ({ page }) => {
  await page.goto(`/reader/${REVENUE_DOC_ID}`);

  // The concept value is the widest unbreakable token in the panel.
  const concept = page.locator(".fact-card dd", { hasText: /^us-gaap:/ }).first();
  await expect(concept).toBeVisible();

  const panelRight = await page
    .locator(".evidence-panel")
    .evaluate((el) => el.getBoundingClientRect().left + el.clientWidth);
  const conceptRight = await concept.evaluate((el) => el.getBoundingClientRect().right);

  // Its right edge must sit inside the panel's visible content box.
  expect(conceptRight).toBeLessThanOrEqual(panelRight + 1);
});

for (const width of [390, 1440]) {
  test(`long XBRL names wrap without sideways overflow at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await page.goto(`/reader/${REVENUE_DOC_ID}`);

    const panel = page.locator(".evidence-panel");
    await expect(panel).toBeVisible();
    const heading = page
      .locator(".fact-card h3", { hasText: LONG_DIMENSIONED_CONCEPT })
      .first();
    await expect(heading).toBeVisible();

    const documentOverflow = await page.evaluate(() => ({
      clientWidth: document.documentElement.clientWidth,
      scrollWidth: document.documentElement.scrollWidth,
    }));
    expect(documentOverflow.scrollWidth).toBeLessThanOrEqual(documentOverflow.clientWidth + 1);

    const panelOverflow = await panel.evaluate((element) => ({
      clientWidth: element.clientWidth,
      scrollWidth: element.scrollWidth,
    }));
    expect(panelOverflow.scrollWidth).toBeLessThanOrEqual(panelOverflow.clientWidth + 1);

    const geometry = await heading.evaluate((element) => {
      const card = element.closest(".fact-card")!;
      const evidencePanel = element.closest(".evidence-panel")!;
      const cardBox = card.getBoundingClientRect();
      const panelBox = evidencePanel.getBoundingClientRect();
      const overflowingMetadata = [...card.querySelectorAll("dd")]
        .filter((dd) => dd.scrollWidth > dd.clientWidth + 1)
        .map((dd) => dd.textContent ?? "");
      return {
        cardRight: cardBox.right,
        panelRight: panelBox.right,
        headingClientWidth: element.clientWidth,
        headingScrollWidth: element.scrollWidth,
        overflowingMetadata,
      };
    });

    expect(geometry.cardRight).toBeLessThanOrEqual(geometry.panelRight + 1);
    expect(geometry.headingScrollWidth).toBeLessThanOrEqual(geometry.headingClientWidth + 1);
    expect(geometry.overflowingMetadata).toEqual([]);
  });
}
