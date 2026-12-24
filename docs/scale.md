# Scale: where we are, what breaks, and the plan for Phase A

Issue #27 section 1 ("Scale: billions of spans"), Step A. This document is the Phase 0 survey:
what retention and rollups already do, which pages scan raw spans and at what cost (measured, not
assumed), and the concrete plan for Phase A. No code was changed for it.

Machine for every number below: Intel i5-14400, 16 threads, 64 GiB RAM, NVMe, kernel 7.0.0-44-generic,
Python 3.12.14 — the same box as `docs/perf/baseline.md` and `docs/perf/results.md`.

## 1. What already exists

### Storage layout (`partition.py`, `store.py`)

- **Catalog** (`DB_PATH`, default `/data/traces.db`): organizations, users, memberships, projects,
  tokens, sessions, invites, the shard registry (`partitions`), jobs, and the small feature tables
  (dashboards, datasets, prompts, evals, webhooks, alert rules, SLOs, logs, metrics, ...).
- **Span shards**: `<data dir>/spans/<project_id>/<YYYY-MM>.db` — one SQLite file per project per UTC
  month, schema version 2. Per shard: `spans` (WITHOUT ROWID, PK `(trace_id, span_id)`),
  `span_content` (zlib level 1, packed on the ingest thread), `trace_summary` (one row per trace,
  recomputed in the write transaction), `trace_tag`, `score`, `rollup_hourly`, `rollup_tool`.
  The path is the tenancy boundary; retention drops whole files.
- **Write path**: a batch is routed by each trace's first-seen month (hinted, checked against the
  month and its two neighbours), then written in one transaction per shard: upsert spans + content,
  recompute `trace_summary` for every touched trace, apply the rollup **deltas** (new minus old
  contribution, so re-sent spans never double count), update tool rollups and identity (user/tags).
- **Read path**: read-only cached connections (`query_only`, WAL snapshots) per thread; the writer is
  never blocked by a reader. Trace list/open go through `trace_summary` with keyset pagination and
  month pruning; `metrics`/`tool_metrics` read only the rollup tables.

### Hourly rollups (`rollup.py`)

`rollup_hourly`, one row per `(hour, service, model, user_id, tag)` inside each shard:

| column | meaning |
|---|---|
| `spans` | every span |
| `traces` | root spans (= requests) |
| `errors` | error spans (any span, not trace-level) |
| `tokens_in` / `tokens_out` / `cost` | summed |
| `h0..h11` | latency histogram of **root spans only**, edges 10/50/100/250/500/1k/2.5k/5k/10k/30k/60k ms + open bucket |

`rollup_tool`: `(hour, tool)` → calls, errors. Rows are adjusted incrementally in the write
transaction; `rebuild` recomputes everything from span rows and a test keeps the two paths equal
(`tests/test_sharding.py::test_incremental_rollups_equal_rebuilt`). Consumers today: the dashboard
page (`dashboard.py`, via `Store.metrics` / `tool_metrics`), the JSON `/api/metrics` series
(`api.py`), and alert metric rules (`alerts.metric_value`). SLOs do *not* read rollups — they scan
raw spans twice per sweep (window + 1 h burn); that is one of the gaps A2 closes.

### Retention (`store.py::_cleanup`, `__main__.py`)

- Server-wide env defaults: `RETENTION_DAYS`, `MAX_BYTES`, `RETENTION_ERROR_DAYS`.
- Per-project overrides already exist as **columns** `projects.retention_days` /
  `projects.retention_error_days`, settable only through the admin CLI
  (`openlogfire admin project retention <org>/<project> --days N --error-days M`). There is no UI,
  no API, and no per-project `max_bytes`.
- `Store.cleanup()`: reconcile registry with disk; per project, drop a whole shard file when its
  month is entirely past both cutoffs (fast, no row work); for a month the cutoff falls inside,
  delete whole traces in short chunks (error traces outlive normal ones when `error_days` is set);
  `MAX_BYTES` drops the oldest idle shards until the total fits, trimming rows only when just live
  shards remain. Returns spans removed; idempotent.
- Enforcement points: the `traceviewer cleanup` CLI and a background loop in `serve`
  (`start_cleanup_loop`, hourly, always on). The 30 s `Scheduler` does **not** run cleanup today.

## 2. Measured state

### The probe

