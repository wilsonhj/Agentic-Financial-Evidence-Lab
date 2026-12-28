import { describe, expect, it } from "vitest";

import type { FinancialFactRecord, NormalizedFinancialFact } from "./contracts";
import {
  conflictKind,
  duplicateGroupIndex,
  factIdentityKey,
  formatScaledValue,
  groupDuplicateFacts,
  isRestatementGroup,
  scaledDecimal,
} from "./facts";

const ENTITY = "11111111-1111-4111-8111-111111111111";
const SPAN = "cccccccc-0000-4000-8000-00000000ffff";

function fact(overrides: Partial<NormalizedFinancialFact> = {}): NormalizedFinancialFact {
  return {
    entity_id: ENTITY,
    concept: "us-gaap:Revenues",
    value: "100",
    unit: "USD",
    scale: 0,
    period: { type: "duration", start: "2026-01-01", end: "2026-03-31" },
    dimensions: {},
    source_span_id: SPAN,
    reported_or_derived: "reported",
    ...overrides,
  };
}

function record(id: string, overrides: Partial<NormalizedFinancialFact> = {}): FinancialFactRecord {
  return {
    id,
    document_version_id: "aaaaaaaa-0000-4000-8000-000000001001",
    fact: fact(overrides),
  };
}

describe("scaledDecimal", () => {
  it("applies positive powers of ten without floats", () => {
    expect(scaledDecimal("1250", 6)).toBe("1250000000");
    expect(scaledDecimal("86.4", 6)).toBe("86400000");
    expect(scaledDecimal("1250000000", 0)).toBe("1250000000");
  });

  it("applies negative scales", () => {
    expect(scaledDecimal("52", -2)).toBe("0.52");
    expect(scaledDecimal("1234", -1)).toBe("123.4");
  });

  it("canonicalizes zeros and signs", () => {
    expect(scaledDecimal("0.520", 0)).toBe("0.52");
    expect(scaledDecimal("-86.4", 6)).toBe("-86400000");
    expect(scaledDecimal("0", 6)).toBe("0");
    expect(scaledDecimal("-0", 3)).toBe("0");
  });

  it("stays exact beyond float precision", () => {
    expect(scaledDecimal("9007199254740993", 2)).toBe("900719925474099300");
  });

  it("rejects non-decimal strings", () => {
    expect(() => scaledDecimal("1e9", 0)).toThrow(/decimal/i);
    expect(() => scaledDecimal("", 0)).toThrow(/decimal/i);
  });
});

describe("formatScaledValue", () => {
  it("groups digits for display", () => {
    expect(formatScaledValue(fact({ value: "1250", scale: 6 }))).toBe("1,250,000,000");
    expect(formatScaledValue(fact({ value: "-86.45", scale: 3 }))).toBe("-86,450");
    expect(formatScaledValue(fact({ value: "0.52", scale: 0 }))).toBe("0.52");
  });
});

describe("factIdentityKey", () => {
  it("ignores value and scale but keys on dimensions and period", () => {
    expect(factIdentityKey(fact({ value: "1250", scale: 6 }))).toBe(
      factIdentityKey(fact({ value: "1243000000", scale: 0 })),
    );
    expect(factIdentityKey(fact({ dimensions: { segment: "Instruments" } }))).not.toBe(
      factIdentityKey(fact()),
    );
    expect(factIdentityKey(fact({ period: { type: "instant", instant: "2026-03-31" } }))).not.toBe(
      factIdentityKey(fact()),
    );
  });

  it("keeps separators inside a free-text dimension value from merging facts", () => {
    expect(factIdentityKey(fact({ dimensions: { "a:X": "A&b:Y=B" } }))).not.toBe(
      factIdentityKey(fact({ dimensions: { "a:X": "A", "b:Y": "B" } })),
    );
  });

  it("treats dimension ordering as irrelevant", () => {
    expect(factIdentityKey(fact({ dimensions: { a: "1", b: "2" } }))).toBe(
      factIdentityKey(fact({ dimensions: { b: "2", a: "1" } })),
    );
  });
});

