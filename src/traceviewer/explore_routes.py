"""SQL Workbench: the page (``/sql``) and its JSON API (``POST /api/query``). Reads only: a session or the project's read token is
enough, exactly like the trace API; the query itself is confined by ``sqlquery`` to one project's data."""

from __future__ import annotations

import re
import time
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse
from markupsafe import Markup, escape

from . import timefmt

from . import agents_detail, alerts as alerts_mod, dashboards, issues as issues_mod, dockerwatch, logs as logs_mod, metrics, rollup, sqlai, sqlquery
from .integrations_catalog import BY_KEY, CATALOG, TAGS, alert_rules, collector_config, dashboards as int_dashboards
from .gateway import GatewayError
from .gateway_routes import get_gateway
from .api import get_store, json_body
from .auth import Scope, need, read_form, resolve_scope, ui_scope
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


@router.post("/api/sql/ai")
async def api_sql_ai(request: Request, scope: Scope = Depends(resolve_scope), gw=Depends(get_gateway)) -> dict:
    """``{"question": "..."}`` -> ``{"sql": "SELECT ...", "model": "..."}``. Members and above: it spends model tokens."""
    need(scope, "member")
    b = await json_body(request)
    try:
        return await run_in_threadpool(sqlai.generate, gw, scope.project_id, b.get("question"))
    except sqlai.SqlAiError as e:
        raise HTTPException(e.status, str(e)) from None


@router.post("/api/live/command")
async def api_live_command(request: Request, scope: Scope = Depends(resolve_scope), store: Store = Depends(get_store), gw=Depends(get_gateway)) -> dict:
    """``{"command": "..."}`` -> ``{"sql": "<condition>", "model": "..."}`` for the Live view's agent command box. The condition is
    test-run (read-only sandbox) before it is returned, so a broken answer is reported here, not as an empty Live view."""
    need(scope, "member")
    b = await json_body(request)
    try:
        r = await run_in_threadpool(sqlai.condition, gw, scope.project_id, b.get("command"))
        await run_in_threadpool(sqlquery.run, store, scope.project_id, f"SELECT count(*) FROM records WHERE ({r['sql']})", "1h", 1)
    except sqlai.SqlAiError as e:
        raise HTTPException(e.status, str(e)) from None
    except sqlquery.QueryError as e:
        raise HTTPException(422, f"the model wrote a filter that does not run: {e}") from None
    return r


@router.get("/api/query/schema")
def api_schema(scope: Scope = Depends(resolve_scope)) -> dict:
    return {"records": sqlquery.RECORDS_COLUMNS, "traces": sqlquery.TRACES_COLUMNS, "windows": list(sqlquery.WINDOWS), "limit_max": sqlquery.MAX_ROWS}