`bench/bench_storage.py`'s generator, forced to one project (`default`), 1,000,082 spans /
125,123 traces spread over 7 days (so the default 24 h window holds real data), ingested through
`Ingestor` at **7,098 spans/s** into **4,098 MiB** — 4.1 MiB/span (4.3 KB decimal). The published
"after" run measured 4,422 MiB per 1M spans (~4.4 KB/span, `docs/perf/results.md`): same generator,
close but not identical (one project over 7 days here, four projects over 180 days there). Reads: a
throwaway viewer on 127.0.0.1:8766 (`DB_PATH` set, data deleted afterwards), pages warmed once then
timed 3–5 runs each, p50 reported.

### Page cost at 1M spans in one project (p50 ms)

| page | 24 h | 7 d | 90 d | verdict |
|---|---|---|---|---|
| **Services** `/services` | **500** | **500** | **500** | **broken** |
| **Agents** `/agents` | **500** | **500** | **500** | **broken** |
| Errors `/errors` | 101 | 116 | 118 | works, ~flat |
| LLMs `/llms` | 164 | 560 | 559 | works, linear |
| Dashboard (Overview) `/dashboard` | 3.8 | 5.6 | – | works, flat (rollups) |
| Live `/` | 24 | – | – | works (capped raw reads) |
| Users `/users` | 1.5 | – | – | works (trace_summary) |
| Metrics `/metrics` | 1.3 | – | – | works (metric_points) |
| API list traces (50) | 1.8 | – | – | works |
| API open one trace | ~1.5 (10 opens in 14.5 ms) | – | – | works |
| SQL workbench, 90 d group-by service | 48 | – | – | works (user SQL, raw by design) |
| SQL workbench, 90 d error count | 109 | – | – | works |

The 500s are not slowness: `sqlquery.run` enforces a 5 s limit (progress handler), the query is
interrupted, `QueryError` is raised — and `services_page` / `agents_page` do not catch it, so the
request dies with HTTP 500 (confirmed in the server log: `QueryError: the query took longer than
5 s and was stopped`). **At 1M spans per project these two pages are already unusable.**

### Why they break (EXPLAIN QUERY PLAN on the probe shard)

`SERVICES_AGG` (Services page):

```
SCAN s0.spans USING INDEX idx_spans_service
CORRELATED SCALAR SUBQUERY 1        <- per outer row: the trace's error flag
SEARCH s0.spans USING PRIMARY KEY
```

`AGENTS_SQL` (Agents page):

```
CO-ROUTINE a
SCAN s0.spans                       <- every span, grouped by trace
CORRELATED SCALAR SUBQUERY 1        <- per row: SCAN s0.spans (provider lookup)
CORRELATED SCALAR SUBQUERY 2        <- per row: SCAN s0.spans (model lookup)
```