describe("groupDuplicateFacts", () => {
  it("flags duplicates whose canonical values disagree", () => {
    const groups = groupDuplicateFacts([
      record("f1", { value: "1250", scale: 6 }),
      record("f2", { value: "1243000000", scale: 0 }),
    ]);
    expect(groups).toHaveLength(1);
    expect(groups[0]!.status).toBe("conflicting");
    expect(groups[0]!.canonicalValues.sort()).toEqual(["1243000000", "1250000000"]);
  });

  it("treats scale-only representation differences as consistent", () => {
    const groups = groupDuplicateFacts([
      record("f1", { value: "1250", scale: 6 }),
      record("f2", { value: "1250000000", scale: 0 }),
    ]);
    expect(groups).toHaveLength(1);
    expect(groups[0]!.status).toBe("consistent");
    expect(groups[0]!.canonicalValues).toEqual(["1250000000"]);
  });

  // CRM 10-K for fiscal 2025: the prose says $2.1 billion, the table 2,143 million.
  const precise = record("precise", { value: "2143000000" });
  const rounded = { ...record("rounded", { value: "2100000000" }), duplicate_of: "precise" };

  it("compares a linked rounded duplicate by its canonical fact's value", () => {
    const [group] = groupDuplicateFacts([rounded, precise]);
    expect(group!.status).toBe("consistent");
    expect(group!.canonicalValues).toEqual(["2143000000"]);
    // Both reported values stay available for display.
    expect(group!.records.map((r) => r.fact.value)).toEqual(["2100000000", "2143000000"]);
  });

  it("still flags a rounded value that no duplicate link explains", () => {
    const unlinked = record("unlinked", { value: "2100000000" });
    expect(groupDuplicateFacts([precise, unlinked])[0]!.status).toBe("conflicting");
  });

  it("ignores a duplicate link that leaves the group or the document version", () => {
    const dangling = { ...rounded, duplicate_of: "somewhere-else" };
    expect(groupDuplicateFacts([precise, dangling])[0]!.status).toBe("conflicting");
    const otherVersion = {
      ...rounded,
      document_version_id: "aaaaaaaa-0000-4000-8000-000000001002",
    };
    expect(groupDuplicateFacts([precise, otherVersion])[0]!.status).toBe("conflicting");
  });

  it("does not group facts with different dimensions or concepts", () => {
    const groups = groupDuplicateFacts([
      record("f1"),
      record("f2", { dimensions: { segment: "Instruments" } }),
      record("f3", { concept: "us-gaap:NetIncomeLoss" }),
    ]);
    expect(groups).toEqual([]);
  });

  it("indexes group membership by fact record id", () => {
    const groups = groupDuplicateFacts([
      record("f1", { value: "1250", scale: 6 }),
      record("f2", { value: "1243000000", scale: 0 }),
      record("f3", { concept: "us-gaap:NetIncomeLoss" }),
    ]);
    const index = duplicateGroupIndex(groups);
    expect(index.get("f1")?.status).toBe("conflicting");
    expect(index.get("f2")?.status).toBe("conflicting");
    expect(index.has("f3")).toBe(false);
  });
});

describe("restatement classification", () => {
  const ORIGINAL = "dddddddd-0000-4000-8000-000000000001";
  const AMENDMENT = "dddddddd-0000-4000-8000-000000000002";
  const OTHER = "dddddddd-0000-4000-8000-000000000003";
  const links = [{ originalId: ORIGINAL, amendmentId: AMENDMENT }];
  const span = (n: number) => `cccccccc-0000-4000-8000-00000000000${n}`;

  function groupOf(entries: [spanId: string, value: string][]) {
    const [group] = groupDuplicateFacts(
      entries.map(([spanId, value], index) =>
        record(`r${index}`, { source_span_id: spanId, value }),
      ),
    );
    return group!;
  }

  it("calls a difference fully explained by an amendment a restatement", () => {
    const group = groupOf([
      [span(1), "864"],
      [span(2), "864"],
      [span(3), "795"],
    ]);
    const docs = { [span(1)]: ORIGINAL, [span(2)]: ORIGINAL, [span(3)]: AMENDMENT };
    expect(isRestatementGroup(group, docs, links)).toBe(true);
    expect(conflictKind(group, docs, links)).toBe("restatement");
  });

  it("keeps two values inside one filing a conflict even when an amendment also restated it", () => {
    const group = groupOf([
      [span(1), "1250"],
      [span(2), "1243"],
      [span(3), "1260"],
    ]);
    const docs = { [span(1)]: ORIGINAL, [span(2)]: ORIGINAL, [span(3)]: AMENDMENT };
    expect(isRestatementGroup(group, docs, links)).toBe(true);
    expect(conflictKind(group, docs, links)).toBe("conflict");
  });

  it("does not mistake a rounded duplicate for a second value in one filing", () => {
    const [group] = groupDuplicateFacts([
      record("precise", { source_span_id: span(1), value: "2143000000" }),
      {
        ...record("rounded", { source_span_id: span(2), value: "2100000000" }),
        duplicate_of: "precise",
      },
      record("amended", { source_span_id: span(3), value: "2150000000" }),
    ]);
    const docs = { [span(1)]: ORIGINAL, [span(2)]: ORIGINAL, [span(3)]: AMENDMENT };
    expect(conflictKind(group!, docs, links)).toBe("restatement");
  });

  it("follows a chain of successive amendments", () => {
    const SECOND = "dddddddd-0000-4000-8000-000000000004";
    const chain = [
      { originalId: ORIGINAL, amendmentId: AMENDMENT },
      { originalId: AMENDMENT, amendmentId: SECOND },
    ];
    const group = groupOf([
      [span(1), "100"],
      [span(2), "110"],
      [span(3), "120"],
    ]);
    const docs = { [span(1)]: ORIGINAL, [span(2)]: AMENDMENT, [span(3)]: SECOND };
    expect(conflictKind(group, docs, chain)).toBe("restatement");
    // A filing outside the chain that disagrees is still a conflict.
    const withOther = groupOf([
      [span(1), "100"],
      [span(2), "110"],
      [span(4), "130"],
    ]);
    expect(
      conflictKind(
        withOther,
        { [span(1)]: ORIGINAL, [span(2)]: AMENDMENT, [span(4)]: OTHER },
        chain,
      ),
    ).toBe("conflict");
  });

  it("keeps a difference between filings no amendment links a conflict", () => {
    const group = groupOf([
      [span(1), "864"],
      [span(2), "900"],
    ]);
    const docs = { [span(1)]: ORIGINAL, [span(2)]: OTHER };
    expect(isRestatementGroup(group, docs, links)).toBe(false);
    expect(conflictKind(group, docs, links)).toBe("conflict");
  });
});
