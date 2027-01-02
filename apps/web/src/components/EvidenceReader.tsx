"use client";

import { useEffect, useMemo, useReducer, useRef, useState } from "react";
import Link from "next/link";

import type {
  DocumentMeta,
  FinancialFactRecord,
  SectionRecord,
  SourceSpanRecord,
} from "../lib/contracts";
import type { CitationIntegrityFailure } from "../lib/citation-integrity";
import type { AmendmentLink } from "../lib/amendments";
import { amendmentStatusFor, linkAmendments } from "../lib/amendments";
import { formatPeriodRange } from "../lib/document-display";
import type { DuplicateFactGroup } from "../lib/facts";
import {
  conflictKind,
  duplicateGroupIndex,
  formatScaledValue,
  groupDuplicateFacts,
  isRestatementGroup,
} from "../lib/facts";
import { buildOutline } from "../lib/outline";
import type { NoteAnchor } from "../lib/notes";
import { initReaderState, readerReducer } from "../lib/reader-state";
import { recordTiming } from "../lib/telemetry";
import { DocumentPane } from "./DocumentPane";
import { FactPanel } from "./FactPanel";
import { NotesPanel } from "./NotesPanel";
import { OutlineNav } from "./OutlineNav";
import "../styles/reader.css";

export interface EvidenceReaderProps {
  documentId: string;
  /** Every document of the entity (for amendment linkage). */
  documents: DocumentMeta[];
  /** Canonical sections of the selected target version. */
  sections: SectionRecord[];
  /** Verified target spans plus non-rendered sibling provenance spans. */
  spans: SourceSpanRecord[];
  /** All normalized facts of the entity. */
  facts: FinancialFactRecord[];
  /**
   * Provenance: section/span record id -> DocumentMeta.id, built by the data
   * loader from its per-document fetches. The UI attributes evidence to
   * documents ONLY through these maps — never by comparing
   * `document_version_id` (a different UUID namespace) with DocumentMeta.id.
   */
  documentIdBySectionId: Record<string, string>;
  documentIdBySpanId: Record<string, string>;
  /** Spans excluded fail-closed by citation verification. */
  integrityFailures: CitationIntegrityFailure[];
  /**
   * Span to select and scroll to on mount (from an Observatory candidate deep
   * link, `?span=`). Ignored unless it belongs to this document.
   */
  initialSpanId?: string | null;
  historyComplete?: boolean;
  documentVersionIdByDocumentId?: Record<string, string>;
  evidenceScope?: { as_of: string; corpus_version_id: string | null };
  /**
   * Link that reloads this filing with its related history. Rendered as the
   * action of the "Related history incomplete" notice it resolves.
   */
  loadRelatedHref?: string | null;
}