Both pages resolve a per-trace fact (error flag; provider/model of the trace's LLM calls) with a
correlated subquery **per row** over the `records` view. The work is quadratic in the window's row
count; at 1M rows it passes the 5 s limit, at 10M it is hopeless by orders of magnitude.

The Errors and LLMs pages survive because their expensive parts run per *output group*, not per row
(`WHERE is_exception = 1` / `WHERE model IS NOT NULL AND kind = 'llm'` filters first, then
`json_extract` on the few matching rows), but they still scan every row of the window and grow
linearly: Errors ~0.12 µs/span, LLMs ~0.56 µs/span measured.

### Extrapolation to the Phase A target (labelled: extrapolated, not measured)

| page | 10M spans | 50M spans |
|---|---|---|
| Services / Agents | broken (5 s limit) | broken |
| Errors | ~1.2 s (ok) | ~6 s (**breaks**) |
| LLMs | ~5.6 s (**breaks**) | ~28 s (**breaks**) |
| Dashboard / Live / API list / open | flat (ms) | flat |

### What is already fine at scale

- Trace list/open: `trace_summary` + keyset pagination + month pruning; published numbers: first
  page p50 1.4 ms at 5M spans, open 1.0 ms; this probe: 1.8 ms list, 10 opens in 14.5 ms (~1.5 ms
  each) at 1M. Cost does not grow with history for the first page.
- Dashboard/Overview, alert metric rules, tool metrics: rollup tables only (1,968 rollup rows for
  1M spans here); flat 3.8–5.6 ms.
- Sessions, Users: `trace_summary`-level (1 row per trace), not span-level. Users does a
  `GROUP BY user_id` over all trace rows: 1.5 ms at 125k traces; linear in *traces* (~120 ms
  extrapolated at 10M traces) — acceptable, not in Phase A scope.
- Known linear scans that remain (Phase 0 scope): span-name text search with no match (`LIKE
  '%x%'`), `?count=1`, user SQL in the workbench/dashboards/SQL-alerts (published: 70 ms p50 at 1M
  for the no-match search), and the per-agent drill-down `/agents/{name}` (scans the window for
  that agent's spans — row-capped at 1,000 but still a full window scan, so it also 500s at 10M;
  a follow-up candidate, not in Phase A).

### The ceilings Phase A does not remove (honest limits)

- **Ingest**: ~7.1k spans/s through the single `Ingestor` writer (7,098 measured here; published
  7.0–7.2k), ~7.8–10.2k over HTTP with 4 clients. ≈600M spans/day at 100% duty.
- **Disk**: 4.3 KB/span measured → 300M spans ≈ 1.3 TB, 500M ≈ 2.2 TB per project. SQLite handles
  it (shards), but the disk is the real constraint; Phase B (Parquet) is where storage and parallel
  scans scale beyond one machine.
- Rollup granularity is hourly: sub-hour windows (1 h, 6 h) keep reading raw spans — that is fine,
  those windows hold little data.

## 3. Phase A plan

Target: **a few hundred million spans per project** with the summary pages working at 10M–50M.
Three sub-steps, each committed separately, tests green after every commit.

### A1 — Per-project retention (catalog table + admin UI + API + scheduled enforcement)

Today the per-project knobs exist only as `projects.*` columns set by CLI. The issue asks for a
`project_retention(project_id, days, error_days, max_bytes)` catalog table, an admin-only settings
page, an API, and enforcement by the scheduler's cleanup logic (whole old shards first — which
`_cleanup` already does).

1. **Catalog**: add `project_retention(project_id INTEGER PRIMARY KEY, days INTEGER,
   error_days INTEGER, max_bytes INTEGER)` to `store.CATALOG` (and the `_ensure_columns` upgrade
   path for existing catalogs). On open, migrate existing `projects.retention_days` /
   `retention_error_days` values into it once (idempotent); `project_retention` becomes the source
   of truth, the old columns stay as a read fallback so a rollback still works.
2. **Store**: `set_project_retention(project_id, days, error_days, max_bytes)` writes the table
   (admin CLI keeps working, now writing both). `_cleanup` reads per-project limits from
   `project_retention` (fallback: `projects` columns → env arguments) and gains **per-project
   `max_bytes`**: after the day-based pass, enforce each project's byte cap by dropping its oldest
   idle shards first, then trimming rows of its oldest live shard (reusing `_enforce_max_bytes`
   logic scoped to one project). Whole old shards first, always.
3. **Enforcement point**: add a `retention` step to `Scheduler.tick` that runs `store.cleanup()` at
   most once per hour (tick counter × interval), so server mode enforces per-project limits through
   the scheduler as the issue asks; the existing hourly `start_cleanup_loop` stays (cleanup is
   idempotent and cheap when nothing is expired) and the `traceviewer cleanup` CLI is unchanged.
4. **UI**: a `Retention` section in the existing settings area
   (`/o/{org}/settings/retention?project=<slug>`), styled exactly like the tokens section
   (`settings.html`: project selector, `row-form`, grid table). Shows each project's current limits,
   its shard count and bytes, and the server-wide env defaults; the form is admin-only
   (`need(org, "admin")` on the POST; other roles see a read-only note). Local mode uses the same
   page under the `local` org (owner).
5. **API**: `GET /api/retention` and `POST /api/retention` (project id in the body, `need(scope,
   "admin")`) following the existing api.py patterns; a viewer or read token gets **403**.
6. **Tests** (new `tests/test_retention.py` + additions to `test_tenancy.py`/`test_admin_cli.py`):
   - a shard whose month is older than a per-project `days` is dropped by `cleanup()` (file gone,
     registry updated, spans counted as removed);
   - with `error_days > days`, error traces survive longer than normal ones in a partial month;
   - per-project `max_bytes` drops the oldest shards until the project fits;
   - migration: values set via the old columns carry over to `project_retention`;
   - viewer role gets 403 on the API and cannot submit the settings form; admin can;
   - the scheduler's retention step runs cleanup (fake clock).

### A1 — status: done (branch `scale`, 2026-12-23)

Implemented in five commits, full suite green after each (876 baseline → **897 passed / 7 skipped /
1 deselected**; 21 new tests):

