"""SQL Workbench, dashboards and alerts on ClickHouse (see chstore.py). The user writes the same SQLite SQL as everywhere
else; it is parsed with sqlglot, checked, rewritten and run read-only.

Safety: the statement may read only the ``records`` and ``traces`` tables (and its own CTEs), never a database-qualified
table or a table function (url, file, s3, remote, ...), and no function that reaches outside the data (dictionaries,
settings, files). Each ``records``/``traces`` reference becomes a subquery pinned to the project, the window and the
picked environment, and ClickHouse runs it with readonly=1 and time, row and memory limits."""

from __future__ import annotations

import json
import re
import time

from . import chstore
from .sqlquery import logfire_columns

ALLOWED = {"records", "traces", "metrics", "logs"}
DENIED_PREFIXES = ("dict", "joinget", "file", "url", "s3", "remote", "hdfs", "azure", "gcs", "executable", "input", "getsetting", "getmacro",
                   "getserver", "getclient", "mysql", "postgresql", "mongodb", "jdbc", "odbc", "sqlite", "redis", "cluster", "merge", "generaterandom",
                   "zookeeper", "system", "hostname", "fqdn", "currentuser", "currentprofiles", "currentroles", "enabledroles", "defaultroles",
                   "filesystem", "uptime", "throwif", "sleep", "catboost", "naivebayes", "deltalake", "hudi", "iceberg", "view", "loop", "numbers",
                   "zeros", "values", "format", "null", "kafka", "nats", "rabbitmq")
CH_FORMAT = {"M": "%i", "f": "%S.%f", "w": "%w", "s": "%s"}  # SQLite strftime codes that differ in ClickHouse; %f there is milliseconds
MAX_MEMORY = 4 * 1024**3


class Untranslatable(Exception):
    pass


class QueryRefused(Exception):
    pass


def ready() -> bool:
    if not chstore.enabled():
        return False
    try:
        import sqlglot  # noqa: F401  (the [clickhouse] extra)
        return True
    except ImportError:
        return False


# SQLite turns unixepoch seconds into milliseconds through a julian-day double (~2.1e14 ms, 1/32 ms steps), so values
# near a half millisecond round differently from exact rounding; doing the same float steps gives SQLite's answer.
_JD_MS = 210866760000000
_SQLITE_MS = "(toInt64(toFloat64({x}) * 1000.0 + " + f"{_JD_MS}.0 + 0.5) - {_JD_MS})"


_LOGFIRE_COLS = logfire_columns(lambda src, k, is_int: f"toInt64OrNull(JSONExtractRaw({src}, '{k}'))" if is_int
                                else f"nullIf(JSONExtractString({src}, '{k}'), '')")


def _records(project_id: int, lo_ns: int | None, env: str, db: str) -> str:
    conds = [f"project_id = {int(project_id)}"] + ([f"start_ns >= {int(lo_ns)}"] if lo_ns is not None else [])
    if env:
        e = env.replace("\\", "\\\\").replace("'", "\\'")
        conds.append(f"coalesce(nullIf(JSONExtractString(resource, 'deployment.environment.name'), ''), JSONExtractString(resource, 'deployment.environment')) = '{e}'")
    return ("SELECT trace_id, span_id, parent_span_id, "
            f"formatDateTime(fromUnixTimestamp64Milli({_SQLITE_MS.format(x='start_ns / 1e9')}, 'UTC'), '%Y-%m-%dT%H:%i:%S.%fZ') AS start_timestamp, "
            f"formatDateTime(fromUnixTimestamp64Milli({_SQLITE_MS.format(x='end_ns / 1e9')}, 'UTC'), '%Y-%m-%dT%H:%i:%S.%fZ') AS end_timestamp, "
            "start_ns, end_ns, (end_ns - start_ns) / 1e6 AS duration_ms, name AS span_name, service_name, scope_name, semantic_kind AS kind, "
            "operation_name, model, tokens_in, tokens_out, cost, error AS is_exception, session_id, attributes, resource, "
            f"{_LOGFIRE_COLS} FROM {db}.spans FINAL WHERE {' AND '.join(conds)}")


def _env_attrs(env: str) -> str:
    """Metric points and log records keep resource attributes as "resource.*" keys in attrs."""
    if not env:
        return ""
    e = env.replace("\\", "\\\\").replace("'", "\\'")
    return (f" AND coalesce(nullIf(JSONExtractString(attrs, 'resource.deployment.environment.name'), ''), "
            f"JSONExtractString(attrs, 'resource.deployment.environment')) = '{e}'")


