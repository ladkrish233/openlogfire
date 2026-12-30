"""Hourly rollups (the pre-computed result tables of the storage design).

One row per (hour, service, model, user, tag) inside each shard. Rows are adjusted in the same
transaction that writes the spans, by the *difference* between a span's new and old contribution, so
re-sent spans never double count. ``rebuild`` recomputes everything from the span rows; a test keeps the
two paths equal. Dashboards read these tables only (never the span rows).
"""

from __future__ import annotations

import json
import sqlite3
from typing import Iterable

from . import identity
from .agentrun import _PROTOCOL

HOUR_S = 3600
LATENCY_EDGES_MS = (10, 50, 100, 250, 500, 1000, 2500, 5000, 10_000, 30_000, 60_000)  # upper edges; one more open bucket
N_BUCKETS = len(LATENCY_EDGES_MS) + 1
GROUPS = ("service", "model", "user", "tag")
# dur_ms (index 6) is the second REAL column next to cost (index 5); the histogram follows.
_COLS = ("spans", "traces", "errors", "tokens_in", "tokens_out", "cost", "dur_ms") + tuple(f"h{i}" for i in range(N_BUCKETS))
_FLOATS = (5, 6)  # cost, dur_ms
_HIST0 = 7  # first histogram index in a contribution vector

DDL = f"""
CREATE TABLE IF NOT EXISTS rollup_hourly (
    hour INTEGER NOT NULL,
    service TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    user_id TEXT NOT NULL DEFAULT '',
    tag TEXT NOT NULL DEFAULT '',
    spans INTEGER NOT NULL DEFAULT 0,
    traces INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    cost REAL NOT NULL DEFAULT 0,
    dur_ms REAL NOT NULL DEFAULT 0,
    error_traces INTEGER NOT NULL DEFAULT 0,
    {", ".join(f"h{i} INTEGER NOT NULL DEFAULT 0" for i in range(N_BUCKETS))},
    PRIMARY KEY (hour, service, model, user_id, tag)
) WITHOUT ROWID;
"""

_UPSERT = (
    f"INSERT INTO rollup_hourly (hour, service, model, user_id, tag, {', '.join(_COLS)}) VALUES (?, ?, ?, ?, ?, {', '.join('?' * len(_COLS))}) "
    f"ON CONFLICT(hour, service, model, user_id, tag) DO UPDATE SET {', '.join(f'{c} = {c} + excluded.{c}' for c in _COLS)}"
)


def _bucket(duration_ms: float) -> int:
    for i, edge in enumerate(LATENCY_EDGES_MS):
        if duration_ms <= edge:
            return i
    return N_BUCKETS - 1


def hour_of(start_ns, received_at_ms) -> int:
    """The rollup hour (seconds, floored to HOUR_S) a span belongs to: its start, or its receive time."""
    ns = start_ns if start_ns is not None else (received_at_ms or 0) * 1_000_000
    return ns // 10**9 // HOUR_S * HOUR_S


def key_of(start_ns, received_at_ms, service, model, attributes) -> tuple:
    """The rollup_hourly key of a span: (hour, service, model, user_id, tag)."""
    user = tag = ""
    if attributes and any(n in attributes for n in identity.NEEDLES):  # parse JSON only when a key can be there
        try:
            attrs = json.loads(attributes)
        except ValueError:
            attrs = {}
        if isinstance(attrs, dict):
            user, tag = identity.user_of(attrs) or "", (identity.tags_of(attrs) or [""])[0]
    return (hour_of(start_ns, received_at_ms), service or "", model or "", user, tag)


def contribution(start_ns, end_ns, received_at_ms, service, model, error, tokens_in, tokens_out, cost,
                 parent_span_id, attributes) -> tuple[tuple, list[float]]:
    """(key, vector) of one span. Latency histogram counts root spans only (= end-to-end request latency);
    dur_ms sums the same root spans' durations so the Services average stays exact."""
    vec = [0.0] * len(_COLS)
    vec[0] = 1
    root = parent_span_id is None
    vec[1] = 1 if root else 0
    vec[2] = 1 if error else 0
    vec[3], vec[4], vec[5] = tokens_in or 0, tokens_out or 0, cost or 0.0
    if root and start_ns is not None and end_ns is not None and end_ns >= start_ns:
        d = (end_ns - start_ns) / 1e6
        vec[6] = d
        vec[_HIST0 + _bucket(d)] = 1
    return (key_of(start_ns, received_at_ms, service, model, attributes), vec)


