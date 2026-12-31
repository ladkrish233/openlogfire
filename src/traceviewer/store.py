"""The storage seam: a small catalog DB plus per-project, per-month span shards.

The catalog is the DB_PATH file: organizations, users, projects, tokens, sessions, invites, the partition
registry and the jobs table. Span data lives in ``<data dir>/spans/<project_id>/<YYYY-MM>.db`` (see
partition.py). ``Store`` is the SQLite-partitioned implementation of ``spanstore.SpanStore``.

Routing: a trace lives in the shard of the month of its first-seen span; later spans of the same trace
follow it (checked in the month and its two neighbours), so one trace is almost always one shard. Reads
that cannot know the month (open a trace) look the trace up in the project's shards, newest first, and
also read the neighbour of a hit, so even a trace split across a month boundary reads whole.
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import threading
import time
import zlib
from collections import OrderedDict
from pathlib import Path

from . import chstore, coldstore, identity, rollup
from .agentrun import AGENT_KINDS, AGENT_OPS
from .models import SessionSummary, Span, TraceFilter, TraceSummary
from .normalizer import resolve_sessions
from .partition import POOL, SHARD_VERSION, add_months, month_bounds_ns, month_of_ns, valid_month

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 2  # catalog PRAGMA user_version: 1 = tenancy + spans in one file (0.2.x), 2 = catalog only + shards
DEFAULT_ORG_ID = DEFAULT_PROJECT_ID = 1  # the implicit organization `local` / project `default`
DAY_NS = 86_400 * 10**9
IDLE_S = 300  # a shard written within this many seconds is not dropped by a separate process

CATALOG = """
CREATE TABLE IF NOT EXISTS organizations (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    slug TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS memberships (
    user_id INTEGER NOT NULL REFERENCES users(id),
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    role TEXT NOT NULL CHECK (role IN ('owner', 'admin', 'member', 'viewer')),
    PRIMARY KEY (user_id, org_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    name TEXT NOT NULL,
    slug TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    retention_days INTEGER,
    retention_error_days INTEGER,
    UNIQUE (org_id, slug)
);
CREATE TABLE IF NOT EXISTS project_retention (
    project_id INTEGER PRIMARY KEY,
    days INTEGER,
    error_days INTEGER,
    max_bytes INTEGER
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS tokens (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    kind TEXT NOT NULL CHECK (kind IN ('write', 'read')),
    name TEXT NOT NULL,
    token_prefix TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    last_used_at INTEGER,
    revoked_at INTEGER
);
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    expires_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS invites (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    email TEXT NOT NULL,
    role TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    used_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_tokens_project ON tokens (project_id);
CREATE INDEX IF NOT EXISTS idx_projects_org ON projects (org_id);
CREATE TABLE IF NOT EXISTS partitions (
    project_id INTEGER NOT NULL,
    month TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (project_id, month)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    project_id INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'done', 'error')),
    params TEXT,
    result_path TEXT,
    result_name TEXT,
    error TEXT,
    progress INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    started_at INTEGER,
    finished_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_jobs_project ON jobs (project_id, created_at);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS dashboards (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    panels TEXT NOT NULL DEFAULT '[]',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE (project_id, name)
);
CREATE TABLE IF NOT EXISTS datasets (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    UNIQUE (project_id, name)
);
CREATE TABLE IF NOT EXISTS dataset_items (
    id INTEGER PRIMARY KEY,
    dataset_id INTEGER NOT NULL REFERENCES datasets(id),
    trace_id BLOB,
    span_id BLOB,
    input TEXT,
    expected_output TEXT,
    metadata TEXT,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_items_dataset ON dataset_items (dataset_id, id);
CREATE TABLE IF NOT EXISTS prompts (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE (project_id, name)
);
CREATE TABLE IF NOT EXISTS prompt_versions (
    prompt_id INTEGER NOT NULL REFERENCES prompts(id),
    version INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('text', 'chat')),
    template TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    author TEXT,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (prompt_id, version)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS prompt_labels (
    prompt_id INTEGER NOT NULL REFERENCES prompts(id),
    label TEXT NOT NULL,
    version INTEGER NOT NULL,
    PRIMARY KEY (prompt_id, label)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS evals (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    judge_prompt TEXT NOT NULL,
    score_type TEXT NOT NULL CHECK (score_type IN ('numeric', 'boolean', 'categorical')),
    sample_rate REAL NOT NULL DEFAULT 1,
    filter TEXT NOT NULL DEFAULT '{}',
    model TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    cursor_ns INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    UNIQUE (project_id, name)
);
CREATE TABLE IF NOT EXISTS webhooks (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    secret TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'webhook',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL,
    project_id INTEGER,
    actor TEXT,
    action TEXT NOT NULL,
    target TEXT,
    ip TEXT,
    ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit ON audit_log (org_id, id);
CREATE TABLE IF NOT EXISTS experiments (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    dataset_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    model TEXT NOT NULL,
    system_prompt TEXT NOT NULL DEFAULT '',
    template TEXT NOT NULL DEFAULT '{{input}}',
    status TEXT NOT NULL DEFAULT 'running',
    total INTEGER NOT NULL DEFAULT 0,
    done INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at INTEGER NOT NULL,
    finished_at INTEGER
);
CREATE TABLE IF NOT EXISTS experiment_results (
    id INTEGER PRIMARY KEY,
    experiment_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    output TEXT,
    latency_ms INTEGER,
    tokens_in INTEGER,
    tokens_out INTEGER,
    cost REAL,
    error TEXT,
    trace_id TEXT,
    UNIQUE (experiment_id, item_id)
);
CREATE TABLE IF NOT EXISTS gateway_limits (
    project_id INTEGER PRIMARY KEY,
    rpm REAL,
    daily_budget_usd REAL,
    weekly_budget_usd REAL,
    total_budget_usd REAL,
    cache_ttl_s REAL
);
CREATE TABLE IF NOT EXISTS gateway_settings (
    project_id INTEGER PRIMARY KEY,
    health_hours REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS probes (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    expect_status INTEGER NOT NULL DEFAULT 200,
    interval_s INTEGER NOT NULL DEFAULT 60,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_run_at INTEGER,
    last_ok INTEGER,
    last_ms REAL,
    last_status INTEGER,
    last_error TEXT,
    fails INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    UNIQUE (project_id, name)
);
CREATE TABLE IF NOT EXISTS sandbox_projects (
    project_id INTEGER PRIMARY KEY,
    enabled_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sandbox_runs (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    author TEXT,
    code TEXT NOT NULL,
    exit_code INTEGER,
    timed_out INTEGER NOT NULL DEFAULT 0,
    ms INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS frontend_apps (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    token TEXT NOT NULL UNIQUE,
    origins TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    UNIQUE (project_id, name)
);
CREATE TABLE IF NOT EXISTS rum_events (
    project_id INTEGER NOT NULL,
    app_id INTEGER NOT NULL,
    ts_ns INTEGER NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    value REAL,
    url TEXT NOT NULL DEFAULT '',
    session TEXT NOT NULL DEFAULT '',
    attrs TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS rum_events_by_time ON rum_events (project_id, ts_ns);
CREATE TABLE IF NOT EXISTS custom_panels (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS panel_hosts (
    org_id INTEGER PRIMARY KEY,
    hosts TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS user_prefs (
    user_key TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (user_key, key)
);
CREATE TABLE IF NOT EXISTS org_security (
    org_id INTEGER PRIMARY KEY,
    max_key_days INTEGER NOT NULL DEFAULT 0,
    mcp_enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS trust_policies (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL,
    project_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    issuer TEXT NOT NULL,
    audience TEXT NOT NULL,
    subject TEXT NOT NULL,
    kind TEXT NOT NULL,
    ttl_min INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    last_used_at INTEGER
);
CREATE TABLE IF NOT EXISTS oauth_apps (
    id INTEGER PRIMARY KEY,
    org_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    client_id TEXT NOT NULL UNIQUE,
    secret_hash TEXT,
    redirect_uris TEXT NOT NULL,
    scopes TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_codes (
    code_hash TEXT PRIMARY KEY,
    app_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    project_id INTEGER NOT NULL,
    scope TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    challenge TEXT NOT NULL DEFAULT '',
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS fleet_settings (
    project_id INTEGER PRIMARY KEY,
    remove_after TEXT NOT NULL DEFAULT '90d'
);
CREATE TABLE IF NOT EXISTS issue_settings (
    project_id INTEGER PRIMARY KEY,
    enabled_at INTEGER,
    last_sweep_ns INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS issues (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    etype TEXT NOT NULL,
    message TEXT NOT NULL,
    service TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'open',
    regressed INTEGER NOT NULL DEFAULT 0,
    first_ns INTEGER NOT NULL,
    last_ns INTEGER NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    stack TEXT NOT NULL DEFAULT '',
    traces TEXT NOT NULL DEFAULT '[]',
    daily TEXT NOT NULL DEFAULT '{}',
    state_changed_at INTEGER,
    state_changed_by TEXT,
    UNIQUE (project_id, fingerprint)
);
CREATE TABLE IF NOT EXISTS mcp_sessions (
    project_id INTEGER NOT NULL,
    session TEXT NOT NULL,
    client TEXT NOT NULL,
    client_version TEXT NOT NULL DEFAULT '',
    started_at INTEGER NOT NULL,
    last_at INTEGER NOT NULL,
    calls INTEGER NOT NULL DEFAULT 0,
    last_tool TEXT,
    PRIMARY KEY (project_id, session)
);
CREATE TABLE IF NOT EXISTS cold_days (
    project_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    spans INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (project_id, day)
);
CREATE TABLE IF NOT EXISTS opamp_agents (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    uid TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    host TEXT NOT NULL DEFAULT '',
    version TEXT NOT NULL DEFAULT '',
    attrs TEXT NOT NULL DEFAULT '{}',
    capabilities INTEGER NOT NULL DEFAULT 0,
    healthy INTEGER,
    health_error TEXT NOT NULL DEFAULT '',
    effective_config TEXT NOT NULL DEFAULT '',
    policy_id INTEGER,
    sent_hash TEXT NOT NULL DEFAULT '',
    applied_hash TEXT NOT NULL DEFAULT '',
    remote_status INTEGER NOT NULL DEFAULT 0,
    remote_error TEXT NOT NULL DEFAULT '',
    connected INTEGER NOT NULL DEFAULT 1,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    UNIQUE (project_id, uid)
);
CREATE TABLE IF NOT EXISTS fleet_policies (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    components TEXT NOT NULL,
    token TEXT NOT NULL UNIQUE,
    published_at INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE (project_id, name)
);
CREATE TABLE IF NOT EXISTS fleet_policy_fetches (
    policy_id INTEGER NOT NULL,
    client TEXT NOT NULL,
    user_agent TEXT NOT NULL DEFAULT '',
    first_at INTEGER NOT NULL,
    last_at INTEGER NOT NULL,
    PRIMARY KEY (policy_id, client)
);
CREATE TABLE IF NOT EXISTS replay_sessions (
    project_id INTEGER NOT NULL,
    app_id INTEGER NOT NULL,
    session TEXT NOT NULL,
    started_ns INTEGER NOT NULL,
    last_ns INTEGER NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    width INTEGER,
    height INTEGER,
    n_events INTEGER NOT NULL DEFAULT 0,
    n_clicks INTEGER NOT NULL DEFAULT 0,
    n_errors INTEGER NOT NULL DEFAULT 0,
    bytes INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (project_id, session)
);
CREATE TABLE IF NOT EXISTS replay_events (
    project_id INTEGER NOT NULL,
    session TEXT NOT NULL,
    t_ms INTEGER NOT NULL,
    kind TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS replay_events_by_session ON replay_events (project_id, session, t_ms);
CREATE TABLE IF NOT EXISTS agent_icons (
    project_id INTEGER NOT NULL,
    agent TEXT NOT NULL,
    icon TEXT NOT NULL,
    color INTEGER NOT NULL,
    PRIMARY KEY (project_id, agent)
);
CREATE TABLE IF NOT EXISTS agent_optimizations (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    agent TEXT NOT NULL,
    model TEXT NOT NULL,
    runs INTEGER NOT NULL,
    findings TEXT NOT NULL,
    suggestion TEXT NOT NULL,
    author TEXT,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS mvars (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    live_version INTEGER NOT NULL,
    candidate_version INTEGER,
    rollout_pct INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    UNIQUE (project_id, name)
);
CREATE TABLE IF NOT EXISTS mvar_types (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    schema TEXT,
    source TEXT NOT NULL DEFAULT 'ui',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE (project_id, name)
);
CREATE TABLE IF NOT EXISTS mvar_versions (
    id INTEGER PRIMARY KEY,
    var_id INTEGER NOT NULL,
    version INTEGER NOT NULL,
    value TEXT NOT NULL,
    author TEXT,
    created_at INTEGER NOT NULL,
    UNIQUE (var_id, version)
);
CREATE TABLE IF NOT EXISTS slos (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    service TEXT NOT NULL DEFAULT '',
    target REAL NOT NULL,
    threshold_ms REAL,
    window_days INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE (project_id, name)
);
CREATE TABLE IF NOT EXISTS log_records (
    project_id INTEGER NOT NULL,
    ts_ns INTEGER NOT NULL,
    level TEXT NOT NULL,
    source TEXT NOT NULL,
    service TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL,
    attrs TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS log_records_by_time ON log_records (project_id, ts_ns);
CREATE TABLE IF NOT EXISTS metric_points (
    project_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    unit TEXT NOT NULL DEFAULT '',
    service TEXT NOT NULL DEFAULT '',
    ts_ns INTEGER NOT NULL,
    value REAL NOT NULL,
    count INTEGER NOT NULL DEFAULT 1,
    attrs TEXT NOT NULL DEFAULT '{}',
    mtype TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS metric_points_by_name ON metric_points (project_id, name, ts_ns);
CREATE TABLE IF NOT EXISTS trace_shares (
    token TEXT PRIMARY KEY,
    project_id INTEGER NOT NULL,
    trace_id TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE (project_id, trace_id)
);
CREATE TABLE IF NOT EXISTS infra_alerts (
    key TEXT NOT NULL,
    project_id INTEGER NOT NULL,
    fired_at INTEGER NOT NULL,
    PRIMARY KEY (key, project_id)
);
CREATE TABLE IF NOT EXISTS alert_rules (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    metric TEXT NOT NULL,
    op TEXT NOT NULL DEFAULT '>',
    threshold REAL NOT NULL,
    window_s INTEGER NOT NULL,
    cooldown_s INTEGER NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_fired_at INTEGER,
    last_value REAL,
    created_at INTEGER NOT NULL,
    sql TEXT,
    sql_window TEXT NOT NULL DEFAULT '1h',
    interval_s INTEGER NOT NULL DEFAULT 300,
    last_run_at INTEGER,
    last_error TEXT
);
CREATE TABLE IF NOT EXISTS webhook_deliveries (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    webhook_id INTEGER NOT NULL,
    rule_id INTEGER,
    event TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'ok', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at INTEGER NOT NULL,
    http_status INTEGER,
    error TEXT,
    created_at INTEGER NOT NULL,
    delivered_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_deliveries_project ON webhook_deliveries (project_id, id);
CREATE TABLE IF NOT EXISTS gateway_health (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    target TEXT NOT NULL,
    ok INTEGER NOT NULL,
    http_status INTEGER,
    latency_ms INTEGER,
    error TEXT,
    checked_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_gateway_health ON gateway_health (project_id, id);
CREATE TABLE IF NOT EXISTS gateway_credentials (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT 'custom',
    base_url TEXT NOT NULL,
    key_enc TEXT NOT NULL DEFAULT '',
    key_hint TEXT NOT NULL DEFAULT 'none',
    created_at INTEGER NOT NULL,
    UNIQUE (project_id, name)
);
CREATE TABLE IF NOT EXISTS gateway_models (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    credential_id INTEGER NOT NULL,
    price_in REAL,
    price_out REAL,
    fallbacks TEXT NOT NULL DEFAULT '[]',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_gateway_models ON gateway_models (project_id, name);
CREATE TABLE IF NOT EXISTS gateway_spend (
    project_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    usd REAL NOT NULL DEFAULT 0,
    calls INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (project_id, day)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS org_settings (
    org_id INTEGER PRIMARY KEY,
    require_sso INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS oidc_identities (
    issuer TEXT NOT NULL,
    sub TEXT NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(id),
    created_at INTEGER NOT NULL,
    PRIMARY KEY (issuer, sub)
) WITHOUT ROWID;
"""

COMPRESS_MIN = 256  # below this the zlib header costs more than it saves
ZLIB_LEVEL = 1


def pack_content(text: str) -> str | bytes:
    """New rows: zlib BLOB. Short text and rows written before compression stay TEXT; typeof() tells them apart."""
    raw = text.encode("utf-8")
    return zlib.compress(raw, ZLIB_LEVEL) if len(raw) >= COMPRESS_MIN else text


def pack_span(span: Span) -> Span:
    """Pack ``span.content`` in place (idempotent). The ingest request thread does this so compression runs in
    parallel with the writer instead of inside its transaction."""
    if isinstance(span.content, str):
        span.content_size = len(span.content.encode("utf-8"))
        span.content = pack_content(span.content)
    return span


def unpack_content(value: str | bytes | None) -> str | None:
    return zlib.decompress(value).decode("utf-8") if isinstance(value, bytes) else value


def _agent_sql(alias: str) -> str:
    """SQL twin of agentrun.is_agent_span (a test keeps them in step)."""
    ops, kinds = ",".join(f"'{o}'" for o in AGENT_OPS), ",".join(f"'{k}'" for k in AGENT_KINDS)
    return f"({alias}.operation_name IN ({ops}) OR {alias}.semantic_kind IN ({kinds}))"


_SPAN_COLUMNS = (
    "trace_id, span_id, parent_span_id, name, kind, start_ns, end_ns, status, "
    "service_name, scope_name, session_id, semantic_kind, operation_name, model, "
    "tokens_in, tokens_out, cost, error, attributes, resource, received_at"
)
_UPSERT_SPAN = (
    f"INSERT INTO spans ({_SPAN_COLUMNS}) VALUES ({', '.join('?' * 21)}) ON CONFLICT(trace_id, span_id) DO UPDATE SET "
    + ", ".join(f"{c.strip()} = excluded.{c.strip()}" for c in _SPAN_COLUMNS.split(",")[2:])
)
_UPSERT_CONTENT = (
    "INSERT INTO span_content (trace_id, span_id, content, content_bytes) VALUES (?, ?, ?, ?) "
    "ON CONFLICT(trace_id, span_id) DO UPDATE SET content = excluded.content, content_bytes = excluded.content_bytes"
)
_TS_INSERT = (
    "trace_id, root_name, service_name, session_id, root_semantic_kind, "
    "start_ns, end_ns, duration_ns, span_count, error_count, tokens_in, tokens_out, cost"
)
_TRACE_SUMMARY_COLUMNS = _TS_INSERT + ", user_id"
# Recompute one trace's summary row from its spans in the writer's transaction. Idempotent, so spans that
# are re-sent (or change) never double count; cost is one indexed read of the trace's few spans.
_REFRESH_SUMMARY = (
    f"INSERT OR REPLACE INTO trace_summary ({_TS_INSERT}, is_agent, user_id) "
    "SELECT ?, r.name, r.service_name, r.session_id, r.semantic_kind, a.start_ns, a.end_ns, a.end_ns - a.start_ns, "
    "a.span_count, a.error_count, a.tokens_in, a.tokens_out, a.cost, a.is_agent, "
    "(SELECT t.user_id FROM trace_summary t WHERE t.trace_id = ?) FROM ("
    "SELECT MIN(start_ns) AS start_ns, MAX(end_ns) AS end_ns, COUNT(*) AS span_count, "
    "COALESCE(SUM(CASE WHEN error THEN 1 ELSE 0 END), 0) AS error_count, SUM(tokens_in) AS tokens_in, "
    f"SUM(tokens_out) AS tokens_out, SUM(cost) AS cost, MAX(CASE WHEN {_agent_sql('spans')} THEN 1 ELSE 0 END) AS is_agent "
    "FROM spans WHERE trace_id = ?) a LEFT JOIN ("
    # the title is the Logfire message when there is one: the Logfire SDK names spans by their template ("handle {q}")
    "SELECT coalesce(json_extract(s.attributes, '$.\"logfire.msg\"'), s.name) AS name, s.service_name, s.session_id, s.semantic_kind "
    "FROM spans s WHERE s.trace_id = ? AND NOT EXISTS ("
    "SELECT 1 FROM spans p WHERE p.trace_id = s.trace_id AND p.span_id = s.parent_span_id) "
    "ORDER BY s.start_ns, s.span_id LIMIT 1) r"
)


SCORE_TYPES = ("numeric", "boolean", "categorical")
SCORE_SOURCES = ("api", "ui", "eval")


def validate_score(name, data_type, value, label, comment, source) -> dict:
    """Normalized {name, value, label, comment} or ValueError. numeric -> finite float; boolean -> 0/1; categorical -> label."""
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
        raise ValueError("name must be 1-100 characters")
    if data_type not in SCORE_TYPES:
        raise ValueError(f"data_type must be one of {', '.join(SCORE_TYPES)}")
    if source not in SCORE_SOURCES:
        raise ValueError(f"source must be one of {', '.join(SCORE_SOURCES)}")
    if comment is not None and (not isinstance(comment, str) or len(comment) > 2000):
        raise ValueError("comment must be a string of at most 2000 characters")
    v = lab = None
    if data_type == "categorical":
        if not isinstance(label, str) or not label.strip() or len(label.strip()) > 100:
            raise ValueError("categorical scores need a label of 1-100 characters")
        lab = label.strip()
    elif data_type == "boolean":
        if value not in (0, 1, True, False) or isinstance(value, str):
            raise ValueError("boolean scores need value true/false (or 1/0)")
        v = float(value)
    else:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or abs(value) == float("inf"):
            raise ValueError("numeric scores need a finite number value")
        v = float(value)
    return {"name": name.strip(), "value": v, "label": lab, "comment": comment or None}


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _span_row(span: Span) -> tuple:
    error = None if span.error is None else int(bool(span.error))
    received_at = span.received_at if span.received_at is not None else _now_ms()
    return (span.trace_id, span.span_id, span.parent_span_id, span.name, span.kind, span.start_ns, span.end_ns,
            span.status, span.service_name, span.scope_name, span.session_id, span.semantic_kind, span.operation_name,
            span.model, span.tokens_in, span.tokens_out, span.cost, error, span.attributes, span.resource, received_at)


def _span_from_row(row: sqlite3.Row) -> Span:
    return Span(
        trace_id=row["trace_id"], span_id=row["span_id"], parent_span_id=row["parent_span_id"], name=row["name"],
        kind=row["kind"], start_ns=row["start_ns"], end_ns=row["end_ns"], status=row["status"],
        service_name=row["service_name"], scope_name=row["scope_name"], session_id=row["session_id"],
        semantic_kind=row["semantic_kind"], operation_name=row["operation_name"], model=row["model"],
        tokens_in=row["tokens_in"], tokens_out=row["tokens_out"], cost=row["cost"],
        error=None if row["error"] is None else bool(row["error"]), attributes=row["attributes"],
        resource=row["resource"], received_at=row["received_at"],
    )


def _trace_summary_from_row(row: sqlite3.Row) -> TraceSummary:
    return TraceSummary(**{k: row[k] for k in TraceSummary.__slots__})


def _add(a, b):
    return None if a is None and b is None else (a or 0) + (b or 0)


def _merge_summaries(rows: list[TraceSummary]) -> list[TraceSummary]:
    """A trace split over two shards (month boundary) shows once, with the parts added up."""
    seen: dict[bytes, TraceSummary] = {}
    for t in rows:
        o = seen.get(t.trace_id)
        if o is None:
            seen[t.trace_id] = t
            continue
        first, other = (t, o) if (t.start_ns or 0) < (o.start_ns or 0) else (o, t)
        starts = [x for x in (t.start_ns, o.start_ns) if x is not None]
        ends = [x for x in (t.end_ns, o.end_ns) if x is not None]
        st, en = (min(starts) if starts else None), (max(ends) if ends else None)
        seen[t.trace_id] = TraceSummary(
            trace_id=t.trace_id, root_name=first.root_name or other.root_name,
            service_name=first.service_name or other.service_name, session_id=first.session_id or other.session_id,
            root_semantic_kind=first.root_semantic_kind or other.root_semantic_kind, start_ns=st, end_ns=en,
            duration_ns=None if st is None or en is None else en - st, span_count=t.span_count + o.span_count,
            error_count=t.error_count + o.error_count, tokens_in=_add(t.tokens_in, o.tokens_in),
            tokens_out=_add(t.tokens_out, o.tokens_out), cost=_add(t.cost, o.cost), user_id=first.user_id or other.user_id)
    return list(seen.values())


def _sort_key(t: TraceSummary):
    return (-(t.start_ns if t.start_ns is not None else -1), t.trace_id)


class _Hints:
    """Small LRU: (project, trace) -> month, so routing and reads skip the shard probes for hot traces."""

    def __init__(self, cap: int = 100_000):
        self._d: OrderedDict[tuple[int, bytes], str] = OrderedDict()
        self._cap, self._lock = cap, threading.Lock()

    def get(self, key):
        with self._lock:
            m = self._d.get(key)
            if m is not None:
                self._d.move_to_end(key)
            return m

    def put(self, key, month: str) -> None:
        with self._lock:
            self._d[key] = month
            self._d.move_to_end(key)
            while len(self._d) > self._cap:
                self._d.popitem(last=False)

    def forget(self, project_id: int, month: str) -> None:
        with self._lock:
            for k in [k for k, v in self._d.items() if k[0] == project_id and v == month]:
                del self._d[k]


class Store:
    """Catalog connection(s) plus the SpanStore operations over the shards."""

    def __init__(self, db_path: str | Path, delete_backup: bool = False):
        self.db_path = str(db_path)
        p = Path(self.db_path)
        self.data_dir = p.parent if str(p.parent) else Path(".")
        # default name `traces.db` -> <dir>/spans (the documented layout); another name gets its own folder
        self.spans_dir = self.data_dir / ("spans" if p.stem == "traces" else f"spans-{p.stem}")
        self._conn = self._connect()
        self._reg = self._connect()  # private connection for registry/jobs (the public one belongs to Accounts)
        self._reg_lock = threading.RLock()
        self._hints = _Hints()
        from .migrate_storage import ensure_layout  # late: it imports this module

        self.migration = ensure_layout(self, delete_backup)  # result dict when this open migrated a legacy file
        self._ensure_columns()
        self._reconcile()
        self._upgrade_shards()

    # -- catalog ---------------------------------------------------------------------------------
    def _ensure_columns(self) -> None:
        """Columns added after a catalog was first created (CREATE TABLE IF NOT EXISTS does not add them)."""
        with self._reg_lock:
            have = {r[1] for r in self._reg.execute("PRAGMA table_info(alert_rules)")}
            for col, ddl in (("sql", "TEXT"), ("sql_window", "TEXT NOT NULL DEFAULT '1h'"), ("interval_s", "INTEGER NOT NULL DEFAULT 300"), ("last_run_at", "INTEGER"), ("last_error", "TEXT")):
                if col not in have:
                    try:
                        self._reg.execute(f"ALTER TABLE alert_rules ADD COLUMN {col} {ddl}")
                    except sqlite3.OperationalError:  # another opener added it first
                        pass
            if "type_name" not in {r[1] for r in self._reg.execute("PRAGMA table_info(mvars)")}:
                try:
                    self._reg.execute("ALTER TABLE mvars ADD COLUMN type_name TEXT")
                except sqlite3.OperationalError:  # another opener added it first
                    pass
            if "overrides" not in {r[1] for r in self._reg.execute("PRAGMA table_info(mvars)")}:
                try:
                    self._reg.execute("ALTER TABLE mvars ADD COLUMN overrides TEXT NOT NULL DEFAULT '[]'")
                except sqlite3.OperationalError:  # another opener added it first
                    pass
            if "variables" not in {r[1] for r in self._reg.execute("PRAGMA table_info(dashboards)")}:
                try:
                    self._reg.execute("ALTER TABLE dashboards ADD COLUMN variables TEXT NOT NULL DEFAULT '[]'")
                except sqlite3.OperationalError:  # another opener added it first
                    pass
            if "description" not in {r[1] for r in self._reg.execute("PRAGMA table_info(projects)")}:
                try:
                    self._reg.execute("ALTER TABLE projects ADD COLUMN description TEXT NOT NULL DEFAULT ''")
                except sqlite3.OperationalError:  # another opener added it first
                    pass
            if "expires_at" not in {r[1] for r in self._reg.execute("PRAGMA table_info(tokens)")}:
                try:
                    self._reg.execute("ALTER TABLE tokens ADD COLUMN expires_at INTEGER")
                except sqlite3.OperationalError:  # another opener added it first
                    pass
            if "mtype" not in {r[1] for r in self._reg.execute("PRAGMA table_info(metric_points)")}:
                try:
                    self._reg.execute("ALTER TABLE metric_points ADD COLUMN mtype TEXT NOT NULL DEFAULT ''")  # gauge / sum / histogram
                except sqlite3.OperationalError:  # another opener added it first
                    pass
            if "kind" not in {r[1] for r in self._reg.execute("PRAGMA table_info(webhooks)")}:
                try:
                    self._reg.execute("ALTER TABLE webhooks ADD COLUMN kind TEXT NOT NULL DEFAULT 'webhook'")
                except sqlite3.OperationalError:  # another opener added it first
                    pass

    def _connect(self) -> sqlite3.Connection:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None, check_same_thread=False)  # FastAPI threadpool reads
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA cache_size=-16384")
        conn.execute("PRAGMA temp_store=MEMORY")
        return conn

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def journal_mode(self) -> str:
        return self._conn.execute("PRAGMA journal_mode").fetchone()[0]

    def close(self) -> None:
        POOL.close_under(str(self.spans_dir))
        self._conn.close()
        self._reg.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def catalog(self):
        """Lock + private catalog connection for registry/jobs code: ``with store.catalog() as c: c.execute(...)``."""
        store = self

        class _Ctx:
            def __enter__(self_):
                store._reg_lock.acquire()
                return store._reg

            def __exit__(self_, *exc):
                store._reg_lock.release()

        return _Ctx()

    # -- registry --------------------------------------------------------------------------------
    def path_of(self, project_id: int, month: str) -> str:
        if not valid_month(month):
            raise ValueError(f"bad month {month!r}")
        return str(self.spans_dir / str(int(project_id)) / f"{month}.db")

    def months(self, project_id: int) -> list[str]:
        """Months that have a shard for this project, newest first."""
        with self.catalog() as c:
            return [r[0] for r in c.execute("SELECT month FROM partitions WHERE project_id = ? ORDER BY month DESC", (project_id,))]

    def _register(self, project_id: int, month: str) -> None:
        with self.catalog() as c:
            c.execute("INSERT OR IGNORE INTO partitions (project_id, month, created_at) VALUES (?, ?, ?)",
                      (project_id, month, int(time.time())))

    def _unregister(self, project_id: int, month: str) -> None:
        with self.catalog() as c:
            c.execute("DELETE FROM partitions WHERE project_id = ? AND month = ?", (project_id, month))

    def _reconcile(self) -> None:
        """Registry == files on disk: add shards found, forget shards whose file is gone (cheap: a directory listing)."""
        found: set[tuple[int, str]] = set()
        if self.spans_dir.is_dir():
            for d in self.spans_dir.iterdir():
                if d.is_dir() and d.name.isdigit():
                    for f in d.glob("????-??.db"):
                        if valid_month(f.stem):
                            found.add((int(d.name), f.stem))
        with self.catalog() as c:
            have = {(r[0], r[1]) for r in c.execute("SELECT project_id, month FROM partitions")}
            now = int(time.time())
            c.execute("BEGIN IMMEDIATE")
            c.executemany("INSERT OR IGNORE INTO partitions (project_id, month, created_at) VALUES (?, ?, ?)",
                          [(p, m, now) for p, m in found - have])
            c.executemany("DELETE FROM partitions WHERE project_id = ? AND month = ?", list(have - found))
            c.execute("COMMIT")

    def _upgrade_shards(self) -> None:
        """Bring shards written by an older version to SHARD_VERSION (readers ignore a shard below it)."""
        for p in self.partitions():
            if not os.path.exists(p["path"]):
                continue
            con = sqlite3.connect(f"file:{p['path']}?mode=ro", uri=True)
            try:
                old = con.execute("PRAGMA user_version").fetchone()[0] < SHARD_VERSION
            finally:
                con.close()
            if old:
                with POOL.wlock(p["path"]):
                    POOL.writer(p["path"])

    def partitions(self, project_id: int | None = None) -> list[dict]:
        """Registry rows with the current file size, newest month first."""
        sql = "SELECT project_id, month FROM partitions " + ("WHERE project_id = ? " if project_id is not None else "")
        with self.catalog() as c:
            rows = c.execute(sql + "ORDER BY project_id, month DESC", (project_id,) if project_id is not None else ()).fetchall()
        out = []
        for r in rows:
            path = self.path_of(r[0], r[1])
            size = sum(os.path.getsize(path + s) for s in ("", "-wal") if os.path.exists(path + s))
            out.append({"project_id": r[0], "month": r[1], "path": path, "bytes": size})
        return out

    def _shards_for_range(self, project_id: int, lo_ns: int | None, hi_ns: int | None) -> list[str]:
        """Shard months that can hold traces starting in [lo, hi]: a trace sits in the month of its first-seen span,
        which can be the month after its (late-arriving earliest) span, so the upper bound is one month wider."""
        ms = self.months(project_id)
        if lo_ns is not None:
            ms = [m for m in ms if m >= month_of_ns(max(lo_ns, 0))]
        if hi_ns is not None:
            ms = [m for m in ms if m <= add_months(month_of_ns(max(hi_ns, 0)), 1)]
        return ms

    # -- routing + writing -----------------------------------------------------------------------
    def _route(self, project_id: int, spans: list[Span]) -> dict[str, list[Span]]:
        existing = set(self.months(project_id))
        by_trace: dict[bytes, list[Span]] = {}
        for s in spans:
            by_trace.setdefault(s.trace_id, []).append(s)
        out: dict[str, list[Span]] = {}
        for tid, group in by_trace.items():
            starts = [s.start_ns for s in group if s.start_ns is not None]
            m = month_of_ns(min(starts) if starts else min((s.received_at if s.received_at is not None else _now_ms()) for s in group) * 10**6)
            month = self._hints.get((project_id, tid))
            if month is None or month not in existing:
                month = m
                for cand in (m, add_months(m, -1), add_months(m, 1)):
                    if cand in existing and self._trace_in(project_id, cand, tid):
                        month = cand
                        break
            self._hints.put((project_id, tid), month)
            out.setdefault(month, []).extend(group)
        return out

    def _trace_in(self, project_id: int, month: str, trace_id: bytes) -> bool:
        conn = POOL.reader(self.path_of(project_id, month))
        return conn is not None and conn.execute("SELECT 1 FROM trace_summary WHERE trace_id = ?", (trace_id,)).fetchone() is not None

    def upsert_spans(self, project_id: int, spans: list[Span]) -> int:
        """Write spans into one project; the same ids from another project stay separate (different shard files)."""
        return self.write_batch(project_id, spans)

    def write_batch(self, project_id: int, spans: list[Span], resolve: bool = False) -> int:
        """Route a batch to its month shards and write each in one transaction. ``resolve`` also settles
        trace-level session ids against the spans already stored (the ingest path asks for it)."""
        if not spans:
            return 0
        for month, group in self._route(project_id, spans).items():
            self._write_shard(project_id, month, group, resolve)
        chstore.mirror(project_id, spans)  # no-op unless CLICKHOUSE_URL is set; never blocks
        return len(spans)

    def _write_shard(self, project_id: int, month: str, spans: list[Span], resolve: bool) -> None:
        path = self.path_of(project_id, month)
        by_key: dict[tuple[bytes, bytes], Span] = {(s.trace_id, s.span_id): s for s in spans}  # last write wins
        spans = list(by_key.values())
        traces = {s.trace_id for s in spans}
        with POOL.wlock(path):
            created = not os.path.exists(path)
            conn = POOL.writer(path)
            conn.execute("BEGIN IMMEDIATE")
            try:
                # shortcut: re-reads every stored span of each touched trace, so one trace of ~100k spans costs ~0.5 s a batch;
                # keep running per-trace totals in trace_summary if traces that long become common
                old: dict[tuple[bytes, bytes], Span] = {}
                for t in traces:
                    for r in conn.execute(f"SELECT {_SPAN_COLUMNS} FROM spans WHERE trace_id = ?", (t,)):
                        old[(t, r["span_id"])] = _span_from_row(r)
                if resolve:  # shares the old Span objects: it only changes session_id, which no rollup below reads
                    stored = [o for k, o in old.items() if k not in by_key]
                    for s in resolve_sessions(spans + stored):
                        if (s.trace_id, s.span_id) not in by_key:
                            conn.execute("UPDATE spans SET session_id = ? WHERE trace_id = ? AND span_id = ?",
                                         (s.session_id, s.trace_id, s.span_id))
                conn.executemany(_UPSERT_SPAN, [_span_row(s) for s in spans])
                content = [(s.trace_id, s.span_id, pack_span(s).content, s.content_size) for s in spans if s.content is not None]
                if content:
                    conn.executemany(_UPSERT_CONTENT, content)
                conn.executemany(_REFRESH_SUMMARY, [(t, t, t, t) for t in traces])
                olds = [old[k] for k in by_key if k in old]
                # trace-level rollups: each touched trace's old spans vs its new state (this batch plus the
                # old spans it did not overwrite), so re-sends never double count. A trace lives in one shard
                # (the router keeps it there), so these deltas are whole-trace.
                old_by_trace: dict[bytes, list[Span]] = {}
                for k, o in old.items():
                    old_by_trace.setdefault(k[0], []).append(o)
                new_by_trace: dict[bytes, list[Span]] = {}
                for s in spans:
                    new_by_trace.setdefault(s.trace_id, []).append(s)
                edeltas: list = []
                adeltas: list = []
                for t in traces:
                    o = old_by_trace.get(t, [])
                    n = new_by_trace[t] + [s for s in o if (t, s.span_id) not in by_key]
                    edeltas.append(rollup.trace_error_delta(o, n))
                    adeltas.append(rollup.agent_trace_deltas(o, n))
                rollup.apply_error_trace_delta(conn, edeltas)  # before apply_delta: its prune must see the new flags
                rollup.apply_delta(conn, (rollup.span_contribution(s) for s in spans), (rollup.span_contribution(o) for o in olds))
                rollup.apply_tool_delta(conn, spans, olds)
                rollup.apply_agent_delta(conn, adeltas)
                rollup.apply_model_delta(conn, (c for s in spans if (c := rollup.model_contribution(s))),
                                         (c for s in olds if (c := rollup.model_contribution(s))))
                rollup.apply_error_delta(conn, (c for s in spans if (c := rollup.error_contribution(s))),
                                         (c for s in olds if (c := rollup.error_contribution(s))))
                if identity.mentions(spans):  # user / tags of the whole trace: stored spans plus this batch
                    for t in traces:
                        mine = [s for s in spans if s.trace_id == t] + [o for k, o in old.items() if k[0] == t and k not in by_key]
                        user, tags = identity.of_spans(mine)
                        if user or tags:
                            conn.execute("UPDATE trace_summary SET user_id = COALESCE(?, user_id) WHERE trace_id = ?", (user, t))
                            conn.executemany("INSERT OR IGNORE INTO trace_tag (tag, trace_id) VALUES (?, ?)", [(g, t) for g in tags])
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        if created:
            self._register(project_id, month)

    # -- reads -----------------------------------------------------------------------------------
    def _trace_months(self, project_id: int, trace_id: bytes) -> list[str]:
        """Months whose shard holds spans of this trace: the hinted month first, else newest first until a hit,
        plus the neighbour of a hit (a trace split across a month boundary)."""
        ms = self.months(project_id)
        hint = self._hints.get((project_id, trace_id))
        order = ([hint] if hint in ms else []) + [m for m in ms if m != hint]
        found: list[str] = []
        for m in order:
            if found and m not in (add_months(found[0], -1), add_months(found[0], 1)):
                continue
            if self._trace_in(project_id, m, trace_id):
                found.append(m)
                if len(found) == 1:
                    self._hints.put((project_id, trace_id), m)
        return sorted(found)

    def get_trace(self, project_id: int, trace_id: bytes) -> list[Span]:
        out: list[Span] = []
        for m in self._trace_months(project_id, trace_id):
            conn = POOL.reader(self.path_of(project_id, m))
            if conn is not None:
                out += [_span_from_row(r) for r in conn.execute(f"SELECT {_SPAN_COLUMNS} FROM spans WHERE trace_id = ?", (trace_id,))]
        if coldstore.has_cold(self, project_id):  # older days live in Parquet; hot rows win over a cold copy of the same span
            have = {s.span_id for s in out}
            for r in coldstore.trace_rows(self, project_id, trace_id, self._cold_days_of(project_id, trace_id)):
                if r["span_id"] not in have:
                    have.add(r["span_id"])
                    out.append(_span_from_row(r))
        if not out and chstore.enabled():  # past SQLite's retention: ClickHouse keeps traces longer
            try:
                out = chstore.get_trace(project_id, trace_id)
            except chstore.ChError as e:
                logger.warning("ClickHouse trace read failed: %s", e)
        return sorted(out, key=lambda s: (s.start_ns if s.start_ns is not None else -1, s.span_id))

    def _cold_days_of(self, project_id: int, trace_id: bytes) -> list[str]:
        s = self.get_trace_summary(project_id, trace_id)
        return coldstore.days_between(s.start_ns, s.end_ns) if s is not None else []

    def service_spans(self, project_id: int, service: str | None, limit: int = 5000, agent_only: bool = True) -> list[Span]:
        """Newest agent spans of one service (stats window); newest shards first, stops at ``limit``."""
        out: list[Span] = []
        for m in self.months(project_id):
            conn = POOL.reader(self.path_of(project_id, m))
            if conn is None:
                continue
            rows = conn.execute(f"SELECT {_SPAN_COLUMNS} FROM spans WHERE service_name IS ? AND {_agent_sql('spans') if agent_only else '1'} "
                                "ORDER BY start_ns DESC LIMIT ?", (service, limit - len(out))).fetchall()
            out += [_span_from_row(r) for r in rows]
            if len(out) >= limit:
                break
        return out

    def _content_row(self, project_id: int, trace_id: bytes, span_id: bytes, col: str):
        for m in self._trace_months(project_id, trace_id):
            conn = POOL.reader(self.path_of(project_id, m))
            r = conn and conn.execute(f"SELECT {col} FROM span_content WHERE trace_id = ? AND span_id = ?", (trace_id, span_id)).fetchone()
            if r:
                return r[0]
        if coldstore.has_cold(self, project_id):
            r = coldstore.content_row(self, project_id, trace_id, span_id, self._cold_days_of(project_id, trace_id), col)
            if r is not None:
                return r
        if chstore.enabled():
            try:
                text = chstore.get_content(project_id, trace_id, span_id)
            except chstore.ChError as e:
                logger.warning("ClickHouse body read failed: %s", e)
                return None
            return text if col == "content" or text is None else len(text.encode("utf-8"))
        return None

    def get_span_content(self, project_id: int, trace_id: bytes, span_id: bytes) -> str | None:
        return unpack_content(self._content_row(project_id, trace_id, span_id, "content"))

    def get_span_content_size(self, project_id: int, trace_id: bytes, span_id: bytes) -> int | None:
        return self._content_row(project_id, trace_id, span_id, "content_bytes")

    def get_trace_summary(self, project_id: int, trace_id: bytes) -> TraceSummary | None:
        parts = []
        for m in self._trace_months(project_id, trace_id):
            conn = POOL.reader(self.path_of(project_id, m))
            r = conn and conn.execute(f"SELECT {_TRACE_SUMMARY_COLUMNS} FROM trace_summary WHERE trace_id = ?", (trace_id,)).fetchone()
            if r:
                parts.append(_trace_summary_from_row(r))
        return _merge_summaries(parts)[0] if parts else None

    @staticmethod
    def _trace_where(f: TraceFilter) -> tuple[str, list]:
        clauses: list[str] = ["1"]
        params: list[object] = []
        if f.start_ns is not None:
            clauses.append("ts.start_ns >= ?")
            params.append(f.start_ns)
        if f.end_ns is not None:
            clauses.append("ts.start_ns <= ?")
            params.append(f.end_ns)
        if f.service_name is not None:
            clauses.append("ts.service_name = ?")
            params.append(f.service_name)
        if f.agent_only:
            clauses.append("ts.is_agent = 1")
        for col, val in (("user_id", f.user_id), ("session_id", f.session_id)):
            if val:
                clauses.append(f"ts.{col} = ?")
                params.append(val)
        if f.tag:
            clauses.append("ts.trace_id IN (SELECT trace_id FROM trace_tag WHERE tag = ?)")
            params.append(f.tag)
        if f.score_name:
            sc = "sc.trace_id = ts.trace_id AND sc.name = ?"
            params.append(f.score_name)
            for cond, val in (("sc.value >= ?", f.score_min), ("sc.value <= ?", f.score_max), ("sc.label = ?", f.score_label)):
                if val is not None:
                    sc += f" AND {cond}"
                    params.append(val)
            clauses.append(f"EXISTS (SELECT 1 FROM score sc WHERE {sc})")
        if f.error_only:
            clauses.append("ts.error_count > 0")
        if f.span_name_text:
            clauses.append("EXISTS (SELECT 1 FROM spans s WHERE s.trace_id = ts.trace_id AND s.name LIKE ?)")
            params.append(f"%{f.span_name_text}%")
        return " AND ".join(clauses), params

    def list_traces(self, project_id: int, trace_filter: TraceFilter | None = None, limit: int | None = None,
                    after: tuple[int, bytes] | None = None) -> list[TraceSummary]:
        """Newest first. ``after`` = (start_ns, trace_id) of the last row seen: keyset pagination, no OFFSET.
        Walks shards newest first and stops as soon as ``limit`` rows are certain (no older shard can beat them)."""
        f = trace_filter or TraceFilter()
        if f.score_name and f.sort in ("score_desc", "score_asc"):
            return self._list_by_score(project_id, f, limit)
        where, params = self._trace_where(f)
        if after is not None:
            where += " AND (ts.start_ns < ? OR (ts.start_ns = ? AND ts.trace_id > ?))"
            params = params + [after[0], after[0], after[1]]
        sql = f"SELECT {_TRACE_SUMMARY_COLUMNS} FROM trace_summary ts WHERE {where} ORDER BY ts.start_ns DESC, ts.trace_id ASC"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        rows: list[TraceSummary] = []
        for m in self._shards_for_range(project_id, f.start_ns, f.end_ns):
            if limit is not None and len(rows) >= limit:
                kth = sorted(rows, key=_sort_key)[limit - 1].start_ns
                if kth is not None and kth >= month_bounds_ns(m)[1]:  # every trace of this shard starts before its month ends
                    break
            conn = POOL.reader(self.path_of(project_id, m))
            if conn is not None:
                rows += [_trace_summary_from_row(r) for r in conn.execute(sql, params)]
        rows = sorted(_merge_summaries(rows), key=_sort_key)
        return rows if limit is None else rows[:limit]

    def count_traces(self, project_id: int, trace_filter: TraceFilter | None = None) -> int:
        f = trace_filter or TraceFilter()
        where, params = self._trace_where(f)
        total = 0
        for m in self._shards_for_range(project_id, f.start_ns, f.end_ns):
            conn = POOL.reader(self.path_of(project_id, m))
            if conn is not None:
                total += conn.execute(f"SELECT COUNT(*) FROM trace_summary ts WHERE {where}", params).fetchone()[0]
        return total  # shortcut: a boundary-split trace counts once per shard

    def list_sessions(self, project_id: int, limit: int | None = None) -> list[SessionSummary]:
        """Newest sessions first. With ``limit``, only the newest shards that supply that many sessions are read
        (a session that also reaches into an older shard then shows the newer part's counts)."""
        acc: dict[str, SessionSummary] = {}
        for m in self.months(project_id):
            conn = POOL.reader(self.path_of(project_id, m))
            if conn is None:
                continue
            for r in conn.execute("SELECT session_id, trace_count, span_count, start_ns, end_ns, error_count FROM session_summary"):
                n = SessionSummary(*r)
                a = acc.get(n.session_id)
                if a is not None:
                    starts = [x for x in (a.start_ns, n.start_ns) if x is not None]
                    ends = [x for x in (a.end_ns, n.end_ns) if x is not None]
                    n = SessionSummary(n.session_id, a.trace_count + n.trace_count, a.span_count + n.span_count,
                                       min(starts) if starts else None, max(ends) if ends else None, a.error_count + n.error_count)
                acc[n.session_id] = n
            if limit is not None and len(acc) >= limit:
                break
        out = sorted(acc.values(), key=lambda s: -(s.start_ns if s.start_ns is not None else -1))
        return out if limit is None else out[:limit]

    def get_session(self, project_id: int, session_id: str) -> list[TraceSummary]:
        rows: list[TraceSummary] = []
        for m in self.months(project_id):
            conn = POOL.reader(self.path_of(project_id, m))
            if conn is not None:
                rows += [_trace_summary_from_row(r) for r in conn.execute(
                    f"SELECT {_TRACE_SUMMARY_COLUMNS} FROM trace_summary WHERE session_id = ?", (session_id,))]
        return sorted(_merge_summaries(rows), key=lambda t: (t.start_ns if t.start_ns is not None else -1, t.trace_id))

    def _list_by_score(self, project_id: int, f: TraceFilter, limit: int | None) -> list[TraceSummary]:
        """Traces carrying score ``f.score_name`` ordered by its mean value. No keyset pagination: each shard returns its
        own top ``limit`` and the merge keeps the best (shortcut: offset paging only, fine for a filtered view)."""
        where, params = self._trace_where(f)
        desc = f.sort == "score_desc"
        sql = (f"SELECT {_TRACE_SUMMARY_COLUMNS}, (SELECT AVG(sc.value) FROM score sc WHERE sc.trace_id = ts.trace_id AND sc.name = ?) AS sv "
               f"FROM trace_summary ts WHERE {where} ORDER BY sv {'DESC' if desc else 'ASC'}, ts.start_ns DESC"
               + (f" LIMIT {int(limit)}" if limit is not None else ""))
        rows: list[tuple[float, TraceSummary]] = []
        for m in self._shards_for_range(project_id, f.start_ns, f.end_ns):
            conn = POOL.reader(self.path_of(project_id, m))
            if conn is not None:
                rows += [(r["sv"] if r["sv"] is not None else 0.0, _trace_summary_from_row(r)) for r in conn.execute(sql, [f.score_name] + params)]
        rows.sort(key=lambda x: (-x[0] if desc else x[0], _sort_key(x[1])))
        out = [t for _, t in rows]
        return out if limit is None else out[:limit]

    def list_users(self, project_id: int, limit: int = 500) -> list[dict]:
        """Users seen in this project: traces, errors, tokens, cost, last seen. Most traces first."""
        acc: dict[str, dict] = {}
        for m in self.months(project_id):
            conn = POOL.reader(self.path_of(project_id, m))
            if conn is None:
                continue
            for r in conn.execute("SELECT user_id, COUNT(*), SUM(error_count > 0), COALESCE(SUM(tokens_in), 0) + COALESCE(SUM(tokens_out), 0), "
                                  "COALESCE(SUM(cost), 0), MAX(start_ns) FROM trace_summary WHERE user_id IS NOT NULL GROUP BY user_id"):
                u = acc.setdefault(r[0], {"user_id": r[0], "traces": 0, "errors": 0, "tokens": 0, "cost": 0.0, "last_seen_ns": None})
                u["traces"] += r[1]
                u["errors"] += r[2]
                u["tokens"] += r[3]
                u["cost"] += r[4]
                u["last_seen_ns"] = max((x for x in (u["last_seen_ns"], r[5]) if x is not None), default=None)
        return sorted(acc.values(), key=lambda u: (-u["traces"], u["user_id"]))[:limit]

    # -- scores (per trace, so they live in the trace's shard and go with it on retention) ----------
    def _score_shard(self, project_id: int, trace_id: bytes, span_id: bytes | None) -> str | None:
        """Path of the shard holding the trace (and the span, when given), else None."""
        for m in self._trace_months(project_id, trace_id):
            conn = POOL.reader(self.path_of(project_id, m))
            if conn is not None and (span_id is None or conn.execute("SELECT 1 FROM spans WHERE trace_id = ? AND span_id = ?",
                                                                     (trace_id, span_id)).fetchone()):
                return self.path_of(project_id, m)
        return None

    def add_score(self, project_id: int, trace_id: bytes, name: str, data_type: str, value=None, label: str | None = None,
                  comment: str | None = None, source: str = "api", author: str | None = None, span_id: bytes | None = None) -> dict | None:
        """Attach a score to a trace (or one of its spans). None when the trace/span is not in this project; ValueError when
        the score is malformed. A ui `feedback` score replaces the same author's earlier one on the same target."""
        v = validate_score(name, data_type, value, label, comment, source)
        path = self._score_shard(project_id, trace_id, span_id)
        if path is None:
            return None
        now = int(time.time())
        with POOL.wlock(path):
            conn = POOL.writer(path)
            conn.execute("BEGIN IMMEDIATE")
            try:
                if source == "ui" and name == "feedback" and author:
                    conn.execute("DELETE FROM score WHERE trace_id = ? AND span_id IS ? AND name = ? AND author = ? AND source = 'ui'",
                                 (trace_id, span_id, name, author))
                cur = conn.execute("INSERT INTO score (trace_id, span_id, name, data_type, value, label, comment, source, author, created_at) "
                                   "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                   (trace_id, span_id, v["name"], data_type, v["value"], v["label"], v["comment"], source, author, now))
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        return {"id": cur.lastrowid, "trace_id": trace_id.hex(), "span_id": span_id.hex() if span_id else None, "name": v["name"],
                "data_type": data_type, "value": v["value"], "label": v["label"], "comment": v["comment"], "source": source,
                "author": author, "created_at": now}

    def list_scores(self, project_id: int, trace_id: bytes) -> list[dict]:
        out: list[dict] = []
        for m in self._trace_months(project_id, trace_id):
            conn = POOL.reader(self.path_of(project_id, m))
            if conn is not None:
                for r in conn.execute("SELECT id, trace_id, span_id, name, data_type, value, label, comment, source, author, created_at "
                                      "FROM score WHERE trace_id = ? ORDER BY created_at, id", (trace_id,)):
                    out.append({**dict(r), "trace_id": r["trace_id"].hex(), "span_id": r["span_id"].hex() if r["span_id"] else None})
        return out

    def recent_scores(self, project_id: int, name: str, limit: int = 100) -> list[dict]:
        """Newest scores with this name across the project's shards (newest month first), at most ``limit``."""
        out: list[dict] = []
        for m in sorted(self.months(project_id), reverse=True):
            conn = POOL.reader(self.path_of(project_id, m))
            if conn is None:
                continue
            for r in conn.execute("SELECT id, trace_id, span_id, name, data_type, value, label, comment, source, author, created_at "
                                  "FROM score WHERE name = ? ORDER BY created_at DESC, id DESC LIMIT ?", (name, limit - len(out))):
                out.append({**dict(r), "trace_id": r["trace_id"].hex(), "span_id": r["span_id"].hex() if r["span_id"] else None})
            if len(out) >= limit:
                break
        out.sort(key=lambda x: (-x["created_at"], -x["id"]))
        return out[:limit]

    def delete_score(self, project_id: int, trace_id: bytes, score_id: int) -> bool:
        for m in self._trace_months(project_id, trace_id):
            path = self.path_of(project_id, m)
            with POOL.wlock(path):
                conn = POOL.writer(path)
                if conn.execute("DELETE FROM score WHERE id = ? AND trace_id = ?", (score_id, trace_id)).rowcount:
                    return True
        return False

    def score_summary(self, project_id: int, lo_s: int, hi_s: int) -> list[dict]:
        """Per score name: how many, and the mean of numeric/boolean values, for scores created in [lo_s, hi_s)."""
        acc: dict[str, list] = {}
        lo_m = add_months(month_of_ns(max(lo_s, 0) * 10**9), -1)  # shortcut: a score on a trace older than that is not counted
        for m in self.months(project_id):
            conn = POOL.reader(self.path_of(project_id, m)) if m >= lo_m else None
            if conn is not None:
                for r in conn.execute("SELECT name, COUNT(*), COUNT(value), COALESCE(SUM(value), 0) FROM score "
                                      "WHERE created_at >= ? AND created_at < ? GROUP BY name", (lo_s, hi_s)):
                    a = acc.setdefault(r[0], [0, 0, 0.0])
                    a[0] += r[1]
                    a[1] += r[2]
                    a[2] += r[3]
        return sorted(({"name": n, "count": a[0], "mean": a[2] / a[1] if a[1] else None} for n, a in acc.items()), key=lambda x: -x["count"])

    def tool_metrics(self, project_id: int, lo_s: int, hi_s: int, limit: int = 10) -> list[dict]:
        """Most-called tools in [lo_s, hi_s) from the tool rollup (never reads span rows)."""
        acc: dict[str, list[int]] = {}
        lo_m, hi_m = add_months(month_of_ns(max(lo_s, 0) * 10**9), -1), add_months(month_of_ns(max(hi_s, 0) * 10**9), 1)
        for m in self.months(project_id):
            conn = POOL.reader(self.path_of(project_id, m)) if lo_m <= m <= hi_m else None
            if conn is not None:
                for k, (c, e) in rollup.tools(conn, lo_s, hi_s).items():
                    a = acc.setdefault(k, [0, 0])
                    a[0] += c
                    a[1] += e
        return [{"tool": k, "calls": a[0], "errors": a[1]} for k, a in sorted(acc.items(), key=lambda kv: (-kv[1][0], kv[0]))[:limit]]

    # -- rollups ---------------------------------------------------------------------------------
    def metrics(self, project_id: int, lo_s: int, hi_s: int, group_by: tuple[str, ...] = (), interval_s: int = 3600) -> list[dict]:
        """Rollup rows with lo_s <= hour < hi_s. Reads only the rollup tables of the shards that can hold those hours."""
        acc: dict[tuple, list[float]] = {}
        lo_m, hi_m = add_months(month_of_ns(max(lo_s, 0) * 10**9), -1), add_months(month_of_ns(max(hi_s, 0) * 10**9), 1)
        for m in self.months(project_id):
            if lo_m <= m <= hi_m:
                conn = POOL.reader(self.path_of(project_id, m))
                if conn is not None:
                    rollup.merge(acc, rollup.query(conn, lo_s, hi_s, group_by, interval_s))
        return rollup.render(acc, group_by)

    def _rollup_readers(self, project_id: int, lo_s: int, hi_s: int):
        """Read connections of the shards that can hold hours in [lo_s, hi_s) — the same month pruning metrics()
        uses, so the summary pages never open a shard that cannot contribute."""
        lo_m, hi_m = add_months(month_of_ns(max(lo_s, 0) * 10**9), -1), add_months(month_of_ns(max(hi_s, 0) * 10**9), 1)
        for m in self.months(project_id):
            if lo_m <= m <= hi_m:
                conn = POOL.reader(self.path_of(project_id, m))
                if conn is not None:
                    yield conn

    def summary_services(self, project_id: int, lo_s: int, hi_s: int, interval_s: int) -> tuple[list[dict], list[dict]]:
        """(rows, buckets) for the Services page, read from rollup_hourly (never the span rows).
        rows: {service, requests, errors, avg_ms, last_ns, p95, p99, latency_hist} — requests/errors are root
        traces and error traces, avg_ms the mean root duration, p95/p99 the histogram's bucket edges (the raw
        path samples at most 1000 recent spans and computes exact percentiles; here they are bucket edges).
        buckets: {service, b, n, errs, ms} for the activity chart, b = hour // interval_s."""
        hist_cols = ", ".join(f"SUM(h{i})" for i in range(rollup.N_BUCKETS))
        agg: dict[str, list] = {}
        buck: dict[tuple, list] = {}
        last: dict[str, int] = {}
        for conn in self._rollup_readers(project_id, lo_s, hi_s):
            for r in conn.execute(f"SELECT service, SUM(traces), SUM(error_traces), SUM(dur_ms), {hist_cols} "
                                  "FROM rollup_hourly WHERE hour >= ? AND hour < ? GROUP BY service", (lo_s, hi_s)):
                a = agg.setdefault(r[0], [0, 0, 0.0] + [0] * rollup.N_BUCKETS)
                a[0] += r[1]; a[1] += r[2]; a[2] += r[3]
                for i in range(rollup.N_BUCKETS):
                    a[3 + i] += r[4 + i]
            for r in conn.execute("SELECT service, hour / ? AS b, SUM(traces), SUM(error_traces), SUM(dur_ms) "
                                  "FROM rollup_hourly WHERE hour >= ? AND hour < ? GROUP BY service, b", (interval_s, lo_s, hi_s)):
                t = buck.setdefault((r[0], r[1]), [0, 0, 0.0])
                t[0] += r[2]; t[1] += r[3]; t[2] += r[4]
            for r in conn.execute("SELECT service_name, MAX(start_ns) FROM trace_summary WHERE start_ns >= ? GROUP BY service_name",
                                  (lo_s * 10**9,)):
                last[r[0]] = max(last.get(r[0], 0), r[1])
        rows = [{"service": svc, "requests": a[0], "errors": a[1], "avg_ms": round(a[2] / a[0], 1) if a[0] else None,
                 "last_ns": last.get(svc), "p95": rollup._quantile([int(x) for x in a[3:]], 0.95),
                 "p99": rollup._quantile([int(x) for x in a[3:]], 0.99), "latency_hist": [int(x) for x in a[3:]]}
                for svc, a in agg.items()]
        buckets = [{"service": s, "b": b, "n": v[0], "errs": v[1], "ms": (v[2] / v[0] if v[0] else None)}
                   for (s, b), v in sorted(buck.items())]
        return rows, buckets

    def summary_agents(self, project_id: int, lo_s: int, hi_s: int, interval_s: int) -> tuple[list[dict], dict[str, list[int]]]:
        """(rows, usage) for the Agents page, read from rollup_agent. rows: {agent, provider, model, runs, failed,
        cost, tokens_in, tokens_out, avg_ms, last_ns} grouped by (agent, provider) — the Agents page's shape.
        usage: per agent, the trace count per time bucket (the raw path counts agent *spans* per bucket; here it
        is traces, a documented simplification)."""
        acc: dict[tuple, list] = {}
        usage: dict[str, list] = {}
        for conn in self._rollup_readers(project_id, lo_s, hi_s):
            for r in conn.execute("SELECT agent, provider, SUM(runs), SUM(errors), SUM(cost), SUM(tokens_in), SUM(tokens_out), "
                                  "SUM(dur_ms), MAX(last_ns), MAX(model) FROM rollup_agent WHERE hour >= ? AND hour < ? "
                                  "GROUP BY agent, provider", (lo_s, hi_s)):
                a = acc.setdefault((r[0], r[1]), [0, 0, 0.0, 0, 0, 0.0, None, None])
                a[0] += r[2]; a[1] += r[3]; a[2] += r[4]; a[3] += r[5]; a[4] += r[6]
                a[5] += r[7]
                a[6] = max(a[6] or 0, r[8])
                a[7] = max(a[7] or "", r[9] or "")
            for r in conn.execute("SELECT agent, hour / ? AS b, SUM(runs) FROM rollup_agent WHERE hour >= ? AND hour < ? "
                                  "GROUP BY agent, b", (interval_s, lo_s, hi_s)):
                usage.setdefault(r[0], []).append((r[1], r[2]))
        rows = [{"agent": k[0], "provider": None if k[1] == "unknown" else k[1], "model": v[7], "runs": v[0], "failed": v[1], "cost": v[2],
                 "tokens_in": v[3], "tokens_out": v[4], "avg_ms": round(v[5] / v[0], 1) if v[0] else None, "last_ns": v[6]}
                for k, v in acc.items()]
        # usage lists must be in bucket order across shards: sort each agent's (bucket, count) pairs
        return rows, {a: [c for _, c in sorted(pairs)] for a, pairs in usage.items()}

    def summary_models(self, project_id: int, lo_s: int, hi_s: int) -> list[dict]:
        """Rows for the LLMs page, read from rollup_model — the exact shape of the page's MODELS_SQL
        ({model, provider, calls, errors, avg_ms, max_ms, dur_ms, tokens_in, tokens_out, cost}). max_ms is the
        monotonic high-water the rollup keeps (a re-sent span that got faster keeps the old peak until rebuild)."""
        acc: dict[tuple, list] = {}
        for conn in self._rollup_readers(project_id, lo_s, hi_s):
            for r in conn.execute("SELECT model, provider, SUM(calls), SUM(errors), SUM(dur_ms), MAX(max_ms), SUM(tokens_in), "
                                  "SUM(tokens_out), SUM(cost) FROM rollup_model WHERE hour >= ? AND hour < ? "
                                  "GROUP BY model, provider", (lo_s, hi_s)):
                a = acc.setdefault((r[0], r[1]), [0, 0, 0.0, None, 0, 0, 0.0])
                a[0] += r[2]; a[1] += r[3]; a[2] += r[4]
                a[3] = max(a[3] or 0.0, r[5])
                a[4] += r[6]; a[5] += r[7]; a[6] += r[8]
        return [{"model": k[0], "provider": k[1], "calls": v[0], "errors": v[1], "avg_ms": round(v[2] / v[0], 1) if v[0] else None,
                 "max_ms": round(v[3], 1) if v[3] else None, "dur_ms": v[2], "tokens_in": v[4], "tokens_out": v[5], "cost": v[6]}
                for k, v in acc.items()]

    def summary_errors(self, project_id: int, lo_s: int, hi_s: int) -> list[dict]:
        """Rows for the Errors page, read from rollup_error — {etype, message, service, n, traces, first_ns,
        last_ns, trace_id}. The distinct-trace count is not kept in the rollup, so ``traces`` is None (the
        template shows an em dash); ``trace_id`` is a sample — the most recent error trace of the row's service
        (the raw path links the most recent error *span's* trace)."""
        acc: dict[tuple, list] = {}
        services: set[str] = set()
        for conn in self._rollup_readers(project_id, lo_s, hi_s):
            for r in conn.execute("SELECT etype, message, service, SUM(n), MIN(first_ns), MAX(last_ns) FROM rollup_error "
                                  "WHERE hour >= ? AND hour < ? GROUP BY etype, message, service", (lo_s, hi_s)):
                a = acc.setdefault((r[0], r[1], r[2]), [0, None, None])
                a[0] += r[3]
                a[1] = min(a[1] if a[1] is not None else r[4], r[4])
                a[2] = max(a[2] if a[2] is not None else r[5], r[5])
                services.add(r[2])
        # Sample error trace per service — the most recent error trace of the service in the window. One
        # indexed LIMIT 1 per service (idx_ts_service covers service_name, start_ns DESC) instead of a
        # ROW_NUMBER() window over every error trace in the window: trace_summary has no index on
        # error_count, so the window forced a table lookup per row across the whole windowed trace set
        # (the 2.8x Errors-page regression the 10M-span benchmark measured).
        sample: dict[str, str] = {}
        for conn in self._rollup_readers(project_id, lo_s, hi_s):
            for svc in services:
                if svc not in sample:
                    r = conn.execute("SELECT lower(hex(trace_id)) FROM trace_summary "
                                     "WHERE service_name = ? AND error_count > 0 AND start_ns >= ? "
                                     "ORDER BY start_ns DESC LIMIT 1", (svc, lo_s * 10**9)).fetchone()
                    if r:
                        sample[svc] = r[0]
        rows = [{"etype": k[0], "message": k[1], "service": k[2], "n": v[0], "traces": None,
                 "first_ns": v[1], "last_ns": v[2], "trace_id": sample.get(k[2])}
                for k, v in acc.items()]
        rows.sort(key=lambda r: -(r["last_ns"] or 0))
        return rows

    def slo_counts(self, project_id: int, lo_s: int, hi_s: int, service: str | None = None) -> tuple[int, int, list[int]]:
        """(root traces, error traces, summed latency histogram) over [lo_s, hi_s) for one service (or all),
        from rollup_hourly — the SLO windows read the rollups, the 1-hour burn rate stays on the raw path."""
        hist_cols = ", ".join(f"SUM(h{i})" for i in range(rollup.N_BUCKETS))
        where = "hour >= ? AND hour < ?" + (" AND service = ?" if service else "")
        params: tuple = (lo_s, hi_s) + ((service,) if service else ())
        traces = errors = 0
        hist = [0] * rollup.N_BUCKETS
        for conn in self._rollup_readers(project_id, lo_s, hi_s):
            for r in conn.execute(f"SELECT SUM(traces), SUM(error_traces), {hist_cols} FROM rollup_hourly WHERE {where}", params):
                traces += r[0] or 0
                errors += r[1] or 0
                for i in range(rollup.N_BUCKETS):
                    hist[i] += r[2 + i] or 0
        return traces, errors, hist

    def rebuild_rollups(self, project_id: int | None = None) -> int:
        """Recompute rollup tables from span rows (all projects by default). Returns rollup rows written."""
        n = 0
        for p in self.partitions(project_id):
            with POOL.wlock(p["path"]):
                if os.path.exists(p["path"]):
                    n += rollup.rebuild(POOL.writer(p["path"]))
        return n

    # -- retention -------------------------------------------------------------------------------
    def set_project_retention(self, project_id: int, days: int | None, error_days: int | None = None,
                              max_bytes: int | None = None) -> None:
        """Set a project's retention. Writes the project_retention table (source of truth) and keeps the
        legacy projects columns in sync so an older build (or a rollback) still reads the same values."""
        with self.catalog() as c:
            c.execute("UPDATE projects SET retention_days = ?, retention_error_days = ? WHERE id = ?", (days, error_days, project_id))
            c.execute("""INSERT INTO project_retention (project_id, days, error_days, max_bytes) VALUES (?, ?, ?, ?)
                        ON CONFLICT(project_id) DO UPDATE SET days = excluded.days, error_days = excluded.error_days,
                        max_bytes = excluded.max_bytes""", (project_id, days, error_days, max_bytes))

    def project_retention(self, project_id: int) -> tuple[int | None, int | None, int | None]:
        """(days, error_days, max_bytes) configured for a project; None means 'use the server default'.
        The project_retention table is the source of truth; the legacy projects columns are the fallback."""
        with self.catalog() as c:
            row = c.execute("SELECT days, error_days, max_bytes FROM project_retention WHERE project_id = ?", (project_id,)).fetchone()
            if row is not None:
                return row[0], row[1], row[2]
            legacy = c.execute("SELECT retention_days, retention_error_days FROM projects WHERE id = ?", (project_id,)).fetchone()
            return (None, None, None) if legacy is None else (legacy[0], legacy[1], None)

    def drop_project_data(self, project_id: int) -> None:
        """Remove every shard of a project (the project was deleted)."""
        for p in self.partitions(project_id):
            POOL.drop(p["path"])
        shutil.rmtree(self.spans_dir / str(int(project_id)), ignore_errors=True)
        shutil.rmtree(coldstore.root(self) / str(int(project_id)), ignore_errors=True)
        if chstore.enabled():
            try:
                chstore.drop_project(project_id)
            except chstore.ChError as e:  # the project is gone here either way; say so loudly
                logger.error("could not delete project %s from ClickHouse, remove it by hand: %s", project_id, e)
        with self.catalog() as c:
            c.execute("DELETE FROM cold_days WHERE project_id = ?", (int(project_id),))
        with self.catalog() as c:
            c.execute("DELETE FROM partitions WHERE project_id = ?", (project_id,))
            c.execute("DELETE FROM dataset_items WHERE dataset_id IN (SELECT id FROM datasets WHERE project_id = ?)", (project_id,))
            c.execute("DELETE FROM datasets WHERE project_id = ?", (project_id,))
            c.execute("DELETE FROM dashboards WHERE project_id = ?", (project_id,))
            c.execute("DELETE FROM mvar_versions WHERE var_id IN (SELECT id FROM mvars WHERE project_id = ?)", (project_id,))
            c.execute("DELETE FROM mvars WHERE project_id = ?", (project_id,))
            c.execute("DELETE FROM fleet_policy_fetches WHERE policy_id IN (SELECT id FROM fleet_policies WHERE project_id = ?)", (project_id,))
            for t in ("prompt_versions", "prompt_labels"):
                c.execute(f"DELETE FROM {t} WHERE prompt_id IN (SELECT id FROM prompts WHERE project_id = ?)", (project_id,))
            for t in ("prompts", "evals", "webhooks", "alert_rules", "webhook_deliveries", "probes", "infra_alerts", "metric_points", "trace_shares", "log_records", "slos", "rum_events", "frontend_apps", "sandbox_runs", "sandbox_projects", "agent_icons", "agent_optimizations", "replay_sessions", "replay_events", "fleet_policies", "mcp_sessions", "issue_settings", "fleet_settings", "custom_panels", "issues", "mvar_types", "project_retention"):
                c.execute(f"DELETE FROM {t} WHERE project_id = ?", (project_id,))

    def cleanup(self, retention_days: int | None = None, max_bytes: int | None = None, now_ms: int | None = None,
                retention_error_days: int | None = None, min_idle_s: float = IDLE_S) -> int:
        """Apply retention (see ``_cleanup``); retries a few times when another process holds the catalog lock."""
        for attempt in range(4):
            try:
                return self._cleanup(retention_days, max_bytes, now_ms, retention_error_days, min_idle_s)
            except sqlite3.OperationalError as e:
                if "locked" not in str(e) or attempt == 3:
                    raise
                time.sleep(0.5 * (attempt + 1))
        return 0  # unreachable

    def _cleanup(self, retention_days, max_bytes, now_ms, retention_error_days, min_idle_s) -> int:
        """Apply retention; returns spans removed.

        A shard whose whole month is older than the cutoff is dropped as a file (fast, no row work). Row-level
        deletes happen only for a month the cutoff falls inside, or when error traces outlive normal ones, and
        run in short transactions (the writer is never locked for long). Per-project settings come from the
        project_retention table (the legacy projects columns are the fallback), then the arguments as the
        server default. A per-project ``max_bytes`` is enforced after the day-based pass; the server-wide
        ``max_bytes`` then drops the oldest shards not written for ``min_idle_s`` seconds (a shard that is
        being written is trimmed row by row instead) until the total fits."""
        now = (now_ms if now_ms is not None else _now_ms()) * 10**6
        removed = 0
        self._reconcile()
        with self.catalog() as c:
            tbl = {r[0]: (r[1], r[2], r[3]) for r in c.execute("SELECT project_id, days, error_days, max_bytes FROM project_retention")}
            col = {r[0]: (r[1], r[2]) for r in c.execute("SELECT id, retention_days, retention_error_days FROM projects")}
        caps = {}
        for pid in {p["project_id"] for p in self.partitions()}:
            t, lg = tbl.get(pid), col.get(pid, (None, None))
            days, err_days, cap = t if t is not None else (lg[0], lg[1], None)
            days = days if days is not None else retention_days
            err_days = err_days if err_days is not None else retention_error_days
            if cap is not None:
                caps[pid] = cap
            if days is None:
                continue
            cut_n = now - days * DAY_NS
            cut_e = now - max(err_days if err_days is not None else days, days) * DAY_NS
            for m in sorted(self.months(pid)):
                removed += self._retain_shard(pid, m, cut_n, cut_e, min_idle_s)
            if coldstore.has_cold(self, pid):  # whole cold days past both cutoffs go as files
                coldstore.drop_before(self, pid, cut_e)
        # per-project byte caps (issue #27 step A): whole old shards first, then trim the oldest live shard
        for pid, cap in caps.items():
            removed += self._enforce_max_bytes(cap, min_idle_s, pid)
        if max_bytes is not None:
            removed += self._enforce_max_bytes(max_bytes, min_idle_s)
        return removed

    @staticmethod
    def _idle(path: str, min_idle_s: float) -> bool:
        newest = max((os.path.getmtime(path + s) for s in ("", "-wal") if os.path.exists(path + s)), default=0)
        return time.time() - newest >= min_idle_s

    def _shard_spans(self, path: str) -> int:
        conn = POOL.reader(path)
        return 0 if conn is None else (conn.execute("SELECT COALESCE(SUM(span_count), 0) FROM trace_summary").fetchone()[0] or 0)

    def _drop_shard(self, pid: int, month: str) -> int:
        path = self.path_of(pid, month)
        n = self._shard_spans(path)
        POOL.drop(path)
        self._unregister(pid, month)
        self._hints.forget(pid, month)
        return n

    def _retain_shard(self, pid: int, month: str, cut_n: int, cut_e: int, min_idle_s: float) -> int:
        path = self.path_of(pid, month)
        lo, hi = month_bounds_ns(month)
        if lo >= cut_n:  # nothing in this month is past the normal cutoff
            return 0
        if hi <= cut_e:  # whole month past both cutoffs: drop the file
            return self._drop_shard(pid, month)
        return self._delete_rows(pid, month, "(error_count = 0 AND start_ns < ?) OR (error_count > 0 AND start_ns < ?)",
                                 (cut_n, cut_e), vacuum=hi <= cut_n)

    def _delete_rows(self, pid: int, month: str, where: str, params: tuple, vacuum: bool, chunk: int = 400,
                     budget_bytes: int | None = None) -> int:
        """Delete whole traces matching ``where``, oldest first, in short transactions; optionally VACUUM after."""
        path = self.path_of(pid, month)
        removed = 0
        while os.path.exists(path):
            with POOL.wlock(path):
                conn = POOL.writer(path)
                ids = [r[0] for r in conn.execute(
                    f"SELECT trace_id FROM trace_summary WHERE {where} ORDER BY start_ns LIMIT {chunk}", params)]
                if not ids:
                    break
                q = ",".join("?" * len(ids))
                conn.execute("BEGIN IMMEDIATE")
                try:
                    removed += conn.execute(f"SELECT COALESCE(SUM(span_count), 0) FROM trace_summary WHERE trace_id IN ({q})",
                                            ids).fetchone()[0]
                    gone: dict[bytes, list[Span]] = {}
                    for r in conn.execute(f"SELECT {_SPAN_COLUMNS} FROM spans WHERE trace_id IN ({q})", ids):
                        gone.setdefault(r["trace_id"], []).append(_span_from_row(r))
                    rollup.apply_removed_traces(conn, gone)  # same transaction: the pages never see spans gone but still counted
                    for t in ("span_content", "spans", "trace_tag", "score", "trace_summary"):
                        conn.execute(f"DELETE FROM {t} WHERE trace_id IN ({q})", ids)
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                conn.execute("COMMIT")
                if budget_bytes is not None and self._used(conn) <= budget_bytes:
                    break
            time.sleep(0.005)  # let the ingest writer through between chunks
        if removed and vacuum and os.path.exists(path):
            with POOL.wlock(path):
                try:
                    c = POOL.writer(path)
                    c.execute("VACUUM")
                    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.OperationalError:
                    logger.warning("cleanup: vacuum of %s skipped (busy)", path)
        return removed

    @staticmethod
    def _used(conn: sqlite3.Connection) -> int:
        def q(p):
            return conn.execute(f"PRAGMA {p}").fetchone()[0]

        return (q("page_count") - q("freelist_count")) * q("page_size")

    def _total_bytes(self, used: bool = False) -> int:
        """Bytes of every shard plus the catalog: on disk (files and WAL), or only live pages (``used``: file size
        minus free pages, which later inserts reuse)."""
        total = sum(os.path.getsize(self.db_path + s) for s in ("", "-wal") if os.path.exists(self.db_path + s))
        for p in self.partitions():
            conn = POOL.reader(p["path"]) if used else None
            total += self._used(conn) if conn is not None else p["bytes"]
        return total

    def _project_bytes(self, pid: int, used: bool = False) -> int:
        """Bytes of one project's shards: on disk (files and WAL), or only live pages (``used``)."""
        total = 0
        for p in self.partitions(pid):
            conn = POOL.reader(p["path"]) if used else None
            total += self._used(conn) if conn is not None else p["bytes"]
        return total

    def _enforce_max_bytes(self, max_bytes: int, min_idle_s: float, pid: int | None = None) -> int:
        """Drop the oldest shards that are not live (live = current or previous month AND written within
        ``min_idle_s``) until the total fits. If only live shards remain, trim the oldest traces of the oldest.
        With ``pid``, only that project's shards count toward the cap and are trimmed."""
        removed = 0
        live_from = add_months(month_of_ns(time.time_ns()), -1)

        def parts():
            return self.partitions(pid) if pid is not None else self.partitions()

        def total(used=False):
            return self._project_bytes(pid, used) if pid is not None else self._total_bytes(used)

        while total() > max_bytes:
            ps = sorted(parts(), key=lambda p: (p["month"], p["project_id"]))
            if not ps:
                break
            victim = next((p for p in ps if p["month"] < live_from or self._idle(p["path"], min_idle_s)), None)
            if victim is not None:
                removed += self._drop_shard(victim["project_id"], victim["month"])
                continue
            if total(used=True) <= max_bytes:
                break  # trimmed rows free pages inside the files; they are reused, the files stop growing
            p = ps[0]
            conn = POOL.reader(p["path"])
            n_traces = conn.execute("SELECT COUNT(*) FROM trace_summary").fetchone()[0] if conn is not None else 0
            if n_traces == 0:
                removed += self._drop_shard(p["project_id"], p["month"])
                continue
            budget = max(self._used(conn) - (total(used=True) - max_bytes), 0)
            removed += self._delete_rows(p["project_id"], p["month"], "1", (), vacuum=False,
                                         chunk=max(1, min(200, n_traces // 20)), budget_bytes=budget)
        return removed
