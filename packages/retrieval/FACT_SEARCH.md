# Searching numeric cells

For a question such as “How much was North America goodwill on October 31,
2024?”, pass the resolved issuer as `LaneQuery.entity_id`. Company names in
text never change scope. The facts lane joins pinned items to the matching
`financial_facts` row by fact, entity, document version and source span.
Index, corpus, publication cutoff and explicit filters still apply. The
REST `periods` filter accepts exact indexed keys (`YYYY-MM-DD` or
`YYYY-MM-DD/YYYY-MM-DD`) as well as existing year, quarter, half-year and
month labels. An instant does not match a duration ending that day.

For ranking, PostgreSQL splits XBRL names, stems English words and counts
distinct matches in the concept and label. A fact is found when its tag has at
least one word of the question. “Net”, “gross”, “total”, “other”, “current” and
“noncurrent” count for the score, but none of them finds a tag on its own: “net
income” does not ask for net sales. A fact is also found by its literal cell text.
No provider, migration or index rebuild is needed to query an existing index.
Passage and table search are unchanged.

Facts are ranked by one score, which is a sum:

- one point for each metric word matched, plus the matched share of the
  concept's words, plus 0.15 when its first word matches;
- for each dimension, plus the matched share of the member's words when the
  question names it, or minus one when it does not. A consolidated amount
  therefore precedes its segments unless the question names a segment. The
  first word alone of an issuer's own member does not name it, because it is
  often the brand; nor do two words that begin three or more of its members.
  The issuer's name itself is not available to this query. The standard “operating segments” member costs only 0.1
  beside another dimension, where filers add it to a named segment;
- one point when the literal cell text matches, and one when the period ends on
  a date in the question. A date range must also match the start, within 14
  days; a balance matches either end of the range. A period that ends within a range
  of more than a year gets a quarter of a point;
- half a point each for the year, the fiscal quarter, the length of the
  period (in months or weeks; a balance at the fiscal year end
  counts as annual, if it is in a year the question names) and the filing date.

**Dates in question text are hints, never filters.** A specific period
does not give the same year bonus to unrelated periods. “Due 2030” names
an instrument, “filed February 15, 2025” a filing, “2020 to 2024” and
“since 2021” every year in the range, and “December 31, 2024 and 2023” both
dates. Two dates joined by “to”, a dash or “between … and” are one range with its
own start, end and length, so two ranges in one question do not mix. The first
date may omit the year (“January 1 to June 30, 2024”). They are two dates, not a
range, when the first is the last day of a month and the second at most a year
later, or when the question asks for a change or comparison (“How did revenue
change from … to …”) and names no other period. A range of more than a year names
every year in it, and full years unless the question names another length, as in
“quarterly revenue from … to …”. A quarter
keeps the year named beside it, so “Q1 2024 vs Q3-2023” does not favor
Q3 2024. A year alone favors the full year. A period belongs to the year of
the day 15 days before its end, because 52-week years can end in early January;
with the word “calendar”, a balance belongs to the year of its own date, and years
and quarters end in December and not with the issuer's fiscal year.
An impossible date such as February 31 returns nothing. Use `LaneQuery.periods`
to filter.

The fiscal year and quarter numbers come from the month in which the issuer's
reported full years end. When no full year is in scope, the quarter number is
not used, so “Q1” and “Q3” then rank alike. A fourth quarter is usually not
reported as a fact; the full year comes first instead.

A fiscal year has the name of the calendar year in which it ends, except on
the retail calendar: 52 or 53 weeks from the Sunday or Monday nearest
February 1. A retailer's year ended January 31, 2026 is fiscal 2025. The
name on the filing's cover is not stored, so this is an inference: it needs a
year in scope that starts on February 2 to 4. For any issuer whose year ends
in January, the other reading gets half the bonus and so follows next. Use
the exact period key when the year must be certain.

Equal scores are ordered by: the first copy of each fact before its repeats
(canonical before `duplicate_of`, then the newest filing within the cutoff, so
a restated value precedes the value it replaced); the latest period end; full
years, then quarters, then other lengths; the newest filing; concept and
dimensions; and last the item id.

These are ranking heuristics, not proof that a value answers the question.
There is no synonym expansion beyond EPS (also “net income per share” and “net loss
per share”), R&D, SG&A, “net sales” and “net revenue” (revenue), “United States” and some standard tags. Each tag is matched under
several names by the same rule, and the best match counts: its own words; for five
kinds of tag the plain name (revenue, cost of revenue, deferred revenue, consolidated
net income or loss for `ProfitLoss`, just below `NetIncomeLoss`, and the metric without
“at carrying value”); and for revenue and deferred revenue the name
with “from contracts with customers”. The own words of an “at carrying value” tag
count only when the question has all of them, because people say “carrying value”
of any metric. Otherwise
“free cash flow”, “capital expenditures” or “tax provision” match only on the
words they share with a tag. A segment tagged under another name is not found
by the printed name. If the requested segment or period is not reported, the
nearest fact still ranks first, so check its concept, period and dimensions.

Search uses the first 4,000 input characters and up to 64 distinct English
words of 2–100 letters; the separate literal fallback is limited to 512
characters. Words are compared once per distinct concept and dimension set at
query time, but every scoped fact is read, so cost grows with the number of
facts of the issuer.

The ranked trace retains fact, table and passage hits with their actual lane
ranks. Answer context prefers a fact over a table row and a table row over
a passage for the same versioned span. Distinct fact IDs sharing a printed
number retain separate slots, since their periods or dimensions can differ.
Only redundant representations are marked `duplicate_source_span`; a distinct
fact outside the budget is marked `beyond_context_budget`. Fused ranks decide
where facts stand among passages and tables; the facts lane's own order then
decides which fact takes each of those places, because every other lane sees a
fact only as a bare number. On equal fused scores a fact precedes text. A table row matches the lexical and the tables lane
with the same text, so for a short question rows could fill every place:
therefore each row in the context follows at least as many facts, while the
facts lane has any left. There is one exception, for a metric that the issuer
prints but does not tag: when the best fact is only a partial match, one row that has
every word of the question and ends in a number goes first. A fact is a full match when
its tag begins with a word of the question and has them all, counting the words of its
segment; if the question says “total”, the tag must also have no other words, since
long-term debt is only a part of total debt. The same choice is made before `fused_top_k` cuts the
list, so a small `top_k` keeps the best facts too. With `top_k=1` a passage that
two lanes rank first can still take the only place. The trace keeps the fused
ranks. The original cell,
span, offsets and hash remain the citation source. Equal values at different
spans are not presumed to be the same evidence.

For generation, accepted facts carry their concept, label and dimensions
as separate descriptive metadata keyed by item ID. These fields help
distinguish a segment from a consolidated amount. They are untrusted data,
not instructions or replacement quotes.