def span_contribution(s) -> tuple[tuple, list[float]]:
    return contribution(s.start_ns, s.end_ns, s.received_at, s.service_name, s.model, s.error, s.tokens_in, s.tokens_out,
                        s.cost, s.parent_span_id, s.attributes)


def apply_delta(conn: sqlite3.Connection, new: Iterable, old: Iterable) -> None:
    """Add the new contributions and subtract the old ones for the same span keys, in the caller's transaction."""
    acc: dict[tuple, list[float]] = {}
    for sign, items in ((1, new), (-1, old)):
        for key, vec in items:
            a = acc.setdefault(key, [0.0] * len(_COLS))
            for i, v in enumerate(vec):
                a[i] += sign * v
    rows = [(*k, *[v if i in _FLOATS else int(v) for i, v in enumerate(vec)]) for k, vec in acc.items() if any(vec)]
    if rows:
        conn.executemany(_UPSERT, rows)
        hours = sorted({k[0] for k in acc})
        # a row is dropped once it holds nothing; error_traces (maintained separately, per trace) keeps its row alive
        conn.execute(f"DELETE FROM rollup_hourly WHERE spans <= 0 AND error_traces <= 0 AND hour IN ({','.join('?' * len(hours))})", hours)


_ERROR_TRACE_UPSERT = (
    "INSERT INTO rollup_hourly (hour, service, model, user_id, tag, error_traces) VALUES (?, ?, ?, ?, ?, ?) "
    "ON CONFLICT(hour, service, model, user_id, tag) DO UPDATE SET error_traces = error_traces + excluded.error_traces"
)


def _root_of(spans) -> object | None:
    """A trace's root span (earliest parentless one), the bucket its error_traces is attributed to."""
    roots = [s for s in spans if s.parent_span_id is None]
    return min(roots, key=lambda s: (s.start_ns or 0, s.span_id)) if roots else None


def trace_error_delta(old_spans, new_spans) -> tuple[tuple | None, int, tuple | None, int]:
    """(old root key, old has-error, new root key, new has-error) for one touched trace — the error_traces delta.
    A trace with no root span is not counted (the pages' ROOTS filter excludes it), so both keys stay None."""
    old_root, new_root = _root_of(old_spans), _root_of(new_spans)
    old_flag = int(any(s.error for s in old_spans)) if old_root else 0
    new_flag = int(any(s.error for s in new_spans)) if new_root else 0
    ok = key_of(old_root.start_ns, old_root.received_at, old_root.service_name, old_root.model, old_root.attributes) if old_root else None
    nk = key_of(new_root.start_ns, new_root.received_at, new_root.service_name, new_root.model, new_root.attributes) if new_root else None
    return ok, old_flag, nk, new_flag


def apply_error_trace_delta(conn: sqlite3.Connection, deltas: Iterable) -> None:
    """Move each touched trace's has-error flag between root buckets, in the caller's transaction. Run this
    BEFORE apply_delta: a re-sent root whose key moved must give its flag back before the old bucket is pruned."""
    acc: dict[tuple, int] = {}
    for old_key, old_flag, new_key, new_flag in deltas:
        if new_key is not None and new_flag:
            acc[new_key] = acc.get(new_key, 0) + new_flag
        if old_key is not None and old_flag:
            acc[old_key] = acc.get(old_key, 0) - old_flag
    rows = [(k[0], k[1], k[2], k[3], k[4], v) for k, v in acc.items() if v]
    if rows:
        conn.executemany(_ERROR_TRACE_UPSERT, rows)


MODEL_DDL = """
CREATE TABLE IF NOT EXISTS rollup_model (
    hour INTEGER NOT NULL,
    model TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT 'unknown',
    calls INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    dur_ms REAL NOT NULL DEFAULT 0,
    max_ms REAL NOT NULL DEFAULT 0,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    cost REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (hour, model, provider)
) WITHOUT ROWID;
"""

