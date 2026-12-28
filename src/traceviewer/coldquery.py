"""SQL Workbench over the cold tier: when a query's window reaches days that live in Parquet, it runs on DuckDB over the
project's SQLite shards (DuckDB's sqlite extension, installed once by ``traceviewer cold-setup``) plus its Parquet days,
behind the same ``records`` / ``traces`` / ``metrics`` / ``logs`` tables as the SQLite path.

Queries are written for SQLite, so they are parsed into DuckDB's syntax tree and the constructs that behave differently
are rewritten: LIKE is case-insensitive (ILIKE), json_extract returns plain text, the 'unixepoch' date functions
(strftime/datetime/date/time) become to_timestamp + strftime with SQLite's format letters, integer division stays
integer, columns a grouped query selects without grouping get any_value() (SQLite picks a row's value), times are UTC
and NULLs sort first ascending / last descending, as in SQLite. Every built-in page query is checked to give the same
rows on both engines (tests/test_coldstore.py). Safety: only SELECT (the parser refuses anything else), no table functions, only the four tables (or the
query's own CTEs), and the connection may read exactly this project's files: everything else on disk, network access,
ATTACH, INSTALL, COPY and settings changes are refused by DuckDB itself (enable_external_access off, allowed_paths,
lock_configuration). A timer interrupts it after the time limit."""

from __future__ import annotations

import copy
import json
import threading
import time

from . import coldstore

ALLOWED = {"records", "traces", "metrics", "logs"}
_ONCE: dict[str, dict] = {}


def ready() -> bool:
    """The sqlite extension is installed (``traceviewer cold-setup``); loading never downloads anything."""
    if not coldstore.available():
        return False
    import duckdb
    c = duckdb.connect()
    try:
        c.execute("SET autoinstall_known_extensions = false; SET autoload_known_extensions = false; LOAD sqlite")
        return True
    except duckdb.Error:
        return False
    finally:
        c.close()


def setup() -> None:
    """One-time download of DuckDB's sqlite extension (signed by DuckDB); afterwards everything works offline."""
    import duckdb
    c = duckdb.connect()
    try:
        c.execute("INSTALL sqlite")
        c.execute("LOAD sqlite")
    finally:
        c.close()


# -- SQLite -> DuckDB rewriting on the syntax tree ----------------------------------------------------------------

def _template(con, expr: str) -> dict:
    """A syntax-tree node for ``expr`` (built once by serializing a tiny SELECT), used to build rewritten nodes."""
    if expr not in _ONCE:
        j = json.loads(con.execute("SELECT json_serialize_sql(?)", [f"SELECT {expr}"]).fetchone()[0])
        _ONCE[expr] = j["statements"][0]["node"]["select_list"][0]
    return copy.deepcopy(_ONCE[expr])


def _lit(node) -> tuple[str, object] | None:
    """(kind, value) of a constant in either syntax-tree shape: DuckDB 2.x {"literal": {"kind", "text"}} or 1.x
    {"value": {"type": {"id"}, "value"}}. kind is STRING, NUMBER, NULL or OTHER."""
    if not isinstance(node, dict) or node.get("class") != "CONSTANT":
        return None
    if "literal" in node:
        k = str(node["literal"].get("kind", ""))
        kind = "STRING" if k == "STRING" else "NULL" if k == "NULL" else "NUMBER" if k.startswith(("INTEGER", "BIGINT", "SMALLINT", "TINYINT", "DECIMAL", "DOUBLE", "FLOAT", "HUGEINT")) else "OTHER"
        return kind, node["literal"].get("text")
    v = node.get("value", {})
    t = str(v.get("type", {}).get("id", ""))
    kind = "NULL" if v.get("is_null") else "STRING" if t == "VARCHAR" else "NUMBER" if t in ("INTEGER", "BIGINT", "SMALLINT", "TINYINT", "DECIMAL", "DOUBLE", "FLOAT", "HUGEINT", "UBIGINT") else "OTHER"
    return kind, v.get("value")


def _set_text(node: dict, text: str) -> None:
    if "literal" in node:
        node["literal"]["text"] = text
    else:
        node["value"]["value"] = text


def _const(node) -> str | None:
    lit = _lit(node)
    return str(lit[1]) if lit and lit[0] == "STRING" else None