export function EvidenceReader({
  documentId,
  documents,
  sections,
  spans,
  facts,
  documentIdBySectionId,
  documentIdBySpanId,
  integrityFailures,
  initialSpanId = null,
  historyComplete = true,
  documentVersionIdByDocumentId = {},
  evidenceScope,
  loadRelatedHref = null,
}: EvidenceReaderProps) {
  const document = documents.find((doc) => doc.id === documentId);
  const ownSections = useMemo(
    () =>
      sections
        .filter((section) => documentIdBySectionId[section.id] === documentId)
        .sort((a, b) => a.order - b.order),
    [sections, documentIdBySectionId, documentId],
  );
  const outline = useMemo(() => buildOutline(ownSections), [ownSections]);

  const spansById = useMemo(() => new Map(spans.map((record) => [record.id, record])), [spans]);
  const sectionsById = useMemo(
    () => new Map(sections.map((section) => [section.id, section])),
    [sections],
  );
  const documentsById = useMemo(() => new Map(documents.map((doc) => [doc.id, doc])), [documents]);

  const amendmentLinks = useMemo(() => linkAmendments(documents), [documents]);
  const amendment = amendmentStatusFor(documentId, amendmentLinks);

  const duplicateGroups = useMemo(() => groupDuplicateFacts(facts), [facts]);
  const duplicateIndex = useMemo(() => duplicateGroupIndex(duplicateGroups), [duplicateGroups]);
  // Conflicting duplicate groups that involve at least one fact of THIS
  // filing, surfaced above the columns so the finding is not buried in a fact
  // card. Presentation only: grouping and status come from lib/facts.
  const conflictGroups = useMemo(
    () =>
      duplicateGroups.filter(
        (group) =>
          group.status === "conflicting" &&
          group.records.some(
            (record) => documentIdBySpanId[record.fact.source_span_id] === documentId,
          ),
      ),
    [duplicateGroups, documentIdBySpanId, documentId],
  );

  const integrityFailureBySpanId = useMemo(
    () => new Map(integrityFailures.map((failure) => [failure.spanId, failure])),
    [integrityFailures],
  );
  const ownIntegrityFailures = useMemo(
    () => integrityFailures.filter((failure) => documentIdBySpanId[failure.spanId] === documentId),
    [integrityFailures, documentIdBySpanId, documentId],
  );

  const docFacts = useMemo(
    () => facts.filter((record) => documentIdBySpanId[record.fact.source_span_id] === documentId),
    [facts, documentIdBySpanId, documentId],
  );

  // Only target spans are hash-verified before reaching this component (see
  // loadReaderData); any span attributed to this document is one of those.
  const verifiedSpanCount = useMemo(
    () => spans.filter((span) => documentIdBySpanId[span.id] === documentId).length,
    [spans, documentIdBySpanId, documentId],
  );

  useEffect(() => {
    const ms = typeof performance !== "undefined" ? performance.now() : 0;
    recordTiming("reader.load", ms, { documentId });
    if (verifiedSpanCount > 0) {
      recordTiming("reader.first_verified_span", ms, { documentId, count: verifiedSpanCount });
    }
    // Re-run when the document changes (component can stay mounted across
    // client-side navigation — see the reducer note below).
  }, [documentId, verifiedSpanCount]);

  // Only honour a deep-linked span that belongs to this document; a foreign
  // span id from the URL must never select or scroll cross-document evidence.
  const deepLinkedSpanId =
    initialSpanId && documentIdBySpanId[initialSpanId] === documentId ? initialSpanId : null;
  const deepLinkedSectionId = deepLinkedSpanId
    ? (spansById.get(deepLinkedSpanId)?.span.section_id ?? null)
    : null;

  const initialActiveSectionId = deepLinkedSectionId ?? ownSections[0]?.id ?? null;

  // Single reducer for selection, outline focus, and the notes overlay, keyed
  // by documentId (see lib/reader-state.ts). Without a key={documentId}
  // remount at the page level, this component instance can stay mounted
  // across a client-side navigation to a different filing; when that happens
  // state.documentId no longer matches the documentId prop, so a "reset"
  // action is dispatched during render (an established React pattern for
  // adjusting state from a prop change) to derive fresh state for the new
  // document before anything paints.
  const [state, dispatch] = useReducer(
    readerReducer,
    undefined,
    (): ReturnType<typeof initReaderState> =>
      initReaderState(documentId, initialActiveSectionId, deepLinkedSpanId),
  );
  if (state.documentId !== documentId) {
    dispatch({
      type: "reset",
      documentId,
      activeSectionId: initialActiveSectionId,
      selectedSpanId: deepLinkedSpanId,
    });
  }
  const { activeSectionId, selectedSpanId, notes } = state;

  useEffect(() => {
    if (!deepLinkedSpanId || !deepLinkedSectionId) return;
    const section = globalThis.document?.getElementById(`section-${deepLinkedSectionId}`);
    if (!section) return;
    const citation = section
      .querySelector(`button.span-mark[data-span-ids~="${CSS.escape(deepLinkedSpanId)}"]`)
      ?.closest(".span-cite");
    if (citation) {
      // Center short quotes, but keep the first line of a long quote below the sticky notice.
      const root = globalThis.document.documentElement;
      const padding = parseFloat(getComputedStyle(root).scrollPaddingTop) || 0;
      const fits = citation.getBoundingClientRect().height <= root.clientHeight - padding;
      citation.scrollIntoView({ block: fits ? "center" : "start" });
    } else {
      section.scrollIntoView();
    }
  }, [documentId, deepLinkedSectionId, deepLinkedSpanId]);

  const handleSelectSection = (sectionId: string) => {
    dispatch({ type: "select-section", sectionId });
    globalThis.document?.getElementById(`section-${sectionId}`)?.scrollIntoView();
  };

  // "Show in document" from the conflict summary: the same select-span action
  // a click on the citation dispatches, then scroll to and focus that span's
  // button once it has re-rendered as pressed. A nonce (not the span id)
  // drives the effect so re-activating an already selected span still jumps.
  const pendingJump = useRef<string | null>(null);
  const [jumpNonce, setJumpNonce] = useState(0);
  const handleJumpToSpan = (spanId: string) => {
    pendingJump.current = spanId;
    dispatch({ type: "select-span", spanId });
    setJumpNonce((nonce) => nonce + 1);
  };
  useEffect(() => {
    const spanId = pendingJump.current;
    if (!spanId) return;
    pendingJump.current = null;
    const target = [
      ...(globalThis.document?.querySelectorAll<HTMLButtonElement>("button.span-mark") ?? []),
    ].find((button) => button.dataset.spanIds?.split(" ").includes(spanId));
    if (!target) return;
    target.scrollIntoView({ block: "center" });
    target.focus({ preventScroll: true });
  }, [jumpNonce]);

  const describeAnchor = (anchor: NoteAnchor): string => {
    if (anchor.kind === "section") {
      return `Section: ${sectionsById.get(anchor.id)?.title ?? anchor.id}`;
    }
    const span = spansById.get(anchor.id);
    const section = span ? sectionsById.get(span.span.section_id) : undefined;
    return `Span in ${section?.title ?? anchor.id}`;
  };

  const noteAnchor: NoteAnchor | null = selectedSpanId
    ? { kind: "span", id: selectedSpanId }
    : activeSectionId
      ? { kind: "section", id: activeSectionId }
      : null;

  const filingHref = (id: string) =>
    `/reader/${encodeURIComponent(id)}${evidenceScope ? `?${new URLSearchParams({ as_of: evidenceScope.as_of, ...(documentVersionIdByDocumentId[id] ? { document_version_id: documentVersionIdByDocumentId[id] } : {}), corpus_version_id: evidenceScope.corpus_version_id ?? "" })}` : ""}`;
  if (!document) return null;

  return (
    <>
      <header className="reader-header">
        <h2>
          {document.form ?? "Filing"} — {document.accession}
        </h2>
        <p>
          Period {formatPeriodRange(document)} · Published {document.published_at.slice(0, 10)}
        </p>
      </header>

      {!historyComplete && (
        <aside className="reader-banner reader-banner-history" role="status">
          <span>
            Related history incomplete. Amendment and duplicate comparisons cover only the loaded
            filings.
          </span>
          {loadRelatedHref && (
            <Link className="reader-banner-action" href={loadRelatedHref}>
              Load related filings
            </Link>
          )}
        </aside>
      )}
      {historyComplete && amendment.kind === "superseded" && (
        <aside className="reader-banner superseded" aria-label="Amendment notice">
          <span aria-hidden="true">&#9888;</span> <strong>Superseded.</strong> This filing was
          amended and restated by{" "}
          <Link href={filingHref(amendment.byDocumentId)}>
            {documentsById.get(amendment.byDocumentId)?.form ?? "an amendment"} (
            {documentsById.get(amendment.byDocumentId)?.accession})
          </Link>
          . Values here may no longer be authoritative.
        </aside>
      )}
      {historyComplete && amendment.kind === "amendment" && (
        <aside className="reader-banner" aria-label="Amendment notice">
          <strong>Amendment / restatement.</strong> This filing amends{" "}
          <Link href={filingHref(amendment.amendsDocumentId)}>
            {documentsById.get(amendment.amendsDocumentId)?.form ?? "the original filing"} (
            {documentsById.get(amendment.amendsDocumentId)?.accession})
          </Link>
          .
        </aside>
      )}
      {ownIntegrityFailures.length > 0 && (
        <aside className="reader-banner citation-error" role="alert">
          <span aria-hidden="true">&#9888;</span> <strong>Citation integrity error.</strong>{" "}
          {ownIntegrityFailures.length === 1
            ? "1 cited source span"
            : `${ownIntegrityFailures.length} cited source spans`}{" "}
          in this filing failed offset or hash verification and{" "}
          {ownIntegrityFailures.length === 1 ? "is" : "are"} not highlighted or quoted.
        </aside>
      )}

      {conflictGroups.length > 0 && (
        <ConflictSummary
          groups={conflictGroups}
          amendmentLinks={amendmentLinks}
          documentId={documentId}
          spansById={spansById}
          sectionsById={sectionsById}
          documentsById={documentsById}
          documentIdBySpanId={documentIdBySpanId}
          integrityFailureBySpanId={integrityFailureBySpanId}
          filingHref={filingHref}
          onJump={handleJumpToSpan}
        />
      )}

      <div className="reader-layout">
        <OutlineNav model={outline} activeId={activeSectionId} onSelect={handleSelectSection} />
        <main id="main-content" tabIndex={-1} aria-label="Document reader">
          <DocumentPane
            sections={ownSections}
            spans={spans}
            selectedSpanId={selectedSpanId}
            onSelectSpan={(spanId) => dispatch({ type: "select-span", spanId })}
          />
        </main>
        <aside className="evidence-panel" aria-label="Evidence details">
          <FactPanel
            facts={docFacts}
            spansById={spansById}
            sectionsById={sectionsById}
            documentsById={documentsById}
            documentIdBySpanId={documentIdBySpanId}
            integrityFailureBySpanId={integrityFailureBySpanId}
            duplicateIndex={duplicateIndex}
            amendmentLinks={amendmentLinks}
            selectedSpanId={selectedSpanId}
            historyComplete={historyComplete}
          />
          <NotesPanel
            notes={notes}
            anchor={noteAnchor}
            anchorLabel={noteAnchor ? describeAnchor(noteAnchor) : "nothing selected"}
            onAdd={(anchor, body) => dispatch({ type: "add-note", anchor, body })}
            onRemove={(noteId) => dispatch({ type: "remove-note", noteId })}
            describeAnchor={describeAnchor}
          />
        </aside>
      </div>
    </>
  );
}