def _metrics(project_id: int, lo_ns: int | None, env: str, db: str) -> str:
    lo = f" AND ts_ns >= {int(lo_ns)}" if lo_ns is not None else ""
    return ("SELECT name AS metric_name, unit, service AS service_name, ts_ns AS recorded_ns, "
            "formatDateTime(fromUnixTimestamp64Milli(intDiv(ts_ns, 1000000), 'UTC'), '%Y-%m-%dT%H:%i:%SZ') AS recorded_timestamp, "
            f"value AS scalar_value, count AS point_count, attrs AS attributes FROM {db}.metric_points WHERE project_id = {int(project_id)}{lo}{_env_attrs(env)}")


def _logs(project_id: int, lo_ns: int | None, env: str, db: str) -> str:
    lo = f" AND ts_ns >= {int(lo_ns)}" if lo_ns is not None else ""
    return ("SELECT ts_ns, formatDateTime(fromUnixTimestamp64Milli(intDiv(ts_ns, 1000000), 'UTC'), '%Y-%m-%dT%H:%i:%SZ') AS timestamp, level, source, "
            f"service AS service_name, body, attrs AS attributes FROM {db}.log_records WHERE project_id = {int(project_id)}{lo}{_env_attrs(env)}")


def _traces(records_sql: str) -> str:
    # inner names differ from every column: ClickHouse lets an alias shadow a column inside other aggregates, SQLite does not
    first = "if(parent_span_id IS NULL, 0, 1) * 1e19 + start_ns"  # the root span, else the earliest
    return ("SELECT trace_id, t_root AS root_name, t_service AS service_name, t_session AS session_id, t_user AS user_id, t_start AS start_ns, "
            "t_end AS end_ns, (t_end - t_start) / 1e6 AS duration_ms, t_spans AS span_count, t_errors AS error_count, t_in AS tokens_in, "
            "t_out AS tokens_out, t_cost AS cost, t_agent AS is_agent FROM ("
            f"SELECT trace_id, argMin(span_name, {first}) AS t_root, argMin(service_name, {first}) AS t_service, any(session_id) AS t_session, "
            "nullIf(any(coalesce(nullIf(JSONExtractString(attributes, 'user.id'), ''), nullIf(JSONExtractString(attributes, 'enduser.id'), ''))), '') AS t_user, "
            "min(start_ns) AS t_start, max(coalesce(end_ns, start_ns)) AS t_end, count() AS t_spans, sum(is_exception) AS t_errors, "
            "sum(tokens_in) AS t_in, sum(tokens_out) AS t_out, sum(cost) AS t_cost, max(kind = 'agent' OR operation_name = 'invoke_agent') AS t_agent "
            f"FROM ({records_sql}) GROUP BY trace_id)")


def _time_fn(fn, exp):
    """SQLite strftime/datetime/date(x, 'unixepoch') -> ClickHouse formatDateTime(toDateTime64(x), fmt)."""
    name = fn.name.lower()
    args = list(fn.expressions)
    if name == "strftime":
        if len(args) < 2 or not isinstance(args[0], exp.Literal):
            raise Untranslatable("strftime needs a literal format")
        fmt, value, mods = args[0].this, args[1], args[2:]
    else:
        if not args:
            raise Untranslatable(f"{name}() without a value")
        fmt, value, mods = {"datetime": "%Y-%m-%d %H:%M:%S", "date": "%Y-%m-%d", "time": "%H:%M:%S"}[name], args[0], args[1:]
    if [m.this for m in mods if isinstance(m, exp.Literal)] != ["unixepoch"] or len(mods) != 1:
        raise Untranslatable(f"{name}() is supported with 'unixepoch' only")
    fmt = re.sub(r"%(.)", lambda m: CH_FORMAT.get(m.group(1), m.group(0)), fmt)
    secs = exp.Anonymous(this="toFloat64", expressions=[exp.Paren(this=value)])
    jd = exp.Add(this=exp.Add(this=exp.Mul(this=secs, expression=exp.Literal.number("1000.0")), expression=exp.Literal.number(f"{_JD_MS}.0")),
                 expression=exp.Literal.number("0.5"))
    ms = exp.Paren(this=exp.Sub(this=exp.Anonymous(this="toInt64", expressions=[jd]), expression=exp.Literal.number(_JD_MS)))
    return exp.Anonymous(this="formatDateTime", expressions=[  # whole milliseconds the way SQLite rounds them (see _SQLITE_MS)
        exp.Anonymous(this="fromUnixTimestamp64Milli", expressions=[ms, exp.Literal.string("UTC")]), exp.Literal.string(fmt)])


