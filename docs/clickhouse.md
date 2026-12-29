# ClickHouse (optional, for when one machine is outgrown)

openlogfire runs on SQLite by default and needs nothing else. When one machine is no longer enough (billions of spans,
long retention, many people running heavy queries), add a ClickHouse server, on another machine or as a cluster.
SQLite stays as it is; ClickHouse holds a full copy and answers the heavy queries.

## Turn it on

```sh
pip install "openlogfire[clickhouse]"   # adds the SQL translator (sqlglot); the server itself is separate
export CLICKHOUSE_URL=http://openlogfire:secret@clickhouse:8123/openlogfire   # the path names the database
export CLICKHOUSE_RETENTION_DAYS=365    # how long ClickHouse keeps spans (default 365)
openlogfire serve
openlogfire clickhouse-backfill          # once: copy the spans you already have
```

With Docker Compose, next to the viewer:

```yaml
services:
  clickhouse:
    image: clickhouse/clickhouse-server:25.8
    environment: {CLICKHOUSE_USER: openlogfire, CLICKHOUSE_PASSWORD: secret}
    volumes: ["clickhouse:/var/lib/clickhouse"]
    ulimits: {nofile: {soft: 262144, hard: 262144}}
  openlogfire:
    image: ghcr.io/ladkrish233/openlogfire:latest
    environment: {CLICKHOUSE_URL: "http://openlogfire:secret@clickhouse:8123/openlogfire"}
volumes: {clickhouse: {}}
```

The database and table are created on first use.

## What it does

| | SQLite only | with ClickHouse |
|---|---|---|
| New spans | stored in SQLite | also copied to ClickHouse in the background (batches of up to 20,000, every second); ingest never waits on it |
| SQL Workbench, dashboards, alerts | SQLite over the kept days | run on ClickHouse over any window; you still write the same SQLite SQL |
| Opening a trace or a span body | SQLite | SQLite, then ClickHouse once SQLite's retention removed it |
| Deleting a project | its files go | its ClickHouse rows go too |
| Metrics and logs | SQLite (7 days) | also copied; `metrics` and `logs` queries run on ClickHouse over its whole retention |

If ClickHouse is down, spans queue (up to 200 batches, then the oldest are dropped with a warning) and queries fall back
to SQLite with a note saying so. A query that uses SQLite-only syntax (`json_each`, a correlated subquery inside an
aggregate, `json_extract` nested in an expression inside an aggregate) also runs on SQLite, with a note. Every query the
app's own pages run works on ClickHouse.

## A cluster

To spread data over several ClickHouse servers, define the cluster in their `remote_servers` config (with ClickHouse
Keeper for `ON CLUSTER`) and set `CLICKHOUSE_CLUSTER=<name>`. Tables are then created on every node as `<table>_local`,
with a Distributed table in front: spans are sharded by trace, so one trace stays on one shard (reads stay correct and a
trace is still one point read); metric points and log records spread evenly. Point `CLICKHOUSE_URL` at any node.
`tests/clickhouse-cluster/` holds a two-shard example, and CI runs every test on it.

## Safety

Workbench SQL is parsed (sqlglot) before anything runs. It may read only `records` and `traces` (and its own `WITH`
tables): no `database.table`, no table functions (`url`, `file`, `s3`, `remote`, ...) and no functions that reach outside
the data (dictionaries, settings, host names). Each `records`/`traces` becomes a subquery pinned to the project, the
time window and the picked environment. ClickHouse runs it with `readonly=1`, a time limit, a row limit and a 4 GB memory
cap. Give the viewer a ClickHouse user that can only use its own database.

## Table

Three tables: `metric_points` and `log_records` (MergeTree, ordered by project and time), and one `ReplacingMergeTree` table, `spans`, ordered by `(project_id, trace_id, span_id)` (a trace is one point read),
partitioned by month, with a TTL of `CLICKHOUSE_RETENTION_DAYS`. Attributes, resource and span bodies are ZSTD-compressed
columns. Copying a span twice is harmless: reads use `FINAL`, which keeps one row per span.

## Tested

`tests/test_chstore.py` runs against a real ClickHouse 25.8 in CI: copies read back identically (trace and body),
updates replace rather than add, 14 Workbench queries and every one of the app's built-in queries give the same rows as
SQLite, metrics and logs queries give the same rows (with and without an environment picked), 23 escape attempts are refused
or stay inside the project, an unreachable server falls back, backfill copies spans, metrics and logs, and project delete
removes all three. The same tests run on a single server and on a two-shard cluster.

## Measured

`bench/clickhouse_bench.py 2000000` against ClickHouse 25.8 in Docker on the same i5-14400 desktop (2M spans, 8 per trace,
over 30 days): 112,000 spans/s inserted; trace open p50 4.5 ms / p95 7.8 ms; span body p50 6.6 ms; Workbench over 30 days:
count 68 ms, group by service 42 ms, text search in attributes 31 ms, per day 34 ms, traces per user 101 ms. (On disk it
took 33 MiB, but the benchmark's bodies repeat; real bodies compress less.)
