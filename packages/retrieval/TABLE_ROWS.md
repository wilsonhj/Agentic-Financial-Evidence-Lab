# Table row anchors

Starting with `fel-parser/1.2.0`, filing ingestion keeps `tables_meta.rows`
as arrays of cell strings and writes row anchors to `source_spans`. The span
ID is UUIDv5 with the document-version-scoped table UUID as namespace and
`row|<index>` as name. The zero-based index counts stored body rows, including
empty rows, not the separate header. Equal rows therefore have distinct IDs.

The parser captures character offsets at the row tags, trims outer whitespace
and hashes the exact canonical slice. It skips empty rows, rows outside the
table's section and slices that contain text not in the direct cells (for
example, a nested table's contents). Inner rows are independent. Paragraphs
and inline facts covering exactly the same range share the span.

Pass the stored arrays through unchanged. As for passages, supply each span's
`text` from its stored offsets into the selected version's canonical text.
Retrieval looks up the row ID directly, checks section and supplied document
metadata, and compares cell text ignoring layout whitespace. It rechecks
offsets and the hash against **unmodified** canonical text. Within one table,
verified array rows must have disjoint slices in body order. Both sides of a
conflict are rejected; explicit legacy references and facts can share a slice.
There is no text search fallback. Dedicated row spans are not indexed again
as passages, even if the stored row is malformed.

When building a keyword index from persisted `fel-parser/1.2.0` filings,
each passage must have the ingestion UUIDv5 for its document version and
character range. If a truncated row list leaves an unexplained span ID, the
build rolls back instead of publishing that span as prose. This check does
not apply to other parser versions or generic in-memory corpus views.

## Rollout

If the corpus already contains row anchors, rebuild the index with the
`fel-chunker/1.1.0` default. Even on the same corpus, this creates a distinct
index instead of reusing the pre-upgrade one. Keep old index IDs for replay.

For arrays without row anchors, rebuilding alone still produces
`UNANCHORED_TABLE_ROW` diagnostics. Follow
[the worker re-ingestion steps](../../workers/README.md#re-ingest-after-a-version-bump)
and build a new index on the new corpus version. No database migration or
in-place updates are needed.