@router.get("/sql", response_class=HTMLResponse)
def sql_page(request: Request, theme: str = "", q: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    from . import coldstore
    from . import coldquery
    cold = sorted(coldstore.cold_days(store, scope.project_id)) if coldstore.has_cold(store, scope.project_id) and not coldquery.ready() else []
    return templates.TemplateResponse(request, "sql.html", {"cold_until": cold[-1] if cold else None,
        "theme": _theme(theme), "records": sqlquery.RECORDS_COLUMNS, "traces": sqlquery.TRACES_COLUMNS, "examples": sqlquery.EXAMPLES,
        "windows": list(sqlquery.WINDOWS), "q": q[:4000] or sqlquery.EXAMPLES[0][1], "max_rows": sqlquery.MAX_ROWS})


# -- Agents and LLMs overviews: fixed queries over the same sandbox ---------------------------------------------------
WINDOW_SECS = {"1h": 3600, "6h": 6 * 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "90d": 90 * 86400}
WINDOW_LABELS = {"1h": "Last hour", "6h": "Last 6 hours", "24h": "Last day", "7d": "Last 7 days", "30d": "Last 30 days", "90d": "Last 90 days", "all": "All time"}
# Windows at least a day long read the hourly rollups instead of scanning span rows; the short windows (and
# Live) stay on the exact raw path.
ROLLUP_WINDOWS = {"24h", "7d", "30d", "90d", "all"}
AGENTS_SQL = """SELECT a.agent AS agent, count(*) AS runs, sum(t.error_count > 0) AS failed, sum(t.cost) AS cost, sum(t.tokens_in) AS tokens_in,
  sum(t.tokens_out) AS tokens_out, round(avg(t.duration_ms), 1) AS avg_ms, max(t.start_ns) AS last_ns, l.provider AS provider, max(l.model) AS model
FROM (SELECT trace_id, coalesce(json_extract(attributes, '$."gen_ai.agent.name"'), replace(span_name, 'invoke_agent ', '')) AS agent
      FROM records WHERE kind = 'agent' GROUP BY trace_id) a JOIN traces t ON t.trace_id = a.trace_id
LEFT JOIN (SELECT trace_id, coalesce(max(json_extract(attributes, '$."gen_ai.provider.name"')), max(json_extract(attributes, '$."gen_ai.system"')),
             max(json_extract(attributes, '$."llm.provider"')), max(json_extract(attributes, '$."llm.system"'))) AS provider, max(model) AS model
           FROM records WHERE kind = 'llm' GROUP BY trace_id) l
  ON l.trace_id = a.trace_id
GROUP BY a.agent, l.provider"""
AGENT_USAGE_SQL = """SELECT coalesce(json_extract(attributes, '$."gen_ai.agent.name"'), replace(span_name, 'invoke_agent ', '')) AS agent,
  cast(start_ns / {bsec}000000000 AS INTEGER) AS b, count(*) AS n FROM records WHERE kind = 'agent' GROUP BY agent, b ORDER BY b"""
# the provider as each convention names it: OTel GenAI (new, then old name), then OpenInference (instrument_openai() and friends)
MODELS_SQL = """SELECT model, coalesce(json_extract(attributes, '$."gen_ai.provider.name"'), json_extract(attributes, '$."gen_ai.system"'),
  json_extract(attributes, '$."llm.provider"'), json_extract(attributes, '$."llm.system"'), 'unknown') AS provider, count(*) AS calls, sum(is_exception) AS errors,
  round(avg(duration_ms), 1) AS avg_ms, round(max(duration_ms), 1) AS max_ms, sum(duration_ms) AS dur_ms, sum(tokens_in) AS tokens_in, sum(tokens_out) AS tokens_out, sum(cost) AS cost
FROM records WHERE model IS NOT NULL AND kind = 'llm' GROUP BY model, provider"""
_SORTS = {"runs": "runs", "cost": "cost", "recent": "last_ns", "name": "agent"}


def _use_rollup(window: str) -> bool:
    """Hourly rollups have no environment column, so a picked environment reads the spans (exact, slower on huge projects)."""
    return window in ROLLUP_WINDOWS and not sqlquery.ENV.get()


def _win(w: str) -> str:
    return w if w in sqlquery.WINDOWS else "24h"


def _rollup_window(window: str) -> tuple[int, int]:
    """(lo_s, hi_s) in seconds for a rollup-backed summary read; "all" reaches back to the beginning. The
    rollup tables bucket by hour, so these windows are approximate at the edges (the raw path is exact)."""
    hi_s = int(time.time())
    secs = WINDOW_SECS.get(window)
    return (hi_s - secs, hi_s) if secs else (0, hi_s)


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
def agents_page(request: Request, theme: str = "", window: str = "7d", sort: str = "runs", q: str = "", group: str = "provider",
                dir: str = "desc", view: str = "grid", color: str = "tokens", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    window, sort = _win(window), sort if sort in _SORTS else "runs"
    bsec = BUCKET_SECS.get(window, 3600 if window == "24h" else 86400)
    if _use_rollup(window):  # a day or more: read the hourly agent rollup instead of scanning spans
        lo_s, hi_s = _rollup_window(window)
        rows, usage = store.summary_agents(scope.project_id, lo_s, hi_s, bsec)
    else:
        rows = _rows(store, scope, AGENTS_SQL, window)
        usage: dict[str, list[int]] = {}
        for x in _rows(store, scope, AGENT_USAGE_SQL.format(bsec=bsec), window):
            usage.setdefault(x["agent"], []).append(x["n"])
    needle = q.strip().lower()[:100]
    rows = [r for r in rows if not needle or needle in str(r["agent"]).lower()]
    rows.sort(key=lambda r: (str(r["agent"]).lower() if sort == "name" else -(r[_SORTS[sort]] or 0)))
    if dir == "asc":
        rows.reverse()
    for r in rows:
        r["usage"] = _spark(usage.get(r["agent"], []))
        r["initials"] = "".join(w[0] for w in re.split(r"[\s_\-.]+", str(r["agent"]).strip())[:2] if w).upper() or "A"
        r["ago"] = _ago(r["last_ns"])
        r["sql_link"] = "/sql?q=" + quote("SELECT start_timestamp, span_name, duration_ms, trace_id\nFROM records\nWHERE kind = 'agent' AND span_name LIKE '%" + str(r["agent"]).replace("'", "''").replace("%", "") + "%'\nORDER BY start_ns DESC")
    icons = agents_detail.icons(store, scope.project_id)
    color = color if color in HONEY_METRICS else "tokens"
    vals = [_honey_value(r, color) for r in rows]
    lo, hi = (min(vals), max(vals)) if vals else (0, 0)
    for r, v in zip(rows, vals):
        r["icon"] = icons.get(r["agent"]) or agents_detail.default_icon(str(r["agent"]))
        t = (v - lo) / (hi - lo) if hi > lo else 0.0
        r["honey"] = {"value": _short(v) if color != "cost" else f"${v:.2f}", "hue": round(120 * (1 - t)), "light": round(84 - 44 * t), "dark": t > 0.55}
    groups: dict[str, list] = {}
    for r in rows:
        groups.setdefault(PROVIDER_NAMES.get((r["provider"] or "unknown").lower(), (r["provider"] or "unknown").capitalize()) if group == "provider" else "", []).append(r)
    return templates.TemplateResponse(request, "agents.html", {
        "theme": _theme(theme), "groups": groups, "n": len(rows), "window": window, "sort": sort, "q": q, "group": "provider" if group == "provider" else "none",
        "window_labels": WINDOW_LABELS, "dir": "asc" if dir == "asc" else "desc", "view": view if view in ("list", "honeycomb") else "grid", "secs": _secs,
        "color": color, "honey_metrics": HONEY_METRICS})


PROVIDER_NAMES = {"openai": "OpenAI", "anthropic": "Anthropic", "google": "Google", "gcp.gemini": "Google", "aws.bedrock": "AWS Bedrock", "azure.ai.openai": "Azure OpenAI",
                  "mistral_ai": "Mistral", "groq": "Groq", "cohere": "Cohere", "deepseek": "DeepSeek", "ollama": "Ollama", "unknown": "Unknown"}
HONEY_METRICS = {"tokens": "Tokens", "runs": "Runs", "cost": "Cost", "failed": "Errors"}


def _honey_value(r: dict, metric: str) -> float:
    if metric == "tokens":
        return float((r.get("tokens_in") or 0) + (r.get("tokens_out") or 0))
    return float(r.get(metric) or 0)


def _agent_runs_sql(name: str) -> str:
    lit = name.replace("'", "''")
    return f"""SELECT t.trace_id AS trace_id, t.start_ns AS start_ns, t.duration_ms AS duration_ms, t.cost AS cost, t.tokens_in AS tokens_in,
  t.tokens_out AS tokens_out, t.error_count AS errors
FROM (SELECT trace_id FROM records WHERE kind = 'agent' AND coalesce(json_extract(attributes, '$."gen_ai.agent.name"'), replace(span_name, 'invoke_agent ', '')) = '{lit}' GROUP BY trace_id) a
JOIN traces t ON t.trace_id = a.trace_id ORDER BY t.start_ns DESC"""


@router.post("/agents/{name:path}/icon")
async def agent_icon(request: Request, name: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    d = await read_form(request)
    try:
        agents_detail.set_icon(store, scope.project_id, name, d.get("icon", ""), d.get("hue", 0))
    except agents_detail.AgentError as e:
        raise HTTPException(e.status, str(e)) from None
    back = d.get("back", "")
    return RedirectResponse(back if back.startswith(scope.base + "/agents") else f"{scope.base}/agents{scope.tq}", 303)


@router.post("/agents/{name:path}/optimize")
async def agent_optimize(request: Request, name: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope), gw=Depends(get_gateway)):
    need(scope, "member")
    await read_form(request)
    try:
        model = sqlai.default_model(gw, scope.project_id)
    except sqlai.SqlAiError as e:
        raise HTTPException(e.status, str(e)) from None

    def complete(m, msgs):
        try:
            return sqlai._complete(gw, scope.project_id, m, msgs, max_tokens=1500)
        except sqlai.SqlAiError as e:
            raise agents_detail.AgentError(str(e), e.status) from None
    try:
        await run_in_threadpool(agents_detail.optimize, store, scope.project_id, name, complete, model, scope.user["email"] if scope.user else "local")
    except agents_detail.AgentError as e:
        raise HTTPException(e.status, str(e)) from None
    return RedirectResponse(f"{scope.base}/agents/{quote(name)}{scope.tq}{'&' if scope.tq else '?'}tab=optimize", 303)


@router.get("/agents/{name:path}", response_class=HTMLResponse)
def agent_page(request: Request, name: str, theme: str = "", window: str = "7d", tab: str = "metrics", q: str = "", page: int = 0,
               store: Store = Depends(get_store), scope: Scope = Depends(ui_scope), gw=Depends(get_gateway)):
    window = _win(window)
    tab = tab if tab in ("metrics", "runs", "info", "optimize") else "metrics"
    runs = agents_detail.runs(store, scope.project_id, name, window)
    widened = False
    if not runs and window != "all":  # the agent exists but not in this window (a link from a longer one): look at all time
        runs, widened, window = agents_detail.runs(store, scope.project_id, name, "all"), True, "all"
    if not runs:
        raise HTTPException(404, "agent not found")
    n = len(runs)
    stats = {"runs": n, "failed": sum(1 for r in runs if r["errors"]), "cost": sum(r["cost"] or 0 for r in runs),
             "tokens": sum((r["tokens_in"] or 0) + (r["tokens_out"] or 0) for r in runs), "avg_ms": sum(r["duration_ms"] or 0 for r in runs) / n,
             "unpriced": sum(1 for r in runs if r["cost"] is None), "last_ns": runs[0]["start_ns"], "model": next((r["model"] for r in runs if r["model"]), None)}
    ctx = {"theme": _theme(theme), "agent": name, "tab": tab, "window": window, "window_labels": WINDOW_LABELS, "widened": widened, "stats": stats,
           "icon": agents_detail.icon_for(store, scope.project_id, name), "palette": agents_detail.PALETTE, "ago": _ago(stats["last_ns"]), "q": q,
           "live_sql": agents_detail.name_match(name)}
    if tab == "metrics":
        bsec = BUCKET_SECS.get(window, 86400)
        s = agents_detail.series(runs, bsec)
        ctx["charts"] = {k: _chart(v, "latency" if k in ("cost", "cost_per_run", "latency") else "requests" if k == "runs" else "errors", span_s=WINDOW_SECS.get(window))
                         for k, v in s.items()}
    elif tab == "runs":
        shown = runs
        if q.strip():
            needle = q.strip().lower()
            shown = [r for r in runs[:300] if needle in " ".join(agents_detail.run_summary(store, scope.project_id, r).values()).lower()]
        page = max(page, 0)
        chunk = shown[page * agents_detail.MAX_RUNS_SHOWN:(page + 1) * agents_detail.MAX_RUNS_SHOWN]
        for r in chunk:
            r.update(agents_detail.run_summary(store, scope.project_id, r))
            r["ago"] = _ago(r["start_ns"])
        annotated = {x["trace_id"] for x in store.recent_scores(scope.project_id, "annotation", 1000)}
        ctx.update(page_runs=chunk, total_runs=len(shown), page=page, pages=(len(shown) + agents_detail.MAX_RUNS_SHOWN - 1) // agents_detail.MAX_RUNS_SHOWN,
                   annotated=annotated, n_annotated=sum(1 for r in runs if r["trace_id"] in annotated))
    elif tab == "info":
        ctx["info"] = agents_detail.info(store, scope.project_id, name, window, runs[0])
    else:
        ctx["opts"] = agents_detail.optimizations(store, scope.project_id, name)
        try:  # say up front when there is no model, instead of a button that can only fail
            sqlai.default_model(gw, scope.project_id)
            ctx["no_model"] = ""
        except sqlai.SqlAiError as e:
            ctx["no_model"] = str(e)
    return templates.TemplateResponse(request, "agent.html", ctx)


ERRORS_SQL = """SELECT coalesce(json_extract(attributes, '$."exception.type"'), json_extract(attributes, '$."error.type"'), 'Error') AS etype,
  substr(coalesce(json_extract(attributes, '$."exception.message"'), json_extract(attributes, '$."error.message"'), span_name), 1, 200) AS message,
  service_name AS service, count(*) AS n, count(DISTINCT trace_id) AS traces, min(start_ns) AS first_ns, max(start_ns) AS last_ns,
  substr(max(start_ns || trace_id), 20) AS trace_id  -- the group's latest trace: start_ns has 19 digits from 2001 to 2286, so text order is time order
FROM records WHERE is_exception = 1 GROUP BY 1, 2, 3 ORDER BY last_ns DESC"""  # by position: records has its own message column


ROOTS = "FROM records WHERE (parent_span_id IS NULL OR parent_span_id = '')"
SERVICES_AGG = f"""SELECT service_name AS service, count(*) AS requests, sum(CASE WHEN trace_id IN (SELECT trace_id FROM records WHERE is_exception = 1) THEN 1 ELSE 0 END) AS errors,
  round(avg(duration_ms), 1) AS avg_ms, max(start_ns) AS last_ns {ROOTS} GROUP BY service_name"""
SERVICES_SAMPLE = f"SELECT service_name AS service, duration_ms AS d {ROOTS} ORDER BY start_ns DESC"
EXACT_PCT_MAX = 1000  # up to this many requests (the internal query row cap) Services shows exact p95/p99, not histogram edges
BUCKET_SECS = {"1h": 300, "6h": 900, "24h": 3600}


def _ago(ns) -> str:
    if not ns:
        return "-"
    s = max(int(time.time() - ns / 1e9), 0)
    return "just now" if s < 60 else f"{s // 60}m ago" if s < 3600 else f"{s // 3600}h ago" if s < 86400 else f"{s // 86400}d ago"


def _pct(vals: list[float], p: float) -> float | None:
    if not vals:
        return None
    v = sorted(vals)
    return v[min(int(len(v) * p), len(v) - 1)]


PALETTE = ("#3b2bd1", "#e0457b", "#1a9e75", "#d98a00", "#2b8fd9", "#8f4bd9")


def _chart(points: list[tuple[int, float]], kind: str, w: int = 960, h: int = 190, span_s: int | None = None,
           multi: dict[str, list[tuple[int, float]]] | None = None) -> Markup:
    """Inline SVG, as Logfire draws it: a shaded area per series (a line for latency), a legend when there are named
    series, and dates spread across the whole time range. Only numbers and escaped names go in, so it is safe HTML."""
    series = {k: v for k, v in (multi if multi else {"": points}).items() if v}
    if not series:
        return Markup("")
    every = [p for v in series.values() for p in v]
    hi = max(v for _, v in every) or 1.0
    lo_t, hi_t = min(t for t, _ in every), max(t for t, _ in every)
    if span_s:  # the axis covers the selected range, not just the buckets that have data
        hi_t = max(hi_t, int(time.time()))
        lo_t = min(lo_t, hi_t - span_s)
    span = (hi_t - lo_t) or 1
    top = 26 if multi else 14
    labels = [f"{hi * (4 - i) / 4:.3g}" for i in range(5)]
    pl, pb = max(36, 12 + 6 * max(len(t) for t in labels)), 18  # room for the longest axis number (0.000568)
    pw, ph = w - pl - 8, h - pb - top
    x = lambda t: pl + pw * (t - lo_t) / span
    y = lambda v: top + ph - ph * v / hi
    grid = "".join(f'<line x1="{pl}" x2="{w - 8}" y1="{top + ph * i / 4:.1f}" y2="{top + ph * i / 4:.1f}" class="gl"/>'
                   f'<text x="{pl - 6}" y="{top + 3 + ph * i / 4:.1f}" class="gt" text-anchor="end">{labels[i]}</text>' for i in range(5))
    body, legend = [], []
    for i, (name, pts) in enumerate(series.items()):
        col = "var(--danger,#d33)" if kind == "errors" and not multi else PALETTE[i % len(PALETTE)]
        pts = sorted(pts)
        line = " ".join(f"{x(t):.1f},{y(v):.1f}" for t, v in pts)
        if kind != "latency":
            body.append(f'<polygon points="{x(pts[0][0]):.1f},{top + ph} {line} {x(pts[-1][0]):.1f},{top + ph}" fill="{col}" opacity=".14"/>')
        body.append(f'<polyline points="{line}" fill="none" stroke="{col}" stroke-width="1.6"/>')
        if len(pts) <= 2:  # a lone bucket has no line to draw: mark it
            body.extend(f'<circle cx="{x(t):.1f}" cy="{y(v):.1f}" r="3" fill="{col}"/>' for t, v in pts)
        if name:
            legend.append((col, escape(name)))
    leg = ""
    if legend:
        width = sum(18 + 6.2 * len(n) for _, n in legend)
        cx = (w - width) / 2
        for col, n in legend:
            leg += f'<circle cx="{cx + 4:.1f}" cy="9" r="3" fill="{col}"/><text x="{cx + 11:.1f}" y="12" class="gt">{n}</text>'
            cx += 18 + 6.2 * len(n)
    fmt = "%H:%M" if span <= 86400 else "%b %d %H:%M" if span < 3 * 86400 else "%b %d"
    ticks = "".join(f'<text x="{x(lo_t + span * i / 7):.1f}" y="{h - 3}" class="gt" text-anchor="{"start" if i == 0 else "end" if i == 7 else "middle"}">'
                    f'{timefmt.strf(lo_t + span * i / 7, fmt)}</text>' for i in range(8))  # the viewer's time zone, like the row clocks
    return Markup(f'<svg viewBox="0 0 {w} {h}" class="actsvg" role="img" aria-label="{kind} over time">{leg}{grid}{"".join(body)}{ticks}</svg>')


@router.get("/services", response_class=HTMLResponse)
def services_page(request: Request, theme: str = "", window: str = "7d", q: str = "", view: str = "table", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    window = _win(window)
    needle = q.strip().lower()[:100]
    bsec = BUCKET_SECS.get(window, 86400)
    if _use_rollup(window):  # a day or more: read the hourly service rollup instead of scanning spans
        lo_s, hi_s = _rollup_window(window)
        rows, buckets = store.summary_services(scope.project_id, lo_s, hi_s, bsec)
        ghist = [0] * rollup.N_BUCKETS
        for r in rows:
            for i, c in enumerate(r["latency_hist"]):
                ghist[i] += c
        global_p95 = rollup._quantile(ghist, 0.95)  # bucket edge, not the exact percentile of a sample
        approx = True
        if sum(r["requests"] or 0 for r in rows) <= EXACT_PCT_MAX:  # small enough: exact percentiles from the spans themselves
            lat: dict[str, list[float]] = {}
            for r in _rows(store, scope, SERVICES_SAMPLE + f" LIMIT {EXACT_PCT_MAX}", window):
                lat.setdefault(r["service"], []).append(r["d"] or 0)
            for r in rows:
                v = lat.get(r["service"], [])
                if v:
                    r["p95"], r["p99"] = _pct(v, 0.95), _pct(v, 0.99)
            every = [x for v in lat.values() for x in v]
            if every:
                global_p95, approx = _pct(every, 0.95), False
    else:
        approx = False
        rows = _rows(store, scope, SERVICES_AGG, window)
        lat: dict[str, list[float]] = {}
        for r in _rows(store, scope, SERVICES_SAMPLE + " LIMIT 1000", window):
            lat.setdefault(r["service"], []).append(r["d"] or 0)
        buckets = _rows(store, scope, f"SELECT service_name AS service, cast(start_ns / {bsec * 10**9} AS INTEGER) AS b, count(*) AS n, "
                        f"sum(coalesce((SELECT max(c.is_exception) FROM records c WHERE c.trace_id = records.trace_id), 0)) AS errs, avg(duration_ms) AS ms {ROOTS} GROUP BY service_name, b ORDER BY b", window)
        for r in rows:
            v = lat.get(r["service"], [])
            r["p95"], r["p99"] = _pct(v, 0.95), _pct(v, 0.99)
        every = [x for v in lat.values() for x in v]
        global_p95 = _pct(every, 0.95)
    per: dict[str, list[dict]] = {}
    total: dict[int, list[float]] = {}
    for x in buckets:
        per.setdefault(x["service"], []).append(x)
        t = total.setdefault(x["b"], [0, 0, 0.0])
        t[0] += x["n"]; t[1] += x["errs"] or 0; t[2] += (x["ms"] or 0) * x["n"]
    for r in rows:
        r["thr"] = _spark([x["n"] for x in per.get(r["service"], [])])
        r["errs_spark"] = _spark([(x["errs"] or 0) / x["n"] for x in per.get(r["service"], [])])
        r["rate"] = 100 * (r["errors"] or 0) / r["requests"] if r["requests"] else 0
    rows = [r for r in rows if not needle or needle in str(r["service"]).lower()]
    rows.sort(key=lambda r: -(r["requests"] or 0))
    req, errs = sum(r["requests"] for r in rows), sum(r["errors"] or 0 for r in rows)
    stats = {"services": len(rows), "requests": req, "error_rate": 100 * errs / req if req else 0, "errors": errs, "p95": global_p95}
    series = sorted((b * bsec, t) for b, t in total.items())
    span_s = WINDOW_SECS.get(window)
    top6 = [r["service"] for r in rows[:6]]
    by = lambda f: {str(sv or "unknown_service"): [(x["b"] * bsec, f(x)) for x in per.get(sv, [])] for sv in top6}
    charts = {"requests": _chart([], "requests", span_s=span_s, multi=by(lambda x: x["n"])),
              "errors": _chart([], "errors", span_s=span_s, multi=by(lambda x: x["errs"] or 0)),
              "latency": _chart([(t, v[2] / v[0]) for t, v in series if v[0]], "latency", span_s=span_s)}
    meta = {r["service"]: r for r in _rows(store, scope, "SELECT service_name AS service, max(json_extract(resource, '$.\"telemetry.sdk.language\"')) AS lang, "
                                            "max(json_extract(resource, '$.\"service.version\"')) AS ver " + ROOTS + " GROUP BY service_name", window)}
    for r in rows:
        m = meta.get(r["service"]) or {}
        r["lang"], r["ver"] = m.get("lang"), m.get("ver")
    return templates.TemplateResponse(request, "services.html", {"theme": _theme(theme), "rows": rows, "window": window, "q": q, "window_labels": WINDOW_LABELS, "secs": _secs, "stats": stats, "charts": charts, "rollup": approx, "window_secs": span_s, "view": "cards" if view == "cards" else "table"})


@router.get("/issues", response_class=HTMLResponse, include_in_schema=False)
@router.get("/errors", response_class=HTMLResponse)
def errors_page(request: Request, theme: str = "", window: str = "24h", q: str = "", view: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    window = _win(window)
    needle = q.strip().lower()[:100]
    enabled = bool(issues_mod.settings(store, scope.project_id)["enabled_at"])
    view = view if view in (*issues_mod.STATES, "all") else ("open" if enabled else "all")
    common = {"theme": _theme(theme), "window": window, "q": q, "window_labels": WINDOW_LABELS, "enabled": enabled, "view": view,
              "can_admin": role_at_least(scope.role, "admin"), "counts": issues_mod.counts(store, scope.project_id) if enabled else {}}
    if enabled and view != "all":
        return templates.TemplateResponse(request, "errors.html", {**common, "issues": issues_mod.list_issues(store, scope.project_id, view, q.strip()[:100]), "rows": []})
    if _use_rollup(window):  # a day or more: read the hourly error rollup instead of scanning spans
        lo_s, hi_s = _rollup_window(window)
        rows = store.summary_errors(scope.project_id, lo_s, hi_s)
    else:
        rows = _rows(store, scope, ERRORS_SQL, window)
    rows = [r for r in rows if not needle or needle in f"{r['etype']} {r['message']} {r['service']}".lower()]
    return templates.TemplateResponse(request, "errors.html", {**common, "rows": rows, "issues": []})


@router.post("/errors/issues/{action}")
async def issues_toggle(request: Request, action: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    await read_form(request)
    if action not in ("enable", "disable"):
        raise HTTPException(404, "unknown action")
    await run_in_threadpool(issues_mod.enable, store, scope.project_id, action == "enable")
    return RedirectResponse(f"{scope.base}/errors{scope.tq}", 303)


@router.post("/errors/issues/{issue_id}/state")
async def issue_state(request: Request, issue_id: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    d = await read_form(request)
    if d.get("state") not in issues_mod.STATES:
        raise HTTPException(422, "state must be open, resolved or ignored")
    if not issues_mod.set_state(store, scope.project_id, issue_id, d["state"], scope.user["email"] if scope.user else "local"):
        raise HTTPException(404, "issue not found")
    back = d.get("back", "")
    return RedirectResponse(back if back.startswith(scope.base + "/errors") else f"{scope.base}/errors{scope.tq}", 303)


@router.get("/errors/issues/{issue_id}", response_class=HTMLResponse)
def issue_page(request: Request, issue_id: int, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    it = issues_mod.get(store, scope.project_id, issue_id)
    if it is None:
        raise HTTPException(404, "issue not found")
    days = sorted(it["daily"].items())
    top = max((n for _, n in days), default=1)
    return templates.TemplateResponse(request, "issue.html", {"theme": _theme(theme), "it": it, "days": days, "top": top})


def _short(n) -> str:
    """384200 -> '384.2k' (Logfire's compact token counts)."""
    n = n or 0
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.1f}k" if n >= 1e3 else str(int(n))


def _secs(ms) -> str:
    return "-" if ms is None else f"{ms / 1000:.1f}s" if ms >= 1000 else f"{ms:.0f}ms"


def _speed(tokens_out, dur_ms) -> str:
    return f"{(tokens_out or 0) / (dur_ms / 1000):.0f} tok/s" if dur_ms else "0 tok/s"


@router.get("/llms", response_class=HTMLResponse)
def llms_page(request: Request, theme: str = "", window: str = "24h", tab: str = "providers", q: str = "", view: str = "table",
              store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    window = _win(window)
    needle = q.strip().lower()[:100]
    if _use_rollup(window):  # a day or more: read the hourly model rollup instead of scanning spans
        lo_s, hi_s = _rollup_window(window)
        models = store.summary_models(scope.project_id, lo_s, hi_s)
    else:
        models = _rows(store, scope, MODELS_SQL, window)
    models = [m for m in models if not needle or needle in f"{m['model']} {m['provider']}".lower()]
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
        e = 100 * (r["errors"] or 0) / r["calls"] if r["calls"] else 0
        r["err_pct"] = "0%" if not e else f"{e:.1f}%" if e < 10 else f"{e:.0f}%"  # Logfire's 6.4% / 16% / 0%
        r["avg_s"], r["max_s"] = _secs(r["avg_ms"]), _secs(r["max_ms"])
        r["speed"] = _speed(r["tokens_out"], r["dur_ms"])
        r["in_k"], r["out_k"] = _short(r["tokens_in"]), _short(r["tokens_out"])
        r["label"] = PROVIDER_NAMES.get(str(r["provider"]).lower(), str(r["provider"]).capitalize())  # OpenAI, not Openai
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
    """Where apps send OTLP: this host, on the configured ingest port (OTLP_LISTEN_ADDR, 4318 by default)."""
    addr = getattr(getattr(request.app.state, "config", None), "otlp_listen_addr", "") or ":4318"
    port = addr.rsplit(":", 1)[-1] if ":" in addr else "4318"
    return f"{request.url.scheme}://{request.url.hostname or '127.0.0.1'}:{port}"


def _receiving(store: Store, project_id: int) -> set[str]:
    """Integrations whose data is arriving: metric names with the item's prefix, or (SDK integrations) spans from its scope."""
    with store.catalog() as c:
        names = [r[0] for r in c.execute("SELECT DISTINCT name FROM metric_points WHERE project_id = ?", (project_id,))]
    scopes: set[str] = set()
    if any(i.get("scope") for i in CATALOG):
        try:
            r = sqlquery.run(store, project_id, "SELECT DISTINCT scope_name FROM records", "24h", 200, internal=True)
            scopes = {x[0] for x in r["rows"]}
        except sqlquery.QueryError:
            pass
    return {i["key"] for i in CATALOG if (i["scope"] in scopes if i.get("scope") else any(n.startswith(i["prefix"]) for n in names))}


def _installed(store: Store, project_id: int) -> set[str]:
    have = {d["name"] for d in dashboards.list_all(store, project_id)}
    return {i["key"] for i in CATALOG if int_dashboards(i)[0][0] in have}


def _install(store: Store, project_id: int, item: dict) -> dict:
    """The item's dashboards and alert rules; running it again reuses what exists (matched by name). Returns the first dashboard."""
    made = []
    for name, _desc, panels in int_dashboards(item):
        try:
            made.append(dashboards.create(store, project_id, name, panels))
        except dashboards.DashboardError:  # already installed: open the one we made
            made.append(next(x for x in dashboards.list_all(store, project_id) if x["name"] == name))
    have = {r["name"] for r in alerts_mod.list_rules(store, project_id)}
    for rule in alert_rules(item):
        if rule["name"] not in have:
            r = alerts_mod.create_rule(store, project_id, {**rule, "interval_min": 5})
            if rule.get("off"):
                alerts_mod.set_rule_enabled(store, project_id, r["id"], False)
    return made[0]


@router.get("/integrations", response_class=HTMLResponse)
def integrations_page(request: Request, theme: str = "", detected: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    live, installed = _receiving(store, scope.project_id), _installed(store, scope.project_id)
    groups: dict[str, list] = {}
    for i in CATALOG:
        groups.setdefault(i["group"], []).append({**i, "live": i["key"] in live, "installed": i["key"] in installed, "n_alerts": len(alert_rules(i)), "n_dash": len(int_dashboards(i))})
    return templates.TemplateResponse(request, "integrations.html", {"theme": _theme(theme), "groups": groups, "tags": TAGS,
                                                                     "detected": [BY_KEY[k]["name"] for k in detected.split(",") if k in BY_KEY], "detect_ran": bool(detected)})


@router.post("/integrations/detect")
async def integrations_detect(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    """Detect and Install: every integration whose data is already arriving gets its dashboard and alerts."""
    need(scope, "member")
    await read_form(request)
    found = sorted(_receiving(store, scope.project_id) - _installed(store, scope.project_id))
    for k in found:
        _install(store, scope.project_id, BY_KEY[k])
    return RedirectResponse(f"{scope.base}/integrations{scope.tq}{'&' if scope.tq else '?'}detected={','.join(found) or 'none'}", 303)


@router.post("/integrations/{key}/install")
async def integration_install(request: Request, key: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    await read_form(request)
    item = BY_KEY.get(key)
    if item is None:
        raise HTTPException(404, "unknown integration")
    d = _install(store, scope.project_id, item)
    return RedirectResponse(f"{scope.base}/dashboards/{d['id']}{scope.tq}", 303)


@router.get("/integrations/{key}/setup", response_class=HTMLResponse)
def integration_setup(request: Request, key: str, tab: str = "setup", theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    item = BY_KEY.get(key)
    if item is None:
        raise HTTPException(404, "unknown integration")
    have_dash = {d["name"] for d in dashboards.list_all(store, scope.project_id)}
    dashes = int_dashboards(item)
    return templates.TemplateResponse(request, "integration_setup.html", {
        "theme": _theme(theme), "i": item, "tab": tab if tab in ("setup", "dashboards", "alerts") else "setup", "dashes": dashes, "have_dash": have_dash,
        "installed": dashes[0][0] in have_dash, "have_rules": {r["name"] for r in alerts_mod.list_rules(store, scope.project_id)}, "live": key in _receiving(store, scope.project_id), "can_admin": role_at_least(scope.role, "admin"), "config": collector_config(item, _ingest_url(request)), "endpoint": _ingest_url(request),
        "alerts": alert_rules(item), "code": item.get("code", "").replace("{endpoint}", _ingest_url(request))})


def _spark(vals: list[float], w: int = 140, h: int = 28) -> str:
    """Points for an inline SVG polyline."""
    if len(vals) < 2:
        return ""
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    return " ".join(f"{i * w / (len(vals) - 1):.1f},{h - 2 - (v - lo) / span * (h - 4):.1f}" for i, v in enumerate(vals))


NAMESPACES = {  # Logfire's namespace cards: what each OpenTelemetry metric group covers
    "http": "Web client and server traffic, latency, and payload sizes.", "process": "Processor, memory, and runtime health for running processes.",
    "system": "Host CPU, memory, disk, network and filesystem usage.", "db": "Database client operations and connection pools.",
    "rpc": "Remote procedure calls: duration, sizes and counts.", "gen_ai": "Model token usage and operation duration.",
    "k8s": "Kubernetes nodes, pods and containers.", "container": "Container CPU, memory, network and I/O.",
    "jvm": "Java virtual machine memory, threads and garbage collection.", "messaging": "Message publish and consume operations.",
    "faas": "Function invocations, duration and errors.", "otelcol": "The OpenTelemetry Collector's own health.",
    "postgresql": "PostgreSQL connections, rows and locks.", "redis": "Redis clients, memory and commands.", "nginx": "NGINX connections and requests."}
MTYPES = {"gauge": "Gauge", "sum": "Sum", "histogram": "Histogram", "exponential_histogram": "Histogram"}


def _interval(s: int) -> str:
    return f"{s // 3600} hr" if s >= 3600 and s % 3600 == 0 else f"{s // 60} min" if s >= 60 and s % 60 == 0 else f"{max(s, 1)} sec"


@router.get("/metrics", response_class=HTMLResponse)
def metrics_page(request: Request, theme: str = "", window: str = "1h", q: str = "", metric: str = "", agg: str = "avg", ns: str = "",
                 store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    window = _win(window)
    secs_ = WINDOW_SECS.get(window) or metrics.RETENTION_DAYS * 86400
    now = time.time()
    since = int((now - secs_) * 1e9)
    rows = metrics.summary(store, scope.project_id, int((now - metrics.RETENTION_DAYS * 86400) * 1e9))  # every known metric stays findable
    ctx = {"theme": _theme(theme), "window": window, "q": q, "ns": ns[:100], "window_labels": WINDOW_LABELS, "aggs": metrics.AGGS, "explore": None, "mtypes": MTYPES}
    if metric:  # one metric: an overall chart and one breakdown chart per attribute, as Logfire's metric page
        filters = [tuple(f.split("=", 1)) for f in request.query_params.getlist("f") if "=" in f][:5]
        e = metrics.explore(store, scope.project_id, metric[:200], since, time.time_ns(), agg, "", filters, buckets=120)
        mt = next((r["mtype"] for r in rows if r["name"] == metric and r["mtype"]), "")
        e.update(name=metric, agg=agg if agg in metrics.AGGS else "avg", filters=filters, mtype=MTYPES.get(mt, "Metric"), interval=_interval(e["interval_s"]),
                 ns=metric.split(".", 1)[0] if "." in metric else "", leaf=metric.split(".", 1)[1] if "." in metric else metric,
                 chart=_chart([], "latency", span_s=secs_, multi=e["series"]) if e["series"] else Markup(""),
                 charts={k: (b["n"], _chart([], "latency", span_s=secs_, multi=b["series"], h=150)) for k, b in e["breakdowns"].items()})
        ctx["explore"] = e
        return templates.TemplateResponse(request, "metrics.html", ctx)
    needle = q.strip().lower()[:100]
    if needle or ctx["ns"]:  # a search or one namespace: the table of matching metrics
        rows = [r for r in rows if (not needle or needle in r["name"].lower()) and (not ctx["ns"] or r["name"].split(".", 1)[0] == ctx["ns"])]
        cache: dict[str, str] = {}
        for r in rows:
            if r["name"] not in cache:
                cache[r["name"]] = _spark(metrics.series(store, scope.project_id, r["name"], since))
            r["spark"] = cache[r["name"]]
        ctx["rows"] = rows
        return templates.TemplateResponse(request, "metrics.html", ctx)
    hour = int((now - 3600) * 1e9)
    recent, spaces = {}, {}
    for r in rows:
        if r["last_ns"] >= hour:
            recent.setdefault(r["name"], MTYPES.get(r["mtype"], "Metric"))
        sp = spaces.setdefault(r["name"].split(".", 1)[0], {"names": set(), "last_ns": 0})
        sp["names"].add(r["name"])
        sp["last_ns"] = max(sp["last_ns"], r["last_ns"])
    ctx.update(known=bool(rows), recent=sorted(recent.items())[:12],
               spaces=[{"name": k, "n": len(v["names"]), "active": v["last_ns"] >= hour, "last_ns": v["last_ns"], "about": NAMESPACES.get(k, "")}
                       for k, v in sorted(spaces.items())])
    return templates.TemplateResponse(request, "metrics.html", ctx)


LOG_WINDOWS = {"5m": 300, "15m": 900, "1h": 3600, "6h": 6 * 3600, "24h": 86400, "7d": 7 * 86400}
LOG_LABELS = {"5m": "Last 5 minutes", "15m": "Last 15 minutes", "1h": "Last hour", "6h": "Last 6 hours", "24h": "Last 24 hours", "7d": "Last 7 days"}


@router.get("/logs", response_class=HTMLResponse)
def logs_page(request: Request, theme: str = "", window: str = "5m", source: str = "all", level: str = "", q: str = "", frag: int = 0, end: int = 0,
              cols: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    f = _log_filters(window, source, level, q, end)
    extra, docker_note = _docker_lines(scope, f)
    rows = logs_mod.query(store, scope.project_id, f["source"], f["level"], f["q"], f["since"], 500, extra, f["until"])
    picked = [c for c in dict.fromkeys(x.strip() for x in cols.split(",")) if c and len(c) <= 120][:12] if cols else list(LOG_DEFAULT_COLS)
    extra_cols = [c for c in picked if c not in ("time", "message")]
    ctx = {"theme": _theme(theme), "rows": rows, "window": f["window"], "windows": LOG_LABELS, "source": f["source"], "level": f["level"], "q": f["q"],
           "docker_note": docker_note, "sources": [("all", "All"), ("kubernetes", "Kubernetes"), ("docker", "Docker"), ("hosts", "Hosts")], "levels": logs_mod.LEVELS,
           "cols": picked, "extra_cols": extra_cols, "ncols": 1 + ("time" in picked) + ("message" in picked) + len(extra_cols), "end": f["end"]}
    if frag:
        return templates.TemplateResponse(request, "logs_rows.html", ctx)
    keys: dict[str, int] = {}
    for r in rows:
        for k in r["attrs"]:
            keys[k] = keys.get(k, 0) + 1
    hist = logs_mod.histogram(store, scope.project_id, f["source"], f["level"], f["q"], f["since"], f["until"] or time.time_ns())
    step = max(1, ((f["until"] or time.time_ns()) - f["since"]) // len(hist))
    for x in extra:  # live Docker lines are not stored, but they are in the table: count them too
        if (not f["level"] or x["level"] == f["level"]) and (not f["q"] or f["q"].lower() in x["body"].lower()):
            i = (x["ts_ns"] - f["since"]) // step
            if 0 <= i < len(hist):
                hist[i]["error" if x["level"] == "error" else "warn" if x["level"] == "warn" else "other"] += 1
    span_s = LOG_WINDOWS[f["window"]]
    now = int(time.time())
    end_s = f["end"] or now
    ctx.update(attr_keys=["service", "source"] + sorted(keys, key=lambda k: (-keys[k], k))[:60], hist=_log_hist_svg(hist, span_s), cols_csv=",".join(picked),
               back_end=end_s - span_s, fwd_end=0 if end_s + span_s >= now else end_s + span_s, span_label=_dur_label(span_s),
               end_label="Now" if not f["end"] else timefmt.strf(end_s, "%b %d %H:%M"))
    return templates.TemplateResponse(request, "logs.html", ctx)


LOG_DEFAULT_COLS = ("time", "message")


def _docker_lines(scope: Scope, f: dict) -> tuple[list[dict], str]:
    """Live container output shown with the stored logs (admins, the All/Docker sources, up to now): the page and Summarize
    must see the same rows."""
    if not (role_at_least(scope.role, "admin") and f["source"] in ("all", "docker") and not f["end"]):
        return [], ""
    try:
        return dockerwatch.container_logs(LOG_WINDOWS[f["window"]]), ""
    except dockerwatch.DockerError:
        return [], "Docker is not reachable from here, so container output is not shown."


def _log_filters(window: str, source: str, level: str, q: str, end: int) -> dict:
    window = window if window in LOG_WINDOWS else "5m"
    end = end if 0 < end < time.time() else 0  # 0 = up to now (live); a past end comes from the shift arrows
    hi = end or time.time()
    return {"window": window, "source": source if source in ("all", *logs_mod.SOURCES) else "all", "level": level if level in logs_mod.LEVELS else "",
            "q": q.strip()[:200], "end": end, "since": int((hi - LOG_WINDOWS[window]) * 1e9), "until": int(end * 1e9) if end else None}


def _dur_label(s: int) -> str:
    return f"{s // 86400}d" if s >= 86400 else f"{s // 3600}h" if s >= 3600 else f"{s // 60}m"


def _log_hist_svg(hist: list[dict], span_s: int, w: int = 1200, h: int = 34) -> Markup:
    """The timeline strip: one bar per bucket (errors red, warnings amber, the rest grey) with five time labels."""
    top = max((b["error"] + b["warn"] + b["other"] for b in hist), default=0) or 1
    bw = w / len(hist)
    parts = []
    for i, b in enumerate(hist):
        y = h
        for k, cls in (("other", "hb-o"), ("warn", "hb-w"), ("error", "hb-e")):
            if b[k]:
                bh = max(1.5, (h - 2) * b[k] / top)
                y -= bh
                parts.append(f'<rect class="{cls}" x="{i * bw + 1:.1f}" y="{y:.1f}" width="{max(bw - 2, 1):.1f}" height="{bh:.1f}"><title>{b[k]} {k}</title></rect>')
        if not (b["error"] or b["warn"] or b["other"]):
            parts.append(f'<rect class="hb-z" x="{i * bw + 1:.1f}" y="{h - 1.5}" width="{max(bw - 2, 1):.1f}" height="1.5"/>')
    fmt = "%H:%M:%S" if span_s <= 3600 else "%H:%M" if span_s <= 86400 else "%b %d"
    labels = "".join(f'<span>{timefmt.strf(hist[min(len(hist) - 1, j * (len(hist) - 1) // 4)]["t"] / 1e9, fmt)}</span>' for j in range(5)) if hist else ""
    return Markup(f'<svg class="loghist" viewBox="0 0 {w} {h}" preserveAspectRatio="none" aria-hidden="true">{"".join(parts)}</svg><div class="loghistax">{labels}</div>')


@router.post("/api/logs/summarize")
async def api_logs_summarize(request: Request, scope: Scope = Depends(resolve_scope), store: Store = Depends(get_store), gw=Depends(get_gateway)) -> dict:
    """``{"window","source","level","q","end"}`` -> ``{"summary","model","count"}``: a gateway model summarizes the newest 300 matching logs."""
    need(scope, "member")
    b = await json_body(request)
    try:
        end = int(b.get("end") or 0)
    except (TypeError, ValueError):
        end = 0
    f = _log_filters(str(b.get("window") or "5m"), str(b.get("source") or "all"), str(b.get("level") or ""), str(b.get("q") or ""), end)
    extra, _ = await run_in_threadpool(_docker_lines, scope, f)
    rows = await run_in_threadpool(logs_mod.query, store, scope.project_id, f["source"], f["level"], f["q"], f["since"], 300, extra, f["until"])
    if not rows:
        raise HTTPException(404, "no logs in this range to summarize")
    try:
        model = sqlai.default_model(gw, scope.project_id)
        text = await run_in_threadpool(sqlai._complete, gw, scope.project_id, model, logs_mod.summarize_prompt(rows), 700)
    except sqlai.SqlAiError as e:
        raise HTTPException(e.status, str(e)) from None
    return {"summary": text.strip(), "model": model, "count": len(rows)}


@router.get("/hosts", response_class=HTMLResponse)
def hosts_page(request: Request, theme: str = "", window: str = "7d", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    window = window if window in WINDOW_SECS else "7d"
    rows = metrics.hosts(store, scope.project_id, int((time.time() - WINDOW_SECS[window]) * 1e9))
    return templates.TemplateResponse(request, "hosts.html", {"theme": _theme(theme), "rows": rows, "window": window, "window_labels": {k: v for k, v in WINDOW_LABELS.items() if k in WINDOW_SECS}, "kind": "hosts", "endpoint": _ingest_url(request)})


@router.get("/kubernetes", response_class=HTMLResponse)
def kubernetes_page(request: Request, theme: str = "", window: str = "7d", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    window = window if window in WINDOW_SECS else "7d"
    rows = metrics.k8s(store, scope.project_id, int((time.time() - WINDOW_SECS[window]) * 1e9))
    return templates.TemplateResponse(request, "hosts.html", {"theme": _theme(theme), "rows": rows, "window": window, "window_labels": {k: v for k, v in WINDOW_LABELS.items() if k in WINDOW_SECS}, "kind": "k8s", "endpoint": _ingest_url(request)})