_MODEL_UPSERT = (
    "INSERT INTO rollup_model (hour, model, provider, calls, errors, dur_ms, max_ms, tokens_in, tokens_out, cost) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(hour, model, provider) DO UPDATE SET "
    "calls = calls + excluded.calls, errors = errors + excluded.errors, dur_ms = dur_ms + excluded.dur_ms, "
    "max_ms = MAX(max_ms, excluded.max_ms), tokens_in = tokens_in + excluded.tokens_in, "
    "tokens_out = tokens_out + excluded.tokens_out, cost = cost + excluded.cost"
)


def _attrs_of(s) -> dict:
    """A span's attributes as a dict ({} when absent or not JSON)."""
    if not s.attributes:
        return {}
    try:
        attrs = json.loads(s.attributes)
    except ValueError:
        return {}
    return attrs if isinstance(attrs, dict) else {}


PROVIDER_KEYS = ("gen_ai.provider.name", "gen_ai.system", "llm.provider", "llm.system")  # OTel GenAI (new, old), OpenInference


def model_contribution(s) -> tuple[tuple, tuple] | None:
    """((hour, model, provider), (calls, errors, dur_ms, max_ms, tokens_in, tokens_out, cost)) of an LLM span
    that carries a model — the exact twin of the LLMs page's MODELS_SQL (provider is the first of PROVIDER_KEYS
    the span has, else 'unknown'). dur_ms/max_ms stay 0 when the span has no usable timestamps (the page's
    avg/max ignore those); max_ms is a monotonic high-water, so a re-sent span that got faster keeps the old
    peak until ``rebuild`` runs."""
    if s.semantic_kind != "llm" or s.model is None:
        return None
    attrs = _attrs_of(s)
    provider = next((v for k in PROVIDER_KEYS if isinstance(v := attrs.get(k), str) and v), "unknown")
    d = (s.end_ns - s.start_ns) / 1e6 if (s.start_ns is not None and s.end_ns is not None and s.end_ns >= s.start_ns) else None
    return (hour_of(s.start_ns, s.received_at), s.model, provider), (1, 1 if s.error else 0, d or 0.0, d or 0.0,
                                                  s.tokens_in or 0, s.tokens_out or 0, s.cost or 0.0)


def apply_model_delta(conn: sqlite3.Connection, new: Iterable, old: Iterable) -> None:
    """Add the new LLM-span contributions and subtract the old ones for the same keys, in the caller's
    transaction (re-sends never double count)."""
    acc: dict[tuple, list[float]] = {}
    mx: dict[tuple, float] = {}
    for sign, items in ((1, new), (-1, old)):
        for key, v in items:
            a = acc.setdefault(key, [0.0] * 6)
            a[0] += sign * v[0]; a[1] += sign * v[1]; a[2] += sign * v[2]; a[3] += sign * v[4]; a[4] += sign * v[5]; a[5] += sign * v[6]
            if sign > 0:
                mx[key] = max(mx.get(key, 0.0), v[3])
    rows = [(*k, int(a[0]), int(a[1]), a[2], mx.get(k, 0.0), int(a[3]), int(a[4]), a[5]) for k, a in acc.items() if any(a) or mx.get(k, 0.0)]
    if rows:
        conn.executemany(_MODEL_UPSERT, rows)
        conn.execute("DELETE FROM rollup_model WHERE calls <= 0")


def rebuild_model(conn: sqlite3.Connection) -> None:
    """Recompute rollup_model from the span rows. Caller's transaction."""
    from .models import Span

    conn.execute("DELETE FROM rollup_model")
    cur = conn.execute("SELECT start_ns, end_ns, received_at, model, error, tokens_in, tokens_out, cost, attributes "
                       "FROM spans WHERE semantic_kind = 'llm' AND model IS NOT NULL")
    while True:
        rows = cur.fetchmany(5000)
        if not rows:
            break
        apply_model_delta(conn, (model_contribution(Span(b"", b"", semantic_kind="llm", start_ns=r[0], end_ns=r[1], received_at=r[2],
                                                      model=r[3], error=bool(r[4]), tokens_in=r[5], tokens_out=r[6], cost=r[7], attributes=r[8]))
                                 for r in rows), ())


