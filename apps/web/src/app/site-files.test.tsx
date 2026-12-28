import { existsSync } from "node:fs";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { metadata } from "./layout";
import NotFound from "./not-found";
import robots from "./robots";

describe("site-level files", () => {
  it("asks crawlers to stay out", () => {
    expect(robots()).toEqual({ rules: { userAgent: "*", disallow: "/" } });
    expect(metadata.robots).toEqual({ index: false, follow: false });
  });

  it("has a favicon", () => {
    expect(existsSync(new URL("./icon.svg", import.meta.url))).toBe(true);
  });

  it("gives an unknown address a page with a landmark, a heading and a way back", () => {
    const html = renderToStaticMarkup(<NotFound />);
    expect(html).toContain('<main id="main-content"');
    // The reader acceptance finds "404" as the exact text of one element.
    expect(html).toContain(">404<");
    expect(html).toContain("Page not found");
    expect(html).toContain('href="/"');
  });
});
