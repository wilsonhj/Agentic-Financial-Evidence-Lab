# Table row anchors

Starting with `fel-parser/1.2.0`, filing ingestion keeps `tables_meta.rows`
as arrays of cell strings and writes row anchors to `source_spans`. The span
ID is UUIDv5 with the document-version-scoped table UUID as namespace and
`row|<index>` as name. The zero-based index counts stored body rows, including
empty rows, not the separate header. Equal rows therefore have distinct IDs.

The parser captures character offsets at the row tags, trims outer whitespace
and hashes the exact canonical slice. It skips empty rows, rows outside the
table's section and slices that contain text not in the direct cells (for
example, a nested table's contents) or text that the filing hides from its
reader. A row that one non-nil inline fact fills exactly is the exception: it
keeps its anchor even if the filing hides it, so a row item may hold a hidden
figure. Such a fact has a span in any case, and without the row's anchor
retrieval would take that span for prose. A nil fact has no span, and a hidden
row that it fills has no anchor. Inner rows are independent. Paragraphs and
inline facts covering exactly the same range share the span.

Pass the stored arrays through unchanged. As for passages, supply each span's
`text` from its stored offsets into the selected version's canonical text.
Also supply `parser_version` and `sections` (`id`, `start_char`, `end_char`);
without them the span ID and section bounds checks below are skipped.
Retrieval looks up the row ID directly and rechecks offsets and the hash
against **unmodified** canonical text. It then requires the slice to lie in
the table's section and compares cell text ignoring layout whitespace.
`HASH_MISMATCH`, `OFFSET_MISMATCH`, `SECTION_MISMATCH` and `ROW_MISMATCH` mean
corrupt evidence. `UNANCHORED_TABLE_ROW` means the row has no usable or
unambiguous span, as for empty rows. Within one table,
verified array rows must have disjoint slices in body order. Both sides of a
conflict are rejected as `ROW_ORDER_CONFLICT`, which stops keyword publication.
Explicit legacy references and facts can share a slice.
There is no text search fallback. Dedicated row spans are not indexed again
as passages, even if the stored row is malformed.

In filings from any `fel-parser/` version, each passage must have the ingestion
UUIDv5 for its document version and character range. If a truncated row list
leaves another span ID, `build_items` rejects it as `UNEXPLAINED_SPAN` instead
of returning prose. Generic in-memory corpus views are exempt.

The keyword build rolls back on every rejection except `UNANCHORED_TABLE_ROW`.
The embedding build leaves rejected items out and reports them in its outcome.
In a dense build, an anchored cell-array row above 8,192 UTF-8 bytes is
reported as `TABLE_ROW_TOO_LARGE` before staging. The row is never cut.
Shorter paragraphs inside it remain eligible, and keyword builds retain the
full verified row. A document with no remaining items still stops publication.

## Rollout

Before re-ingesting, run `parse_filing(raw).reader_warning` offline for
each filing. Stop rollout for any non-empty result and retain the previous
corpus pin. A row sharing an existing fact or paragraph range costs no extra
span, but a dedicated row adds one. From `fel-parser/1.3.0`, so does each
passage of prose laid out with `<div>`. Above 10,000 target spans the reader
returns 413 `READER_TOO_LARGE` even without siblings (ADR-0021 §3.3).
Unpinned readers select the latest parsed version. Ingestion preserves all
evidence and reports this warning in the job diagnostic, including on replay;
it does not raise the cap or silently truncate the filing. Passing this
preflight does not check the reader's separate byte, fact and section limits.

If the corpus already contains row anchors, rebuild the index with the
`fel-chunker/1.1.0` default. Even on the same corpus, this creates a distinct
index instead of reusing the pre-upgrade one. Keep old index IDs for replay.

For arrays without row anchors, rebuilding alone still produces
`UNANCHORED_TABLE_ROW` diagnostics. Follow
[the worker re-ingestion steps](../../workers/README.md#re-ingest-after-a-version-bump)
and build a new index on the new corpus version. No database migration or
in-place updates are needed.
