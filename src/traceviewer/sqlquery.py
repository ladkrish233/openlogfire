"""SQL Workbench backend: run a user's read-only SELECT over ONE project's data.

Safety, in layers: (1) a fresh in-memory connection with only this project's shard files attached read-only (``mode=ro``), so
another project's data is not reachable; (2) an authorizer that allows only SELECT, reads of the two exposed views (and the
shard tables behind them) and plain functions, and denies everything else (ATTACH, PRAGMA, DDL, DML, extensions); (3) a
statement time limit enforced by a progress handler, a row limit, a cell-size limit and a statement-length limit; (4) a per-project
rate limit. The data shows up as two views:

  records  one row per span: trace_id, span_id, parent_span_id, start_timestamp, end_timestamp, start_ns, end_ns, duration_ms,
           span_name, service_name, scope_name, kind, operation_name, model, tokens_in, tokens_out, cost, is_exception,
           session_id, attributes (JSON text), resource (JSON text), and Logfire's column names read from them (message,
           exception_type, exception_message, exception_stacktrace, http_method, http_route, http_response_status_code, ...)
  metrics  one row per exported metric data point: metric_name, unit, service_name, recorded_ns, recorded_timestamp, scalar_value,
           point_count (histograms: the mean is scalar_value), attributes (JSON text); kept 7 days
  traces   one row per trace: trace_id, root_name, service_name, session_id, user_id, start_ns, end_ns, duration_ms, span_count,
           error_count, tokens_in, tokens_out, cost, is_agent
  logs     one row per log record (Kubernetes, Docker, hosts, OTLP logs): ts_ns, timestamp, level, source, service_name, body,
           attributes (JSON text; resource attributes as "resource.*" keys); kept 7 days
"""

from __future__ import annotations

import contextvars
import sqlite3
import threading
import time
from collections import deque
from urllib.parse import quote

from .partition import month_of_ns
from .store import Store

MAX_SQL, MAX_ROWS, MAX_CELL, MAX_SHARDS, TIMEOUT_S, PER_MINUTE = 20_000, 1000, 20_000, 9, 5.0, 30
MAX_VALUE = 50_000_000  # bytes in any one string or blob: zeroblob(900000000) alone takes 1.7 GB in well under TIMEOUT_S
# Python 3.10 has no Connection.setlimit: refuse the functions that build a huge value in one call instead
_BIG_VALUE_FUNCS = () if hasattr(sqlite3.Connection, "setlimit") else ("zeroblob", "randomblob", "printf", "format")
WINDOWS = {"1h": 3600, "6h": 6 * 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "90d": 90 * 86400, "all": None}

RECORDS_COLUMNS = ["trace_id", "span_id", "parent_span_id", "start_timestamp", "end_timestamp", "start_ns", "end_ns", "duration_ms", "span_name",
                   "service_name", "scope_name", "kind", "operation_name", "model", "tokens_in", "tokens_out", "cost", "is_exception", "session_id",
                   "attributes", "resource"]
# Logfire's records column names, read from the span's attributes/resource, so queries written for Logfire run here unchanged:
# (column, JSON column, keys tried in order, is integer, fallback column)
LOGFIRE_COLUMNS = [
    ("message", "attributes", ("logfire.msg",), False, "name"),
    ("exception_type", "attributes", ("exception.type",), False, None),
    ("exception_message", "attributes", ("exception.message",), False, None),
    ("exception_stacktrace", "attributes", ("exception.stacktrace",), False, None),
    ("http_method", "attributes", ("http.request.method", "http.method"), False, None),
    ("http_route", "attributes", ("http.route",), False, None),
    ("http_response_status_code", "attributes", ("http.response.status_code", "http.status_code"), True, None),
    ("url_full", "attributes", ("url.full", "http.url"), False, None),
    ("otel_scope_name", None, (), False, "scope_name"),
    ("service_version", "resource", ("service.version",), False, None),
    ("deployment_environment", "resource", ("deployment.environment.name", "deployment.environment"), False, None),
]
RECORDS_COLUMNS += [c[0] for c in LOGFIRE_COLUMNS]


def logfire_columns(extract) -> str:
    """The LOGFIRE_COLUMNS select list for one SQL dialect; extract(json_col, key, is_int) reads one key."""
    out = []
    for col, src, keys, is_int, fallback in LOGFIRE_COLUMNS:
        parts = [extract(src, k, is_int) for k in keys] + ([fallback] if fallback else [])
        out.append((parts[0] if len(parts) == 1 else f"coalesce({', '.join(parts)})") + f" AS {col}")
    return ", ".join(out)


_SQLITE_COLS = logfire_columns(lambda src, k, is_int: f"json_extract({src}, '$.\"{k}\"')")
TRACES_COLUMNS = ["trace_id", "root_name", "service_name", "session_id", "user_id", "start_ns", "end_ns", "duration_ms", "span_count", "error_count",
                  "tokens_in", "tokens_out", "cost", "is_agent"]
