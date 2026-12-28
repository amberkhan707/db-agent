# Stage 3 · SQL validation evaluation

**Question** — Agar SQL syntactically valid hai lekin forbidden field WHERE clause mein hai, toh kya database call rukegi?

**Result** — Haan. Offline cases ne projection, filter, aggregate, join aur ordering ke references check kiye. [Validator](../../backend/tools/sql_validation.py) submitted text ko PostgreSQL syntax tree mein parse karta hai. Approved subset se nayi SQL banata hai. Values psycopg parameters mein jaati hain.

| Field | Details |
|---|---|
| Options | Keyword checks, LLM reviewer, PostgreSQL parser + deterministic rules |
| Selected | pglast 7.25, PostgreSQL 17 grammar, reviewed catalog, database read-only role |
| Reason | Tables, aliases, columns aur join keys ko explicitly resolve kar sakte hain. Runtime par model call ki zarurat nahi hai. |
| Limits | 8,192 SQL characters, 4 tables, 32 projections, 10,000 rows default cap, 15 seconds, 2,000,000 bytes compact JSON header + rows |
| Allowed | Single SELECT, explicit fields, simple comparisons, IS NULL, boolean filters, DISTINCT, GROUP BY, ORDER BY, LIMIT, reviewed INNER / LEFT equijoins, count, sum, min, max, avg aur aggregate FILTER |
| Rejected | Writes, stacked queries, unrestricted wildcards, unreviewed relations, ambiguous fields, comments, locks, SELECT INTO, arbitrary functions, CTEs, subqueries aur set operations |
| Measurement | 8/8 blocked harness requests, 0 unauthorized DB opens. 12/12 local synthetic reference checks. Median dispatch 26.13 ms, fresh reader connection included. |
| Cost | 0 real model calls, 0 model tokens, projected model cost USD 0. Infrastructure cost unmeasured. |

[Unit cases](../../tests/unit/test_sql_validation.py) aur [runtime tests](../../tests/unit/test_tool_session.py) parser, permissions, budget, error handling aur output boundaries cover karte hain. Keyword-only aur LLM alternatives par comparative measurements nahi liye. Future LLM reviewer semantic fit assess kar sakta hai. Execution authority deterministic gate ke paas rahegi.

## Fixed reference queries

[Harness](../../evals/harness/tool_safety.py) ne [synthetic fixture](synthetic_data_eval.md) par handwritten SQL aur independent expected values use kiye. Output reducers Python mein hain. Sirf aggregate checks [report](../../evals/results/stage3_tools_20261228.json) mein save hote hain.

| Case | Expected aur actual match |
|---|---|
| Q1 · INV01 status | Latest status SYN_ON since 28 Dec 06:00 IST |
| Q2 · 16:00–17:00 alarms | 3 occurrences, 1 distinct notification |
| Q3 · Asset list | 3 expected IDs |
| Q4 · INV02 last 50 | 50 timestamps, 12:55 se 17:00, 3 signal columns, 1 NULL cell |
| Q5 · INV01 reactive power | 27 Dec 22:00–23:00 ke 12 raw values aur kVAr units match |
| Q6 · Morning active power | 72 timestamps, 71 paired. INV02 ka 09:00 gap preserved |
| Q7 · STATCOM since 06:00 | 05:55 ka prior state OFF. 109 ON samples, 2 OFF → ON transitions |
| Q8 · INV01 setpoint below measured | 28 Dec midnight se 17:00 inclusive, 205 slots mein 33 timestamps |
| Four extra checks | Asset aliases, duplicate conflict, quality 0 aur 13 general events |

**Scope** — 20/20 component checks ka score natural-language accuracy establish nahi karta. Semantic correctness, unit compatibility, safe handling of duplicate values before a pivot aur actual plant mappings alag checks hain. Candidate joins ko business owner se verify karna baaki hai. SQL grammar intentionally limited hai. Supported structure ke andar type mismatch ho toh PostgreSQL query reject kar sakta hai. Result cap current internal payload ke liye hai. CSV size, latest-data ordering aur UI preview Stage 6 mein separately verify honge.
