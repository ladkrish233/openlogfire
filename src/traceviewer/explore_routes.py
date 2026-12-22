"""SQL Workbench: the page (``/sql``) and its JSON API (``POST /api/query``). Reads only: a session or the project's read token is
enough, exactly like the trace API; the query itself is confined by ``sqlquery`` to one project's data."""

from __future__ import annotations

import time
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse

from . import dashboards, metrics, sqlquery
from .integrations_catalog import BY_KEY, CATALOG, TAGS, collector_config
from .gateway import GatewayError
from .gateway_routes import get_gateway
from .api import get_store, json_body
from .auth import Scope, resolve_scope, ui_scope
from .tenancy import role_at_least
from .store import Store
from .ui import _theme, templates

router = APIRouter()


@router.post("/api/query")
async def api_query(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> dict:
    """``{"sql": "SELECT ...", "window": "24h", "limit": 100, "explain": false}`` -> ``{columns, rows, truncated, ms, shards}``."""
    b = await json_body(request)
    try:
        return await run_in_threadpool(sqlquery.run, store, scope.project_id, b.get("sql"), b.get("window", "24h"), b.get("limit", 100), bool(b.get("explain")))
    except sqlquery.QueryError as e:
        raise HTTPException(e.status, str(e)) from None


@router.get("/api/query/schema")
def api_schema(scope: Scope = Depends(resolve_scope)) -> dict:
    return {"records": sqlquery.RECORDS_COLUMNS, "traces": sqlquery.TRACES_COLUMNS, "windows": list(sqlquery.WINDOWS), "limit_max": sqlquery.MAX_ROWS}


@router.get("/sql", response_class=HTMLResponse)
def sql_page(request: Request, theme: str = "", q: str = "", scope: Scope = Depends(ui_scope)):
    return templates.TemplateResponse(request, "sql.html", {
        "theme": _theme(theme), "records": sqlquery.RECORDS_COLUMNS, "traces": sqlquery.TRACES_COLUMNS, "examples": sqlquery.EXAMPLES,
        "windows": list(sqlquery.WINDOWS), "q": q[:4000] or sqlquery.EXAMPLES[0][1], "max_rows": sqlquery.MAX_ROWS})


# -- Agents and LLMs overviews: fixed queries over the same sandbox ---------------------------------------------------
WINDOW_SECS = {"1h": 3600, "6h": 6 * 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "90d": 90 * 86400}
WINDOW_LABELS = {"1h": "Last hour", "6h": "Last 6 hours", "24h": "Last day", "7d": "Last 7 days", "30d": "Last 30 days", "90d": "Last 90 days", "all": "All time"}
AGENTS_SQL = """SELECT a.agent AS agent, count(*) AS runs, sum(t.error_count > 0) AS failed, sum(t.cost) AS cost, sum(t.tokens_in) AS tokens_in,
  sum(t.tokens_out) AS tokens_out, round(avg(t.duration_ms), 1) AS avg_ms, max(t.start_ns) AS last_ns, a.provider AS provider
FROM (SELECT trace_id, coalesce(json_extract(attributes, '$."gen_ai.agent.name"'), replace(span_name, 'invoke_agent ', '')) AS agent,
             (SELECT json_extract(r.attributes, '$."gen_ai.system"') FROM records r WHERE r.trace_id = records.trace_id AND r.kind = 'llm' LIMIT 1) AS provider
      FROM records WHERE kind = 'agent' GROUP BY trace_id) a JOIN traces t ON t.trace_id = a.trace_id GROUP BY a.agent, a.provider"""
MODELS_SQL = """SELECT model, coalesce(json_extract(attributes, '$."gen_ai.system"'), 'unknown') AS provider, count(*) AS calls, sum(is_exception) AS errors,
  round(avg(duration_ms), 1) AS avg_ms, round(max(duration_ms), 1) AS max_ms, sum(duration_ms) AS dur_ms, sum(tokens_in) AS tokens_in, sum(tokens_out) AS tokens_out, sum(cost) AS cost
FROM records WHERE model IS NOT NULL AND kind = 'llm' GROUP BY model, provider"""
_SORTS = {"runs": "runs", "cost": "cost", "recent": "last_ns", "name": "agent"}


def _win(w: str) -> str:
    return w if w in sqlquery.WINDOWS else "24h"


def _rows(store: Store, scope: Scope, sql: str, window: str) -> list[dict]:
    r = sqlquery.run(store, scope.project_id, sql, window, 1000, internal=True)
    return [dict(zip(r["columns"], row)) for row in r["rows"]]


@router.get("/dashboards", response_class=HTMLResponse)
def dashboards_page(request: Request, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    return templates.TemplateResponse(request, "dashboards.html", {"theme": _theme(theme), "items": dashboards.list_all(store, scope.project_id)})


@router.get("/dashboards/{dash_id}", response_class=HTMLResponse)
def dashboard_view(request: Request, dash_id: int, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    d = dashboards.get(store, scope.project_id, dash_id)
    if d is None:
        raise HTTPException(404, "dashboard not found")
    return templates.TemplateResponse(request, "dashboard_view.html", {
        "theme": _theme(theme), "d": d, "kinds": dashboards.KINDS, "windows": dashboards.WINDOWS, "window_labels": WINDOW_LABELS,
        "can_admin": role_at_least(scope.role, "admin")})


@router.get("/agents", response_class=HTMLResponse)
def agents_page(request: Request, theme: str = "", window: str = "24h", sort: str = "runs", q: str = "", group: str = "none",
                dir: str = "desc", view: str = "grid", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    window, sort = _win(window), sort if sort in _SORTS else "runs"
    rows = _rows(store, scope, AGENTS_SQL, window)
    needle = q.strip().lower()[:100]
    rows = [r for r in rows if not needle or needle in str(r["agent"]).lower()]
    rows.sort(key=lambda r: (str(r["agent"]).lower() if sort == "name" else -(r[_SORTS[sort]] or 0)))
    if dir == "asc":
        rows.reverse()
    for r in rows:
        r["sql_link"] = "/sql?q=" + quote("SELECT start_timestamp, span_name, duration_ms, trace_id\nFROM records\nWHERE kind = 'agent' AND span_name LIKE '%" + str(r["agent"]).replace("'", "''").replace("%", "") + "%'\nORDER BY start_ns DESC")
    groups: dict[str, list] = {}
    for r in rows:
        groups.setdefault((r["provider"] or "unknown") if group == "provider" else "", []).append(r)
    return templates.TemplateResponse(request, "agents.html", {
        "theme": _theme(theme), "groups": groups, "n": len(rows), "window": window, "sort": sort, "q": q, "group": group, "window_labels": WINDOW_LABELS,
        "dir": "asc" if dir == "asc" else "desc", "view": "list" if view == "list" else "grid"})


def _agent_runs_sql(name: str) -> str:
    lit = name.replace("'", "''")
    return f"""SELECT t.trace_id AS trace_id, t.start_ns AS start_ns, t.duration_ms AS duration_ms, t.cost AS cost, t.tokens_in AS tokens_in,
  t.tokens_out AS tokens_out, t.error_count AS errors
FROM (SELECT trace_id FROM records WHERE kind = 'agent' AND coalesce(json_extract(attributes, '$."gen_ai.agent.name"'), replace(span_name, 'invoke_agent ', '')) = '{lit}' GROUP BY trace_id) a
JOIN traces t ON t.trace_id = a.trace_id ORDER BY t.start_ns DESC"""


@router.get("/agents/{name:path}", response_class=HTMLResponse)
def agent_page(request: Request, name: str, theme: str = "", window: str = "24h", tab: str = "runs", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    window = _win(window)
    runs = _rows(store, scope, _agent_runs_sql(name), window)
    if not runs:
        raise HTTPException(404, "agent not found in this time range")
    n = len(runs)
    days: dict[str, dict] = {}
    for r in runs:
        d = days.setdefault(time.strftime("%Y-%m-%d", time.gmtime((r["start_ns"] or 0) / 1e9)), {"day": "", "runs": 0, "cost": 0.0})
        d["runs"] += 1
        d["cost"] += r["cost"] or 0
    series = [{"day": k, "runs": v["runs"], "cost": v["cost"]} for k, v in sorted(days.items())]
    stats = {"runs": n, "failed": sum(1 for r in runs if r["errors"]), "cost": sum(r["cost"] or 0 for r in runs),
             "tokens": sum((r["tokens_in"] or 0) + (r["tokens_out"] or 0) for r in runs), "avg_ms": sum(r["duration_ms"] or 0 for r in runs) / n,
             "max_runs": max(d["runs"] for d in series)}
    return templates.TemplateResponse(request, "agent.html", {
        "theme": _theme(theme), "agent": name, "runs": runs[:200], "series": series, "stats": stats, "window": window, "window_labels": WINDOW_LABELS,
        "tab": "metrics" if tab == "metrics" else "runs"})


SERVICES_SQL = """SELECT service_name AS service, count(*) AS spans, count(DISTINCT trace_id) AS traces, sum(is_exception) AS errors,
  round(avg(duration_ms), 1) AS avg_ms, round(max(duration_ms), 1) AS max_ms, max(start_ns) AS last_ns, sum(cost) AS cost
FROM records GROUP BY service_name"""
ERRORS_SQL = """SELECT coalesce(json_extract(attributes, '$."exception.type"'), json_extract(attributes, '$."error.type"'), 'Error') AS etype,
  substr(coalesce(json_extract(attributes, '$."exception.message"'), json_extract(attributes, '$."error.message"'), span_name), 1, 200) AS message,
  service_name AS service, count(*) AS n, count(DISTINCT trace_id) AS traces, min(start_ns) AS first_ns, max(start_ns) AS last_ns,
  (SELECT r2.trace_id FROM records r2 WHERE r2.is_exception = 1 AND r2.service_name = records.service_name ORDER BY r2.start_ns DESC LIMIT 1) AS trace_id
FROM records WHERE is_exception = 1 GROUP BY etype, message, service_name ORDER BY last_ns DESC"""


@router.get("/services", response_class=HTMLResponse)
def services_page(request: Request, theme: str = "", window: str = "24h", q: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    window = _win(window)
    needle = q.strip().lower()[:100]
    rows = [r for r in _rows(store, scope, SERVICES_SQL, window) if not needle or needle in str(r["service"]).lower()]
    rows.sort(key=lambda r: -(r["spans"] or 0))
    return templates.TemplateResponse(request, "services.html", {"theme": _theme(theme), "rows": rows, "window": window, "q": q, "window_labels": WINDOW_LABELS, "secs": _secs})


@router.get("/errors", response_class=HTMLResponse)
def errors_page(request: Request, theme: str = "", window: str = "24h", q: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    window = _win(window)
    needle = q.strip().lower()[:100]
    rows = [r for r in _rows(store, scope, ERRORS_SQL, window) if not needle or needle in f"{r['etype']} {r['message']} {r['service']}".lower()]
    return templates.TemplateResponse(request, "errors.html", {"theme": _theme(theme), "rows": rows, "window": window, "q": q, "window_labels": WINDOW_LABELS})


def _short(n) -> str:
    """384200 -> '384.2k' (Logfire's compact token counts)."""
    n = n or 0
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.1f}k" if n >= 1e4 else str(int(n))


def _secs(ms) -> str:
    return "-" if ms is None else f"{ms / 1000:.1f}s" if ms >= 1000 else f"{ms:.0f}ms"


def _speed(tokens_out, dur_ms) -> str:
    return f"{(tokens_out or 0) / (dur_ms / 1000):.0f} tok/s" if dur_ms else "0 tok/s"


@router.get("/llms", response_class=HTMLResponse)
def llms_page(request: Request, theme: str = "", window: str = "24h", tab: str = "providers", q: str = "", view: str = "table",
              store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    window = _win(window)
    needle = q.strip().lower()[:100]
    models = [m for m in _rows(store, scope, MODELS_SQL, window) if not needle or needle in f"{m['model']} {m['provider']}".lower()]
    models.sort(key=lambda r: -(r["calls"] or 0))
    providers: dict[str, dict] = {}
    for m in models:
        p = providers.setdefault(m["provider"], {"provider": m["provider"], "models": 0, "calls": 0, "errors": 0, "tokens_in": 0, "tokens_out": 0, "cost": 0.0, "ms": 0.0, "dur_ms": 0.0, "max_ms": 0.0})
        p["models"] += 1
        p["calls"] += m["calls"] or 0
        p["errors"] += m["errors"] or 0
        p["tokens_in"] += m["tokens_in"] or 0
        p["tokens_out"] += m["tokens_out"] or 0
        p["cost"] += m["cost"] or 0
        p["ms"] += (m["avg_ms"] or 0) * (m["calls"] or 0)
        p["dur_ms"] += m["dur_ms"] or 0
        p["max_ms"] = max(p["max_ms"], m["max_ms"] or 0)
    for p in providers.values():
        p["avg_ms"] = round(p["ms"] / p["calls"], 1) if p["calls"] else None
    for r in [*providers.values(), *models]:  # display strings, so the template stays plain
        r["err_pct"] = f"{100 * (r['errors'] or 0) / r['calls']:.1f}%" if r["calls"] else "0.0%"
        r["avg_s"], r["max_s"] = _secs(r["avg_ms"]), _secs(r["max_ms"])
        r["speed"] = _speed(r["tokens_out"], r["dur_ms"])
        r["in_k"], r["out_k"] = _short(r["tokens_in"]), _short(r["tokens_out"])
    return templates.TemplateResponse(request, "llms.html", {
        "theme": _theme(theme), "models": models, "providers": sorted(providers.values(), key=lambda p: -p["calls"]), "tab": "models" if tab == "models" else "providers",
        "window": window, "window_labels": WINDOW_LABELS, "q": q, "view": "grid" if view == "grid" else "table"})


@router.get("/playground", response_class=HTMLResponse)
def playground_page(request: Request, theme: str = "", scope: Scope = Depends(ui_scope), gw=Depends(get_gateway)):
    try:
        models = gw.model_names(scope.project_id)
        prov = gw.model_providers(scope.project_id)
    except GatewayError:
        models, prov = [], {}
    return templates.TemplateResponse(request, "playground.html", {"theme": _theme(theme), "models": models, "prov": prov, "providers": sorted(set(prov.values())), "can_send": role_at_least(scope.role, "member")})


def _ingest_url(request: Request) -> str:
    h = request.url.hostname or "127.0.0.1"
    return f"{request.url.scheme}://{h}:{4318}"


def _receiving(store: Store, project_id: int) -> set[str]:
    with store.catalog() as c:
        names = [r[0] for r in c.execute("SELECT DISTINCT name FROM metric_points WHERE project_id = ?", (project_id,))]
    return {i["key"] for i in CATALOG if any(n.startswith(i["prefix"]) for n in names)}


@router.get("/integrations", response_class=HTMLResponse)
def integrations_page(request: Request, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    live = _receiving(store, scope.project_id)
    groups: dict[str, list] = {}
    for i in CATALOG:
        groups.setdefault(i["group"], []).append({**i, "live": i["key"] in live})
    return templates.TemplateResponse(request, "integrations.html", {"theme": _theme(theme), "groups": groups, "tags": TAGS})


@router.get("/integrations/{key}/setup", response_class=HTMLResponse)
def integration_setup(request: Request, key: str, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    item = BY_KEY.get(key)
    if item is None:
        raise HTTPException(404, "unknown integration")
    return templates.TemplateResponse(request, "integration_setup.html", {
        "theme": _theme(theme), "i": item, "live": key in _receiving(store, scope.project_id), "config": collector_config(item, _ingest_url(request)), "endpoint": _ingest_url(request)})


def _spark(vals: list[float], w: int = 140, h: int = 28) -> str:
    """Points for an inline SVG polyline."""
    if len(vals) < 2:
        return ""
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    return " ".join(f"{i * w / (len(vals) - 1):.1f},{h - 2 - (v - lo) / span * (h - 4):.1f}" for i, v in enumerate(vals))


@router.get("/metrics", response_class=HTMLResponse)
def metrics_page(request: Request, theme: str = "", window: str = "24h", q: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    window = _win(window)
    secs_ = WINDOW_SECS.get(window) or metrics.RETENTION_DAYS * 86400
    since = int((time.time() - secs_) * 1e9)
    needle = q.strip().lower()[:100]
    rows = [r for r in metrics.summary(store, scope.project_id, since) if not needle or needle in r["name"].lower()]
    cache: dict[str, str] = {}
    for r in rows:
        if r["name"] not in cache:
            cache[r["name"]] = _spark(metrics.series(store, scope.project_id, r["name"], since))
        r["spark"] = cache[r["name"]]
    return templates.TemplateResponse(request, "metrics.html", {"theme": _theme(theme), "rows": rows, "window": window, "q": q, "window_labels": WINDOW_LABELS})