- `8c488eb` **store**: `project_retention` catalog table is the source of truth (legacy columns
  stay in sync as a rollback fallback); `set_project_retention` writes both; `_cleanup` reads the
  table and enforces a per-project `max_bytes` (oldest idle shards first, then trim the oldest live
  shard); `drop_project_data` clears the row so a reused project id cannot inherit a stale cap.
  Legacy column values backfill into the table on open — in `_catalog_additions` (idempotent
  `INSERT OR IGNORE`), not `_ensure_columns`, which is for ALTER TABLE columns. 7 store tests
  (`tests/test_retention.py`).
- `a0bedce` **scheduler**: `Scheduler.tick` runs `store.cleanup()` at most hourly (a
  `_next_retention` timestamp rather than a tick counter — cleaner under the fake-clock tests);
  the hourly `start_cleanup_loop` stays (cleanup is idempotent). 2 tests.
- `f4133aa` **cli**: `openlogfire project retention --max-bytes`; validation mirrors the days rule
  (at least 1) and an omitted cap resets it — the store call is a full replace, same as the CLI
  already was. 3 tests.
- `c3a1756` **api**: `GET/POST /api/retention`. The project comes from the URL scope (like every
  other api.py endpoint — not "project id in the body" as first planned); `need(scope, "admin")`
  means viewer/member/read-token get 403, a write token 401, session writes need X-CSRF-Token,
  bad values 422, form posts 415. 7 tests.
- `4513a93` **ui**: `/o/{org}/settings/retention` — project selector, current limits vs server
  defaults, shard count and bytes in use, admin-only form (blank field = server default). The page
  is readable by any member (like the projects page) and works in local mode; nav link added to
  the settings sidebar. 2 tests, plus a throwaway-viewer smoke test on :8766 (stopped by exact
  PID, probe dir deleted).

Deviations from the plan above, all deliberate: the backfill lives in `_catalog_additions`; the
API is URL-scoped instead of taking a project id in the body; the settings page is member-readable
with an admin-only form rather than a read-only note for other roles. A2 and A3 are not started.

### A2 — Summary pages read the hourly rollups for windows ≥ 24 h

Rewire Services, Agents, Errors, LLMs (and SLOs — see scope note) to rollup tables for the
24 h/7 d/30 d/90 d windows; raw-span queries stay for the 1 h/6 h windows and the Live view.
Overview/`/dashboard` already reads rollups — verify, no change expected.

What each page runs today (all raw-span SQL over `records`/`traces`), and what serves it in the
rollup path:

| page | queries today | rollup path |
|---|---|---|
| Services | `SERVICES_AGG` (requests, trace-level errors via a **per-row correlated subquery**, avg, last seen); `SERVICES_SAMPLE LIMIT 1000` (p95/p99 from the newest 1,000 root spans, computed in Python); a bucketed chart query with the **same correlated subquery** | `rollup_hourly`: requests = `traces` (root spans), errors = new `error_traces`, avg = new `dur_ms` / `traces`, last seen = `trace_summary` via `idx_ts_service`, p95/p99 = histogram buckets (root-only — exactly the page's quantity; today they come from a capped sample, so the rollup path is bucket-approximate — documented), chart = hourly rows |
| Agents | `AGENTS_SQL` (per agent: runs, **two correlated subqueries per row** for provider/model, trace-level failed/cost/tokens via a `traces` join); `AGENT_USAGE_SQL` (sparkline) | new `rollup_agent` (+ its hourly rows for the sparkline) |
| Errors | `ERRORS_SQL` (group by etype/message/service over `is_exception = 1`: n, **distinct trace count**, first/last; a per-group subquery for the newest errored trace) | new `rollup_error` + a `trace_summary` (`idx_ts_errors`) lookup for the sample trace |
| LLMs | `MODELS_SQL` (group by model/provider over `model IS NOT NULL AND kind = 'llm'`: calls, errors, avg/max/duration, tokens, cost) | new `rollup_model` — an exact twin |

Rollup gaps this exposes: no agent dimension; no *trace-level* error count (Services and
SLO-availability need "traces with ≥1 exception"; the current `errors` column counts error *spans*);
no per-model duration sum/max; and Errors' distinct-trace count cannot be maintained by deltas at
all (item 4).

1. **`rollup_hourly` extensions** (SHARD_VERSION 3, `partition.upgrade` adds the columns + a
   backfill pass over existing shards, like the user_id upgrade):
   - `error_traces` — delta of the per-trace "has ≥1 error span" flag, attributed to the root
     span's rollup key. Computed in `_write_shard`, which already loads every span of each touched
     trace for the summary refresh — the old/new comparison is nearly free. Re-send safe like the
     other deltas. (Traces split across two month shards count per shard — documented limitation.)
   - `dur_ms` — sum of root-span durations in ms, so the Services average latency stays exact
     instead of being approximated from histogram buckets.
2. **New `rollup_model(hour, model, provider, calls, errors, dur_ms, max_ms, tokens_in,
   tokens_out, cost)`** — exact twin of `MODELS_SQL` (`model IS NOT NULL AND kind = 'llm'`,
   provider = the span's own `gen_ai.system`). `max_ms` updates monotonically (a re-sent shorter
   span cannot lower it; `rebuild` fixes it — documented).
3. **New `rollup_agent(hour, agent, provider, model, runs, errors, tokens_in, tokens_out, cost,
   dur_ms, last_ns)`** — agent = `gen_ai.agent.name` else span name minus `invoke_agent `;
   provider/model resolved from the trace's LLM spans **at write time** (the writer already has all
   of the trace's spans in memory). `runs` counts *traces with ≥1 agent span* for that agent — that
   is what the page's `count(*)` over its `GROUP BY trace_id` subquery returns today (a trace with
   two agent spans still counts once); the rollup maintains the same quantity. failed/cost/tokens/
   avg are trace-level (the page joins `traces`), so they move with the trace's totals: when a
   touched trace's totals change, the delta goes to that trace's agent key.