AGENT_DDL = """
CREATE TABLE IF NOT EXISTS rollup_agent (
    hour INTEGER NOT NULL,
    agent TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT 'unknown',
    model TEXT NOT NULL DEFAULT '',
    runs INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    cost REAL NOT NULL DEFAULT 0,
    dur_ms REAL NOT NULL DEFAULT 0,
    last_ns INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour, agent, provider, model)
) WITHOUT ROWID;
"""

_AGENT_UPSERT = (
    "INSERT INTO rollup_agent (hour, agent, provider, model, runs, errors, tokens_in, tokens_out, cost, dur_ms, last_ns) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(hour, agent, provider, model) DO UPDATE SET "
    "runs = runs + excluded.runs, errors = errors + excluded.errors, tokens_in = tokens_in + excluded.tokens_in, "
    "tokens_out = tokens_out + excluded.tokens_out, cost = cost + excluded.cost, dur_ms = dur_ms + excluded.dur_ms, "
    "last_ns = MAX(last_ns, excluded.last_ns)"
)


def _agent_name(s) -> str:
    """The agent name of an agent span: gen_ai.agent.name, else the name minus every `invoke_agent ` — the
    pages' coalesce(json_extract(...), replace(span_name, 'invoke_agent ', ''))."""
    v = _attrs_of(s).get("gen_ai.agent.name")
    if isinstance(v, str):
        return v
    return (s.name or "").replace("invoke_agent ", "")


def agent_key_of(spans) -> tuple | None:
    """(hour, agent, provider, model) of a trace's agent row: the earliest agent span's name and hour, and the
    provider/model of the trace's earliest LLM span. The pages' query picks those arbitrarily (LIMIT 1 without
    ORDER BY); this choice is deterministic and equal to the pages' for traces with one agent name and one
    LLM provider/model."""
    agents = [s for s in spans if s.semantic_kind == "agent"]
    if not agents:
        return None
    a = min(agents, key=lambda s: (s.start_ns if s.start_ns is not None else 0, s.span_id))
    llms = [s for s in spans if s.semantic_kind == "llm"]
    provider, model = "unknown", ""
    if llms:
        l = min(llms, key=lambda s: (s.start_ns if s.start_ns is not None else 0, s.span_id))
        provider = _attrs_of(l).get("gen_ai.system")
        if not (isinstance(provider, str) and provider):
            provider = "unknown"
        model = l.model or ""
    return (hour_of(a.start_ns, a.received_at), _agent_name(a), provider, model)


def _trace_state(spans) -> tuple | None:
    """(errors, tokens_in, tokens_out, cost, dur_ms, last_ns) of a trace — the trace_summary quantities the
    Agents page sums over its traces — or None when the trace has no agent span. A trace without usable
    timestamps contributes 0 ms (the page's avg() skips those); last_ns is the trace's earliest start."""
    if not any(s.semantic_kind == "agent" for s in spans):
        return None
    starts = [s.start_ns for s in spans if s.start_ns is not None]
    ends = [s.end_ns for s in spans if s.end_ns is not None]
    start, end = (min(starts), max(ends)) if starts and ends else (None, None)
    dur = (end - start) / 1e6 if (start is not None and end is not None and end >= start) else 0.0
    return (int(any(s.error for s in spans)), sum(s.tokens_in or 0 for s in spans), sum(s.tokens_out or 0 for s in spans),
            sum(s.cost or 0.0 for s in spans), dur, min(starts) if starts else 0)


def agent_trace_deltas(old_spans, new_spans) -> tuple:
    """(old_key, old_state, new_key, new_state) for one touched trace — the rollup_agent adjustment when a
    trace is re-sent (its agent span may be renamed, or its totals may change)."""
    return (agent_key_of(old_spans) if old_spans else None, _trace_state(old_spans) if old_spans else None,
            agent_key_of(new_spans) if new_spans else None, _trace_state(new_spans) if new_spans else None)


