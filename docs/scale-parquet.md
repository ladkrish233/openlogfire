# Scale step B: an optional DuckDB-over-Parquet tier (design; spike passed)

Status: design for issue #27, step B. The spike ran on 2026-12-28 and **passed every go rule** (results below); the
tier itself is not built yet.

## Spike results (2026-12-28)

50 million synthetic spans over 7 UTC days, one sorted ZSTD Parquet file per day (row groups of 128k), message bodies
for one day in a separate file (1 KB of incompressible bytes per span, row groups of 2k), DuckDB 2.0.1 with 8 threads
and an 8 GB memory limit, on the same 16-thread NVMe desktop as docs/perf. Script: `bench/parquet_spike.py` (needs `duckdb`; not part of the
package).

| Measurement | Result | Go rule | SQLite today |
|---|---|---|---|
| open one trace by id (day known from the summary), p50 / p95 | 12.7 / 18.2 ms | p95 under 100 ms: **go** | 1.4 / 1.7 ms |
| fetch one span's message body, p50 / p95 | 27.0 / 30.3 ms | - | about 1 ms |
| `GROUP BY service_name`, 24 h / 7 d | 6.8 / 27.3 ms | 7 d under 5 s: **go** | grows with spans |
| `attributes LIKE '%needle%'` over 7 d (50M rows) | 107 ms | informational | about 70 ms per million rows |
| agent JSON aggregation (`json_extract_string`) over 7 d | 361 ms | informational | - |
| analytic columns on disk | 23 MB per million spans | informational | (bodies dominate) |
| write speed (one day compacted) | 726,000 spans/s | above 6,700/s: **go** | - |

Reading: a cold trace opens about 10x slower than a hot one (still under 20 ms), and scans over a week of 50M spans
stay well under a second, where SQLite needs seconds. Message bodies keep their size (already compressed), so the gain
is scan speed and whole-day deletion, as predicted. The bodies file should use even smaller row groups (or a per-day
index) to bring the 27 ms body fetch down.

## Why

Step A (retention + hourly rollups) made the summary pages independent of span count. What still grows linearly with
data is everything that reads raw spans: the SQL Workbench, the Live list over long windows, `get_trace` on a very
large shard, shard file size (4.6 GB per million spans after zlib) and backup size. Logfire keeps spans as Parquet
files and queries them with a columnar engine; the closest thing that fits one container is DuckDB over Parquet.

## Built and measured (2026-12-29)

The hybrid tier is built (coldstore.py, coldquery.py). `bench/parquet_spike.py` at 100M spans: trace open p95 15.7 ms,
7-day group-by 49 ms, text search 211 ms, 736k spans/s written. `bench/cold_bench.py`, end to end through the Store at 2M
spans over 29 days (1.5M moved): 33k spans/s compaction, cold trace open 3.4 ms p50 (0.08 hot), cold body 2.0 ms (a
per-day trace-id index picks the one file), 30-day Workbench queries 250-310 ms on DuckDB (SQLite: 190-940 ms), full
restore 17 s, every sampled trace and every query answer identical before and after.

Found while building: DuckDB's sqlite extension carries its own SQLite library, and two SQLite copies opening the same
file in one process defeat each other's POSIX locks (the benchmark died with SIGBUS). Cold Workbench queries therefore
run in a child process; a test asserts the server process never maps the extension.

## Key observation: only two tables are big

A shard (`partition.py`) holds `spans`, `span_content`, `trace_summary`, `session_summary` (a view), `trace_tag`,
`score`, `rollup_*`. Measured with SQLite's `dbstat` on 300k synthetic spans (bench generator, 37k traces, five monthly
shards, the split was the same in each):

| Table | Share of the shard |
|---|---|
| `span_content` (zlib message bodies) | 88.4% |
| `spans` | 8.3% |
| `idx_spans_service` + `ux_content` | 2.2% |
| `trace_summary` + its indexes | 0.8% |

(The rollup tables add under 6 MiB at 10M spans, docs/perf/scale-step-a.md.) **`spans` + `span_content` are 99% of the
storage; the summaries and rollups are under 1%.** Two consequences:

1. Moving only those two tables to Parquet leaves everything the pages read in fast SQLite.
2. **Parquet will not make the data much smaller.** The dominant column is already compressed text, and ZSTD on top of
   zlib gains little. Real message bodies differ from the synthetic ones, but the point stands: the win from a columnar
   tier is scan speed on the analytic columns (the 8%) and constant-time deletion of old days, not disk space. Keep the
   analytic columns and the message bodies in **separate Parquet files** so a scan never drags bodies through memory.

So there are two ways to build the backend:

| | Full Parquet backend | Hybrid (recommended) |
|---|---|---|
| Parquet holds | spans, content, summaries, rollups | only `spans` and `span_content` of closed days |
| SQLite keeps | catalog only | catalog, `trace_summary`, `trace_tag`, `score`, `rollup_*` and a hot tier of recent spans |
| Methods to rewrite | all 15 | 4 (`write_batch`, `get_trace`, `get_span_content`, `cleanup`) plus the SQL Workbench views |
| Keyset pagination, filters, sessions, users, scores, metrics | rewritten on Parquet | unchanged (already indexed in SQLite, already fast) |
| Risk | high: new pagination, new mutable-row story | low: the summary path that step A just hardened stays |