4. **New `rollup_error(hour, service, etype, message, n, first_ns, last_ns)`** — for the Errors
   page ≥24 h. Cardinality is bounded in practice by distinct error kinds (message capped at 200
   chars, as the page already does); pathological cardinality (a unique message per span) is a
   documented risk with a row guard. Two honest concessions: the page's **distinct-trace count**
   per group (`count(DISTINCT trace_id)`) cannot be maintained by deltas without a per-group
   membership table, so the rollup path (≥24 h) shows exact `n` and omits it (the 1 h/6 h raw path
   keeps it); and the "latest errored trace" sample becomes a `trace_summary` lookup on
   `idx_ts_errors` instead of today's per-group scan of `records`.
5. **Store read methods**: `summary_services/agents/errors/llms(project_id, lo_s, hi_s)` reading
   only the rollup tables of the shards covering the window (same month-pruning pattern as
   `metrics`). Pages pick the path by window: ≥24 h → rollups; 1 h/6 h → the existing raw SQL.
   The 1 h/6 h raw path also gets a `QueryError` catch (today a timeout is a 500 — fixed regardless).
6. **SLOs (scope note)**: SLO windows are only 7 d and 30 d — always ≥24 h — and `slos.sweep` runs
   from the scheduler every 30 s, so today every SLO re-scans raw spans twice per sweep. Same rollup
   tables serve them: availability = `error_traces` + root count (exact); latency = histogram
   buckets at the threshold (bucket-edge semantics, the same approximation the dashboard already
   uses — documented); the 1 h burn-rate window stays raw (small). Included in A2 because it is the
   same breakage class and the same tables; flagged here so the scope is explicit.
7. **Equivalence tests** (the acceptance bar from the issue): load the same spans into a store,
   compute every page's numbers through both the raw-SQL path and the rollup path, assert counts
   exact (requests, errors, runs, calls, tokens, cost — excluding the Errors distinct-trace count,
   which is raw-path only), averages equal within rounding, and p95/p99 within one histogram bucket
   of the exact percentile computed from the loaded spans in Python. Plus: incremental == `rebuild`
   for the new tables (extend `test_incremental_rollups_equal_rebuilt`), and shard-upgrade backfill
   produces the same rollups as a fresh write path.

### A2 — status: done (branch `scale`, 2026-12-23)

Implemented in six commits plus this record, full suite green after each (897 baseline → **900 passed /
7 skipped / 1 deselected**; 3 new tests):

- `fb3dc18` **rollup**: shard schema v3 — `rollup_hourly` gains `dur_ms` (root-span duration sum) and
  `error_traces` (trace-level has-error flag at the root's key); three new tables `rollup_model` (exact
  twin of the LLMs page query), `rollup_agent` (trace-level twin of the Agents page) and `rollup_error`
  (twin of the Errors grouping, capped at 50k groups per shard). The write path maintains every table by
  the difference between a touched trace's old and new spans, so re-sends never double count;
  `partition.upgrade` adds the v3 columns to older shards and `rebuild` recomputes all five tables.