def _args(fn: dict) -> list[dict]:
    return [a["expression"] for a in fn.get("arguments", [])] if fn.get("arguments") and isinstance(fn["arguments"][0], dict) and "expression" in fn["arguments"][0] else fn.get("children", [])


def _set_args(fn: dict, args: list[dict]) -> None:
    if "arguments" in fn:
        fn["arguments"] = [{"name": "", "expression": a} for a in args]
    else:
        fn["children"] = args


def _strf(con, fmt: str, ts: dict) -> dict:
    """strftime(to_timestamp(ts), fmt) with SQLite's %f (SS.SSS) mapped to DuckDB's %S.%g."""
    node = _template(con, "strftime(to_timestamp(0), 'x')")
    inner = _args(node)[0]
    _set_args(inner, [ts])
    fmt_node = _args(node)[1]
    _set_text(fmt_node, fmt.replace("%f", "%S.%g"))
    _set_args(node, [inner, fmt_node])
    return node


def _rewrite(con, node):
    if isinstance(node, list):
        return [_rewrite(con, x) for x in node]
    if not isinstance(node, dict):
        return node
    node = {k: _rewrite(con, v) for k, v in node.items()}
    if node.get("class") == "FUNCTION":
        name = str(node.get("function_name", "")).lower()
        args = _args(node)
        if name in ("~~", "!~~"):  # SQLite LIKE ignores ASCII case
            node["function_name"] = name + "*"
            node.get("qualified_name", {})["path"] = [name + "*"]
        elif name == "json_extract" and len(args) == 2:
            node["function_name"] = "json_extract_string"
            node.get("qualified_name", {})["path"] = ["json_extract_string"]
        elif name in ("strftime", "datetime", "date", "time"):
            fmt, rest = (_const(args[0]), args[1:]) if name == "strftime" and args else ({"datetime": "%Y-%m-%d %H:%M:%S", "date": "%Y-%m-%d", "time": "%H:%M:%S"}.get(name), args)
            mods = [_const(a) for a in rest[1:]]
            if fmt is not None and rest and "unixepoch" in mods:
                new = _strf(con, fmt, rest[0])
                new["alias"] = node.get("alias", "")  # keep `AS day` so GROUP BY day still finds it
                return new
    if node.get("class") == "COMPARISON":  # json_extract(...) compared with a number: compare as a number, like SQLite
        for side, other in (("left", "right"), ("right", "left")):
            s, o = node.get(side), node.get(other)
            if isinstance(s, dict) and s.get("function_name") == "json_extract_string" and (_lit(o) or ("",))[0] == "NUMBER":
                cast = _template(con, "TRY_CAST(NULL AS DOUBLE)")
                cast["child"] = s
                node[side] = cast
    return node


AGGREGATES = {"count", "sum", "avg", "min", "max", "total", "group_concat", "string_agg", "any_value", "first", "last", "median",
              "count_star", "stddev", "variance", "bool_and", "bool_or", "array_agg", "list", "quantile", "mode"}


def _colname(ref: dict) -> str:
    return str((ref.get("column_names") or [""])[-1]).lower()


def _wrap_bare(con, node, grouped: set[str], aliases: set[str]):
    """SQLite lets a grouped query select columns it does not group by (one row's value); DuckDB needs any_value()."""
    if isinstance(node, list):
        return [_wrap_bare(con, x, grouped, aliases) for x in node]
    if not isinstance(node, dict):
        return node
    cls = node.get("class")
    if cls in ("SUBQUERY", "WINDOW") or (cls == "FUNCTION" and str(node.get("function_name", "")).lower() in AGGREGATES):
        return node
    if cls == "COLUMN_REF":
        if _colname(node) in grouped or _colname(node) in aliases:
            return node
        wrapped = _template(con, "any_value(x)")
        _set_args(wrapped, [node])
        return wrapped
    return {k: _wrap_bare(con, v, grouped, aliases) for k, v in node.items()}