The hybrid is a tiering scheme: **hot** = today's SQLite shard for recent days; **cold** = Parquet for older days. A
background job moves a closed day from SQLite to Parquet and deletes it from SQLite.

## Layout

```
<data dir>/traces.db                                  catalog (unchanged)
<data dir>/spans/<project>/<YYYY-MM>.db               shard: summaries, rollups, scores, tags + HOT spans (last N days)
<data dir>/cold/<project>/<YYYY-MM-DD>/spans-<n>.parquet     COLD analytic columns, sorted by (trace_id, start_ns)
<data dir>/cold/<project>/<YYYY-MM-DD>/content-<n>.parquet   COLD message bodies, same order
```

- Two file families per project and UTC day: `spans-<n>.parquet` (the analytic columns, small, ~8% of the bytes) and
  `content-<n>.parquet` (`trace_id`, `span_id`, `content`, `content_bytes`, ~88%). ZSTD, row groups of ~128k rows for
  spans and ~2k rows for content, both sorted by `trace_id` so one trace sits in one row group; row-group min/max
  statistics plus bloom filters on `trace_id` let DuckDB fetch a trace by reading one row group. **measure** (the main
  risk: see below).
- `spans-*` columns are exactly the `spans` columns. `content` keeps the zlib bytes as they are today (a BLOB column,
  no recompression, no migration cost); only if the spike shows a real gain would plain text + ZSTD be worth it.
- `trace_summary.start_ns` already says which day a trace belongs to, so a read knows the tier without probing.

## Write path and compaction

1. Unchanged: the per-project writer thread writes spans, summaries and rollups into the shard in one transaction.
2. New job (scheduler, hourly): for each project and each day older than `OPENLOGFIRE_HOT_DAYS` (default 2) that has
   not been compacted: stream that day's rows out of `spans`/`span_content` ordered by `(trace_id, start_ns)` into
   Parquet files, write to a `.tmp` name, `fsync`, rename, record the day in a catalog table `cold_days`, and only
   then delete those rows from SQLite (short transactions) and let SQLite reuse the space.
3. A trace that is still receiving spans after its day was compacted (late spans) goes to the hot tier and is merged
   on read by `trace_id`. A later compaction pass writes an extra file for that day; a monthly merge job rewrites
   small files. Crash safety: a day is "cold" only once it is in `cold_days`; reads use SQLite for any day not in
   that table, so an interrupted compaction never loses or duplicates rows.

## The 15 `SpanStore` methods

| Method | Hybrid |
|---|---|
| `write_batch` | unchanged (writes the hot tier) |
| `get_trace` | summary says the day; hot -> SQLite as today; cold -> DuckDB `SELECT ... WHERE trace_id = ?` on that day's files; merge late spans from hot |
| `get_trace_summary`, `list_traces`, `list_sessions`, `get_session`, `list_users` | unchanged (read `trace_summary`) |
| `get_span_content` | hot -> SQLite; cold -> Parquet (`content` column of one row) |
| `metrics`, `tool_metrics` | unchanged (read `rollup_*`) |
| `add_score`, `list_scores`, `recent_scores`, `delete_score`, `score_summary` | unchanged (`score` table stays in SQLite: Parquet cannot be edited in place) |
| `cleanup` | whole cold days older than the cutoff are deleted as files (constant time); row-level trimming for error-days stays on `trace_summary` + hot rows; a partially retained cold day is rewritten (rare, one day) |

## SQL Workbench (`records`, `traces`, `metrics`)

`sqlquery.py` builds the `records`/`traces` views with `ATTACH` over the shard files and a `lower(hex())` projection.
With DuckDB the views become:

```sql
CREATE VIEW records AS
  SELECT lower(hex(trace_id)) AS trace_id, ... FROM read_parquet('<cold>/<project>/*/spans-*.parquet')
  UNION ALL
  SELECT ... FROM sqlite_scan('<shard>.db', 'spans');      -- hot tier, via DuckDB's sqlite extension
```

with the time window turned into a day-directory filter first (`WHERE start_ns >= ?` plus Hive-style day pruning).
The authorizer (read-only, one statement, timeout) maps to DuckDB's `enable_external_access=false`, a read-only
connection, `statement_timeout`-style interrupt (`conn.interrupt()` from a timer) and a memory/thread limit.

## SQLite-specific SQL to translate

Inventory of SQL that runs through the query layer (file and constant, lines as of the `scale` branch):