EXAMPLES = [
    ("Latest spans", "SELECT start_timestamp, service_name, span_name, duration_ms\nFROM records\nORDER BY start_ns DESC"),
    ("Errors", "SELECT start_timestamp, service_name, span_name, attributes\nFROM records\nWHERE is_exception = 1\nORDER BY start_ns DESC"),
    ("Cost by model", "SELECT model, count(*) AS calls, sum(tokens_in) AS tokens_in, sum(tokens_out) AS tokens_out, sum(cost) AS cost\nFROM records\nWHERE model IS NOT NULL\nGROUP BY model\nORDER BY cost DESC"),
    ("Slowest spans", "SELECT span_name, service_name, round(duration_ms, 1) AS ms, trace_id\nFROM records\nORDER BY duration_ms DESC"),
    ("Tool calls", "SELECT span_name, count(*) AS calls, round(avg(duration_ms), 1) AS avg_ms\nFROM records\nWHERE kind = 'tool'\nGROUP BY span_name\nORDER BY calls DESC"),
    ("Traces per hour", "SELECT strftime('%Y-%m-%d %H:00', start_ns / 1e9, 'unixepoch') AS hour, count(*) AS traces, sum(error_count) AS errors\nFROM traces\nGROUP BY hour\nORDER BY hour DESC"),
    ("Top users", "SELECT user_id, count(*) AS traces, sum(cost) AS cost\nFROM traces\nWHERE user_id IS NOT NULL\nGROUP BY user_id\nORDER BY traces DESC"),
    ("Recent error logs", "SELECT timestamp, service_name, body FROM logs WHERE level = 'error' ORDER BY ts_ns DESC LIMIT 50"),
]


class QueryError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


_hits: dict[int, deque] = {}
_lock = threading.Lock()


def _rate(project_id: int) -> None:
    now = time.time()
    with _lock:
        q = _hits.setdefault(project_id, deque())
        while q and q[0] <= now - 60:
            q.popleft()
        if len(q) >= PER_MINUTE:
            raise QueryError("too many queries: try again in a minute", 429)
        q.append(now)


_TS = "strftime('%Y-%m-%dT%H:%M:%fZ', {c} / 1e9, 'unixepoch')"


# The sidebar's Environment picker (cookie olf_env, set per request by the app): records and traces only show spans whose
# resource says deployment.environment(.name) = that value. Empty = every environment.
ENV = contextvars.ContextVar("olf_env", default="")
ENV_SQL = "coalesce(json_extract(resource, '$.\"deployment.environment.name\"'), json_extract(resource, '$.\"deployment.environment\"'))"


def env_attrs_clause(col: str = "attrs") -> tuple[str, list]:
    """(" AND ...", args) limiting metric points or log records to the picked environment ("" when none). Their resource
    attributes are stored as resource.* keys in ``col``."""
    env = ENV.get()
    if not env:
        return "", []
    return (f" AND coalesce(json_extract({col}, '$.\"resource.deployment.environment.name\"'), json_extract({col}, '$.\"resource.deployment.environment\"')) = ?", [env])


def _views(alias: list[str], lo_ns: int | None) -> tuple[str, str]:
    conds = [f"start_ns >= {int(lo_ns)}"] if lo_ns is not None else []
    env = ENV.get()
    if env:
        conds.append(f"{ENV_SQL} = '{env.replace(chr(39), chr(39) * 2)}'")
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    recs = " UNION ALL ".join(
        f"SELECT lower(hex(trace_id)) AS trace_id, lower(hex(span_id)) AS span_id, lower(hex(parent_span_id)) AS parent_span_id, "
        f"{_TS.format(c='start_ns')} AS start_timestamp, {_TS.format(c='end_ns')} AS end_timestamp, start_ns, end_ns, (end_ns - start_ns) / 1e6 AS duration_ms, "
        f"name AS span_name, service_name, scope_name, semantic_kind AS kind, operation_name, model, tokens_in, tokens_out, cost, error AS is_exception, "
        f"session_id, attributes, resource, {_SQLITE_COLS} FROM {a}.spans{where}" for a in alias)
    trs = " UNION ALL ".join(
        f"SELECT lower(hex(trace_id)) AS trace_id, root_name, service_name, session_id, user_id, start_ns, end_ns, (end_ns - start_ns) / 1e6 AS duration_ms, "
        f"span_count, error_count, tokens_in, tokens_out, cost, is_agent FROM {a}.trace_summary{_trace_where(a, lo_ns, env)}" for a in alias)
    return recs, trs