def _bare_columns(con, node):
    if isinstance(node, list):
        return [_bare_columns(con, x) for x in node]
    if not isinstance(node, dict):
        return node
    node = {k: _bare_columns(con, v) for k, v in node.items()}
    if node.get("type") == "SELECT_NODE" and node.get("group_expressions"):
        grouped = {_colname(g) for g in node["group_expressions"] if isinstance(g, dict) and g.get("class") == "COLUMN_REF"}
        exprs = [json.dumps(g, sort_keys=True) for g in node["group_expressions"]]
        positions = {int(float(_lit(g)[1])) for g in node["group_expressions"] if (_lit(g) or ("",))[0] == "NUMBER"}
        new = []
        for i, e in enumerate(node["select_list"], 1):
            if i in positions:  # GROUP BY 1, 2 ...
                new.append(e)
                continue
            bare = dict(e)
            bare.pop("alias", None)
            if str(e.get("alias", "")).lower() in grouped or json.dumps(bare, sort_keys=True) in exprs \
                    or any(json.dumps(dict(e, alias=""), sort_keys=True) == x for x in exprs):
                new.append(e)  # the expression is itself a GROUP BY expression
                continue
            w = _wrap_bare(con, e, grouped, set())
            if isinstance(w, dict) and e.get("alias"):
                w["alias"] = e["alias"]
            new.append(w)
        node["select_list"] = new
    return node


def _check(node, ctes: set[str]) -> None:
    if isinstance(node, list):
        for x in node:
            _check(x, ctes)
        return
    if not isinstance(node, dict):
        return
    t = node.get("type")
    if t == "TABLE_FUNCTION":
        raise coldstore_query_error("table functions are not allowed: only SELECT over the records, traces, metrics and logs tables")
    if t == "BASE_TABLE":
        name = str(node.get("table_name", "")).lower()
        if node.get("schema_name") or node.get("catalog_name") or (name not in ALLOWED and name not in ctes):
            raise coldstore_query_error(f"unknown table {name}: use records, traces, metrics or logs")
    for v in node.values():
        _check(v, ctes)


def _ctes(node, out: set[str]) -> set[str]:
    if isinstance(node, list):
        for x in node:
            _ctes(x, out)
    elif isinstance(node, dict):
        for item in (node.get("cte_map") or {}).get("map", []) or []:
            if isinstance(item, dict) and "key" in item:
                out.add(str(item["key"]).lower())
        for v in node.values():
            _ctes(v, out)
    return out


def translate(con, sql: str) -> str:
    j = json.loads(con.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()[0])
    if j.get("error"):
        raise coldstore_query_error(str(j.get("error_message") or "only SELECT queries are allowed")[:300])
    if len(j["statements"]) != 1:
        raise coldstore_query_error("run one statement at a time")
    _check(j, _ctes(j, set()))
    j = _bare_columns(con, _rewrite(con, j))
    return con.execute("SELECT json_deserialize_sql(?)", [json.dumps(j)]).fetchone()[0]


def coldstore_query_error(msg: str, status: int = 400):
    from .sqlquery import QueryError
    return QueryError(msg, status)


# -- running ------------------------------------------------------------------------------------------------------

def _q(path: str) -> str:
    return "'" + str(path).replace("'", "''") + "'"


SPAN_SELECT = ("lower(hex(trace_id)) AS trace_id, lower(hex(span_id)) AS span_id, lower(hex(parent_span_id)) AS parent_span_id, "
               "strftime(make_timestamp(start_ns // 1000), '%Y-%m-%dT%H:%M:%S.%gZ') AS start_timestamp, "
               "strftime(make_timestamp(end_ns // 1000), '%Y-%m-%dT%H:%M:%S.%gZ') AS end_timestamp, start_ns, end_ns, (end_ns - start_ns) / 1e6 AS duration_ms, "
               "name AS span_name, service_name, scope_name, semantic_kind AS kind, operation_name, model, tokens_in, tokens_out, cost, "
               "CAST(error AS INTEGER) AS is_exception, session_id, attributes, resource")
ENV_DUCK = "coalesce(json_extract_string(resource, '$.\"deployment.environment.name\"'), json_extract_string(resource, '$.\"deployment.environment\"'))"


