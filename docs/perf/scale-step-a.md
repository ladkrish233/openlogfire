# Scale Step A — 10M and 50M spans, before and after the A2 rollups

Measured on branch `scale` by `bench/bench_storage.py --scale`; raw numbers in
`bench/results-pre-a2.json` (before) and `bench/results-post-a2.json` (after). The "before" runs
use the pre-A2 worktree at `af25969` — the commit before the A2 rollup rewiring — via `BENCH_SRC`.

What the benchmark does: synthetic agent traces (the same `Gen` generator as the baseline bench —
`invoke_agent -> chat -> execute_tool -> chat`, 4-12 spans per trace, Zipf-like message text, 3%
error traces, seed 7) ingested through `Ingestor.submit` into ONE project (`scale`), spread over
7 days so the default 24 h window holds real load (~1.4M spans at 10M total, ~7M at 50M). Reads
are HTTP GETs against a real `python -m traceviewer serve` process on the finished DB: the four
summary pages (Services, Agents, Errors, LLMs) at `window=24h` — a rollup window after A2, a raw
span scan before it — 15 samples each, a fresh connection per request (an error response can close
the connection; reusing a dead one would report a bogus ~0 ms). Two controls A2 does not touch:
a SQL-workbench list query (15 samples) and 60 trace opens. Generated DBs live under `--work` and
are deleted after each run.

Machine: Intel(R) Core(TM) i5-14400, 16 threads, 64068 MiB RAM, kernel 7.0.0-44-generic, Python 3.12.14.

## 10M spans

| metric | pre-A2 (`af25969`) | post-A2 (`bf8bf1d`) |
|---|---|---|
| ingest spans/s | 6,709 | 6,864 |
| ingest seconds | 1,491 | 1,457 |
| Services page p50 / p95 (ms) | 5,006 / 5,015 — 500 on all 15 | 59.7 / 65.3 |
| Agents page p50 / p95 (ms) | 5,006 / 5,007 — 500 on all 15 | 1.9 / 2.3 |
| Errors page p50 / p95 (ms) | 1,142 / 1,188 | 1.8 / 2.1 |
| LLMs page p50 / p95 (ms) | 1,730 / 1,755 | 1.6 / 1.8 |
| SQL-workbench list p50 / p95 (ms) | 2.4 / 7.0 | 2.5 / 2.8 |
| open one trace p50 / p95 (ms) | 1.5 / 1.8 | 1.4 / 1.7 |
| summary-page non-200s | 30 | 0 |
| DB size on disk (MiB) | 40,974 | 40,971 |
| idle RSS (MiB) | 63.6 | 63.6 |
| RSS after reads (MiB) | 80.0 | 87.8 |

Notes

- Pre-A2, the Services and Agents pages scan raw spans for the 24 h window and do not finish within
  the 5 s SQLite busy timeout on the shard connection (`partition.py` opens shards with
  `timeout=5.0`), so all 15 samples return 500. The Errors and LLMs pages also scan raw spans but
  their queries are cheaper and complete (1.1 s / 1.7 s).
- Post-A2, all four summary pages read the hourly rollups and drop to 60 ms / 2 ms / 2 ms / 2 ms —
  the rollups do their job, and the 30 pre-A2 500s are gone. Ingest is within run-to-run noise of
  pre-A2 (6,864 vs 6,709 spans/s); the rollup write overhead did not show up as a regression at
  this scale, and the DB size is unchanged to within measurement noise (the rollup tables add
  < 6 MiB at 10M spans).
- **The benchmark caught a real regression in the A2 Errors rewiring, and it is fixed.** The first
  post-A2 run measured the Errors page at 3.26 s — 2.8× *slower* than the 1.14 s raw pre-A2 path.
  `summary_errors` reads `rollup_error` (the aggregation itself is ~2 ms, like Agents / LLMs) and
  then ran a second query per shard for the "sample error trace per service" link: a `ROW_NUMBER()
  OVER (PARTITION BY service_name ORDER BY start_ns DESC)` window function over `trace_summary WHERE
  error_count > 0 AND start_ns >= ?`. `trace_summary` has no index on `error_count`, so that filter
  forced a table lookup per row across the whole windowed trace set (~1.4M traces at 10M / 7 d)
  plus a sort — that lookup, not the rollup, was the 3.26 s. Commit `bf8bf1d` replaces it with one
  indexed `LIMIT 1` per service (`idx_ts_service` covers `service_name, start_ns DESC`; EXPLAIN
  QUERY PLAN confirms `SEARCH ... USING idx_ts_service`), same semantics, ~ms each. The re-measured
  Errors page is now 1.8 ms — faster than the pre-A2 raw path, not just fixed. An equivalence test
  pins the sample to the most recent error trace of the service.
- The SQL-workbench list and trace-open controls are flat before and after because A2 does not
  change those paths; they are recorded to show the rollups did not regress them.

## 50M spans

| metric | pre-A2 (`af25969`) | post-A2 (`bf8bf1d`) |
|---|---|---|
| ingest spans/s | 6,446 | 6,507 |
| ingest seconds | 7,757 | 7,684 |
| Services page p50 / p95 (ms) | 5,010 / 5,014 — 500 on all 15 | 283.4 / 291.2 |
| Agents page p50 / p95 (ms) | 5,012 / 5,020 — 500 on all 15 | 2.1 / 2.6 |
| Errors page p50 / p95 (ms) | 5,008 / 5,016 — 500 on all 15 | 2.2 / 2.6 |
| LLMs page p50 / p95 (ms) | 5,038 / 5,041 — 500 on all 15 | 1.6 / 2.2 |
| SQL-workbench list p50 / p95 (ms) | 2.7 / 3.2 | 2.5 / 2.8 |
| open one trace p50 / p95 (ms) | 1.4 / 1.6 | 1.4 / 1.7 |
| summary-page non-200s | 60 | 0 |
| DB size on disk (MiB) | 204,900 | 204,892 |
| idle RSS (MiB) | 64.1 | 63.7 |
| RSS after reads (MiB) | 78.9 | 87.2 |

Notes

- Pre-A2, **all four summary pages time out** at 50M spans: the raw span scan for the 24 h window
  (~7M spans) does not finish within the 5 s SQLite busy timeout, so all 15 samples return 500. This
  is the "pre-A2 doesn't scale" picture: at 10M the Errors and LLMs pages still completed (1.1 s / 1.7 s),
  but at 50M even those cheaper queries are too slow.
- Post-A2, all four summary pages read the hourly rollups and are fast: Services 283 ms, Agents 2 ms,
  Errors 2 ms, LLMs 2 ms — the 60 pre-A2 500s are gone. Services is slower than at 10M (283 ms vs 60 ms)
  because the rollup query scans more rows (7M spans in the 24 h window vs 1.4M at 10M), but it still
  completes in well under a second. Agents, Errors, and LLMs are flat (2 ms) because their rollup queries
  are cheap regardless of the window size.
- Ingest is within run-to-run noise (6,507 vs 6,446 spans/s); the rollup write overhead did not show up
  as a regression at this scale. The DB size is unchanged (204,892 vs 204,900 MiB); the rollup tables add
  < 6 MiB even at 50M spans.
- The SQL-workbench list and trace-open controls are flat before and after because A2 does not change
  those paths; they are recorded to show the rollups did not regress them.
