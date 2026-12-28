import { afterEach, describe, expect, it, vi } from "vitest";
import { createSource } from "./source";
import { FIXTURE_RECORD, FIXTURE_RUN, initialFixture } from "./fixture";
import { guards } from "./contracts";

describe("explicit extraction source", () => {
  it("rejects impossible calendar cutoffs instead of browser date rollover", () => {
    expect(guards.run({ ...initialFixture().runs[0], as_of: "2026-02-30T00:00:00Z" })).toBe(false);
  });
  it("binds fixture reads to generated contracts and exposes synthetic mode", async () => {
    const source = createSource({ mode: "fixture" });
    expect(source.mode).toBe("fixture");
    const { data: permissions } = await source.read("permissions", guards.permissions);
    expect(permissions.allowed_actions).toContain("edit");
    const { data: page } = await source.read(
      "proposals",
      guards.proposals,
      new URLSearchParams({ limit: "1" }),
    );
    expect(page.items).toHaveLength(1);
    expect(page.next_cursor).not.toBeNull();
    const next = await source.read(
      "proposals",
      guards.proposals,
      new URLSearchParams({ limit: "1", cursor: page.next_cursor! }),
    );
    expect(next.data.items[0]?.id).not.toBe(page.items[0]?.id);
  });
  it("binds a fixture cursor to the limit and filter that produced it", async () => {
    const source = createSource({ mode: "fixture" });
    const { data: page } = await source.read(
      "proposals",
      guards.proposals,
      new URLSearchParams({ limit: "1", state: "needs_review" }),
    );
    expect(page.next_cursor).not.toBeNull();
    // Reinterpreting an offset under a different page size would silently skip rows.
    await expect(
      source.read(
        "proposals",
        guards.proposals,
        new URLSearchParams({ limit: "2", state: "needs_review", cursor: page.next_cursor! }),
      ),
    ).rejects.toThrow();
    // Carrying a cursor across a filter change would page a different list.
    await expect(
      source.read(
        "proposals",
        guards.proposals,
        new URLSearchParams({ limit: "1", state: "accepted", cursor: page.next_cursor! }),
      ),
    ).rejects.toThrow();
  });
  it("never falls back from configured HTTP after a failure", async () => {
    const fetcher = vi.fn().mockRejectedValue(new Error("private upstream failure"));
    const source = createSource(
      {
        mode: "http",
        baseUrl: "https://api.example",
        token: "fixture-only",
        workspaceId: "00000000-0000-4000-8000-000000000001",
      },
      fetcher,
    );
    await expect(source.read("proposals", guards.proposals)).rejects.toThrow("HTTP 502");
    expect(fetcher).toHaveBeenCalledTimes(1);
  });
  it("returns an honest error for invisible fixture resources", async () => {
    const source = createSource({ mode: "fixture" });
    await expect(
      source.read("runs/00000000-0000-4000-8000-999999999999", guards.run),
    ).rejects.toThrow("HTTP 404");
  });
});

describe("read-only fixture source on a public host", () => {
  afterEach(() => vi.unstubAllEnvs());
  const send = (path: string, method: string, body?: unknown, etag?: string) =>
    createSource({ mode: "fixture" }).request(
      path,
      new Request(`http://localhost/api/extraction/${path}`, {
        method,
        headers: {
          origin: "http://localhost",
          "idempotency-key": crypto.randomUUID(),
          ...(body ? { "content-type": "application/json" } : {}),
          ...(etag ? { "if-match": etag } : {}),
        },
        ...(body ? { body: JSON.stringify(body) } : {}),
      }),
    );

  it("refuses every write and shows the next visitor the untouched fixture", async () => {
    vi.stubEnv("VERCEL", "1");
    const initial = initialFixture();
    const [proposal] = initial.proposals,
      [run] = initial.runs,
      [approved] = initial.versions;
    const { evidence } = approved!;
    const responses = await Promise.all([
      send(
        `approved/${FIXTURE_RECORD}/corrections`,
        "POST",
        { reason: "visitor text", payload: approved!.payload, evidence },
        '"1"',
      ),
      send("review", "POST", {
        action: "reject",
        extraction_ids: [proposal!.id],
        expected_versions: { [proposal!.id]: 1 },
        reason: "visitor text",
      }),
      send("runs", "POST", {
        entity_id: run!.entity_id,
        as_of: run!.as_of,
        modes: run!.modes,
        source_span_ids: [evidence[0]!.source_span_id],
      }),
      send(`runs/${FIXTURE_RUN}/rerun`, "POST", { reason: "visitor text" }),
      send(`runs/${FIXTURE_RUN}`, "DELETE", undefined, '"fixture-run-1-waiting_review"'),
    ]);
    expect(responses.map((response) => response.status)).toEqual([403, 403, 403, 403, 403]);

    const next = createSource({ mode: "fixture" });
    expect((await next.read("runs", guards.runs)).data.items).toEqual(initial.runs);
    expect((await next.read("proposals", guards.proposals)).data.items).toEqual(initial.proposals);
    expect((await next.read(`approved/${FIXTURE_RECORD}`, guards.approved)).data).toEqual(approved);
  });

  it("grants no action, says it is read-only and ends the event stream", async () => {
    vi.stubEnv("VERCEL", "1");
    const source = createSource({ mode: "fixture" });
    expect(source.readOnly).toBe(true);
    expect((await source.read("permissions", guards.permissions)).data.allowed_actions).toEqual([]);
    const stream = await send(`runs/${FIXTURE_RUN}/events`, "GET");
    expect(await stream.text()).toContain("review_waiting");
  });

  it("keeps the review workflow writable for local use", () => {
    expect(createSource({ mode: "fixture" }).readOnly).toBe(false);
  });
});