def run(store, project_id: int, sql: str, lo_ns: int | None, limit: int, env: str, timeout_s: float, cell, load_metrics, load_logs) -> dict:
    import duckdb
    from .sqlquery import QueryError
    t0 = time.monotonic()
    con = duckdb.connect()
    timer = threading.Timer(timeout_s, con.interrupt)
    try:
        con.execute("SET autoinstall_known_extensions = false; SET autoload_known_extensions = false; SET threads = 4; SET memory_limit = '1GB'")
        try:
            con.execute("LOAD sqlite")
        except duckdb.Error:
            raise QueryError("older days of this project are in cold storage; run `traceviewer cold-setup` once so queries can include them", 409) from None
        months = [m for m in store.months(project_id) if lo_ns is None or m >= coldstore.day_of(max(lo_ns, 0))[:7]]
        shards = [store.path_of(project_id, m) for m in months]
        days = sorted(d for d in coldstore.cold_days(store, project_id) if lo_ns is None or coldstore._day_lo(d) + coldstore.DAY_NS > lo_ns)
        parquet = [f for d in days for f in coldstore._files(store, project_id, d, "spans")]
        conds = [f"start_ns >= {int(lo_ns)}"] if lo_ns is not None else []
        if env:
            conds.append(f"{ENV_DUCK} = '{env.replace(chr(39), chr(39) * 2)}'")
        where = (" WHERE " + " AND ".join(conds)) if conds else ""
        parts = [f"SELECT {SPAN_SELECT} FROM sqlite_scan({_q(p)}, 'spans'){where}" for p in shards]
        if parquet:
            parts.append(f"SELECT {SPAN_SELECT} FROM read_parquet([{', '.join(_q(f) for f in parquet)}], union_by_name = true){where}")
        empty_r = "SELECT " + ", ".join(f"NULL AS {c}" for c in ("trace_id", "span_id", "parent_span_id", "start_timestamp", "end_timestamp", "start_ns", "end_ns",
                                                             "duration_ms", "span_name", "service_name", "scope_name", "kind", "operation_name", "model", "tokens_in",
                                                             "tokens_out", "cost", "is_exception", "session_id", "attributes", "resource")) + " WHERE false"
        con.execute(f"CREATE VIEW records AS {' UNION ALL '.join(parts) or empty_r}")
        tconds = [f"start_ns >= {int(lo_ns)}"] if lo_ns is not None else []
        if env:
            tconds.append(f"lower(hex(trace_id)) IN (SELECT trace_id FROM records)")
        twhere = (" WHERE " + " AND ".join(tconds)) if tconds else ""
        tparts = [f"SELECT lower(hex(trace_id)) AS trace_id, root_name, service_name, session_id, user_id, start_ns, end_ns, (end_ns - start_ns) / 1e6 AS duration_ms, "
                  f"span_count, error_count, tokens_in, tokens_out, cost, is_agent FROM sqlite_scan({_q(p)}, 'trace_summary'){twhere}" for p in shards]
        con.execute("CREATE VIEW traces AS " + (" UNION ALL ".join(tparts) or "SELECT NULL AS trace_id, NULL AS root_name, NULL AS service_name, NULL AS session_id, "
                    "NULL AS user_id, NULL AS start_ns, NULL AS end_ns, NULL AS duration_ms, NULL AS span_count, NULL AS error_count, NULL AS tokens_in, "
                    "NULL AS tokens_out, NULL AS cost, NULL AS is_agent WHERE false"))
        if "metrics" in sql.lower():
            load_metrics(con)
        if "logs" in sql.lower():
            load_logs(con)
        allowed = [p + s for p in shards for s in ("", "-wal", "-shm")] + parquet
        con.execute("SET allowed_paths = [" + ", ".join(_q(p) for p in allowed) + "]")
        con.execute("SET TimeZone = 'UTC'; SET integer_division = true; SET default_null_order = 'nulls_first_on_asc_last_on_desc'; SET enable_external_access = false; SET lock_configuration = true")
        query = translate(con, sql)
        timer.start()
        cur = con.execute(query)
        cols = [d[0] for d in cur.description or []]
        rows = [[cell(v) for v in r] for r in cur.fetchmany(limit + 1)]
    except duckdb.InterruptException:
        raise QueryError(f"the query took longer than {timeout_s:g} s and was stopped; narrow the time window or add a WHERE") from None
    except duckdb.Error as e:
        raise QueryError(str(e).split("\n")[0][:300]) from None
    finally:
        timer.cancel()
        con.close()
    return {"columns": cols, "rows": rows[:limit], "truncated": len(rows) > limit, "ms": round((time.monotonic() - t0) * 1000, 1),
            "shards": len(shards), "cold_days": len(days), "engine": "duckdb"}