interface ConflictSummaryProps {
  groups: DuplicateFactGroup[];
  amendmentLinks: AmendmentLink[];
  documentId: string;
  spansById: Map<string, SourceSpanRecord>;
  sectionsById: Map<string, SectionRecord>;
  documentsById: Map<string, DocumentMeta>;
  documentIdBySpanId: Record<string, string>;
  integrityFailureBySpanId: Map<string, CitationIntegrityFailure>;
  filingHref: (documentId: string) => string;
  onJump: (spanId: string) => void;
}

function joinPlainly(parts: string[]): string {
  if (parts.length <= 1) return parts.join("");
  return `${parts.slice(0, -1).join(", ")} and ${parts[parts.length - 1]}`;
}

/**
 * Top-of-reader summary of inconsistent duplicate values. It is present at
 * initial render, so it is a labelled region with a heading, not a live
 * alert. Each location in this filing gets a control that activates its span
 * exactly as clicking the citation would; the detailed comparison table stays
 * in the fact card.
 */
function ConflictSummary({
  groups,
  amendmentLinks,
  documentId,
  spansById,
  sectionsById,
  documentsById,
  documentIdBySpanId,
  integrityFailureBySpanId,
  filingHref,
  onJump,
}: ConflictSummaryProps) {
  const metrics = groups.map((group) => {
    const own =
      group.records.find(
        (record) => documentIdBySpanId[record.fact.source_span_id] === documentId,
      ) ?? group.records[0];
    return own?.fact.label ?? own?.fact.concept ?? "A reported fact";
  });
  // A difference fully explained by an amendment is a restatement, not an
  // inconsistency; it is labelled the way the fact card labels it.
  const kinds = groups.map((group) => conflictKind(group, documentIdBySpanId, amendmentLinks));
  const conflictMetrics = metrics.filter((_, index) => kinds[index] === "conflict");
  const restatedMetrics = metrics.filter((_, index) => kinds[index] === "restatement");
  const onlyRestatements = conflictMetrics.length === 0;

  return (
    <section
      className={
        onlyRestatements ? "conflict-summary conflict-summary-restated" : "conflict-summary"
      }
      aria-labelledby="conflict-summary-heading"
    >
      <h2 id="conflict-summary-heading">
        {onlyRestatements ? (
          <>
            <span aria-hidden="true">&#8505;</span> Restated by amendment:{" "}
            {joinPlainly(restatedMetrics)}
          </>
        ) : (
          <>
            <span aria-hidden="true">&#9888;</span> Conflicting values:{" "}
            {joinPlainly(conflictMetrics)}
            {restatedMetrics.length > 0 && (
              <>; restated by amendment: {joinPlainly(restatedMetrics)}</>
            )}
          </>
        )}
      </h2>
      {groups.map((group, groupIndex) => {
        const locations = group.records.map((record) => {
          const spanId = record.fact.source_span_id;
          const span = spansById.get(spanId);
          const section = span ? sectionsById.get(span.span.section_id) : undefined;
          const recordDocumentId = documentIdBySpanId[spanId];
          const recordDocument = recordDocumentId ? documentsById.get(recordDocumentId) : undefined;
          const inThisFiling = recordDocumentId === documentId;
          return {
            id: record.id,
            spanId,
            value: `${formatScaledValue(record.fact)} ${record.fact.unit}`,
            // Sibling filings' sections are not loaded; name the filing instead.
            sectionTitle: section?.title ?? null,
            form: recordDocument?.form ?? "another filing",
            recordDocumentId,
            inThisFiling,
            jumpable: inThisFiling && span !== undefined && !integrityFailureBySpanId.has(spanId),
          };
        });
        const whereOf = (location: (typeof locations)[number]) =>
          [location.sectionTitle, location.inThisFiling ? null : `the ${location.form}`]
            .filter(Boolean)
            .join(", ") || "an unknown section";
        const sentence = joinPlainly(
          locations.map((location) => `${location.value} in ${whereOf(location)}`),
        );
        return (
          <div className="conflict-group" key={group.key}>
            <p>
              {kinds[groupIndex] === "restatement" ? (
                <>
                  <span className="badge badge-info">Restated by amendment</span>{" "}
                  <strong>{metrics[groupIndex]}</strong> was restated: {sentence}.
                </>
              ) : (
                <>
                  {isRestatementGroup(group, documentIdBySpanId, amendmentLinks) && (
                    <>
                      <span className="badge badge-info">Restated by amendment</span>{" "}
                    </>
                  )}
                  <strong>{metrics[groupIndex]}</strong> is reported with{" "}
                  {new Set(locations.map((location) => location.value)).size} different values:{" "}
                  {sentence}.
                </>
              )}
            </p>
            <ul className="conflict-values">
              {locations.map((location) => (
                <li key={location.id}>
                  <span className="conflict-value">{location.value}</span>
                  <span className="conflict-where">
                    {[location.sectionTitle, location.inThisFiling ? null : location.form]
                      .filter(Boolean)
                      .join(" · ") || "Unknown section"}
                  </span>
                  {location.jumpable ? (
                    <button
                      type="button"
                      className="conflict-jump"
                      onClick={() => onJump(location.spanId)}
                    >
                      Show in document
                      <span className="visually-hidden">
                        : {location.value} in {whereOf(location)}
                      </span>
                    </button>
                  ) : location.inThisFiling ? (
                    <span className="conflict-where">
                      Citation not verified, so it is not highlighted.
                    </span>
                  ) : location.recordDocumentId ? (
                    <Link className="conflict-jump" href={filingHref(location.recordDocumentId)}>
                      Open {location.form}
                      <span className="visually-hidden"> filing reporting {location.value}</span>
                    </Link>
                  ) : null}
                </li>
              ))}
            </ul>
          </div>
        );
      })}
    </section>
  );
}