def _json_fn(node, exp):
    """SQLite json_extract / ->> return the value with its JSON type; ClickHouse's JSONExtract(..., 'Dynamic') does too."""
    path = node.expression
    if not isinstance(path, exp.JSONPath):
        raise Untranslatable("json_extract needs a literal path")
    keys = []
    for part in path.expressions:
        if isinstance(part, exp.JSONPathRoot):
            continue
        if isinstance(part, exp.JSONPathKey) and isinstance(part.this, str):
            keys.append(exp.Literal.string(part.this))
        elif isinstance(part, exp.JSONPathSubscript) and isinstance(part.this, int):
            keys.append(exp.Literal.number(part.this + 1))  # ClickHouse counts array items from 1
        else:
            raise Untranslatable("that JSON path")
    if not keys:
        return node.this
    return exp.Anonymous(this="JSONExtract", expressions=[node.this, *keys, exp.Literal.string("Dynamic")])


def _wrap_bare(sel, exp) -> None:
    """SQLite lets a grouped query name a column that is neither grouped nor aggregated (it takes one row's value);
    ClickHouse refuses, so such a select item becomes any(item)."""
    aggs = (exp.AggFunc,)
    group = sel.args.get("group")
    if not group and not any(p.find(*aggs) for p in sel.expressions):
        return
    keys = {g.sql("clickhouse") for g in (group.expressions if group else [])}
    for i, item in enumerate(sel.expressions):
        inner = item.this if isinstance(item, exp.Alias) else item
        if (str(i + 1) in keys or item.alias_or_name in keys or inner.sql("clickhouse") in keys or inner.find(*aggs)
                or not inner.find(exp.Column) or isinstance(inner, exp.Star) or inner.find(exp.Select)):  # a scalar subquery is not a bare column
            continue
        wrapped = exp.Anonymous(this="any", expressions=[inner.copy()])
        sel.expressions[i].replace(exp.alias_(wrapped, item.alias_or_name) if isinstance(item, (exp.Alias, exp.Column)) else wrapped)


SUFFIX = "__olf"


def _outer_selects(tree, exp) -> list:
    if isinstance(tree, exp.Select):
        return [tree]
    if isinstance(tree, (exp.Union, exp.Intersect, exp.Except)):
        return _outer_selects(tree.this, exp) + _outer_selects(tree.expression, exp)
    return []


def _unshadow(sel, exp) -> None:
    """ClickHouse lets an output name stand for its expression everywhere in the select, so `max(x) AS trace_id` next to
    `count(DISTINCT trace_id)` reads the alias; SQLite reads the column. Such names get a suffix (removed again from the
    result's column names); ORDER BY, which means the output in SQLite, follows."""
    used = {c.name.lower() for item in sel.expressions for c in item.find_all(exp.Column)}
    renamed = {}
    for item in sel.expressions:
        if isinstance(item, exp.Alias) and item.alias.lower() in used and not (isinstance(item.this, exp.Column) and item.this.name.lower() == item.alias.lower()):
            renamed[item.alias.lower()] = item.alias + SUFFIX
            item.set("alias", exp.to_identifier(item.alias + SUFFIX))
    order = sel.args.get("order")
    if renamed and order:
        for c in order.find_all(exp.Column):
            if not c.table and c.name.lower() in renamed:
                c.replace(exp.column(renamed[c.name.lower()]))


