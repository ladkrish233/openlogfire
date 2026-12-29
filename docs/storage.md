# Storage design

One process, SQLite only, no new runtime dependencies. The design borrows the parts of Zerodha's
engineering write-ups that fit one box: measure first, partition by month, drop old partitions instead
of deleting rows, pre-computed result tables, an async job queue for heavy reads, one writer per
shard, compression, boring tech.

## Layout

```
<data dir>/traces.db                      catalog: orgs, users, projects, tokens, sessions, invites,
                                          partition registry, jobs, per-project retention,
                                          datasets and dataset items
<data dir>/spans/<project_id>/<YYYY-MM>.db  span data: one file per project per UTC month
<data dir>/jobs/<job_id>.{jsonl,csv}      export results (removed after JOB_TTL_S)
```

(A catalog not named `traces.db` keeps its shards in `spans-<name>/`, so test databases in one folder
cannot collide.) The path is the tenancy boundary: a shard holds one project, so it has no `project_id`
column and a query can only reach what the caller's `project_id` maps to.

Each shard holds `spans`, `span_content` (zlib BLOB; old TEXT rows stay readable), `trace_summary`
(one row per trace, recomputed from the trace's spans inside the write transaction), `session_summary`
(view over `trace_summary`), `rollup_hourly`, and, from shard version 2, `trace_tag`, `score` and `rollup_tool`
(`trace_summary` also gained `user_id`). Upgrade and design notes: [features.md](features.md).

## Routing

A trace lives in the shard of the month of its first-seen span. Later spans of the same trace are
looked up in that month and its two neighbours and follow it, so a trace that crosses midnight on the
last day of a month is still one trace in one file. If a trace ever does split (a gap longer than a
month), reads of one trace look in the project's shards newest first and also read the neighbour of a
hit, and list views merge the parts.

## Reads

- Trace list: keyset pagination (`?cursor=`), shards walked newest first, stops as soon as the page is
  certain. No `COUNT(*)` unless `?count=1`.
- Open a trace: primary-key lookup in the hinted shard, else newest first.
- Metrics (`GET .../api/metrics`): reads only `rollup_hourly` of the shards overlapping the window.
- Heavy reads (`POST .../api/jobs`, kind `export_traces`): run in a small in-process thread pool,
  stream to a result file page by page, poll with `GET .../api/jobs/<id>`, download from
  `.../result`. Jobs are scoped to their project (another project's id is a 404).

## Read/write separation

Writes: one writer thread per active project (bounded queue each, `429` for that project only when it
is full), one write connection per shard guarded by that shard's lock, WAL, `synchronous=NORMAL`,
transactions coalesce whatever is queued. Reads use separate read-only connections
(`mode=ro` + `PRAGMA query_only`), cached per thread, never taking the write lock; in WAL a reader never
blocks the writer and the writer never blocks a reader. Dashboards and exports therefore cannot stall
ingest. Nothing is `ATTACH`ed: every query runs per file and results are merged in Python.

## Retention

- `RETENTION_DAYS`, `RETENTION_ERROR_DAYS`, `MAX_BYTES` (env) and per-project overrides in the catalog
  (`openlogfire project retention <org>/<project> --days N --error-days M`).
- A shard whose whole month is older than both cutoffs is deleted as a file: constant time whatever its
  size. Row-level deletes happen only for the month the cutoff falls inside, and for non-error traces
  while error traces are still being kept; they run in 400-trace transactions with pauses, so the writer
  is never locked for long.
- `MAX_BYTES` drops the oldest shards that were not written in the last 5 minutes until the total fits; if every
  shard is being written it trims the oldest traces of the oldest one instead (short transactions again).
- Retention may run in another process (`traceviewer cleanup`) while the viewer is up: a writer checks the
  inode of its cached connection before each batch, so if its shard was dropped under it, it starts a fresh
  shard instead of writing into a deleted file.
- Retention follows when a trace *happened* (its start time), not when it arrived. Backfilled old data is
  removed by the next run.
- Rollups are dropped with their shard; row-level deletes rebuild the shard's rollups in a short
  transaction so rollup-backed reads (Services/Agents/Errors/LLMs/SLOs for windows >= 24h) never count
  spans that no longer exist.

## Shard upgrade safety

A shard written by an older version (v1 or v2) is upgraded in place when the viewer opens it: the
schema is brought to the current version and the rollup tables are backfilled from the existing span
rows, so the >= 24h summary pages show pre-upgrade data without a manual `rebuild-rollups`. The
upgrade is idempotent (it checks what is missing and only adds that) and runs in one transaction, so
a crash partway through leaves the shard at its old version and the next open retries.

As a safety net, the shard file is copied to `<name>.pre-v3` **once** before the first upgrade
attempt, if there is at least 1 GiB of free disk space. This is a manual-recovery aid: if the upgrade
fails and you need to restore, copy the `.pre-v3` file back over the shard. The backup is not deleted
automatically; delete it manually after you are satisfied the upgrade succeeded (`rm
<data-dir>/spans/<project-id>/<month>.db.pre-v3`). If disk space is tight, the backup is skipped and
the upgrade proceeds anyway (the transaction rollback is the primary safety mechanism).

## Migration

`openlogfire migrate-storage` (and automatically the first time a viewer opens an old file): backup to
`traces.db.bak-<timestamp>` (SQLite online backup), build every (project, month) shard as
`<month>.db.partial`, rename when complete, compare span and content counts per project, then drop the
old tables. Crash-safe and resumable; on a count mismatch nothing is dropped. The backup is kept until
you delete it (`--delete-backup` removes it after verification).

## The `SpanStore` seam and other backends

`traceviewer/spanstore.py` defines the span-storage surface as a `typing.Protocol`:
`write_batch`, `get_trace`, `get_trace_summary`, `list_traces`, `list_sessions`, `get_session`,
`get_span_content`, `metrics`, `cleanup`, plus `list_users`, `tool_metrics`, `add_score` / `list_scores` / `delete_score` /
`score_summary` (the Postgres/ClickHouse notes below apply: scores and tags are rows keyed by trace id). `Store` is the only implementation.
ClickHouse is supported as an optional second tier next to it (`docs/clickhouse.md`: a full copy for heavy queries and long
retention), not as a replacement; the table below is how a full replacement would map.

| method | Postgres | ClickHouse |
|---|---|---|
| `write_batch` | `INSERT ... ON CONFLICT` into a table partitioned by month (`PARTITION BY RANGE (start_time)`) per project or with `project_id` in the key; summary + rollup rows updated in the same transaction | `ReplacingMergeTree` for spans, an `AggregatingMergeTree` materialized view for summaries/rollups; batches are the natural insert unit |
| `get_trace` / `get_span_content` | primary-key lookup (`project_id, trace_id`) | `ORDER BY (project_id, trace_id)` point read; content in a separate table or `ZSTD` column |
| `list_traces` | keyset query on `(project_id, start_ns DESC, trace_id)` | same, on the trace-summary table |
| `list_sessions` / `get_session` | group over the summary table | same |
| `metrics` | read the rollup table (or a continuous aggregate) | `SummingMergeTree` / projection |
| `cleanup` | `DROP PARTITION` / `DETACH PARTITION` | `TTL ... DELETE` or `DROP PARTITION`, different TTL for error rows |

The catalog (accounts, tokens, jobs) can stay in SQLite or move to the same Postgres; it is not part of
the seam.
