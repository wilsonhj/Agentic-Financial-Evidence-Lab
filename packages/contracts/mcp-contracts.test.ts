// MCP evidence-surface contracts (ADR-0034 decision 8, design contract §6-§7).
// The shared suite (contracts.test.ts) already proves every schema compiles and
// every fixture validates. This file pins the MCP-specific invariants: the
// §7.4 input limits at their boundaries, the no-oracle shapes, the closed
// enums and the evidence_context/coverage_note requirement on every output.
import { createHash } from "node:crypto";
import { readFileSync, readdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import Ajv2020 from "ajv/dist/2020";
import addFormats from "ajv-formats";
import { describe, expect, it } from "vitest";

import {
  MCP_NUMERIC_SCALES,
  MCP_PERIOD_KEY_PATTERN,
  MCP_TOOL_SCHEMAS,
  SCHEMA_IDS,
} from "./src/index";

const here = dirname(fileURLToPath(import.meta.url));
// eslint-disable-next-line @typescript-eslint/no-explicit-any
const load = (rel: string): any => JSON.parse(readFileSync(join(here, rel), "utf8"));

const ajv = new Ajv2020({ strict: false, allErrors: true });
addFormats(ajv);
for (const file of readdirSync(join(here, "schemas")).filter((f) => f.endsWith(".schema.json"))) {
  ajv.addSchema(load(`schemas/${file}`));
}

const validator = (id: string) => {
  const validate = ajv.getSchema(id);
  if (!validate) throw new Error(`schema not registered: ${id}`);
  return (value: unknown) => validate(value) as boolean;
};
const fixture = (name: string) => structuredClone(load(`fixtures/${name}.json`));
const repeat = (n: number) => "x".repeat(n);

const TOOLS = [
  "resolve_company",
  "list_filings",
  "search_filings",
  "read_filing",
  "get_citation",
  "get_financial_facts",
  "verify_claim",
  "get_corpus_status",
] as const;
const fileName = (tool: string, side: "input" | "output") =>
  `mcp-${tool.replace(/_/g, "-")}-${side}`;

describe("replay context (ADR-0034 Amendment 2)", () => {
  it("single-document reads echo the guarded selection, including a resolved heading", () => {
    const result = fixture("mcp-get-citation-output");
    const filing = fixture("mcp-read-filing-output");
    for (const [context, selected] of [
      [result.evidence_context, result.citation],
      [filing.evidence_context, filing.document],
    ]) {
      expect(context.document_version_id).toBe(selected.document_version_id);
      expect(context.parser_version).toBe(selected.parser_version);
    }
    expect(filing.evidence_context.filters.section).toBe(filing.section.section_id);
  });

  it("every evidence tool accepts an optional corpus pin without weakening input bounds", () => {
    for (const tool of TOOLS) {
      const valid = validator(MCP_TOOL_SCHEMAS[tool].input);
      const base = fixture(fileName(tool, "input"));
      const corpus = fixture(fileName(tool, "output")).evidence_context.corpus_version_id;
      expect(valid({ ...base, corpus_version_id: corpus }), tool).toBe(true);
      const without = { ...base };
      delete without.corpus_version_id;
      expect(valid(without), `${tool} omitted corpus pin`).toBe(true);
      for (const pin of [null, "retired", 1]) {
        expect(valid({ ...base, corpus_version_id: pin }), `${tool} ${String(pin)}`).toBe(false);
      }
      expect(valid({ ...base, corpus_version_id: corpus, unexpected: true }), tool).toBe(false);
    }
    const valid = validator(SCHEMA_IDS.mcpGetCitationInput);
    const corpus_version_id = fixture("mcp-get-citation-output").evidence_context.corpus_version_id;
    expect(
      valid({
        document_version_id: "6d3e5c4a-8b7f-4a0c-9d9e-3f4051627384",
        start_char: 0,
        end_char: 1,
        corpus_version_id,
      }),
    ).toBe(true);
    expect(valid({ ...fixture("mcp-get-citation-input"), start_char: 0, corpus_version_id })).toBe(
      false,
    );
  });

  it("non-index tool contexts cannot drift when a new index is published", () => {
    const index = fixture("mcp-search-filings-output").evidence_context.index_version_id;
    for (const tool of TOOLS.filter((t) => t !== "search_filings" && t !== "get_corpus_status")) {
      const valid = validator(MCP_TOOL_SCHEMAS[tool].output);
      const body = fixture(fileName(tool, "output"));
      expect(body.evidence_context.index_version_id, tool).toBeNull();
      expect(valid(body), tool).toBe(true);
      expect(
        valid({ ...body, evidence_context: { ...body.evidence_context, index_version_id: index } }),
        tool,
      ).toBe(false);
    }
    const search = fixture("mcp-search-filings-output");
    expect(
      validator(SCHEMA_IDS.mcpSearchFilingsOutput)({
        ...search,
        evidence_context: { ...search.evidence_context, index_version_id: null },
      }),
    ).toBe(false);
  });

  it("only verify_claim can select a verifier version", () => {
    for (const tool of TOOLS.filter((t) => t !== "verify_claim")) {
      const valid = validator(MCP_TOOL_SCHEMAS[tool].output);
      const body = fixture(fileName(tool, "output"));
      expect(body.evidence_context.verifier_version, tool).toBe("deterministic-v1");
      expect(
        valid({
          ...body,
          evidence_context: { ...body.evidence_context, verifier_version: "deterministic-v2" },
        }),
        tool,
      ).toBe(false);
    }
    const input = fixture("mcp-verify-claim-input");
    expect(
      validator(SCHEMA_IDS.mcpVerifyClaimInput)({ ...input, verifier_version: "deterministic-v2" }),
    ).toBe(true);
    const output = fixture("mcp-verify-claim-output");
    expect(
      validator(SCHEMA_IDS.mcpVerifyClaimOutput)({
        ...output,
        evidence_context: { ...output.evidence_context, verifier_version: "deterministic-v2" },
        report: { ...output.report, verifier: "deterministic-v2" },
      }),
    ).toBe(true);
  });

  it("corpus status supports both no-index and explicitly pinned contexts", () => {
    const body = fixture("mcp-get-corpus-status-output");
    const valid = validator(SCHEMA_IDS.mcpGetCorpusStatusOutput);
    expect(valid(body)).toBe(true);
    expect(
      valid({ ...body, evidence_context: { ...body.evidence_context, index_version_id: null } }),
    ).toBe(true);
    const input = fixture("mcp-get-corpus-status-input");
    expect(validator(SCHEMA_IDS.mcpGetCorpusStatusInput)(input)).toBe(true);
    delete input.index_version_id;
    expect(validator(SCHEMA_IDS.mcpGetCorpusStatusInput)(input)).toBe(true);
  });
});

describe("MCP tool registry", () => {
  it("names exactly the eight design-contract tools, in order, each with both schemas", () => {
    expect(Object.keys(MCP_TOOL_SCHEMAS)).toEqual([...TOOLS]);
    for (const tool of TOOLS) {
      expect(tool.length).toBeLessThan(64);
      for (const side of ["input", "output"] as const) {
        const id = MCP_TOOL_SCHEMAS[tool][side];
        expect(id).toBe(`https://contracts.fel.dev/schemas/${fileName(tool, side)}/v1`);
        expect(load(`schemas/${fileName(tool, side)}.schema.json`).$id).toBe(id);
      }
    }
  });

  it("every output requires evidence_context and coverage_note; every input is closed", () => {
    for (const tool of TOOLS) {
      const output = load(`schemas/${fileName(tool, "output")}.schema.json`);
      expect(output.required.slice(0, 2), tool).toEqual(["evidence_context", "coverage_note"]);
      expect(output.properties.evidence_context.allOf[0]).toEqual({
        $ref: SCHEMA_IDS.mcpEvidenceContext,
      });
      const valid = validator(MCP_TOOL_SCHEMAS[tool].output);
      for (const member of ["evidence_context", "coverage_note"]) {
        const body = fixture(fileName(tool, "output"));
        delete body[member];
        expect(valid(body), `${tool} without ${member}`).toBe(false);
      }
      const input = load(`schemas/${fileName(tool, "input")}.schema.json`);
      expect(input.additionalProperties, tool).toBe(false);
      expect(
        validator(MCP_TOOL_SCHEMAS[tool].input)({ ...fixture(fileName(tool, "input")), x: 1 }),
      ).toBe(false);
    }
  });

  it("every input that reads evidence accepts as_of and timestamp_mode", () => {
    for (const tool of TOOLS) {
      const input = load(`schemas/${fileName(tool, "input")}.schema.json`);
      expect(input.properties.as_of, tool).toBeDefined();
      expect(input.properties.timestamp_mode.enum, tool).toEqual(["strict", "approximate"]);
    }
  });
});

describe("as_of (design contract §6.1, §7.4)", () => {
  it("keeps the same cutoff rules on all eight tools", () => {
    const reference = load("schemas/mcp-get-citation-input.schema.json").properties.as_of;
    for (const tool of TOOLS) {
      const input = load(`schemas/${fileName(tool, "input")}.schema.json`);
      expect(input.properties.as_of, tool).toEqual(reference);
    }
  });

  it.each(TOOLS)("%s admits the UTC floor expressed in the previous local year", (tool) => {
    const accepts = validator(MCP_TOOL_SCHEMAS[tool].input);
    const input = fixture(fileName(tool, "input"));
    expect(accepts({ ...input, as_of: "1993-12-31T19:00:00-05:00" })).toBe(true);
  });

  const valid = validator(SCHEMA_IDS.mcpGetCitationInput);
  const withAsOf = (as_of: unknown) => ({ ...fixture("mcp-get-citation-input"), as_of });

  it("accepts an instant with an explicit offset, or a date", () => {
    for (const value of [
      "2024-03-07T14:30:00Z",
      "2024-03-07T09:30:00-05:00",
      "1994-01-01",
      "2024-03-07T14:30:00.123Z",
    ]) {
      expect(valid(withAsOf(value)), value).toBe(true);
    }
  });

  it("rejects naive datetimes, unambiguous pre-floor dates and non-strings", () => {
    for (const value of [
      "2024-03-07T14:30:00",
      "2024-03-07 14:30:00Z",
      "1993-12-31",
      "1993-12-31T23:59:59Z",
      "1993-12-31T23:59:59+01:00",
      "",
      1709821800,
    ]) {
      expect(valid(withAsOf(value)), String(value)).toBe(false);
    }
  });
});

describe("request limits (design contract §7.4)", () => {
  it("query <= 500, top_k <= 20, companies/forms <= 10, periods <= 12", () => {
    const valid = validator(SCHEMA_IDS.mcpSearchFilingsInput);
    const base = fixture("mcp-search-filings-input");
    expect(valid({ ...base, query: repeat(500) })).toBe(true);
    expect(valid({ ...base, query: repeat(501) })).toBe(false);
    expect(valid({ ...base, top_k: 20 })).toBe(true);
    expect(valid({ ...base, top_k: 21 })).toBe(false);
    expect(valid({ ...base, top_k: 0 })).toBe(false);
    const many = (n: number) => Array.from({ length: n }, (_, i) => `C${i}`);
    expect(valid({ ...base, companies: many(10) })).toBe(true);
    expect(valid({ ...base, companies: many(11) })).toBe(false);
    expect(valid({ ...base, forms: many(10) })).toBe(true);
    expect(valid({ ...base, forms: many(11) })).toBe(false);
    const days = (n: number) =>
      Array.from({ length: n }, (_, i) => `2024-01-${String(i + 1).padStart(2, "0")}`);
    expect(valid({ ...base, periods: days(12) })).toBe(true);
    expect(valid({ ...base, periods: days(13) })).toBe(false);
    const resolve = validator(SCHEMA_IDS.mcpResolveCompanyInput);
    expect(resolve({ query: repeat(500) })).toBe(true);
    expect(resolve({ query: repeat(501) })).toBe(false);
  });

  it("limit <= 50 on list_filings and get_financial_facts", () => {
    for (const name of ["mcp-list-filings-input", "mcp-get-financial-facts-input"]) {
      const valid = validator(`https://contracts.fel.dev/schemas/${name}/v1`);
      const base = fixture(name);
      expect(valid({ ...base, limit: 50 }), name).toBe(true);
      expect(valid({ ...base, limit: 51 }), name).toBe(false);
      expect(valid({ ...base, limit: 0 }), name).toBe(false);
    }
  });

  it("claim <= 2000, citations 1..10, quote <= 1000", () => {
    const valid = validator(SCHEMA_IDS.mcpVerifyClaimInput);
    const base = fixture("mcp-verify-claim-input");
    expect(valid({ ...base, claim: repeat(2000) })).toBe(true);
    expect(valid({ ...base, claim: repeat(2001) })).toBe(false);
    const ref = base.citations[0];
    expect(valid({ ...base, citations: Array(10).fill(ref) })).toBe(true);
    expect(valid({ ...base, citations: Array(11).fill(ref) })).toBe(false);
    expect(valid({ ...base, citations: [] })).toBe(false);
    expect(valid({ ...base, citations: [{ ...ref, quote: repeat(1000) }] })).toBe(true);
    expect(valid({ ...base, citations: [{ ...ref, quote: repeat(1001) }] })).toBe(false);
  });

  it("numeric.value is a finite decimal string with at most 34 significant digits", () => {
    const valid = validator(SCHEMA_IDS.mcpVerifyClaimInput);
    const base = fixture("mcp-verify-claim-input");
    const withValue = (value: unknown) => ({ ...base, numeric: { ...base.numeric, value } });
    const digits34 = "1234567890123456789012345678901234";
    for (const value of [
      "0",
      "-0",
      "100",
      "-100.25",
      "0.001",
      "000123",
      digits34,
      `-${digits34}`,
      `0.${digits34}`,
      `0.000${digits34}`,
      `${digits34.slice(0, 20)}.${digits34.slice(20)}`,
      `00${digits34}`,
    ]) {
      expect(valid(withValue(value)), value).toBe(true);
    }
    for (const value of [
      `${digits34}5`,
      `0.${digits34}5`,
      `${digits34.slice(0, 20)}.${digits34.slice(20)}5`,
      "1e6",
      "NaN",
      "Infinity",
      "1.",
      ".5",
      "1_000",
      " 1",
      "1\n",
      "",
      100,
    ]) {
      expect(valid(withValue(value)), JSON.stringify(value)).toBe(false);
    }
  });

  it("numeric.scale is exactly one of NUMERIC_SCALE_EXPONENTS and sign is never an input", () => {
    const valid = validator(SCHEMA_IDS.mcpVerifyClaimInput);
    const base = fixture("mcp-verify-claim-input");
    const withNumeric = (patch: object) => ({ ...base, numeric: { ...base.numeric, ...patch } });
    for (const scale of [0, 3, 6, 9])
      expect(valid(withNumeric({ scale })), String(scale)).toBe(true);
    for (const scale of [-3, 1, 2, 12, 6.0001, "6", null]) {
      expect(valid(withNumeric({ scale })), String(scale)).toBe(false);
    }
    expect(valid(withNumeric({ sign: "positive" }))).toBe(false);
    const schema = load("schemas/mcp-verify-claim-input.schema.json");
    expect(Object.keys(schema.properties.numeric.properties)).toEqual([
      "concept",
      "value",
      "unit",
      "scale",
      "period",
    ]);
  });

  it("cursors are bounded opaque strings", () => {
    const valid = validator(SCHEMA_IDS.mcpListFilingsInput);
    const base = fixture("mcp-list-filings-input");
    expect(valid({ ...base, cursor: repeat(2048) })).toBe(true);
    expect(valid({ ...base, cursor: repeat(2049) })).toBe(false);
    expect(valid({ ...base, cursor: "" })).toBe(false);
  });
});

describe("reference shapes", () => {
  it("get_citation takes span_id xor (document_version_id, start_char, end_char)", () => {
    const valid = validator(SCHEMA_IDS.mcpGetCitationInput);
    const span = "7e4f6d5b-9c8a-4b1d-8e0f-405162738495";
    const dv = "6d3e5c4a-8b7f-4a0c-9d9e-3f4051627384";
    expect(valid({ span_id: span })).toBe(true);
    expect(valid({ document_version_id: dv, start_char: 0, end_char: 4 })).toBe(true);
    expect(valid({})).toBe(false);
    expect(valid({ document_version_id: dv, start_char: 0 })).toBe(false);
    expect(valid({ span_id: span, document_version_id: dv, start_char: 0, end_char: 4 })).toBe(
      false,
    );
    expect(valid({ span_id: span, start_char: 0 })).toBe(false);
  });

  it("read_filing takes document_id xor accession", () => {
    const valid = validator(SCHEMA_IDS.mcpReadFilingInput);
    const doc = "5c2d4b3f-7a6e-4f9b-8c8d-2e3f40516273";
    expect(valid({ document_id: doc })).toBe(true);
    expect(valid({ accession: "0001108524-24-000012" })).toBe(true);
    expect(valid({})).toBe(false);
    expect(valid({ document_id: doc, accession: "0001108524-24-000012" })).toBe(false);
  });
});

describe("evidence context (design contract §6.3)", () => {
  const valid = validator(SCHEMA_IDS.mcpEvidenceContext);

  it("requires every pin, nullable where a pin may not apply", () => {
    for (const key of [
      "effective_as_of",
      "timestamp_mode",
      "temporal_guarantee",
      "corpus_version_id",
      "index_version_id",
      "parser_version",
      "verifier_version",
      "document_version_id",
      "filters",
    ]) {
      const body = fixture("mcp-evidence-context");
      delete body[key];
      expect(valid(body), key).toBe(false);
    }
    expect(valid({ ...fixture("mcp-evidence-context"), corpus_version_id: null })).toBe(false);
  });

  it("ties temporal_guarantee to timestamp_mode", () => {
    const body = fixture("mcp-evidence-context");
    expect(valid({ ...body, timestamp_mode: "strict", temporal_guarantee: "none" })).toBe(false);
    expect(valid({ ...body, timestamp_mode: "approximate", temporal_guarantee: "strict" })).toBe(
      false,
    );
    expect(valid({ ...body, timestamp_mode: "approximate", temporal_guarantee: "none" })).toBe(
      true,
    );
  });

  it("rejects a naive effective_as_of", () => {
    expect(
      valid({ ...fixture("mcp-evidence-context"), effective_as_of: "2024-03-07T14:30:00" }),
    ).toBe(false);
  });
});

describe("citation (design contract §7.1)", () => {
  const valid = validator(SCHEMA_IDS.mcpCitation);

  it("the fixture hash is sha256 of its text by code points, and offsets span the text", () => {
    const citation = fixture("mcp-citation");
    const digest = createHash("sha256").update(citation.text, "utf8").digest("hex");
    expect(citation.text_hash).toBe(`sha256:${digest}`);
    expect(citation.end_char - citation.start_char).toBe([...citation.text].length);
    expect(citation.offset_unit).toBe("unicode_code_point");
    expect(citation.untrusted_source_text).toBe(true);
    expect(citation.reader_url).toBeUndefined();
  });

  it("second precision requires a verified accepted_at", () => {
    const citation = fixture("mcp-citation");
    expect(valid({ ...citation, accepted_at: null })).toBe(false);
    expect(valid({ ...citation, timestamp_precision: "approximate", accepted_at: null })).toBe(
      true,
    );
    expect(valid({ ...citation, timestamp_precision: "date" })).toBe(false);
    expect(valid({ ...citation, accepted_at: "2024-03-06T21:14:09" })).toBe(false);
  });

  it("second precision requires public_at and its basis (ADR-0034 Amendment 1)", () => {
    const citation = fixture("mcp-citation");
    expect(citation.public_at_basis).toBe("acceptance");
    expect(citation.public_at).toBe(citation.accepted_at);
    expect(valid({ ...citation, public_at: null })).toBe(false);
    expect(valid({ ...citation, public_at_basis: null })).toBe(false);
    expect(valid({ ...citation, public_at_basis: "dissemination" })).toBe(false);
    expect(valid({ ...citation, public_at: "2024-03-06T21:14:09" })).toBe(false);
    const nextOpen = {
      ...citation,
      accepted_at: "2024-03-05T23:00:00Z",
      public_at: "2024-03-06T11:00:00Z",
      public_at_basis: "next_session_open",
    };
    expect(valid(nextOpen)).toBe(true);
    expect(
      valid({
        ...citation,
        timestamp_precision: "approximate",
        accepted_at: null,
        public_at: null,
        public_at_basis: null,
      }),
    ).toBe(true);
    for (const key of ["public_at", "public_at_basis"]) {
      const body = fixture("mcp-citation");
      delete body[key];
      expect(valid(body), key).toBe(false);
    }
  });

  it("reader_url is optional but must carry span, version, cutoff and corpus scope", () => {
    const citation = fixture("mcp-citation");
    const scoped =
      "https://reader.example/reader/5c2d4b3f-7a6e-4f9b-8c8d-2e3f40516273?span=7e4f6d5b-9c8a-4b1d-8e0f-405162738495&document_version_id=6d3e5c4a-8b7f-4a0c-9d9e-3f4051627384&as_of=2024-03-07T14%3A30%3A00Z&corpus_version_id=a07c9a8e-2f1d-4e4a-9b3c-738495a6b7c8";
    expect(valid({ ...citation, reader_url: scoped })).toBe(true);
    for (const drop of ["span", "document_version_id", "as_of", "corpus_version_id"]) {
      const url = new URL(scoped);
      url.searchParams.delete(drop);
      expect(valid({ ...citation, reader_url: url.toString() }), drop).toBe(false);
    }
  });
});

describe("verification report (design contract §7.2)", () => {
  const valid = validator(SCHEMA_IDS.mcpVerificationReport);
  const report = () => fixture("mcp-verification-report");

  it("claim status is the closed vocabulary without derived", () => {
    const schema = load("schemas/mcp-verification-report.schema.json");
    expect(schema.properties.claim_status.enum).toEqual([
      "supported",
      "partially_supported",
      "contradicted",
      "unsupported",
    ]);
    expect(valid({ ...report(), claim_status: "derived" })).toBe(false);
    expect(schema.$defs.visible.properties.edge_status.enum).toEqual([
      "entailed",
      "partial",
      "contradictory",
      "irrelevant",
    ]);
  });

  it("states that semantic entailment was not evaluated", () => {
    expect(valid({ ...report(), semantic_entailment: "evaluated" })).toBe(false);
    expect(valid({ ...report(), entailment_method: "model" })).toBe(false);
    const body = report();
    delete body.semantic_entailment;
    expect(valid(body)).toBe(false);
  });

  it("an unresolvable citation carries exactly one uninformative shape", () => {
    const notVisible = report().citations[1];
    expect(notVisible).toEqual({
      index: 1,
      checks: { visible: false, hash_valid: null, quote_found: null },
      reason: "not_found",
      edge_status: "irrelevant",
    });
    const leak = (patch: object) => ({ ...report(), citations: [{ ...notVisible, ...patch }] });
    for (const patch of [
      { span_id: "7e4f6d5b-9c8a-4b1d-8e0f-405162738495" },
      { numeric_checks: null },
      { reason: "hidden" },
      { edge_status: "partial" },
      { checks: { visible: false, hash_valid: false, quote_found: null } },
      { accepted_at: "2024-03-06T21:14:09Z" },
    ]) {
      expect(valid(leak(patch)), JSON.stringify(patch)).toBe(false);
    }
  });

  it("integrity failures name their reason and never support the edge", () => {
    const visible = report().citations[0];
    const withCitation = (c: object) => ({ ...report(), citations: [c] });
    const hashBad = { ...visible, checks: { ...visible.checks, hash_valid: false } };
    expect(
      valid(withCitation({ ...hashBad, reason: "hash_mismatch", edge_status: "irrelevant" })),
    ).toBe(true);
    expect(valid(withCitation({ ...hashBad, reason: null }))).toBe(false);
    expect(
      valid(withCitation({ ...hashBad, reason: "hash_mismatch", edge_status: "entailed" })),
    ).toBe(false);
    const quoteBad = { ...visible, checks: { ...visible.checks, quote_found: false } };
    expect(
      valid(withCitation({ ...quoteBad, reason: "quote_not_found", edge_status: "irrelevant" })),
    ).toBe(true);
    expect(valid(withCitation({ ...quoteBad, reason: null }))).toBe(false);
    expect(valid(withCitation({ ...visible, reason: "hash_mismatch" }))).toBe(false);
    // A lone partial edge with no integrity failure is partially_supported.
    expect(
      valid({
        ...withCitation({
          ...visible,
          checks: { ...visible.checks, quote_found: null },
          edge_status: "partial",
          numeric_checks: null,
        }),
        claim_status: "partially_supported",
      }),
    ).toBe(true);
  });

  it("reports at most ten citations, by request position", () => {
    const body = report();
    expect(valid({ ...body, citations: Array(11).fill(body.citations[1]) })).toBe(false);
    expect(valid({ ...body, citations: [{ ...body.citations[1], index: 10 }] })).toBe(false);
  });
});

describe("errors (design contract §7.5)", () => {
  const valid = validator(SCHEMA_IDS.mcpError);
  const err = (error: object) => ({ error });

  it("codes are the closed §7.5 set", () => {
    expect(load("schemas/mcp-error.schema.json").properties.error.properties.code.enum).toEqual([
      "not_found",
      "invalid_input",
      "cursor_expired",
      "pin_unavailable",
      "rate_limited",
      "overloaded",
      "deadline_exceeded",
      "unavailable",
      "integrity_error",
    ]);
    expect(valid(err({ code: "NOT_FOUND", message: "m", retryable: false, recovery: "r" }))).toBe(
      false,
    );
  });

  it("not_found is one fixed, uninformative envelope", () => {
    const notFound = {
      code: "not_found",
      message: "No visible evidence matches this reference.",
      retryable: false,
      recovery: "Check the identifier, or search within the current context.",
    };
    expect(valid(err(notFound))).toBe(true);
    expect(valid(err({ ...notFound, message: "Document hidden by the cutoff." }))).toBe(false);
    expect(valid(err({ ...notFound, field: "span_id" }))).toBe(false);
    expect(valid(err({ ...notFound, retry_after_seconds: 1 }))).toBe(false);
    expect(valid(err({ ...notFound, retryable: true }))).toBe(false);
  });

  it("retryable and its hints follow the code", () => {
    const base = { message: "m", recovery: "r" };
    expect(
      valid(err({ ...base, code: "rate_limited", retryable: true, retry_after_seconds: 5 })),
    ).toBe(true);
    expect(valid(err({ ...base, code: "rate_limited", retryable: true }))).toBe(false);
    expect(
      valid(err({ ...base, code: "overloaded", retryable: false, retry_after_seconds: 5 })),
    ).toBe(false);
    expect(
      valid(err({ ...base, code: "unavailable", retryable: true, retry_after_seconds: 30 })),
    ).toBe(true);
    expect(valid(err({ ...base, code: "deadline_exceeded", retryable: true }))).toBe(true);
    expect(valid(err({ ...base, code: "invalid_input", retryable: false }))).toBe(false);
    expect(valid(err({ ...base, code: "invalid_input", retryable: false, field: "top_k" }))).toBe(
      true,
    );
    expect(
      valid(
        err({ ...base, code: "pin_unavailable", retryable: false, field: "corpus_version_id" }),
      ),
    ).toBe(true);
    expect(valid(err({ ...base, code: "pin_unavailable", retryable: false }))).toBe(false);
    expect(
      valid(err({ ...base, code: "cursor_expired", retryable: false, retry_after_seconds: 1 })),
    ).toBe(false);
    expect(valid(err({ ...base, code: "integrity_error", retryable: true }))).toBe(false);
  });
});

describe("get_corpus_status (design contract §6.3 exemption)", () => {
  const valid = validator(SCHEMA_IDS.mcpGetCorpusStatusOutput);

  it("separates replayable coverage from live_status, which is labeled replayable: false", () => {
    const body = fixture("mcp-get-corpus-status-output");
    expect(body.coverage.effective_as_of).toBe(body.evidence_context.effective_as_of);
    expect(valid({ ...body, live_status: { ...body.live_status, replayable: true } })).toBe(false);
    const noLive = structuredClone(body);
    delete noLive.live_status;
    expect(valid(noLive)).toBe(false);
    expect(
      valid({
        ...body,
        coverage: {
          ...body.coverage,
          active_corpus_version_id: body.evidence_context.corpus_version_id,
        },
      }),
    ).toBe(false);
  });

  it("takes as_of and both pins as inputs", () => {
    const schema = load("schemas/mcp-get-corpus-status-input.schema.json");
    expect(Object.keys(schema.properties).sort()).toEqual(
      ["as_of", "corpus_version_id", "index_version_id", "timestamp_mode"].sort(),
    );
  });

  it("no other tool output carries live state", () => {
    for (const tool of TOOLS.filter((t) => t !== "get_corpus_status")) {
      const text = readFileSync(
        join(here, `schemas/${fileName(tool, "output")}.schema.json`),
        "utf8",
      );
      expect(text, tool).not.toContain("live_status");
      expect(text, tool).not.toContain("replayable");
    }
  });
});

describe("financial values stay decimal strings", () => {
  it("facts reject float values and the search scores are decimal strings", () => {
    const facts = validator(SCHEMA_IDS.mcpGetFinancialFactsOutput);
    const body = fixture("mcp-get-financial-facts-output");
    expect(facts({ ...body, facts: [{ ...body.facts[0], value: 34857 }] })).toBe(false);
    const search = validator(SCHEMA_IDS.mcpSearchFilingsOutput);
    const results = fixture("mcp-search-filings-output");
    expect(search({ ...results, results: [{ ...results.results[0], fused_score: 0.016 }] })).toBe(
      false,
    );
  });
});

describe("document metadata acceptance fields (OpenAPI 0.10.0)", () => {
  it("reader-response documentMeta takes optional accepted_at and timestamp_precision", () => {
    const valid = validator(SCHEMA_IDS.readerResponse);
    const yaml = readFileSync(join(here, "openapi/openapi.yaml"), "utf8");
    const body = fixture("reader-response");
    expect(valid(body), "unchanged fixture").toBe(true);
    const withMeta = (patch: object) => ({
      ...body,
      document: { ...body.document, meta: { ...body.document.meta, ...patch } },
    });
    expect(
      valid(withMeta({ accepted_at: "2024-03-06T21:14:09Z", timestamp_precision: "second" })),
    ).toBe(true);
    expect(valid(withMeta({ timestamp_precision: "date" }))).toBe(true);
    expect(valid(withMeta({ timestamp_precision: "approximate" }))).toBe(false);
    expect(
      valid(
        withMeta({
          accepted_at: "2024-03-05T23:00:00Z",
          public_at: "2024-03-06T11:00:00Z",
          public_at_basis: "next_session_open",
          timestamp_precision: "second",
        }),
      ),
    ).toBe(true);
    expect(valid(withMeta({ public_at_basis: "dissemination" }))).toBe(false);
    // public_at_basis is present exactly when public_at is (Amendment 4).
    expect(valid(withMeta({ public_at: "2024-03-06T21:14:09Z" }))).toBe(false);
    expect(valid(withMeta({ public_at_basis: "acceptance" }))).toBe(false);
    expect(
      valid(withMeta({ public_at: "2024-03-06T21:14:09Z", public_at_basis: "acceptance" })),
    ).toBe(true);
    expect(yaml).toMatch(
      /DocumentMeta:[\s\S]*?dependentRequired:\n\s+public_at: \[public_at_basis\]\n\s+public_at_basis: \[public_at\]/,
    );
    expect(yaml).toMatch(
      /DocumentMeta:[\s\S]*?timestamp_precision:\n\s+type: string\n\s+enum: \[date, second\]/,
    );
  });
});

describe("publication time (ADR-0034 Amendment 1)", () => {
  // The derivation rule lives in one ingestion function (#393); the fixtures
  // must at least be consistent with it.
  const easternDate = (instant: string) =>
    new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York" }).format(new Date(instant));
  const easternTime = (instant: string) =>
    new Intl.DateTimeFormat("en-GB", {
      timeZone: "America/New_York",
      hour: "2-digit",
      minute: "2-digit",
    }).format(new Date(instant));

  it("list_filings fixture shows both bases, each consistent with the rule", () => {
    const filings = fixture("mcp-list-filings-output").filings as Array<Record<string, string>>;
    const bases = filings.map((f) => f.public_at_basis).sort();
    expect(bases).toEqual(["acceptance", "next_session_open"]);
    for (const f of filings) {
      const later = f.filing_date! > easternDate(f.accepted_at!);
      if (later) {
        expect(f.public_at_basis, f.accession).toBe("next_session_open");
        expect(easternDate(f.public_at!), f.accession).toBe(f.filing_date);
        expect(easternTime(f.public_at!), f.accession).toBe("06:00");
      } else {
        expect(f.public_at_basis, f.accession).toBe("acceptance");
        expect(f.public_at, f.accession).toBe(f.accepted_at);
      }
    }
    expect(validator(SCHEMA_IDS.mcpListFilingsOutput)(fixture("mcp-list-filings-output"))).toBe(
      true,
    );
  });

  it("every schema that carries accepted_at also carries public_at and public_at_basis", () => {
    for (const file of readdirSync(join(here, "schemas")).filter((f) => f.startsWith("mcp-"))) {
      const text = readFileSync(join(here, "schemas", file), "utf8");
      const accepted = (text.match(/"accepted_at":/g) ?? []).length;
      expect((text.match(/"public_at":/g) ?? []).length, file).toBe(accepted);
      expect((text.match(/"public_at_basis":/g) ?? []).length, file).toBe(accepted);
    }
  });

  it("live_status must state both residual uncertainties", () => {
    const valid = validator(SCHEMA_IDS.mcpGetCorpusStatusOutput);
    const body = fixture("mcp-get-corpus-status-output");
    const codes = body.live_status.known_limitations.map((l: { code: string }) => l.code);
    expect(codes).toContain("public_at_next_session_open_is_earliest");
    expect(codes).toContain("intraday_dissemination_delay_assumed_zero");
    expect(valid(body)).toBe(true);
    for (const code of [
      "public_at_next_session_open_is_earliest",
      "intraday_dissemination_delay_assumed_zero",
    ]) {
      const without = structuredClone(body);
      without.live_status.known_limitations = without.live_status.known_limitations.filter(
        (l: { code: string }) => l.code !== code,
      );
      expect(valid(without), code).toBe(false);
    }
  });
});

describe("one period grammar (ADR-0034 Amendment 4)", () => {
  const PERIOD_KEYS = new Set(["period", "periods", "period_key"]);
  // Every string node under a period-bearing member of an MCP schema.
  const periodStrings = (node: unknown, path: string, out: [string, Record<string, unknown>][]) => {
    if (Array.isArray(node)) return node.forEach((n, i) => periodStrings(n, `${path}/${i}`, out));
    if (!node || typeof node !== "object") return;
    const record = node as Record<string, unknown>;
    const props = record.properties as Record<string, Record<string, unknown>> | undefined;
    for (const [key, value] of Object.entries(props ?? {})) {
      if (!PERIOD_KEYS.has(key)) continue;
      const target = (value.items ?? value) as Record<string, unknown>;
      const types = [target.type].flat();
      if (types.includes("string")) out.push([`${path}/properties/${key}`, target]);
    }
    for (const [key, value] of Object.entries(record)) periodStrings(value, `${path}/${key}`, out);
  };

  it("every MCP period input, filter and period_key uses MCP_PERIOD_KEY_PATTERN", () => {
    const found: [string, Record<string, unknown>][] = [];
    for (const file of readdirSync(join(here, "schemas")).filter((f) => f.startsWith("mcp-"))) {
      periodStrings(load(`schemas/${file}`), file, found);
    }
    const paths = found.map(([path]) => path);
    for (const expected of [
      "mcp-verify-claim-input.schema.json/properties/numeric/properties/period",
      "mcp-get-financial-facts-input.schema.json/properties/period",
      "mcp-search-filings-input.schema.json/properties/periods",
      "mcp-evidence-context.schema.json/properties/filters/properties/period",
      "mcp-evidence-context.schema.json/properties/filters/properties/periods",
      "mcp-get-financial-facts-output.schema.json/properties/facts/items/properties/period_key",
      "mcp-search-filings-output.schema.json/properties/results/items/properties/period_key",
    ]) {
      expect(paths, expected).toContain(expected);
    }
    // allOf branches only refine a declared member (type or a narrower shape).
    for (const [path, node] of found.filter(([p]) => !p.includes("/allOf/"))) {
      expect(node.pattern, path).toBe(MCP_PERIOD_KEY_PATTERN);
    }
  });

  it("accepts instants and start/end durations; rejects fiscal labels and free text", () => {
    const valid = validator(SCHEMA_IDS.mcpVerifyClaimInput);
    const base = fixture("mcp-verify-claim-input");
    const withPeriod = (period: unknown) => ({ ...base, numeric: { ...base.numeric, period } });
    for (const period of ["2024-01-31", "2023-02-01/2024-01-31", "2024-02-29", "2024-12-31"]) {
      expect(valid(withPeriod(period)), period).toBe(true);
    }
    for (const period of [
      "FY2024",
      "Q1 FY2027",
      "2024",
      "2024-01",
      "2024-13-01",
      "2024-00-10",
      "2024-01-32",
      "2024-1-31",
      "2023-02-01/",
      "2023-02-01--2024-01-31",
      "2023-02-01/2024-01-31/2025-01-31",
      " 2024-01-31",
      "2024-01-31T00:00:00Z",
      "",
      20240131,
    ]) {
      expect(valid(withPeriod(period)), JSON.stringify(period)).toBe(false);
    }
    const facts = validator(SCHEMA_IDS.mcpGetFinancialFactsInput);
    expect(facts({ ...fixture("mcp-get-financial-facts-input"), period: "FY2024" })).toBe(false);
    const search = validator(SCHEMA_IDS.mcpSearchFilingsInput);
    expect(search({ ...fixture("mcp-search-filings-input"), periods: ["Q1 FY2027"] })).toBe(false);
    const ctx = validator(SCHEMA_IDS.mcpEvidenceContext);
    const context = fixture("mcp-evidence-context");
    expect(ctx({ ...context, filters: { period: "2023-02-01/2024-01-31" } })).toBe(true);
    expect(ctx({ ...context, filters: { period: "FY2024" } })).toBe(false);
    expect(ctx({ ...context, filters: { periods: ["FY2024"] } })).toBe(false);
  });

  it("a fact copied into verify_claim is a valid numeric tuple (no contradictory edge by shape)", () => {
    const fact = fixture("mcp-get-financial-facts-output").facts[0];
    const period = fact.period;
    expect(fact.period_key).toBe(
      period.type === "instant" ? period.instant : `${period.start}/${period.end}`,
    );
    const input = {
      ...fixture("mcp-verify-claim-input"),
      numeric: {
        concept: fact.concept,
        value: fact.value,
        unit: fact.unit,
        scale: fact.scale,
        period: fact.period_key,
      },
    };
    expect(validator(SCHEMA_IDS.mcpVerifyClaimInput)(input)).toBe(true);
    // The same fact's period also filters facts and search.
    expect(
      validator(SCHEMA_IDS.mcpGetFinancialFactsInput)({
        ...fixture("mcp-get-financial-facts-input"),
        period: fact.period_key,
      }),
    ).toBe(true);
  });

  it("facts serve only verify_claim scales and a period_key that matches the period type", () => {
    const valid = validator(SCHEMA_IDS.mcpGetFinancialFactsOutput);
    const body = fixture("mcp-get-financial-facts-output");
    const fact = body.facts[0];
    const withFact = (patch: object) => ({ ...body, facts: [{ ...fact, ...patch }] });
    expect(valid(body)).toBe(true);
    for (const scale of MCP_NUMERIC_SCALES)
      expect(valid(withFact({ scale })), `${scale}`).toBe(true);
    for (const scale of [-3, -2, 1, 2, 12])
      expect(valid(withFact({ scale })), `${scale}`).toBe(false);
    const noKey = structuredClone(fact);
    delete noKey.period_key;
    expect(valid({ ...body, facts: [noKey] })).toBe(false);
    expect(valid(withFact({ period_key: "FY2024" }))).toBe(false);
    // A duration's key is start/end; an instant's key is one date.
    expect(valid(withFact({ period_key: "2024-01-31" }))).toBe(false);
    const instant = { type: "instant", instant: "2024-01-31", start: null, end: null };
    expect(valid(withFact({ period: instant, period_key: "2024-01-31" }))).toBe(true);
    expect(valid(withFact({ period: instant, period_key: "2023-02-01/2024-01-31" }))).toBe(false);
    expect(
      valid(withFact({ period: { ...instant, start: "2023-02-01" }, period_key: "2024-01-31" })),
    ).toBe(false);
    expect(valid(withFact({ period: { ...fact.period, start: null } }))).toBe(false);
    expect(valid(withFact({ period: { ...fact.period, instant: "2024-01-31" } }))).toBe(false);
  });

  it("search exposes period_key on fact hits and null on other hits", () => {
    const valid = validator(SCHEMA_IDS.mcpSearchFilingsOutput);
    const body = fixture("mcp-search-filings-output");
    const hit = body.results[0];
    const withHit = (patch: object) => ({ ...body, results: [{ ...hit, ...patch }] });
    expect(hit.period_key).toBeNull();
    expect(valid(body)).toBe(true);
    expect(valid(withHit({ kind: "fact", period_key: "2023-02-01/2024-01-31" }))).toBe(true);
    expect(valid(withHit({ kind: "fact", period_key: null }))).toBe(false);
    expect(valid(withHit({ kind: "fact", period_key: "FY2024" }))).toBe(false);
    expect(valid(withHit({ kind: "passage", period_key: "2024-01-31" }))).toBe(false);
    expect(valid(withHit({ kind: "table_row", period_key: "2024-01-31" }))).toBe(false);
    const noKey = structuredClone(hit);
    delete noKey.period_key;
    expect(valid({ ...body, results: [noKey] })).toBe(false);
  });
});

describe("claim-level verification rules (design contract §7.2, Amendment 4)", () => {
  const valid = validator(SCHEMA_IDS.mcpVerificationReport);
  const visible = (edge_status: string, index: number) => ({
    index,
    checks: { visible: true, hash_valid: true, quote_found: null },
    reason: null,
    edge_status,
    numeric_checks: null,
  });
  const hashBad = (index: number) => ({
    index,
    checks: { visible: true, hash_valid: false, quote_found: null },
    reason: "hash_mismatch",
    edge_status: "irrelevant",
    numeric_checks: null,
  });
  const quoteBad = (index: number) => ({
    index,
    checks: { visible: true, hash_valid: true, quote_found: false },
    reason: "quote_not_found",
    edge_status: "irrelevant",
    numeric_checks: null,
  });
  const hidden = (index: number) => ({
    index,
    checks: { visible: false, hash_valid: null, quote_found: null },
    reason: "not_found",
    edge_status: "irrelevant",
  });
  const report = (claim_status: string, citations: object[]) => ({
    ...fixture("mcp-verification-report"),
    claim_status,
    citations,
  });
  const STATUSES = ["supported", "partially_supported", "contradicted", "unsupported"];
  // Exactly one claim_status is valid for each citation list.
  const only = (expected: string, citations: object[]) => {
    for (const status of STATUSES) {
      expect(valid(report(status, citations)), `${status} for ${JSON.stringify(citations)}`).toBe(
        status === expected,
      );
    }
  };

  it("any integrity failure makes the claim unsupported, even beside a contradictory edge", () => {
    only("unsupported", [visible("contradictory", 0), hashBad(1)]);
    only("unsupported", [visible("contradictory", 0), quoteBad(1)]);
    only("unsupported", [visible("contradictory", 0), hidden(1)]);
    only("unsupported", [visible("entailed", 0), hidden(1)]);
    only("unsupported", [visible("entailed", 0), hashBad(1)]);
    only("unsupported", [hashBad(0)]);
    only("unsupported", [hidden(0)]);
  });

  it("supported requires every edge entailed and no integrity failure", () => {
    only("supported", [visible("entailed", 0)]);
    only("supported", [visible("entailed", 0), visible("entailed", 1)]);
    only("partially_supported", [visible("entailed", 0), visible("partial", 1)]);
    only("partially_supported", [visible("entailed", 0), visible("irrelevant", 1)]);
    only("partially_supported", [visible("partial", 0)]);
  });

  it("without integrity failures the edges fold through classify_claim", () => {
    only("contradicted", [visible("contradictory", 0)]);
    only("contradicted", [visible("entailed", 0), visible("contradictory", 1)]);
    only("unsupported", [visible("irrelevant", 0), visible("irrelevant", 1)]);
    only("partially_supported", [visible("partial", 0), visible("irrelevant", 1)]);
  });

  it("the fixtures satisfy the claim-level rules", () => {
    expect(valid(fixture("mcp-verification-report"))).toBe(true);
    const output = fixture("mcp-verify-claim-output");
    expect(validator(SCHEMA_IDS.mcpVerifyClaimOutput)(output)).toBe(true);
    expect(
      validator(SCHEMA_IDS.mcpVerifyClaimOutput)({
        ...output,
        report: { ...output.report, claim_status: "partially_supported" },
      }),
    ).toBe(false);
  });
});

describe("bundled outputSchema (README: servers bundle before sending)", () => {
  // A dereferencing bundler in the style of common JSON Schema tools: each $ref
  // node is replaced by its target, and sibling keywords are merged shallowly on
  // top. Internal #/... references resolve against the document they appear in.
  const byId = new Map<string, Record<string, unknown>>();
  for (const file of readdirSync(join(here, "schemas")).filter((f) => f.endsWith(".schema.json"))) {
    const schema = load(`schemas/${file}`);
    byId.set(schema.$id, schema);
  }
  const pointer = (doc: Record<string, unknown>, ref: string) =>
    ref
      .slice(2)
      .split("/")
      .reduce<unknown>((node, key) => (node as Record<string, unknown>)[key], doc);
  const without = (schema: Record<string, unknown>, ...keys: string[]) =>
    Object.fromEntries(Object.entries(schema).filter(([key]) => !keys.includes(key)));
  const deref = (node: unknown, doc: Record<string, unknown>): unknown => {
    if (Array.isArray(node)) return node.map((n) => deref(n, doc));
    if (!node || typeof node !== "object") return node;
    const { $ref, ...siblings } = node as Record<string, unknown>;
    const inlined: Record<string, unknown> = {};
    for (const [key, value] of Object.entries(siblings)) inlined[key] = deref(value, doc);
    if (typeof $ref !== "string") return inlined;
    let target: Record<string, unknown>;
    let targetDoc = doc;
    if ($ref.startsWith("#/")) {
      target = pointer(doc, $ref) as Record<string, unknown>;
    } else {
      target = byId.get($ref)!;
      targetDoc = target;
    }
    const body = without(target, "$id", "$schema", "$defs");
    return { ...(deref(body, targetDoc) as Record<string, unknown>), ...inlined };
  };
  const bundled = (id: string) => {
    const schema = byId.get(id)!;
    const body = without(schema, "$id", "$defs");
    const flat = deref(body, schema) as Record<string, unknown>;
    expect(JSON.stringify(flat), id).not.toContain('"$ref"');
    const standalone = new Ajv2020({ strict: false, allErrors: true });
    addFormats(standalone);
    const validate = standalone.compile(flat);
    return (value: unknown) => validate(value) as boolean;
  };

  it("no MCP schema puts keywords beside a $ref", () => {
    const offenders: string[] = [];
    const walk = (node: unknown, path: string) => {
      if (Array.isArray(node)) return node.forEach((n, i) => walk(n, `${path}/${i}`));
      if (!node || typeof node !== "object") return;
      const record = node as Record<string, unknown>;
      if (typeof record.$ref === "string" && Object.keys(record).length > 1) offenders.push(path);
      for (const [key, value] of Object.entries(record)) walk(value, `${path}/${key}`);
    };
    for (const file of readdirSync(join(here, "schemas")).filter((f) => f.startsWith("mcp-"))) {
      walk(load(`schemas/${file}`), file);
    }
    expect(offenders).toEqual([]);
  });

  it("every tool output fixture validates against its bundled schema", () => {
    for (const tool of TOOLS) {
      const valid = bundled(MCP_TOOL_SCHEMAS[tool].output);
      expect(valid(fixture(fileName(tool, "output"))), tool).toBe(true);
    }
  });

  it("the bundled form keeps each tool's evidence_context override", () => {
    const index = fixture("mcp-search-filings-output").evidence_context.index_version_id;
    for (const tool of TOOLS) {
      const valid = bundled(MCP_TOOL_SCHEMAS[tool].output);
      const body = fixture(fileName(tool, "output"));
      if (tool !== "verify_claim") {
        const drift = { ...body.evidence_context, verifier_version: "deterministic-v2" };
        expect(valid({ ...body, evidence_context: drift }), `${tool} verifier`).toBe(false);
      }
      if (tool !== "search_filings" && tool !== "get_corpus_status") {
        const indexed = { ...body.evidence_context, index_version_id: index };
        expect(valid({ ...body, evidence_context: indexed }), `${tool} index`).toBe(false);
      }
      const unknown = { ...body.evidence_context, unexpected: true };
      expect(valid({ ...body, evidence_context: unknown }), `${tool} closed`).toBe(false);
    }
    const search = fixture("mcp-search-filings-output");
    const nullIndex = { ...search.evidence_context, index_version_id: null };
    expect(
      bundled(SCHEMA_IDS.mcpSearchFilingsOutput)({ ...search, evidence_context: nullIndex }),
    ).toBe(false);
  });
});
