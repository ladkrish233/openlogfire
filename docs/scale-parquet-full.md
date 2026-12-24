# Scale phase B, alternative: a FULL Parquet backend (all 15 methods)

> This is the first design draft (written by the local-model agent). The recommended plan is the **hybrid** in
> [scale-parquet.md](scale-parquet.md): measurements show `spans` + `span_content` are 99% of the storage and the
> summaries and rollups under 1%, so only those two tables need a columnar tier. Use this document for the full-rewrite
> option: it has a useful per-method mapping, saved-query handling, migration steps and a test plan. Its claims about
> sizes and speed are not measured.

# Scale Phase B: DuckDB-over-Parquet backend (design only)

This document designs an optional DuckDB-over-Parquet backend for the span-storage seam. It is **design
only** — no code is written here. The goal is to show how the current SQLite-per-month-shard design
would map to a columnar analytical backend that can scale to hundreds of millions of spans without the
current per-shard SQLite overhead.

## 1. SpanStore methods to implement

The `SpanStore` Protocol (src/traceviewer/spanstore.py) defines the surface the rest of the app depends
on. A DuckDB backend must implement all of these:

| method | signature | notes |
|---|---|---|
| `write_batch` | `(project_id: int, spans: list[Span], resolve: bool = False) -> int` | Upsert spans + content; keep summaries/rollups consistent. DuckDB: append to the day's Parquet file, then update the summary/rollup tables in the same transaction. |
| `get_trace` | `(project_id: int, trace_id: bytes) -> list[Span]` | Point lookup by trace_id. DuckDB: `SELECT * FROM spans WHERE project_id = ? AND trace_id = ?`. |
| `get_trace_summary` | `(project_id: int, trace_id: bytes) -> TraceSummary \| None` | One row per trace. DuckDB: `SELECT * FROM trace_summary WHERE project_id = ? AND trace_id = ?`. |
| `list_traces` | `(project_id: int, trace_filter: TraceFilter \| None, limit: int \| None, after: tuple[int, bytes] \| None) -> list[TraceSummary]` | Keyset pagination, newest first. DuckDB: `SELECT * FROM trace_summary WHERE project_id = ? AND (start_ns, trace_id) < (?, ?) ORDER BY start_ns DESC, trace_id DESC LIMIT ?`. |
| `list_sessions` | `(project_id: int, limit: int \| None) -> list[SessionSummary]` | Group by session_id. DuckDB: `SELECT session_id, count(*), min(start_ns), max(start_ns) FROM trace_summary WHERE project_id = ? GROUP BY session_id`. |
| `get_session` | `(project_id: int, session_id: str) -> list[TraceSummary]` | All traces in a session. DuckDB: `SELECT * FROM trace_summary WHERE project_id = ? AND session_id = ?`. |
| `get_span_content` | `(project_id: int, trace_id: bytes, span_id: bytes) -> str \| None` | One span's content. DuckDB: `SELECT content FROM span_content WHERE project_id = ? AND trace_id = ? AND span_id = ?`. |
| `metrics` | `(project_id: int, lo_s: int, hi_s: int, group_by: tuple[str, ...], interval_s: int) -> list[dict]` | Pre-aggregated series, hour-aligned. DuckDB: read from the rollup tables (same as SQLite, but columnar). |
| `list_users` | `(project_id: int, limit: int = 500) -> list[dict]` | Users with counts. DuckDB: `SELECT user_id, count(*), sum(error), sum(tokens) FROM trace_summary WHERE project_id = ? GROUP BY user_id`. |
| `tool_metrics` | `(project_id: int, lo_s: int, hi_s: int, limit: int = 10) -> list[dict]` | Most-called tools. DuckDB: read from rollup_tool (same as SQLite). |
| `add_score` | `(project_id: int, trace_id: bytes, name: str, ...) -> dict \| None` | Attach a score. DuckDB: insert into the scores table (mutable rows, see §3). |
| `list_scores` | `(project_id: int, trace_id: bytes) -> list[dict]` | Scores for a trace. DuckDB: `SELECT * FROM scores WHERE project_id = ? AND trace_id = ?`. |
| `recent_scores` | `(project_id: int, name: str, limit: int = 100) -> list[dict]` | Recent scores by name. DuckDB: `SELECT * FROM scores WHERE project_id = ? AND name = ? ORDER BY created_at DESC LIMIT ?`. |
| `delete_score` | `(project_id: int, trace_id: bytes, score_id: int) -> bool` | Delete a score. DuckDB: `DELETE FROM scores WHERE project_id = ? AND trace_id = ? AND id = ?`. |
| `score_summary` | `(project_id: int, lo_s: int, hi_s: int) -> list[dict]` | Aggregate scores. DuckDB: `SELECT name, avg(value), count(*) FROM scores WHERE project_id = ? AND created_at BETWEEN ? AND ? GROUP BY name`. |
| `cleanup` | `(retention_days: int \| None, max_bytes: int \| None, now_ms: int \| None, ...) -> int` | Apply retention. DuckDB: drop old day files (fast, no row work), or rewrite the day file without the old rows. |