def apply_agent_delta(conn: sqlite3.Connection, deltas: Iterable) -> None:
    """Move each touched trace's run between agent keys and adjust its totals, in the caller's transaction.
    last_ns is a monotonic max: a trace whose earliest span moves earlier keeps the old value until
    ``rebuild`` runs."""
    acc: dict[tuple, list[float]] = {}
    last: dict[tuple, int] = {}
    for ok, os_, nk, ns_ in deltas:
        if ok is not None and os_ is not None:
            a = acc.setdefault(ok, [0.0] * 6)
            a[0] -= 1; a[1] -= os_[0]; a[2] -= os_[1]; a[3] -= os_[2]; a[4] -= os_[3]; a[5] -= os_[4]
        if nk is not None and ns_ is not None:
            a = acc.setdefault(nk, [0.0] * 6)
            a[0] += 1; a[1] += ns_[0]; a[2] += ns_[1]; a[3] += ns_[2]; a[4] += ns_[3]; a[5] += ns_[4]
            last[nk] = max(last.get(nk, 0), ns_[5])
    rows = [(*k, int(a[0]), int(a[1]), int(a[2]), int(a[3]), a[4], a[5], last.get(k, 0)) for k, a in acc.items() if any(a) or last.get(k, 0)]
    if rows:
        conn.executemany(_AGENT_UPSERT, rows)
        conn.execute("DELETE FROM rollup_agent WHERE runs <= 0")


def rebuild_agent(conn: sqlite3.Connection) -> None:
    """Recompute rollup_agent from the span rows, grouped by trace (the earliest agent span's hour is the
    row's hour). Caller's transaction."""
    from .models import Span

    conn.execute("DELETE FROM rollup_agent")
    cur = conn.execute("SELECT trace_id, span_id, name, semantic_kind, start_ns, end_ns, model, tokens_in, tokens_out, cost, "
                       "error, attributes, received_at FROM spans ORDER BY trace_id, start_ns, span_id")
    tid: object = None
    group: list[Span] = []
    pending: list = []
    for r in cur:
        if r[0] != tid:
            if group:
                pending.append(agent_trace_deltas([], group))
            tid, group = r[0], []
            if len(pending) >= 5000:
                apply_agent_delta(conn, pending)
                pending = []
        group.append(Span(r[0], r[1], name=r[2], semantic_kind=r[3], start_ns=r[4], end_ns=r[5], model=r[6],
                          tokens_in=r[7], tokens_out=r[8], cost=r[9], error=bool(r[10]), attributes=r[11], received_at=r[12]))
    if group:
        pending.append(agent_trace_deltas([], group))
    if pending:
        apply_agent_delta(conn, pending)


ERROR_DDL = """
CREATE TABLE IF NOT EXISTS rollup_error (
    hour INTEGER NOT NULL,
    service TEXT NOT NULL DEFAULT '',
    etype TEXT NOT NULL DEFAULT 'Error',
    message TEXT NOT NULL DEFAULT '',
    n INTEGER NOT NULL DEFAULT 0,
    first_ns INTEGER NOT NULL DEFAULT 0,
    last_ns INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour, service, etype, message)
) WITHOUT ROWID;
"""

ERROR_GROUPS_MAX = 50_000  # a shard stops growing NEW error groups past this, so a flood of one-off messages
# cannot grow the table without bound (existing groups keep updating)

_ERROR_UPSERT = (
    "INSERT INTO rollup_error (hour, service, etype, message, n, first_ns, last_ns) VALUES (?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT(hour, service, etype, message) DO UPDATE SET n = n + excluded.n, "
    "first_ns = MIN(first_ns, excluded.first_ns), last_ns = MAX(last_ns, excluded.last_ns)"
)


def error_contribution(s) -> tuple | None:
    """((hour, service, etype, message), (n, first_ns, last_ns)) of an error span — the twin of the Errors
    page's grouping: exception.type/error.type (else 'Error'), exception.message/error.message/span_name
    truncated to 200 chars. first/last seen are the span's start_ns (monotonic min/max on the row)."""
    if not s.error:
        return None
    attrs = _attrs_of(s)
    etype = attrs.get("exception.type")
    if etype is None:
        etype = attrs.get("error.type")
    if etype is None:
        etype = "Error"
    message = attrs.get("exception.message")
    if message is None:
        message = attrs.get("error.message")
    if message is None:
        message = s.name
    message = str(message)[:200] if message is not None else ""
    return (hour_of(s.start_ns, s.received_at), s.service_name or "", str(etype), message), (1, s.start_ns or 0, s.start_ns or 0)


