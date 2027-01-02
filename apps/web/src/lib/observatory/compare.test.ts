import { describe, expect, it } from "vitest";

import { compareRuns } from "./compare";
import type { RetrievalTrace } from "./query-source";
import { MOCK_TRACE } from "./fixtures/synthetic-trace";

describe("compareRuns", () => {
  it("flags only the metrics that differ between two runs", () => {
    const cheaper: RetrievalTrace = { ...MOCK_TRACE, cost_usd: "0.0100", status: "abstained" };
    const rows = compareRuns(MOCK_TRACE, cheaper);
    const byLabel = new Map(rows.map((row) => [row.label, row]));
    expect(byLabel.get("Cost (USD)")?.changed).toBe(true);
    expect(byLabel.get("Status")?.changed).toBe(true);
    expect(byLabel.get("Claims")?.changed).toBe(false);
  });

  it("reports supported and rejected counts consistent with the integrity guard", () => {
    const rows = compareRuns(MOCK_TRACE, MOCK_TRACE);
    const supported = rows.find((row) => row.label === "Supported candidates");
    // Three fixture candidates are accepted and within cutoff.
    expect(supported?.a).toBe("3");
    expect(supported?.changed).toBe(false);
  });

  it("uses the recorded API total without adding the individual stages again", () => {
    const a = { ...MOCK_TRACE, timings_ms: { planning: 5, retrieving: 40, total: 45 } };
    const b = { ...MOCK_TRACE, timings_ms: { planning: 10, retrieving: 20, total: 30 } };

    expect(compareRuns(a, b)).toContainEqual({
      label: "Total latency (ms)",
      a: "45",
      b: "30",
      changed: true,
    });
  });

  it("sums stage-only timings and reports zero for empty timings", () => {
    const a = { ...MOCK_TRACE, timings_ms: { planning: 5, retrieving: 40 } };
    const b = { ...MOCK_TRACE, timings_ms: {} };

    expect(compareRuns(a, b)).toContainEqual({
      label: "Total latency (ms)",
      a: "45",
      b: "0",
      changed: true,
    });
  });
});