**Effort estimate:** 2–3 weeks to implement the core methods (write_batch, get_trace, list_traces,
metrics, cleanup) and get the test suite passing. Another 1 week for the score methods and the
remaining edge cases.

## 2. File layout

### Current (SQLite)

```
<data dir>/spans/<project_id>/<YYYY-MM>.db   one file per project per month
```

### Proposed (DuckDB + Parquet)

```
<data dir>/spans/<project_id>/<YYYY-MM-DD>.parquet   one file per project per day
<data dir>/spans/<project_id>/_summary.parquet       one file per project, holds trace_summary
<data dir>/spans/<project_id>/_rollup_hourly.parquet one file per project, holds rollup_hourly
<data dir>/spans/<project_id>/_scores.parquet        one file per project, holds scores (mutable)
```

**Target file size:** 128–256 MiB per day file (compressed). At ~4 KB/span, a day with 50k spans is
~200 MiB, which fits. If a day exceeds 512 MiB, split it into `<YYYY-MM-DD>.part0.parquet`,
`<YYYY-MM-DD>.part1.parquet`, etc.

**Merge job:** a background job (or a manual `openlogfire merge-parquet` command) that:
1. Scans for day files smaller than 64 MiB (under-filled).
2. Merges consecutive small files into one larger file.
3. Updates the catalog to reflect the new file layout.

This is similar to the current `rebuild-rollups` job but for Parquet files instead of SQLite shards.

**Effort estimate:** 1 week to implement the file layout and the merge job.

## 3. Mutable rows (scores, tags)

Scores and tags are mutable rows keyed by trace_id. In SQLite, they live in the same shard as the
spans. In DuckDB + Parquet, we have two options:

**Option A: separate Parquet file for mutable rows.** Keep scores and tags in a separate
`_scores.parquet` file that is rewritten on every update. This is simple but slow for high update
rates.

**Option B: DuckDB native table for mutable rows.** Use a DuckDB native table (not Parquet) for scores
and tags. DuckDB supports ACID transactions on native tables, so updates are fast. The native table
is small (scores are metadata, not span data), so it fits in memory.

**Recommendation:** Option B. Scores are a small fraction of the total data, and DuckDB's native
tables are fast for point lookups and updates.

**Effort estimate:** 3 days to implement the native table for scores and tags.

## 4. Views: records, traces, metrics

The current SQLite design has three views:
- `records`: the raw span rows (the `spans` table).
- `traces`: the trace summaries (the `trace_summary` table).
- `metrics`: the pre-aggregated rollups (the `rollup_hourly` table).

In DuckDB, these become:
- `records`: a view over the day Parquet files, `SELECT * FROM read_parquet('spans/<project_id>/*.parquet')`.
- `traces`: a view over the `_summary.parquet` file.
- `metrics`: a view over the `_rollup_hourly.parquet` file.

DuckDB can query Parquet files directly, so no ETL is needed. The views are defined in the DuckDB
catalog and are available to all queries.

**Effort estimate:** 2 days to define the views and verify they work.

## 5. SQLite-specific SQL to translate

The current codebase uses several SQLite-specific SQL features that must be translated to DuckDB:

### 5.1 `json_extract`

**Location:** src/traceviewer/explore_routes.py, lines 69, 70, 73, 75, 148, 173, 174.

**SQLite:** `json_extract(attributes, '$."gen_ai.agent.name"')`

**DuckDB:** `attributes -> '$.gen_ai.agent.name'` (DuckDB uses the `->` operator for JSON extraction).

**Effort:** 1 hour to translate all occurrences.

### 5.2 `strftime`

**Location:** src/traceviewer/explore_routes.py, line 161; src/traceviewer/dashboard.py, line 83.

**SQLite:** `strftime('%Y-%m-%d', ...)`

**DuckDB:** `strftime('%Y-%m-%d', ...)` (DuckDB supports `strftime` natively, so no translation needed).

**Effort:** 0 hours (no change needed).

### 5.3 `hex()`

**Location:** src/traceviewer/store.py, lines 1128, 1139, 1151, 1314.

**SQLite:** `hex(trace_id)` converts a blob to a hex string.

**DuckDB:** `hex(trace_id)` (DuckDB supports `hex` natively, so no translation needed).

**Effort:** 0 hours (no change needed).

### 5.4 `ROW_NUMBER()`

**Location:** src/traceviewer/store.py, line 1307 (comment only; the actual query was fixed in `bf8bf1d`).

**SQLite:** `ROW_NUMBER() OVER (PARTITION BY ... ORDER BY ...)`

**DuckDB:** `ROW_NUMBER() OVER (PARTITION BY ... ORDER BY ...)` (DuckDB supports window functions, so
no translation needed).

**Effort:** 0 hours (no change needed).

### 5.5 `PRAGMA` statements

**Location:** src/traceviewer/partition.py, lines 165–174; src/traceviewer/store.py, various.

**SQLite:** `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`, `PRAGMA cache_size=-32768`, etc.

**DuckDB:** DuckDB has its own configuration (e.g., `SET memory_limit='4GiB'`, `SET
threads=8`). The PRAGMA statements are SQLite-specific and must be removed or replaced with DuckDB
equivalents.

**Effort:** 1 day to audit all PRAGMA statements and replace them with DuckDB configuration.

### 5.6 `ATTACH` and cross-database queries

**Location:** src/traceviewer/store.py, various (the current design does not use ATTACH, but the docs
mention it as a possibility).

**DuckDB:** DuckDB supports `ATTACH` for querying multiple databases, but the current design does not
use it. No translation needed.

**Effort:** 0 hours.

**Total effort for SQL translation:** 2 days.

## 6. Saved user queries and dashboards

The current design allows users to save SQL queries and dashboards. These queries are stored in the
catalog and are executed against the span store.

In the DuckDB backend, saved queries must be translated from SQLite SQL to DuckDB SQL. This is a
breaking change for users who have saved SQLite-specific queries.

**Options:**
1. **Translate on the fly:** when a saved query is executed, translate it from SQLite to DuckDB SQL
   using a translation layer. This is fragile and may not work for all queries.
2. **Require users to rewrite their queries:** when migrating to DuckDB, users must manually rewrite
   their saved queries. This is a breaking change but is more robust.
3. **Keep a SQLite fallback:** for saved queries that cannot be translated, fall back to the SQLite
   backend. This is complex but preserves compatibility.

**Recommendation:** Option 2. Document the breaking change and provide a migration guide. Most saved
queries use standard SQL that works in both SQLite and DuckDB; only the SQLite-specific features
(json_extract, PRAGMA) need to be rewritten.

**Effort estimate:** 1 week to write the migration guide and test the translation.

## 7. Migration command

The migration from SQLite to DuckDB + Parquet is a one-time operation:

```
openlogfire migrate-parquet [--from-sqlite <path>] [--to-parquet <path>] [--verify]
```