- `bc7b622` **store**: `summary_services/agents/errors/llms` and `slo_counts` read the v3 rollup tables
  with `metrics()`'s month pruning — never the span rows. The row dicts match the pages' fixed SQL.
- `9132087` **pages**: Services/Agents/Errors/LLMs branch on the window — ≥24 h reads the rollups, 1 h/6 h
  and Live stay on the exact raw path. The templates and every page test are unchanged and green. Also
  fixes the rollup bucket index (`hour / interval`) so the shared chart math lines up with the raw path's.
- `0eff692` **slos**: SLO windows (7 d/30 d) compute from the rollups — availability reads `error_traces`
  and the root count, latency reads the histogram (bad = whole buckets whose upper edge is above the
  threshold; exact when the threshold sits on an edge). The 1 h burn rate stays on the exact raw path.
- `eb58039` **tests**: equivalence guarantees — for clean data the rollup-backed summary reads return the
  same rows as the pages' raw SQL, and `rollup_model/agent/error` are maintained by per-trace deltas and
  equal a full rebuild after overlapping re-sends and a changed span.
- `374dbfe` **fix**: the v2 → v3 shard upgrade now fills `rollup_model/agent/error` from the existing span
  rows. Before, `SCHEMA` created them empty, so the ≥24 h Agents/Errors/LLMs pages showed nothing for
  pre-upgrade data until someone ran `rebuild-rollups` by hand. Adds the shard-upgrade half of the
  equivalence bar (rewind a written shard to v2, reopen, the five rollup tables match the write path).
  Found by a repro while writing the planned upgrade test; the test fails without the fix and passes with it.

Deviations from the plan above, all deliberate: the Services p95/p99 are histogram bucket edges rather than
exact percentiles of the 1000-span sample (the rollup keeps bucket totals, not individual durations); the
Errors page shows an em dash for the distinct-trace count (not kept in the rollup; the tooltip explains
why) and links a sample error trace per service; the Agents sparkline counts traces per bucket instead of
agent spans; and latency percentiles are bucket edges, not exact.

Known gaps left as-is and documented rather than fixed: retention (`_delete_rows`) removes span rows and
**now rebuilds the shard's rollups** in a short transaction (fix `f750419`), so rollup-backed reads never
count spans that no longer exist. Multi-root traces count once in `error_traces` but per-root-row in the
raw path; hour-granularity window edges vs raw exact-ns edges; Agents sparkline counts traces not agent
spans; Services p95/p99 are histogram bucket edges (the template now shows "~" and a tooltip when the
data comes from rollups); Errors rollup drops the distinct-trace count (the template shows a dash with
a tooltip explaining the limitation).
counting the removed spans until a `rebuild-rollups` — a pre-existing gap the new tables inherit; a trace
split across two month shards counts its `error_traces` flag once per shard (noted in the plan above); and
the rollups bucket by hour, so a window edge that falls mid-hour can differ from the raw path's exact-ns
edge by less than one bucket. A3 is not started.

### A3 — Benchmark at 10M and 50M spans

- Extend `bench/bench_storage.py` (committed generator, synthetic data deleted after each run —
  577 GiB free on this box, so at the measured 4.3 KB/span 10M ≈ 43 GB and 50M ≈ 215 GB fit) with a
  `--scale` mode that times the Services, Agents and Errors pages, a SQL-workbench list query and
  trace-open, before and after the A2 changes, at 10M and 50M spans in one project.
- Also re-measure ingest spans/s before/after (the new rollup columns/tables add write work —
  expected a few percent regression; recorded honestly either way).
- Numbers recorded in `docs/perf/scale-step-a.md` with the machine line, the same way the existing
  perf docs do. Regressions are stated, not hidden.

### A3 — status: 10M measured, 50M running (branch `scale`, 2026-12-24)

The `--scale` bench mode is committed (`3cf2e4f`): one project, synthetic traces over 7 days so the
24 h window holds real load, the four summary pages at `window=24h` (rollup-backed after A2, raw scan
before), a SQL-workbench list query and 60 trace opens as controls, and ingest re-measured. The
pre-A2 "before" runs use the worktree at `af25969` via `BENCH_SRC`. Numbers land in
`docs/perf/scale-step-a.md`; raw JSONs in `bench/results-pre-a2.json` and `bench/results-post-a2.json`.