def apply_error_delta(conn: sqlite3.Connection, new: Iterable, old: Iterable) -> None:
    """Add the new error-span counts and subtract the old ones, in the caller's transaction. first/last seen
    are monotonic (a re-sent span that moved earlier keeps the old first seen until ``rebuild`` runs)."""
    acc: dict[tuple, int] = {}
    first: dict[tuple, int] = {}
    last: dict[tuple, int] = {}
    for sign, items in ((1, new), (-1, old)):
        for key, (n, f, l) in items:
            acc[key] = acc.get(key, 0) + sign * n
            if sign > 0:
                first[key] = min(first.get(key, f), f)
                last[key] = max(last.get(key, l), l)
    rows = [(*k, v, first.get(k, 0), last.get(k, 0)) for k, v in acc.items() if v or first.get(k, 0) or last.get(k, 0)]
    if not rows:
        return
    if conn.execute("SELECT COUNT(*) FROM rollup_error").fetchone()[0] >= ERROR_GROUPS_MAX:
        existing = {r[:4] for r in conn.execute("SELECT hour, service, etype, message FROM rollup_error")}
        rows = [r for r in rows if r[:4] in existing]
    if rows:
        conn.executemany(_ERROR_UPSERT, rows)
        conn.execute("DELETE FROM rollup_error WHERE n <= 0")


def rebuild_error(conn: sqlite3.Connection) -> None:
    """Recompute rollup_error from the span rows. Caller's transaction."""
    from .models import Span

    conn.execute("DELETE FROM rollup_error")
    cur = conn.execute("SELECT start_ns, received_at, service_name, name, attributes FROM spans WHERE error")
    while True:
        rows = cur.fetchmany(5000)
        if not rows:
            break
        apply_error_delta(conn, (error_contribution(Span(b"", b"", start_ns=r[0], received_at=r[1], service_name=r[2],
                                                       name=r[3], attributes=r[4], error=True)) for r in rows), ())


TOOL_DDL = """
CREATE TABLE IF NOT EXISTS rollup_tool (
    hour INTEGER NOT NULL,
    tool TEXT NOT NULL,
    calls INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour, tool)
) WITHOUT ROWID;
"""