def translate(sql: str, project_id: int, lo_ns: int | None, env: str) -> str:
    import sqlglot
    from sqlglot import exp
    try:
        tree = sqlglot.parse(sql, read="sqlite")
    except sqlglot.errors.ParseError as e:
        raise Untranslatable(str(e).splitlines()[0][:200]) from None
    if len(tree) != 1 or tree[0] is None:
        raise QueryRefused("run one statement at a time")
    tree = tree[0]
    if not isinstance(tree, (exp.Select, exp.Union, exp.Intersect, exp.Except, exp.Subquery)) and not tree.find(exp.Select):
        raise QueryRefused("only SELECT queries are allowed")
    for bad in (exp.Insert, exp.Update, exp.Delete, exp.Create, exp.Drop, exp.Alter, exp.Command, exp.Set, exp.Pragma):
        if tree.find(bad):
            raise QueryRefused("only SELECT queries are allowed")
    ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    for t in tree.find_all(exp.Table):
        if isinstance(t.this, exp.Func) and (t.this.name or "").lower() in ("json_each", "json_tree"):
            raise Untranslatable(f"{t.this.name.lower()} is SQLite-only")
        if not isinstance(t.this, exp.Identifier) or t.args.get("db") or t.args.get("catalog"):
            raise QueryRefused("only the records and traces tables can be read here")
        if t.name.lower() not in ALLOWED | ctes:
            raise QueryRefused(f"unknown table {t.name}: query records or traces")
    for f in tree.find_all(exp.Func):
        n = (f.name if isinstance(f, exp.Anonymous) else f.sql_name()).lower().replace("_", "")
        if n.startswith(DENIED_PREFIXES):
            raise QueryRefused(f"the function {f.name or n} is not allowed here")
    db = chstore.query_db()[0]
    rec = _records(project_id, lo_ns, env, db)
    views = {"records": rec, "traces": _traces(rec), "metrics": _metrics(project_id, lo_ns, env, db), "logs": _logs(project_id, lo_ns, env, db)}

    def tables(node):
        if isinstance(node, exp.Table) and node.name.lower() in views and node.name.lower() not in ctes:
            alias = node.alias or node.name
            return exp.Subquery(this=sqlglot.parse_one(views[node.name.lower()], read="clickhouse"), alias=exp.TableAlias(this=exp.to_identifier(alias)))
        return node

    def rewrite(node):
        if isinstance(node, exp.Anonymous) and node.name.lower() in ("strftime", "datetime", "date", "time"):
            return _time_fn(node, exp)
        if isinstance(node, (exp.JSONExtractScalar, exp.JSONExtract)):
            return _json_fn(node, exp)
        if isinstance(node, exp.Anonymous) and node.name.lower() == "total":  # SQLite total() is sum() that gives 0.0, not NULL
            return exp.Coalesce(this=exp.Sum(this=node.expressions[0]), expressions=[exp.Literal.number(0)])
        return node

    tree = tree.transform(rewrite)
    for agg in list(tree.find_all(exp.AggFunc)):  # ClickHouse aggregates refuse Dynamic: numbers for sum/avg, text for the rest
        numeric = isinstance(agg, (exp.Sum, exp.Avg))
        for j in list(agg.find_all(exp.Anonymous)):
            if j.name == "JSONExtract" and j.expressions and j.expressions[-1].sql() == "'Dynamic'":
                if j.parent is not agg:  # inside another expression the wanted type (number or text) is unknown: let SQLite answer
                    raise Untranslatable("json_extract inside an expression inside an aggregate")
                j.replace(exp.Anonymous(this="accurateCastOrNull", expressions=[j.copy(), exp.Literal.string("Float64")]) if numeric
                          else exp.Cast(this=j.copy(), to=exp.DataType.build("Nullable(String)", dialect="clickhouse")))
    for sel in list(tree.find_all(exp.Select)):  # the user's selects only: the views go in after
        _wrap_bare(sel, exp)
    for sel in _outer_selects(tree, exp):
        _unshadow(sel, exp)
    return tree.transform(tables).sql("clickhouse")


def run(project_id: int, sql: str, lo_ns: int | None, limit: int, env: str, timeout_s: float) -> dict:
    t0 = time.monotonic()
    q = translate(sql, project_id, lo_ns, env)
    try:
        chstore.ensure()
    except chstore.ChError as e:
        raise Untranslatable("ClickHouse is not reachable" if "not reachable" in str(e) else str(e)[:160]) from None
    settings = {"readonly": 1, "max_execution_time": max(1, int(timeout_s)), "max_result_rows": limit + 1, "result_overflow_mode": "break",
                "max_memory_usage": MAX_MEMORY, "allow_suspicious_types_in_group_by": 1, "join_use_nulls": 1, "allow_suspicious_types_in_order_by": 1, "formatdatetime_f_prints_scale_number_of_digits": 1, "output_format_json_quote_64bit_integers": 0, "output_format_json_quote_denormals": 1}
    try:
        out = json.loads(chstore.request(q + " FORMAT JSONCompact", settings={**settings, "database": chstore.query_db()[1]}, timeout=timeout_s + 5))
    except chstore.ChError as e:
        msg = str(e)
        if msg.startswith("ClickHouse is not reachable"):
            raise Untranslatable("ClickHouse is not reachable") from None
        if "(NOT_IMPLEMENTED)" in msg or "(UNSUPPORTED_METHOD)" in msg:  # valid SQLite that ClickHouse cannot plan (e.g. correlated subqueries)
            raise Untranslatable(msg.split("Exception: ", 1)[-1].split(" (")[0][:160]) from None
        if "TIMEOUT_EXCEEDED" in msg or "Timeout exceeded" in msg:
            msg = f"the query took longer than {timeout_s:g} s and was stopped; narrow the time window or add a WHERE"
        raise QueryRefused(msg.split(" (version")[0][:300]) from None
    if out.get("exception"):  # an error found while streaming arrives in a 200 response
        raise QueryRefused(out["exception"].split(" (version")[0][:300])
    cols = [c["name"][:-len(SUFFIX)] if c["name"].endswith(SUFFIX) else c["name"] for c in out.get("meta", [])]
    rows = out.get("data", [])
    return {"columns": cols, "rows": rows[:limit], "truncated": len(rows) > limit, "ms": round((time.monotonic() - t0) * 1000, 1),
            "engine": "clickhouse"}