def _trace_where(a: str, lo_ns: int | None, env: str) -> str:
    conds = [f"start_ns >= {int(lo_ns)}"] if lo_ns is not None else []
    if env:  # trace_summary has no resource: keep traces with a span from that environment
        conds.append(f"trace_id IN (SELECT trace_id FROM {a}.spans WHERE {ENV_SQL} = '{env.replace(chr(39), chr(39) * 2)}')")
    return (" WHERE " + " AND ".join(conds)) if conds else ""


def _authorizer(action, a1, a2, db, source):
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ:
        # a table with no database name is a CTE or subquery of the user's own statement; named ones must be the exposed tables
        return sqlite3.SQLITE_OK if db is None or a1 in ("records", "traces", "spans", "trace_summary", "metrics", "logs") else sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION:
        name = str(a2).lower()
        return sqlite3.SQLITE_DENY if name.startswith(("load_", "writefile", "readfile", "edit", "fts3_tokenizer")) or name in _BIG_VALUE_FUNCS else sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


MAX_METRIC_ROWS = 200_000


MAX_LOG_ROWS = 200_000


def _log_rows(store: Store, project_id: int, lo_ns: int | None) -> list:
    ec, ea = env_attrs_clause()
    with store.catalog() as c:
        return c.execute(f"SELECT ts_ns, level, source, service, body, attrs FROM log_records WHERE project_id = ? AND ts_ns >= ?{ec} ORDER BY ts_ns DESC LIMIT ?",
                         (project_id, lo_ns or 0, *ea, MAX_LOG_ROWS)).fetchall()


def _metric_rows(store: Store, project_id: int, lo_ns: int | None) -> list:
    with store.catalog() as c:
        ec, ea = env_attrs_clause()
        return c.execute(f"SELECT name, unit, service, ts_ns, value, count, attrs FROM metric_points WHERE project_id = ? AND ts_ns >= ?{ec} ORDER BY ts_ns DESC LIMIT ?",
                         (project_id, lo_ns or 0, *ea, MAX_METRIC_ROWS)).fetchall()


def _load_logs(conn, store: Store, project_id: int, lo_ns: int | None) -> None:
    """The ``logs`` table: log records (Kubernetes, Docker, hosts, OTLP logs) copied from the catalog, newest first, capped."""
    conn.execute("CREATE TEMP TABLE logs (ts_ns INTEGER, timestamp TEXT, level TEXT, source TEXT, service_name TEXT, body TEXT, attributes TEXT)")
    rows = _log_rows(store, project_id, lo_ns)
    conn.executemany("INSERT INTO logs VALUES (?, strftime('%Y-%m-%dT%H:%M:%SZ', ? / 1000000000, 'unixepoch'), ?, ?, ?, ?, ?)", [(r[0], r[0], *r[1:]) for r in rows])


def _load_metrics(conn, store: Store, project_id: int, lo_ns: int | None) -> None:
    """The ``metrics`` table: one row per exported data point (copied from the catalog, newest first, capped)."""
    conn.execute("CREATE TEMP TABLE metrics (metric_name TEXT, unit TEXT, service_name TEXT, recorded_ns INTEGER, recorded_timestamp TEXT, scalar_value REAL, point_count INTEGER, attributes TEXT)")
    rows = _metric_rows(store, project_id, lo_ns)
    conn.executemany("INSERT INTO metrics VALUES (?,?,?,?,strftime('%Y-%m-%dT%H:%M:%SZ', ? / 1000000000, 'unixepoch'),?,?,?)", [(r[0], r[1], r[2], r[3], r[3], r[4], r[5], r[6]) for r in rows])


def _cell(v):
    import datetime as _dt
    import decimal
    if isinstance(v, (bytes, bytearray)):
        return v.hex()
    if isinstance(v, decimal.Decimal):  # DuckDB results (cold-storage queries) carry richer types than SQLite's
        return float(v)
    if isinstance(v, (_dt.datetime, _dt.date, _dt.time)):
        return v.isoformat()
    if isinstance(v, _dt.timedelta):
        return v.total_seconds()
    if isinstance(v, (list, tuple, dict)):
        import json as _json
        return _json.dumps(v, default=str)[:MAX_CELL]
    if isinstance(v, str) and len(v) > MAX_CELL:
        return v[:MAX_CELL] + "…"
    return v