def tool_contribution(s) -> tuple[tuple, tuple[int, int]] | None:
    """((hour, tool), (calls, errors)) of a tool-call span, else None (protocol plumbing such as `tools/call` is not a tool)."""
    if s.operation_name != "execute_tool" and (s.semantic_kind != "tool" or _PROTOCOL.search(s.name or "")):
        return None
    ns = s.start_ns if s.start_ns is not None else (s.received_at or 0) * 1_000_000
    return (ns // 10**9 // HOUR_S * HOUR_S, (s.name or "").removeprefix("execute_tool ").strip()[:200] or "(unnamed)"), (1, 1 if s.error else 0)


def apply_tool_delta(conn: sqlite3.Connection, new: Iterable, old: Iterable) -> None:
    acc: dict[tuple, list[int]] = {}
    for sign, spans in ((1, new), (-1, old)):
        for s in spans:
            c = tool_contribution(s)
            if c:
                a = acc.setdefault(c[0], [0, 0])
                a[0] += sign * c[1][0]
                a[1] += sign * c[1][1]
    rows = [(*k, *v) for k, v in acc.items() if any(v)]
    if rows:
        conn.executemany("INSERT INTO rollup_tool (hour, tool, calls, errors) VALUES (?, ?, ?, ?) ON CONFLICT(hour, tool) DO UPDATE "
                         "SET calls = calls + excluded.calls, errors = errors + excluded.errors", rows)
        conn.execute("DELETE FROM rollup_tool WHERE calls <= 0")


def rebuild_tools(conn: sqlite3.Connection) -> None:
    """Recompute rollup_tool from the span rows, in the caller's transaction."""
    from .models import Span

    conn.execute("DELETE FROM rollup_tool")
    cur = conn.execute("SELECT name, operation_name, semantic_kind, error, start_ns, received_at FROM spans "
                       "WHERE operation_name = 'execute_tool' OR semantic_kind = 'tool'")
    while True:
        rows = cur.fetchmany(5000)
        if not rows:
            break
        apply_tool_delta(conn, (Span(b"", b"", name=r[0], operation_name=r[1], semantic_kind=r[2], error=bool(r[3]), start_ns=r[4],
                                     received_at=r[5]) for r in rows), ())


def backfill_identity(conn: sqlite3.Connection) -> None:
    """Fill trace_summary.user_id and trace_tag for traces stored before those existed (shard upgrade, caller's transaction)."""
    from .models import Span

    like = " OR ".join("attributes LIKE ?" for _ in identity.NEEDLES)
    by: dict[bytes, list] = {}
    for r in conn.execute(f"SELECT trace_id, start_ns, attributes FROM spans WHERE {like}", tuple(f"%{n}%" for n in identity.NEEDLES)):
        by.setdefault(r[0], []).append(Span(r[0], b"", start_ns=r[1], attributes=r[2]))
    for tid, spans in by.items():
        user, tags = identity.of_spans(spans)
        conn.execute("UPDATE trace_summary SET user_id = ? WHERE trace_id = ?", (user, tid))
        conn.executemany("INSERT OR IGNORE INTO trace_tag (tag, trace_id) VALUES (?, ?)", [(t, tid) for t in tags])


def rebuild_error_traces(conn: sqlite3.Connection) -> None:
    """Recompute rollup_hourly.error_traces from the span rows, grouped by trace (the rebuild path). A trace
    counts once, at its earliest root span's bucket, when it holds ≥1 error span — the same quantity the
    incremental trace-level deltas maintain. Caller's transaction."""
    conn.execute("UPDATE rollup_hourly SET error_traces = 0")
    cur = conn.execute("SELECT trace_id, parent_span_id, start_ns, received_at, service_name, model, error, attributes "
                       "FROM spans ORDER BY trace_id, start_ns, span_id")
    acc: dict[tuple, int] = {}
    tid = root_key = None
    has_error = 0
    for r in cur:
        if r[0] != tid:  # a new trace: settle the previous one
            if tid is not None and root_key is not None and has_error:
                acc[root_key] = acc.get(root_key, 0) + 1
            tid, root_key, has_error = r[0], None, 0
        if r[6]:
            has_error = 1
        if r[1] is None and root_key is None:  # rows arrive ordered by (start_ns, span_id): the first parentless is the earliest root
            root_key = key_of(r[2], r[3], r[4], r[5], r[7])
    if tid is not None and root_key is not None and has_error:
        acc[root_key] = acc.get(root_key, 0) + 1
    rows = [(k[0], k[1], k[2], k[3], k[4], v) for k, v in acc.items() if v]
    if rows:
        conn.executemany(_ERROR_TRACE_UPSERT, rows)


def backfill_dur_ms(conn: sqlite3.Connection) -> None:
    """Recompute rollup_hourly.dur_ms from the root spans (the v2 -> v3 shard upgrade). Caller's transaction."""
    conn.execute("UPDATE rollup_hourly SET dur_ms = 0")
    cur = conn.execute("SELECT start_ns, end_ns, received_at, service_name, model, attributes FROM spans "
                       "WHERE parent_span_id IS NULL AND start_ns IS NOT NULL AND end_ns IS NOT NULL AND end_ns >= start_ns")
    acc: dict[tuple, float] = {}
    for r in cur:
        k = key_of(r[0], r[2], r[3], r[4], r[5])
        acc[k] = acc.get(k, 0.0) + (r[1] - r[0]) / 1e6
    rows = [(v, k[0], k[1], k[2], k[3], k[4]) for k, v in acc.items()]
    if rows:
        conn.executemany("UPDATE rollup_hourly SET dur_ms = dur_ms + ? WHERE hour = ? AND service = ? AND model = ? AND user_id = ? AND tag = ?", rows)


def apply_removed_traces(conn: sqlite3.Connection, spans_by_trace: dict) -> None:
    """Take whole traces out of every rollup table: the same per-trace deltas the write path applies, with an empty new
    state. Retention uses this inside its delete transaction, so the summary pages stop counting a trace the moment its
    spans go, at the cost of the deleted traces only (a full ``rebuild`` costs the whole shard)."""
    olds = [s for spans in spans_by_trace.values() for s in spans]
    if not olds:
        return
    apply_error_trace_delta(conn, [trace_error_delta(o, []) for o in spans_by_trace.values()])  # before apply_delta, as on write
    apply_delta(conn, (), (span_contribution(o) for o in olds))
    apply_tool_delta(conn, [], olds)
    apply_agent_delta(conn, [agent_trace_deltas(o, []) for o in spans_by_trace.values()])
    apply_model_delta(conn, (), (c for o in olds if (c := model_contribution(o))))
    apply_error_delta(conn, (), (c for o in olds if (c := error_contribution(o))))


def rebuild(conn: sqlite3.Connection) -> int:
    """Recompute this shard's rollups from its span rows. Returns the number of rollup_hourly rows."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        rebuild_tools(conn)
        rebuild_model(conn)
        rebuild_agent(conn)
        rebuild_error(conn)
        conn.execute("DELETE FROM rollup_hourly")
        cur = conn.execute("SELECT start_ns, end_ns, received_at, service_name, model, error, tokens_in, tokens_out, cost, "
                           "parent_span_id, attributes FROM spans")
        while True:
            rows = cur.fetchmany(5000)
            if not rows:
                break
            apply_delta(conn, (contribution(*r) for r in rows), ())
        rebuild_error_traces(conn)
        n = conn.execute("SELECT COUNT(*) FROM rollup_hourly").fetchone()[0]
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return n


def _quantile(hist: list[int], q: float) -> float | None:
    """Upper edge (ms) of the bucket holding quantile q; None for the open last bucket or an empty histogram."""
    total = sum(hist)
    if not total:
        return None
    need, run = q * total, 0
    for i, c in enumerate(hist):
        run += c
        if run >= need:
            return float(LATENCY_EDGES_MS[i]) if i < len(LATENCY_EDGES_MS) else None
    return None


def query(conn: sqlite3.Connection, lo_s: int, hi_s: int, group_by: tuple[str, ...], interval_s: int) -> dict[tuple, list[float]]:
    """Sum of rollup rows with lo_s <= hour < hi_s, keyed by (bucket_start_s, *group values)."""
    cols = {"service": "service", "model": "model", "user": "user_id", "tag": "tag"}
    sel = "".join(f", {cols[g]}" for g in group_by)
    sql = (f"SELECT hour - hour % {interval_s} AS b{sel}, {', '.join(f'SUM({c})' for c in _COLS)} FROM rollup_hourly "
           f"WHERE hour >= ? AND hour < ? GROUP BY b{sel}")
    return {(r[0], *r[1:1 + len(group_by)]): list(r[1 + len(group_by):]) for r in conn.execute(sql, (lo_s, hi_s))}


def tools(conn: sqlite3.Connection, lo_s: int, hi_s: int) -> dict[str, list[int]]:
    return {r[0]: [r[1], r[2]] for r in conn.execute(
        "SELECT tool, SUM(calls), SUM(errors) FROM rollup_tool WHERE hour >= ? AND hour < ? GROUP BY tool", (lo_s, hi_s))}


def merge(into: dict[tuple, list[float]], part: dict[tuple, list[float]]) -> None:
    for k, v in part.items():
        cur = into.get(k)
        into[k] = list(v) if cur is None else [a + b for a, b in zip(cur, v)]


def render(rows: dict[tuple, list[float]], group_by: tuple[str, ...]) -> list[dict]:
    out = []
    for key in sorted(rows):
        v = rows[key]
        hist = [int(x) for x in v[_HIST0:]]
        out.append({"t": key[0], "group": dict(zip(group_by, key[1:])), "spans": int(v[0]), "traces": int(v[1]),
                    "errors": int(v[2]), "tokens_in": int(v[3]), "tokens_out": int(v[4]), "cost": v[5], "dur_ms": v[6],
                    "latency_hist": hist, "latency_p50_ms": _quantile(hist, 0.5), "latency_p95_ms": _quantile(hist, 0.95)})
    return out