The benchmark caught a real regression in the A2 Errors rewiring, and it is fixed (`bf8bf1d`). The
first post-A2 10M run measured the Errors page at 3.26 s — 2.8× *slower* than the 1.14 s raw pre-A2
path — because its "sample error trace per service" link ran a `ROW_NUMBER() OVER (PARTITION BY
service_name ...)` window over `trace_summary`, which has no index on `error_count`, forcing a table
lookup per row across the whole windowed trace set. Replaced with one indexed `LIMIT 1` per service
(`idx_ts_service`); the re-measured page is 1.8 ms — faster than the raw path, not just fixed. An
equivalence test pins the sample to the most recent error trace; the suite went 900 → 901 passed.

10M spans in one project over 7 days, p50 ms (full table in `docs/perf/scale-step-a.md`):

| page | pre-A2 (`af25969`) | post-A2 (`bf8bf1d`) |
|---|---|---|
| Services | 5,006 — 500 on all 15 | 59.7 |
| Agents | 5,006 — 500 on all 15 | 1.9 |
| Errors | 1,142 | 1.8 |
| LLMs | 1,730 | 1.6 |

Ingest is unchanged within noise (6,864 vs 6,709 spans/s), the DB size is unchanged, and the 30
pre-A2 500s are gone. The 50M before/after runs are in progress; their numbers will be appended to
the same doc and JSONs and this section updated when they land.

### A4 — hardening Step A (branch `scale`, 2026-12-24)

Five items, all committed, suite green at 905 passed:

- `f750419` **retention fix**: `_delete_rows` now rebuilds the shard's rollups after row deletions, so
  rollup-backed reads (Services/Agents/Errors/LLMs/SLOs for windows >= 24h) never count spans that no
  longer exist. Test: ingest two LLM traces (one 6 days old, one 1 day old), run cleanup with 5-day
  retention, assert the old trace is gone and the rollup tables match the remaining spans.
- `2c8195d` **upgrade safety**: a v2->v3 shard upgrade backs up the shard file to `<name>.pre-v3` once
  before upgrading, if there is at least 1 GiB free disk space. The backup is not deleted automatically;
  delete it manually after verifying the upgrade. The upgrade is idempotent (checks what is missing and
  only adds that), so a crash partway through leaves the shard at its old version and the next open
  retries. Test: create a v2 shard, simulate an upgrade failure, verify the backup exists and the data
  is still accessible, then retry the upgrade and verify the rollups are correct.
- `d931885` **accuracy**: Services page shows p95/p99 with a "~" prefix and a tooltip "approximate
  (histogram bucket)" when the data comes from rollups. Errors page shows an em dash for the
  distinct-trace count (not kept in the rollup) with a tooltip explaining why. Cross-shard trace test:
  a trace with spans in two months is routed to the shard of its first-seen span, and the error_traces
  rollup counts it once, in that shard.
- `88be026` **parity guard**: a seeded mixed dataset (several services, agents, models, errors, over 40
  days) — every page's rollup-backed numbers equal the raw-SQL numbers. Counts match exactly; avg_ms is
  within 1% relative. Covers Models, Agents, Errors, and Services pages.
- `98f00d8` **Phase B0 design**: `docs/scale-parquet.md` — DuckDB-over-Parquet backend design doc
  (methods, layout, SQL translation, migration, risks, test plan, effort estimates). Design only, no
  code. Do not implement until Phase A4 is complete, the 50M benchmark is recorded, and the user
  explicitly approves Phase B.

### Order of work and commit size

A1 (catalog + store + UI + API + tests) → A2 (rollup extensions + backfill + page rewiring +
equivalence tests) → A3 (bench + docs). One commit per sub-step; the full test suite
(876 passed / 7 skipped / 1 deselected baseline) runs after every commit.

## 4. What Phase 0 did not do

- No code changes, no tests added, nothing committed except this document.
- No 10M/50M measurement yet (that is A3); the 10M/50M numbers above are labelled extrapolations.
- Phase B (DuckDB/Parquet) is not started and needs explicit approval.
- The user's viewer on :8765 was never touched; the probe viewer ran on :8766 with `DB_PATH` under
  `/tmp/olf-scale` and that directory was deleted afterwards.