def run(store: Store, project_id: int, sql: str, window: str = "24h", limit: int = 100, explain: bool = False, internal: bool = False) -> dict:
    """Execute one SELECT. Returns {columns, rows, truncated, ms, shards}. Raises QueryError."""
    sql = (sql or "").strip().rstrip(";").strip()
    if not sql:
        raise QueryError("write a query first")
    if len(sql) > MAX_SQL:
        raise QueryError(f"a query is limited to {MAX_SQL} characters")
    if sql.split(None, 1)[0].lower() not in ("select", "with", "values"):
        raise QueryError("only SELECT queries are allowed (a query starts with SELECT or WITH)")
    if window not in WINDOWS:
        raise QueryError(f"window must be one of: {', '.join(WINDOWS)}")
    try:
        limit = max(1, min(int(limit), MAX_ROWS))
    except (TypeError, ValueError):
        raise QueryError("limit must be a number") from None
    if not internal:  # pages built on fixed queries are not what the user-facing limit is for
        _rate(project_id)
    lo_ns = None if WINDOWS[window] is None else time.time_ns() - WINDOWS[window] * 10**9
    note = None
    from . import chquery
    if not explain and chquery.ready():
        try:
            return chquery.run(project_id, sql, lo_ns, limit, ENV.get(), TIMEOUT_S)
        except chquery.QueryRefused as e:
            raise QueryError(str(e)) from None
        except chquery.Untranslatable as e:
            note = f"ClickHouse could not run this query ({e}); these results come from SQLite, which may keep fewer days"
    from . import coldstore
    if not explain and coldstore.has_cold(store, project_id):
        reach = [d for d in coldstore.cold_days(store, project_id) if lo_ns is None or coldstore._day_lo(d) + coldstore.DAY_NS > lo_ns]
        if reach:  # the window reaches days that live in Parquet: run on DuckDB over both tiers
            from . import coldquery
            if coldquery.ready():
                try:
                    return coldquery.run(store, project_id, sql, lo_ns, limit, ENV.get(), TIMEOUT_S,
                                         lambda: _metric_rows(store, project_id, lo_ns), lambda: _log_rows(store, project_id, lo_ns))
                except coldquery.Untranslatable as e:
                    hot = coldstore.day_of(coldstore._day_lo(max(reach)) + coldstore.DAY_NS)
                    note = (f"this query uses SQLite syntax the cold-storage engine cannot run ({e}); the results cover the days still in SQLite "
                            f"(from {hot}), not the {len(reach)} older day(s) in cold storage")
            else:
                note = f"{len(reach)} older day(s) are in cold storage and are not included: run `traceviewer cold-setup` once to query them"
    months = store.months(project_id)
    if lo_ns is not None:
        months = [m for m in months if m >= month_of_ns(max(lo_ns, 0))]
    months = months[:MAX_SHARDS]
    conn = sqlite3.connect(":memory:", uri=True, check_same_thread=False)
    t0 = time.monotonic()
    try:
        conn.execute("PRAGMA cache_size=-8192")
        if not _BIG_VALUE_FUNCS:
            conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_VALUE)
        alias = []
        for i, m in enumerate(months):
            conn.execute(f"ATTACH DATABASE ? AS s{i}", (f"file:{quote(store.path_of(project_id, m), safe='/:')}?mode=ro",))
            alias.append(f"s{i}")
        if alias:
            recs, trs = _views(alias, lo_ns)
        else:  # no data yet: empty views with the right columns
            recs = "SELECT NULL AS " + ", NULL AS ".join(RECORDS_COLUMNS) + " WHERE 0"
            trs = "SELECT NULL AS " + ", NULL AS ".join(TRACES_COLUMNS) + " WHERE 0"
        conn.execute(f"CREATE TEMP VIEW records AS {recs}")
        conn.execute(f"CREATE TEMP VIEW traces AS {trs}")
        if "metrics" in sql.lower():
            _load_metrics(conn, store, project_id, lo_ns)
        if "logs" in sql.lower():
            _load_logs(conn, store, project_id, lo_ns)
        conn.set_authorizer(_authorizer)
        conn.set_progress_handler(lambda: 1 if time.monotonic() - t0 > TIMEOUT_S else 0, 2000)
        cur = conn.execute(("EXPLAIN QUERY PLAN " if explain else "") + sql)
        cols = [d[0] for d in cur.description or []]
        rows = [[_cell(v) for v in r] for r in cur.fetchmany(limit + 1)]
    except (sqlite3.Error, sqlite3.Warning) as e:  # Python < 3.11 reports a second statement as a Warning
        msg = str(e)
        if "one statement" in msg:
            msg = "run one statement at a time"
        elif "interrupted" in msg:
            msg = f"the query took longer than {TIMEOUT_S:g} s and was stopped; narrow the time window or add a WHERE"
        elif "too big" in msg:
            msg = f"a value in this query grew past {MAX_VALUE // 1_000_000} MB and the query was stopped"
        elif "not authorized" in msg:
            msg = "that statement is not allowed: only SELECT over the records, traces, metrics and logs tables"
        raise QueryError(msg[:300]) from None
    finally:
        conn.close()
    out = {"columns": cols, "rows": rows[:limit], "truncated": len(rows) > limit, "ms": round((time.monotonic() - t0) * 1000, 1), "shards": len(months)}
    if note:
        out["note"] = note
    return out