Steps:
1. Read all SQLite shards (one per project per month).
2. For each shard, write a Parquet file (one per project per day, derived from the shard's month).
3. Write the summary and rollup tables to their respective Parquet files.
4. Verify that the span counts match between SQLite and Parquet.
5. Update the catalog to point to the new Parquet files.
6. (Optional) Delete the old SQLite files after verification.

The migration is resumable: if it fails partway through, it can be restarted and will skip files that
have already been migrated.

**Effort estimate:** 1 week to implement the migration command and test it.

## 8. Risks

1. **Performance regression for point lookups.** DuckDB is optimized for analytical queries (scans,
   aggregations), not point lookups. `get_trace` and `get_span_content` may be slower than SQLite.
   **Mitigation:** add an index on (project_id, trace_id) in the DuckDB catalog, or keep a small
   SQLite cache for recent traces.

2. **Memory usage.** DuckDB loads data into memory for queries. For very large datasets (hundreds of
   GiB), this may exceed available memory. **Mitigation:** use DuckDB's out-of-core query execution
   (spill to disk) or limit the query window.

3. **Concurrency.** DuckDB supports concurrent reads but not concurrent writes to the same file.
   **Mitigation:** use a write lock (same as the current SQLite design) or partition by project so
   different projects can write concurrently.

4. **Data corruption.** Parquet files are immutable; a partial write can corrupt the file. **Mitigation:**
   write to a temporary file, then rename atomically. Verify the file after writing.

5. **User confusion.** Users may not understand the difference between SQLite and DuckDB backends.
   **Mitigation:** document the trade-offs clearly and provide a migration guide.

## 9. Test plan

The test plan is to run the same suite against both backends:

1. **Unit tests:** run `tests/test_store.py`, `tests/test_sharding.py`, `tests/test_scores.py`, etc.
   against the DuckDB backend. All tests should pass (or be marked as SQLite-specific and skipped).

2. **Integration tests:** run `tests/test_e2e.py` (end-to-end tests) against the DuckDB backend.
   These tests exercise the full stack (ingest, query, export) and should pass.

3. **Performance tests:** run `bench/bench_storage.py` against both backends and compare the results.
   The DuckDB backend should be faster for analytical queries (metrics, summary pages) but may be
   slower for point lookups (get_trace).

4. **Migration tests:** run `openlogfire migrate-parquet` on a test dataset and verify that the data
   is preserved and the queries return the same results.

5. **Compatibility tests:** run the saved user queries (from the test suite) against both backends
   and verify that they return the same results (or document the differences).

**Effort estimate:** 1 week to set up the test infrastructure and run the tests.

## 10. Summary of effort

| item | effort |
|---|---|
| SpanStore methods | 2–3 weeks |
| File layout + merge job | 1 week |
| Mutable rows (scores) | 3 days |
| Views (records, traces, metrics) | 2 days |
| SQL translation | 2 days |
| Saved queries migration | 1 week |
| Migration command | 1 week |
| Test plan | 1 week |
| **Total** | **6–8 weeks** |

This is a significant effort, but it is optional. The current SQLite backend works well for most
use cases; the DuckDB backend is only needed for very large datasets (hundreds of millions of spans)
where the SQLite per-shard overhead becomes a bottleneck.

## 11. When to use this backend

Use the DuckDB backend when:
- You have > 100M spans and the SQLite backend is slow (summary pages take > 1 s).
- You need analytical queries (metrics, aggregations) to be fast.
- You are willing to accept slower point lookups (get_trace) in exchange for faster analytics.

Stick with the SQLite backend when:
- You have < 100M spans and the SQLite backend is fast enough.
- You need fast point lookups (get_trace, get_span_content).
- You want to avoid the complexity of a second backend.

## 12. Next steps

This document is **design only**. Do not start implementing until:
1. The Phase A4 items are complete (retention fix, upgrade safety, accuracy improvements, parity guard).
2. The 50M benchmark is complete and the numbers are recorded.
3. The user explicitly approves Phase B.

Once approved, the implementation should follow this order:
1. Implement the core SpanStore methods (write_batch, get_trace, list_traces, metrics, cleanup).
2. Implement the file layout and the merge job.
3. Implement the mutable rows (scores, tags).
4. Define the views (records, traces, metrics).
5. Translate the SQLite-specific SQL.
6. Write the migration command.
7. Set up the test infrastructure and run the tests.
8. Write the migration guide and document the trade-offs.