| Where | SQLite construct | DuckDB equivalent |
|---|---|---|
| `explore_routes.py` AGENTS_SQL, AGENT_USAGE_SQL, MODELS_SQL, ERRORS_SQL, `_agent_runs_sql` | `json_extract(attributes, '$."a.b"')` | the same call works (JSON extension, same path syntax); verify quoting |
| `fleet.py` SDK_SQL, `sqlai.py` prompt, saved dashboards | `json_extract(resource, ...)` | same |
| `sqlquery.py` `_TS`, EXAMPLES, `explore_routes.py` services buckets | `strftime(fmt, ns / 1e9, 'unixepoch')` | `strftime(to_timestamp(ns / 1e9), fmt)` (argument order differs) |
| `explore_routes.py` AGENT_USAGE_SQL, services buckets | `cast(start_ns / N AS INTEGER)` | `/` is float division in DuckDB: use `//` or `CAST(floor(...))` |
| `sqlquery.py` `_views` | `lower(hex(blob))` | works (`hex` of a BLOB is upper case) |
| `store.py` (3), `rollup.py` (3), `explore_routes.py`, `dashboard.py`, `alerts.py` | `ntile(100) OVER (...)` | supported |
| `store.py`, `migrate_storage.py` | `ROW_NUMBER() OVER` | supported |
| `rollup.py`, `store.py` | `INSERT OR REPLACE/IGNORE`, `ON CONFLICT` | stays in SQLite in the hybrid (summaries/rollups do not move) |
| `sqlquery.py` | `ATTACH DATABASE ... mode=ro` | replaced by the DuckDB views above |
| any user query | SQLite dialect quirks (`GLOB`, `typeof`, `group_concat`, double-quoted strings as strings) | not all supported; see below |

Only the queries run through the Workbench need translating in the hybrid, because the summary pages already read the
rollups. That is about 20 query strings, each covered by an existing page test.

**User-written and saved queries.** Dashboards and notebooks store SQL written for SQLite. Plan: keep a
`sql_dialect` setting; on the DuckDB backend run a small rewrite for the three known differences (strftime argument
order, integer division, string quoting) and show a clear "this query uses SQLite-only syntax" error otherwise,
instead of silently wrong results. The SQL AI assistant prompt gets the dialect name.

## Migration

`openlogfire migrate-storage --to tiered`: for each project, compact every shard day older than the hot window,
resumable (`cold_days` is the checkpoint), verifying per-day span counts against `trace_summary.span_count` sums
before deleting from SQLite. Dry-run mode prints sizes. Rollback = a `--to sqlite` that reads Parquet back into the
shards (kept, because it doubles as the test oracle).

## Testing

- Parametrize the store and page fixtures over `{sqlite, tiered}`; the 900+ existing tests must pass on both.
- Equivalence test: the same seeded data, compact half of the days, then every read method and every page returns the
  same rows as the pure-SQLite store.
- Crash tests: kill the compaction between "files written" and "rows deleted" and between "rows deleted" and
  "recorded"; reads stay correct and a rerun converges.
- Late-span test: spans arriving for an already-cold day.

## Risks

1. **Trace open latency on cold data** (today 1.5 ms). Needs sorted files, row-group statistics and bloom filters; if
   a trace open costs tens of ms that is acceptable, hundreds is not. **measure**
2. **Small files and write amplification** if apps send tiny batches: compaction merges per day, never per batch.
3. **DuckDB memory** on large scans: set `memory_limit` and `threads`, keep the 5 s workbench timeout.
4. **Dependency weight**: `duckdb` + `pyarrow` go in an optional extra `[tiered]`; the default install stays pure SQLite.
5. **Upgrade of live data**: compaction deletes rows from SQLite, so it must never run before the count check passes.

## Effort

| Item | Days |
|---|---|
| Cold writer (compaction job, `cold_days`, tmp+rename, merge of small files) | 3-4 |
| `get_trace` / `get_span_content` cold reads and late-span merge | 2 |
| Workbench views, DuckDB sandbox limits, dialect rewrite and clear errors | 3-4 |
| Retention for cold days, `cleanup` changes | 1-2 |
| Migration command, dry run, resumability, rollback | 2-3 |
| Test parametrization, equivalence and crash tests | 3-4 |
| Benchmarks at 100M / 1B, docs | 2 |
| **Total (hybrid)** | **about 2.5-3.5 weeks** |

A full Parquet backend (all 15 methods rewritten) would be roughly twice that. The earlier "2-3 weeks" figure was for
the hybrid; it holds only if the spike below passes.

## Spike first (about 1 day, before any of the above)

Generate 10M and 50M synthetic spans (the existing `bench/` generator) into sorted Parquet day-files and measure on
this machine, against the numbers in docs/perf/scale-step-a.md:

| Measurement | Decision rule |
|---|---|
| open one trace by id from cold files | go if p95 is under 100 ms |
| `SELECT service_name, count(*) ... GROUP BY` over 24 h and over 7 d | go if 7 d over 50M is under 5 s (the workbench limit) |
| text search `LIKE '%needle%'` over 7 d | informational (SQLite grows linearly, 70 ms per 1M) |
| size on disk per million spans | informational: expect about the same as SQLite (88% is already-compressed content); the spans-only files should be well under 8% of the total |
| ingest of one compaction (1 day) | go if it keeps up with the ingest rate (6,700 spans/s) |

If trace-open or the 7 d scan fail those rules, stop: the hybrid is not worth building and step A plus retention is the
answer for this machine class.
