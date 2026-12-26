# Searching numeric cells

For a question such as “How much was North America goodwill on October 31,
2024?”, pass the resolved issuer as `LaneQuery.entity_id`. Company names in
text never change scope. The facts lane joins pinned items to the matching
`financial_facts` row by fact, entity, document version and source span.
Index, corpus, publication cutoff and explicit filters still apply.

For ranking, PostgreSQL splits XBRL names,
stems English words and counts distinct matches in the concept and label.
One matching word is sufficient. Dimension matches favor specific segments;
otherwise undimensioned facts get a small preference. Duration, leading
concept word and concept length help break ties. Literal cell search still
works. No provider, migration or index rebuild is needed to query an
existing index. Passage and table search are unchanged.

Explicit ISO dates, English month-day-year dates and ISO `start/end` pairs
narrow by instant, end or exact interval. Comparisons preserve start/end
pairs. A standalone calendar year adds another match, without expanding
explicit dates to their entire year. A calendar year narrows dated rows;
a fiscal year is only a hint because issuer calendars differ. Quarter and
annual wording favor roughly 91 and 365 days, respectively. These are ranking
heuristics, not fiscal-calendar resolution, synonym expansion or proof that
a value answers the question. Use explicit periods when known. Search uses
the first 4,000 input characters and up to 64 distinct English words of 2–100
letters; the separate literal fallback is limited to 512 characters. Derived
text is computed at query time, so cost depends on the scoped fact count.

The ranked trace retains fact, table and passage hits with their actual lane
ranks. Answer context prefers a fact over a table row and a table row over
a passage for the same versioned span. Distinct fact IDs sharing a printed
number retain separate slots, since their periods or dimensions can differ.
Only redundant representations are marked `duplicate_source_span`; a distinct
fact outside the budget is marked `beyond_context_budget`. The original cell,
span, offsets and hash remain the citation source. Equal values at different
spans are not presumed to be the same evidence.

For generation, accepted facts carry their concept, label and dimensions
as separate descriptive metadata keyed by item ID. These fields help
distinguish a segment from a consolidated amount. They are untrusted data,
not instructions or replacement quotes.
