"""Server-rendered UI pages over the Store (ticket #20)."""

from __future__ import annotations

import hashlib
import json
import re
import time
import zlib
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import dashboard, datasets, identity, timefmt
from .agentrun import _val, agent_name, conversation, flat_record, is_agent_span, is_noise, pair_tool_call, service_stats, usage
from .api import _hex, get_store
from .auth import Scope, current_user, get_auth, need, read_form, ui_scope
from .models import Span, TraceFilter
from .store import Store
from .tenancy import role_at_least

HERE = Path(__file__).parent
# What's new (top bar): recently shipped features, newest first. ids are stable; the browser remembers which were read.
WHATS_NEW = [
    {"id": "2026-12-issues", "title": "Error tracking Issues: fingerprints, resolve and ignore, regression alerts", "date": "2026-12-24", "href": "/errors"},
    {"id": "2026-12-mcp", "title": "MCP server: let coding agents query your telemetry", "date": "2026-12-24", "href": "/mcp/setup"},
    {"id": "2026-12-replays", "title": "Session replays and CSP reports for frontend apps", "date": "2026-12-24", "href": "/frontend?tab=replays"},
    {"id": "2026-12-fleet", "title": "Fleet: Collector policies, published configs and flows", "date": "2026-12-24", "href": "/fleet?tab=policies"},
    {"id": "2026-12-integrations", "title": "14 more integrations with prebuilt alerts, and Detect and Install", "date": "2026-12-24", "href": "/integrations"},
]


_ENV_CACHE: dict[tuple, tuple[float, list[str]]] = {}


def _project_envs(request: Request, project_id: int) -> list[str]:
    """Environments seen in the last 30 days, for the sidebar picker (cached a minute per project)."""
    import time as _t
    from . import sqlquery
    store = request.app.state.store
    key = (str(getattr(store, "db_path", id(store))), project_id)
    hit = _ENV_CACHE.get(key)
    if hit and hit[0] > _t.time():
        return hit[1]
    tok = sqlquery.ENV.set("")  # list every environment, not just the picked one
    try:
        r = sqlquery.run(store, project_id, f"SELECT DISTINCT {sqlquery.ENV_SQL} AS e FROM records WHERE e IS NOT NULL LIMIT 50", "30d", 50, internal=True)
        envs = sorted(str(x[0]) for x in r["rows"] if x[0])
    except Exception:  # the picker must never break a page
        envs = []
    finally:
        sqlquery.ENV.reset(tok)
    _ENV_CACHE[key] = (_t.time() + 60, envs)
    return envs


def _nav(request: Request) -> dict:
    """Template globals on every page: tenancy breadcrumb/switchers, CSRF token, link base."""
    a = get_auth(request)
    st = request.state
    scope, org = getattr(st, "scope", None), getattr(st, "org", None)
    user = current_user(request) if not a.local else None
    nav = {"auth_local": a.local, "user": user, "csrf": a.csrf_token(request), "base": scope.base if scope else "",
           "tq": scope.tq if scope else "", "scope": scope, "can_write": bool(scope and role_at_least(scope.role, "member")), "org": org or scope, "orgs": [], "projects": [],
           "sso_enabled": bool(not a.local and a.config.oidc_issuer and a.config.oidc_client_id), "whats_new": WHATS_NEW}
    if scope and scope.token:  # read-token (embed) view: no switchers, no way out of the project
        return nav
    from .prefs import page_json
    nav["prefs_json"] = page_json(request)
    if scope:
        from . import sqlquery
        try:  # custom panels: let this page frame the org's allowed panel hosts (security middleware reads it)
            from .project_settings import list_panels, panel_hosts
            if list_panels(request.app.state.store, scope.project_id):
                request.state.frame_hosts = panel_hosts(a.accounts, scope.org_id)
        except Exception:  # panels must never break a page
            pass
        nav["nav_env"] = sqlquery.ENV.get()
        nav["nav_envs"] = _project_envs(request, scope.project_id)
    try:
        if a.local:
            nav["orgs"] = [{"slug": "local", "name": "local"}]
        elif user:
            nav["orgs"] = [dict(o) for o in a.accounts.orgs_for_user(user["id"])]
        oid = (scope or org).org_id if (scope or org) else None
        if oid and (a.local or user):
            nav["projects"] = [dict(p) for p in a.accounts.projects(oid)]
    except Exception:  # navigation must never break a page
        pass
    return nav


templates = Jinja2Templates(directory=HERE / "templates", context_processors=[_nav])
static = StaticFiles(directory=HERE / "static")
templates.env.globals["asset_v"] = __import__("hashlib").sha1(b"".join(f.read_bytes() for f in sorted((HERE / "static").glob("*.[jc]s*")))).hexdigest()[:10]  # cache-buster: browsers must not keep old CSS/JS after an upgrade
router = APIRouter()


def _ms(ns: int | None) -> str:
    return "-" if ns is None else f"{ns / 1e6:.2f} ms"


def _human(ns: int | None) -> str:
    """Logfire-style duration: 840us, 12.4ms, 1.52s, 2m 5s."""
    if ns is None:
        return "-"
    if ns < 1_000:
        return f"{ns}ns"
    if ns < 1_000_000:
        return f"{ns / 1e3:.0f}\u00b5s"
    if ns < 1_000_000_000:
        return f"{ns / 1e6:.1f}ms" if ns < 100_000_000 else f"{ns / 1e6:.0f}ms"
    if ns < 60_000_000_000:
        return f"{ns / 1e9:.2f}s"
    return f"{ns // 60_000_000_000}m {ns // 1_000_000_000 % 60}s"


def _when(ns: int | None) -> str:
    return "-" if ns is None else timefmt.strf(ns / 1e9, "%Y-%m-%d %H:%M:%S")


def _clock(ns: int | None, ms: bool = False) -> str:
    if ns is None:
        return "-"
    t = timefmt.at(ns / 1e9)
    return t.strftime("%H:%M:%S") + (f".{t.microsecond // 1000:03d}" if ms else "")


def _usd(v) -> str:
    """Money with enough digits that a $0.0000054 call does not read as $0.0000."""
    v = float(v or 0)
    return "$0" if v == 0 else f"${v:.2f}" if v >= 1 else f"${v:.4f}" if v >= 0.01 else f"${v:.6f}"


templates.env.filters["usd"] = _usd
templates.env.filters["ms"] = _ms
templates.env.filters["dur"] = _human
def _agohead(ns) -> str:
    """Heading above each day's traces, as Logfire writes it ("December 12th, 2026"), in the viewer's time zone."""
    if not ns:
        return ""
    t = timefmt.at(ns / 1e9)
    suf = "th" if 10 <= t.day % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(t.day % 10, "th")
    return f"{t:%B} {t.day}{suf}, {t.year}"


templates.env.filters["agohead"] = _agohead
templates.env.filters["when"] = _when
templates.env.filters["clock"] = _clock
templates.env.filters["took"] = lambda ns: "-" if ns is None else timefmt.strf(ns / 1e9, "%b %d %I:%M:%S %p")  # Logfire's "Dec 12 11:03:29 AM"
templates.env.filters["short"] = lambda b: "\u2026" + b.hex()[-6:]
templates.env.filters["hexid"] = lambda b: b.hex()
templates.env.filters["hue"] = lambda name: zlib.crc32((name or "?").encode()) % 360  # stable colour per service
LIVE_MAX = 600
LIVE_TRACES = 60  # newest traces rendered on the live page; older ones stay reachable by /traces/{id}


def _services(groups: list[dict]) -> list[str]:
    return sorted({n for g in groups for n in g["services"].split("|")})


def _env(span) -> str:
    """The deployment environment a span came from (resource attribute), '' when it does not say."""
    try:
        r = json.loads(span.resource or "{}")
    except (TypeError, ValueError):
        return ""
    v = r.get("deployment.environment.name") or r.get("deployment.environment") if isinstance(r, dict) else None
    return str(v)[:60] if v else ""


def _agents(store, project_id: int) -> list[str]:
    """Agent names for the Live filter panel's Agent chip."""
    from . import sqlquery
    try:
        r = sqlquery.run(store, project_id, "SELECT DISTINCT replace(span_name, 'invoke_agent ', '') AS a FROM records WHERE kind = 'agent' ORDER BY a LIMIT 30", "7d", 30, internal=True)
        return [x[0] for x in r["rows"] if x[0]]
    except sqlquery.QueryError:
        return []


def _envs(groups: list[dict]) -> list[str]:
    return sorted({e for g in groups for e in g["envs"].split("|") if e})


def _theme(theme: str) -> str:
    return theme if theme in ("dark", "light") else ""


def _facets(request: Request) -> dict:
    """Server-side list filters from the query string: user, tag, session, score (+ range / label), sort."""
    q = request.query_params

    def num(k):
        try:
            return float(q[k]) if q.get(k) else None
        except ValueError:
            raise HTTPException(422, f"{k} must be a number") from None

    score = q.get("score") or None
    return dict(user_id=q.get("user") or None, tag=q.get("tag") or None, session_id=q.get("session") or None, score_name=score,
                score_min=num("score_min"), score_max=num("score_max"), score_label=q.get("score_label") or None,
                sort=q.get("sort") if score and q.get("sort") in ("score_desc", "score_asc") else None)


@router.get("/api/timeline")
def live_timeline(lo: int, hi: int, w: int, sql: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)) -> dict:
    """Records per time bucket for Live's timeline (as Logfire counts them: every record in the window, not just the
    traces on screen). lo/hi/w are ms; buckets sit on multiples of w so the strip can slide without moving counts.
    ``sql`` is Live's search condition. Answer: {"w": w, "b": [[bucket, records, errors], ...]}."""
    from . import sqlquery
    w = max(int(w), 1000)
    if hi <= lo or (hi - lo) / w > 400:
        raise HTTPException(400, "too many buckets")
    back = time.time() - lo / 1000
    window = next((k for k, v in sqlquery.WINDOWS.items() if v is None or v >= back), "all")
    cond = f" AND ({sql})" if sql.strip() else ""
    q = (f"SELECT start_ns / {w * 1_000_000} AS b, count(*) AS n, sum(is_exception) AS e FROM records "
         f"WHERE start_ns >= {int(lo) * 1_000_000} AND start_ns < {int(hi) * 1_000_000}{cond} GROUP BY b ORDER BY b")
    try:
        r = sqlquery.run(store, scope.project_id, q, window, 1000, internal=True)
    except sqlquery.QueryError as e:
        raise HTTPException(400, str(e)) from None
    acc: dict[int, list[int]] = {}
    for b, n, e in r["rows"]:  # a window over several shards can return a bucket once per shard
        a = acc.setdefault(int(b), [0, 0])
        a[0] += int(n); a[1] += int(e or 0)
    return {"w": w, "b": [[b, n, e] for b, (n, e) in sorted(acc.items())]}


LIVE_RANGES = {"1h": "3600", "6h": "21600", "24h": "86400", "7d": "604800", "30d": "2592000", "all": "0"}  # ?window= (or Logfire's ?last=) -> Live's range


@router.get("/", response_class=HTMLResponse)
def trace_list(request: Request, theme: str = "", all: int = 1, sql: str = "", n: int = LIVE_TRACES, window: str = "", store: Store = Depends(get_store),
               scope: Scope = Depends(ui_scope)):
    """Live view: newest agent traces (all=1: every trace), oldest first, each collapsed to its root row.
    ``sql`` is a WHERE condition over the ``records`` view (like Logfire's search bar); it picks the traces that have a matching span."""
    facets = _facets(request)
    n = max(LIVE_TRACES, min(n, LIVE_MAX))  # "Load more" raises it in steps of LIVE_TRACES
    sql, sql_error = sql.strip()[:2000], None
    sql_window = window if window in LIVE_RANGES else "24h"  # the filter searches the range picked above the list
    if sql:
        from . import sqlquery

        try:
            r = sqlquery.run(store, scope.project_id, f"SELECT trace_id, max(start_ns) AS m FROM records WHERE (\n{sql}\n) GROUP BY trace_id ORDER BY m DESC", sql_window, n, internal=True)
            ids = [bytes.fromhex(row[0]) for row in r["rows"]]
        except sqlquery.QueryError as e:
            ids, sql_error = [], str(e)
        recent = list(reversed(ids))
        groups = [_group(*_rows(spans, bool(all)), spans) for spans in (store.get_trace(scope.project_id, t) for t in recent)]
        groups = [g for g in groups if g["rows"]]
    else:
        found = store.list_traces(scope.project_id, TraceFilter(agent_only=not all, **facets), n)
        recent = found if facets["sort"] else list(reversed(found))  # time order is oldest first; a score sort keeps its own order
        groups = [_group(*_rows(spans, bool(all)), spans) for spans in (store.get_trace(scope.project_id, t.trace_id) for t in recent)]
    more = n + LIVE_TRACES if len(groups) >= n and n < LIVE_MAX else 0  # a full page means older traces may exist
    first_run = not groups and not sql and not store.list_traces(scope.project_id, None, 1)
    flash = None
    if first_run:
        m = re.fullmatch(r"token~([A-Za-z0-9_\-]{10,120})", request.cookies.get("olf_flash", ""))
        flash = m.group(1) if m else None
    resp = templates.TemplateResponse(request, "live.html", {
        "groups": groups, "more": more, "shown_n": n, "services": _services(groups), "agents": _agents(store, scope.project_id), "envs": _envs(groups), "theme": _theme(theme), "embed": False, "range": LIVE_RANGES.get(window) or ("86400" if sql else "3600"), "poll": True,
        "title": "Live", "expand": False, "show_all": bool(all), "facets": request.query_params, "first_run": first_run, "flash_token": flash, "sql": sql, "sql_error": sql_error, "sql_window": {"1h": "last hour", "6h": "last 6 hours", "24h": "last 24 hours", "7d": "last 7 days",
                                                                       "30d": "last 30 days", "all": "all time"}[sql_window],
        "endpoint": f"{request.url.scheme}://{request.url.hostname}:{get_auth(request).config.otlp_port}"})
    if flash:
        resp.delete_cookie("olf_flash", path="/")
    return resp


def _show(v) -> str:
    return v if isinstance(v, str) else "" if v is None else json.dumps(v, indent=2)


def _parse(text: str | None):
    """Textarea -> value: empty is None, text that starts like JSON and parses is JSON, anything else stays a string."""
    t = (text or "").strip()
    if t[:1] in ("{", "["):
        try:
            return json.loads(t)
        except ValueError:
            pass
    return t or None


templates.env.filters["showval"] = _show


def _ds(call, *a, **kw):
    try:
        return call(*a, **kw)
    except datasets.DatasetError as e:
        raise HTTPException(e.status, str(e)) from None


def _dataset_or_404(store: Store, scope: Scope, ds_id: int) -> dict:
    ds = datasets.get(store, scope.project_id, ds_id)
    if ds is None:
        raise HTTPException(404, "dataset not found")
    return ds


@router.get("/datasets", response_class=HTMLResponse)
def datasets_page(request: Request, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    return templates.TemplateResponse(request, "datasets.html", {"datasets": datasets.list_all(store, scope.project_id), "theme": _theme(theme)})


@router.post("/datasets/{ds_id}/import")
async def import_dataset_form(ds_id: int, request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    data = await read_form(request, limit=datasets.IMPORT_MAX_BYTES * 2)  # urlencoding grows the text
    need(scope, "member")
    r = _ds(datasets.import_items, store, scope.project_id, ds_id, data.get("data", ""), data.get("format") or "auto")
    if r is None:
        raise HTTPException(404, "dataset not found")
    return RedirectResponse(f"{scope.base}/datasets/{ds_id}{scope.tq}{'&' if scope.tq else '?'}imported={r['imported']}", 303)


@router.post("/datasets")
async def create_dataset_form(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    data = await read_form(request)
    ds = _ds(datasets.create, store, scope.project_id, data.get("name"), data.get("description", ""))
    return RedirectResponse(f"{scope.base}/datasets/{ds['id']}{scope.tq}", 303)


@router.get("/datasets/{ds_id}", response_class=HTMLResponse)
def dataset_page(request: Request, ds_id: int, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    ds = _dataset_or_404(store, scope, ds_id)
    return templates.TemplateResponse(request, "dataset.html", {"ds": ds, "items": datasets.list_items(store, scope.project_id, ds_id, 200),
                                                                 "theme": _theme(theme), "can_admin": role_at_least(scope.role, "admin"),
                                                                 "can_edit": role_at_least(scope.role, "member"),
                                                                 "imported": (request.query_params.get("imported") or "")[:8] if (request.query_params.get("imported") or "").isdigit() else None})


@router.post("/datasets/{ds_id}/items/{item_id}/edit")
async def edit_item_form(request: Request, ds_id: int, item_id: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    data = await read_form(request)
    if _ds(datasets.update_item, store, scope.project_id, ds_id, item_id, input=_parse(data.get("input")),
           expected_output=_parse(data.get("expected_output"))) is None:
        raise HTTPException(404, "item not found")
    return RedirectResponse(f"{scope.base}/datasets/{ds_id}{scope.tq}", 303)


@router.post("/datasets/{ds_id}/items/{item_id}/delete")
async def delete_item_form(request: Request, ds_id: int, item_id: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    await read_form(request)
    if not datasets.delete_item(store, scope.project_id, ds_id, item_id):
        raise HTTPException(404, "item not found")
    return RedirectResponse(f"{scope.base}/datasets/{ds_id}{scope.tq}", 303)


@router.post("/datasets/{ds_id}/delete")
async def delete_dataset_form(request: Request, ds_id: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    await read_form(request)
    if not datasets.delete(store, scope.project_id, ds_id):
        raise HTTPException(404, "dataset not found")
    return RedirectResponse(f"{scope.base}/datasets{scope.tq}", 303)


@router.post("/traces/{trace_id}/datasets")
async def add_to_dataset_form(request: Request, trace_id: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    data = await read_form(request)
    try:
        ds_id = int(data.get("dataset_id", ""))
    except ValueError:
        raise HTTPException(422, "choose a dataset") from None
    sp = _hex(data["span_id"]) if data.get("span_id") else None
    if _ds(datasets.add_item, store, scope.project_id, ds_id, _hex(trace_id), sp) is None:
        raise HTTPException(404, "dataset not found")
    return RedirectResponse(f"{scope.base}/datasets/{ds_id}{scope.tq}", 303)


@router.get("/dashboard", response_class=HTMLResponse)
def dashboard_page(request: Request, range: str = "24h", theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    try:
        d = dashboard.build(store, scope.project_id, range)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    return templates.TemplateResponse(request, "dashboard.html", {"d": d, "theme": _theme(theme)})


@router.get("/users")
def users_page(scope: Scope = Depends(ui_scope)):
    """Logfire has no Users page: the Live view's user filter (and /api/users) cover it."""
    return RedirectResponse(f"{scope.base}/{scope.tq}", 303)


@router.get("/traces/{trace_id}", response_class=HTMLResponse)
def trace_detail(request: Request, trace_id: str, theme: str = "", all: int = 1, store: Store = Depends(get_store),
                 scope: Scope = Depends(ui_scope)):
    spans = store.get_trace(scope.project_id, _hex(trace_id))
    if not spans:
        raise HTTPException(404, "trace not found")
    rows, total = _rows(spans, bool(all))
    runs = [r["span"] for r in rows if r["span"].operation_name == "invoke_agent"]
    tok = None
    if role_at_least(scope.role, "member"):
        with store.catalog() as c:
            r = c.execute("SELECT token FROM trace_shares WHERE project_id = ? AND trace_id = ?", (scope.project_id, trace_id)).fetchone()
        tok = r[0] if r else None
    return templates.TemplateResponse(request, "trace.html", {
        **({"share_url": f"{request.base_url}share/{tok}" if tok else ""} if role_at_least(scope.role, "member") else {}),
        "trace_id": trace_id, "ident": identity.trace_meta(spans), "scores": store.list_scores(scope.project_id, _hex(trace_id)),
        "ds_list": datasets.list_all(store, scope.project_id), "auto": runs[0].span_id.hex() if len(runs) == 1 else "", "groups": [_group(rows, total, spans)], "n": len(rows), "total_ns": total,
        "theme": _theme(theme), "expand": True, "poll": False})


def _form_score(data: dict, who: str) -> dict:
    """Score fields from the thumbs buttons or the add-score form."""
    thumb = data.get("thumb")
    if thumb in ("up", "down"):
        return dict(name="feedback", data_type="boolean", value=thumb == "up", source="ui", author=who)
    dt = data.get("data_type", "")
    raw = data.get("value", "")
    try:
        value = (raw == "true") if dt == "boolean" else float(raw) if dt == "numeric" else None
    except ValueError:
        raise HTTPException(422, "value must be a number") from None
    return dict(name=data.get("name"), data_type=dt, value=value, label=data.get("label"), comment=data.get("comment") or None, source="ui", author=who)


@router.post("/traces/{trace_id}/scores")
async def add_score_form(request: Request, trace_id: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    data = await read_form(request)
    sp = _hex(data["span_id"]) if data.get("span_id") else None
    try:
        got = store.add_score(scope.project_id, _hex(trace_id), span_id=sp, **_form_score(data, scope.user["email"] if scope.user else "local"))
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    if got is None:
        raise HTTPException(404, "trace not found")
    return RedirectResponse(f"{scope.base}/traces/{trace_id}{scope.tq}", 303)


@router.post("/traces/{trace_id}/scores/{score_id}/delete")
async def delete_score_form(request: Request, trace_id: str, score_id: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    await read_form(request)
    if not store.delete_score(scope.project_id, _hex(trace_id), score_id):
        raise HTTPException(404, "score not found")
    return RedirectResponse(f"{scope.base}/traces/{trace_id}{scope.tq}", 303)


@router.get("/sessions/{session_id}/embed", response_class=HTMLResponse)
def session_embed(request: Request, session_id: str, theme: str = "", all: int = 0,
                  store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    """Trajectory of every trace of one session, for an iframe: no chrome, polled by the page."""
    groups: list[dict] = []
    for t in store.get_session(scope.project_id, session_id):  # start order, so traces read oldest first
        spans = store.get_trace(scope.project_id, t.trace_id)
        if all or any(map(is_agent_span, spans)):
            rows, total = _rows(spans, bool(all))
            groups.append(_group(rows, total, spans))
    origins = request.app.state.config.embed_origins
    resp = templates.TemplateResponse(request, "live.html", {
        "groups": groups, "services": _services(groups), "theme": _theme(theme), "embed": True, "range": "0", "poll": True,
        "title": f"Session {session_id}", "expand": False})
    resp.headers["Content-Security-Policy"] = "frame-ancestors " + (" ".join(origins) or "'none'")
    return resp


def _group(rows: list[dict], total: int, spans) -> dict:
    """One trace = one block of rows on its own time axis."""
    starts = [s.start_ns for s in spans if s.start_ns is not None]
    return dict(rows=rows, total=total, start_ns=min(starts, default=None),
                services="|".join(sorted({r["span"].service_name or "-" for r in rows})),
                envs="|".join(sorted({_env(r["span"]) for r in rows} - {""})),
                errors=sum(bool(r["span"].error) for r in rows))


def _sub(s) -> str | None:
    """Muted text after the span name: the model for llm spans."""
    if s.semantic_kind == "llm" and s.model and s.model not in (s.name or ""):  # the name already says it
        return s.model
    return None


_HTTP_NAME = re.compile(r"^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS) ")


def _http(attrs: dict) -> dict | None:
    """Method, path and status of an HTTP span (old and new semantic-convention names), as Logfire's HTTP block shows them."""
    method = attrs.get("http.request.method") or attrs.get("http.method")
    if not method:
        return None
    path = attrs.get("url.path") or attrs.get("http.target") or attrs.get("http.route") or attrs.get("url.full") or attrs.get("http.url") or ""
    status = attrs.get("http.response.status_code") or attrs.get("http.status_code")
    return {"method": method, "path": path, "status": status}


def _label(s) -> str:
    """Row text: a tool span reads as the bare tool name, not `execute_tool <name>`; an HTTP span shows its status, as in
    Logfire ("POST /api/offer → 200")."""
    n = s.name or "(unnamed)"
    if s.operation_name == "execute_tool" or s.semantic_kind == "tool":
        return n.removeprefix("execute_tool ")
    if s.attributes and "logfire.msg" in s.attributes:  # the Logfire SDK names spans by template; Logfire shows the message
        a = _loads(s.attributes)
        if isinstance(a, dict) and a.get("logfire.msg"):
            n = str(a["logfire.msg"])
    if _HTTP_NAME.match(n) and s.attributes and "status_code" in s.attributes:
        a = _loads(s.attributes)
        h = _http(a) if isinstance(a, dict) else None
        if h and h["status"] is not None:
            return f"{n} \u2192 {h['status']}"
    return n


def _visible(spans, show_all: bool):
    """In an agent trace drop noise spans entirely and hang their kept children on the nearest kept ancestor."""
    if show_all or not any(map(is_agent_span, spans)):
        return spans
    parent = {s.span_id: s.parent_span_id for s in spans}
    has_kid = set(parent.values())
    noise = {s.span_id for s in spans if is_noise(s, s.span_id not in has_kid)}
    out = []
    for s in spans:
        if s.span_id in noise:
            continue
        p, hops = s.parent_span_id, 0
        while p in noise and hops < len(spans):
            p, hops = parent[p], hops + 1
        out.append(s if p == s.parent_span_id else replace(s, parent_span_id=p))
    ids = {s.span_id for s in out}
    tops = [s for s in out if s.parent_span_id not in ids]
    name = agent_name(out)
    if noise and len(tops) > 1 and name:  # a hidden parent left several top rows: hang them under one agent-run row
        rid = _run_id(out[0].trace_id)
        starts, ends = [s.start_ns for s in out if s.start_ns is not None], [s.end_ns for s in out if s.end_ns is not None]
        top = {s.span_id for s in tops}
        out = [Span(trace_id=out[0].trace_id, span_id=rid, name=name, start_ns=min(starts, default=None), end_ns=max(ends, default=None),
                    service_name=tops[0].service_name, semantic_kind="agent", error=False)] + \
              [replace(s, parent_span_id=rid) if s.span_id in top else s for s in out]
    return out


def _run_id(trace_id: bytes) -> bytes:
    """Span id of the synthetic agent-run row of a trace."""
    return hashlib.sha1(b"run" + trace_id).digest()[:8]


def _rows(spans, show_all: bool = False) -> tuple[list[dict], int]:
    spans = _visible(spans, show_all)
    t0 = min((s.start_ns for s in spans if s.start_ns is not None), default=0)
    t1 = max((s.end_ns for s in spans if s.end_ns is not None), default=t0)
    total = max(t1 - t0, 1)
    by_id = {s.span_id for s in spans}
    kids: dict[bytes | None, list] = {}
    for s in spans:  # store order is start_ns
        p = s.parent_span_id if s.parent_span_id in by_id else None
        kids.setdefault(p, []).append(s)
    rows: list[dict] = []
    done: set[bytes] = set()

    def walk(items, parent, depth, pg=()):  # depth-first so children follow their parent
        for i, s in enumerate(items):
            if s.span_id in done:  # cycle guard
                continue
            done.add(s.span_id)
            st = (s.start_ns if s.start_ns is not None else t0) - t0
            en = (s.end_ns if s.end_ns is not None else t0 + st) - t0
            g = pg + (i < len(items) - 1,) if depth else ()  # tree guides: does the line continue below?
            rows.append(dict(span=s, synthetic=s.span_id == _run_id(s.trace_id), depth=depth, sub=_sub(s), label=_label(s), dur=_dur(s), has_kids=s.span_id in kids,
                             parent=parent, left=100 * st / total, guides=g, descendants=0, err_desc=0, warn=_is_4xx(s), warn_desc=0, lvl=_level(s), lvl_desc=0,
                             tok_in=0, tok_out=0, noise=is_noise(s, s.span_id not in kids),
                             width=max(100 * (en - st) / total, 0.5)))
            walk(kids.get(s.span_id, []), s.span_id, depth + 1, g)

    walk(kids.get(None, []), None, 0)
    for s in spans:  # self-parent / cycles are unreachable from roots: show them as roots
        walk([s], None, 0)
    # Roll descendants up: children follow their parent, so a reverse pass sees every child first.
    at = {r["span"].span_id: r for r in rows}
    for r in reversed(rows):
        p = at.get(r["parent"])
        if p:
            p["descendants"] += r["descendants"] + 1
            p["err_desc"] += r["err_desc"] + bool(r["span"].error)
            p["tok_in"] += r["tok_in"] + (r["span"].tokens_in or 0)
            p["tok_out"] += r["tok_out"] + (r["span"].tokens_out or 0)
            p["warn_desc"] += r["warn_desc"] + bool(r["warn"])
            p["lvl_desc"] = max(p["lvl_desc"], r["lvl_desc"], r["lvl"])
    return rows, total


_STATUS_4XX = re.compile(r'"(?:http\.response\.status_code|http\.status_code)"\s*:\s*"?4\d\d\b')


_LEVEL_NUM = re.compile(r'"logfire\.level_num"\s*:\s*"?(\d+)')


def _level(s) -> int:
    """Logfire's level number for a span: logfire.level_num when the SDK sent one, else error 17, HTTP 4xx (warn) 13, info 9."""
    m = _LEVEL_NUM.search(s.attributes or "") if s.attributes and "level_num" in s.attributes else None
    if m:
        return int(m.group(1))
    return 17 if s.error else 13 if _is_4xx(s) else 9


def _lvlcls(n: int) -> str:
    """CSS for a level, as Logfire colours them: trace, debug, info (plain), notice, warn, error, fatal."""
    return " err fatal" if n >= 21 else " err" if n >= 17 else " warn" if n >= 13 else " notice" if n >= 10 else "" if n >= 9 else " debug" if n >= 5 else " trace"


templates.env.filters["lvlcls"] = _lvlcls


def _is_4xx(s) -> bool:
    """A client error (HTTP 4xx) that is not a failure of the span itself: Logfire paints these orange."""
    return not s.error and bool(s.attributes) and bool(_STATUS_4XX.search(s.attributes))


def _dur(s) -> int | None:
    return s.end_ns - s.start_ns if s.end_ns is not None and s.start_ns is not None else None


def _loads(text: str | None):
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def _text(parts) -> str:
    if not isinstance(parts, list):
        return parts if isinstance(parts, str) else json.dumps(parts)
    return "\n".join(p["content"] if isinstance(p, dict) and p.get("type") == "text"
                     and isinstance(p.get("content"), str) else json.dumps(p) for p in parts)


def _msgs(raw, role: str) -> list[dict]:
    """Normalizer content value (text or JSON string) -> [{role, content}]."""
    v = _loads(raw) if isinstance(raw, str) else raw
    if not isinstance(v, list):
        return [{"role": role, "content": raw if isinstance(raw, str) else json.dumps(raw)}]
    if all(isinstance(m, dict) and "role" in m for m in v):
        return [_one(m) for m in v]
    return [{"role": role, "content": _text(v)}]  # a bare list of parts


def _one(m: dict) -> dict:
    """One message; tool calls and tool results are lifted out of its text so the page can draw them as cards."""
    parts = m.get("parts", m.get("content"))
    calls, results, rest, thoughts = [], [], [], []
    for p in parts if isinstance(parts, list) else []:
        kind = p.get("type") if isinstance(p, dict) else None
        body = (p.get("tool") if isinstance(p.get("tool"), dict) else p) if kind else {}
        if kind == "tool_call":
            calls.append({"name": body.get("name") or "tool", "args": body.get("arguments", body.get("args"))})
        elif kind == "tool_call_response":
            results.append({"result": body.get("result", body.get("response"))})
        elif kind in ("reasoning", "thinking"):
            thoughts.append(str(p.get("content") or p.get("text") or p.get("thinking") or ""))
        else:
            rest.append(p)
    out = {"role": m["role"], "content": _text(rest if isinstance(parts, list) else parts)}
    thoughts += [str(m[k]) for k in ("reasoning_content", "reasoning") if isinstance(m.get(k), str) and m[k]]
    if any(thoughts):
        out["thinking"] = "\n\n".join(t for t in thoughts if t)
    if calls:
        out["calls"] = calls
    if results:
        out["results"] = results
    return out


def _view(content: dict, name: str | None, attrs: dict) -> dict:
    """Map the normalizer's content record (input/output/system/tool_*) to the page's shape."""
    if "messages" in content or "tool_calls" in content or "raw" in content:
        return content
    msgs = [m for k, r in (("system", "system"), ("input", "user"), ("output", "assistant"))
            if k in content for m in _msgs(content[k], r)]
    systems: set[str] = set()  # gen_ai.system_instructions is usually repeated as the input's system message: show it once
    deduped = []
    for m in msgs:
        if m["role"] == "system":
            if str(m["content"]) in systems:
                continue
            systems.add(str(m["content"]))
        deduped.append(m)
    out: dict = {"messages": deduped}
    if "tool_arguments" in content or "tool_result" in content:
        a = content.get("tool_arguments")
        out["tool_calls"] = [{"name": attrs.get("gen_ai.tool.name") or name or "tool",
                              "args": _loads(a) if isinstance(a, str) and _loads(a) is not None else a,
                              "result": content.get("tool_result")}]
    return out


_RESERVED = ("code.", "exception.", "logfire.", "otel.", "telemetry.", "gen_ai.")


def _args(attrs: dict) -> dict:
    """Caller-supplied attributes, without instrumentation plumbing (Logfire's 'Arguments')."""
    return {k: v for k, v in attrs.items() if not k.startswith(_RESERVED)}


def _span_ctx(trace_id: str, span_id: str, store: Store, scope: Scope, standalone: bool = False) -> dict:
    sid = _hex(span_id)
    tid = _hex(trace_id)
    pid = scope.project_id
    spans = store.get_trace(pid, tid)
    span = next((s for s in spans if s.span_id == sid), None)
    if span is None:
        raise HTTPException(404, "span not found")
    raw = store.get_span_content(pid, tid, sid)  # fetched only for this span
    attrs = _loads(span.attributes)
    attrs = attrs if isinstance(attrs, dict) else {}
    content = _loads(raw)
    content = _view(content, span.name, attrs) if isinstance(content, dict) else ({"raw": raw} if raw else {})
    exc = {k: attrs.get(f"exception.{k}") for k in ("type", "message", "stacktrace")}
    resource = _loads(span.resource)
    cj = _loads(raw) if isinstance(_loads(raw), dict) else {}
    is_agent = span.operation_name == "invoke_agent" or "all_messages" in cj or "pydantic_ai.all_messages" in attrs
    ctx = {
        "ds_list": datasets.list_all(store, scope.project_id),
        "trace_id": trace_id, "span": span, "content": content, "attrs": attrs, "args": _args(attrs), "standalone": standalone,
        "exc": exc if any(exc.values()) else None, "dur_ns": _dur(span), "is_agent": is_agent,
        "offset_ns": max(0, (span.start_ns or 0) - min((s.start_ns or 0) for s in spans)),  # time since the trace began
        "raw": flat_record(span, attrs, resource), "span_url": f"{scope.base}/traces/{trace_id}/spans/{span_id}", "scope": scope, "base": scope.base, "tq": scope.tq,
        "message": attrs.get("logfire.msg") or span.name, "http": _http(attrs),
        # Logfire shows "Arguments" only for spans that carry function arguments (Logfire SDK spans, agent runs); plain
        # OpenTelemetry spans such as HTTP requests show their attributes once
        "show_args": is_agent or "logfire.msg_template" in attrs or "logfire.json_schema" in attrs,
        "trace_dur_ns": max((s.end_ns or 0) for s in spans) - min((s.start_ns or 0) for s in spans) if spans else 0,
        "trace_start_ns": min((s.start_ns or 0) for s in spans) if spans else None}
    n = _level(span)
    ctx.update(level_num=n, level_name="Fatal" if n >= 21 else "Error" if n >= 17 else "Warning" if n >= 13 else "Notice" if n >= 10 else "Info" if n >= 9 else "Debug" if n >= 5 else "Trace")
    agent_like = is_agent or is_agent_span(span)
    stats = service_stats(store.service_spans(pid, span.service_name, agent_only=agent_like), agent_only=agent_like)  # a card for every span, as Logfire
    ctx["stats"] = stats if stats["requests"] or span.semantic_kind == "log" else None  # Logfire keeps the card on a log: "No operations"
    trace = spans
    if is_agent:
        ctx.update(_agent_ctx(span, attrs, cj, trace))
    elif is_agent_span(span) and not is_noise(span, False) and (span.operation_name == "execute_tool" or span.semantic_kind == "tool"):
        ctx["tool"] = _tool_ctx(span, attrs, content, trace, store, pid)
    return ctx


def _msg_sources(trace: list, store: Store, pid: int) -> list:
    """Message lists that may hold a tool call: agent all_messages first, then each chat span's input/output."""
    out = []
    for s in sorted(trace, key=lambda s: s.operation_name != "invoke_agent"):
        if s.operation_name not in ("invoke_agent", "chat") and s.semantic_kind not in ("agent", "llm"):
            continue
        c = _loads(store.get_span_content(pid, s.trace_id, s.span_id)) or {}
        a = _loads(s.attributes) or {}
        out += [m for m in (c.get("all_messages", a.get("pydantic_ai.all_messages")), c.get("input"), c.get("output")) if m]
    return out


def _tool_ctx(span, attrs: dict, content: dict, trace: list, store: Store, pid: int) -> dict:
    """Tool panel: own arguments/result, else paired from the conversation by call id, else by name + order."""
    tc = (content.get("tool_calls") or [{}])[0] if isinstance(content, dict) else {}
    args, result = tc.get("args"), _val(tc.get("result"))
    name = attrs.get("gen_ai.tool.name") or attrs.get("tool.name") or _label(span)
    if args is None or result is None:
        call_id = attrs.get("gen_ai.tool.call.id")
        mine = [t for t in trace if t.semantic_kind == "tool" or t.operation_name == "execute_tool"]
        nth = sum(1 for t in mine if t.start_ns <= span.start_ns and t.span_id != span.span_id and _label(t) == _label(span)) if not call_id else 0
        for src in _msg_sources(trace, store, pid):
            p = pair_tool_call(src, call_id, name, nth)
            if p:
                args = p["args"] if args is None else args
                result = p["result"] if result is None else result
                break
    return {"name": name, "args": args, "result": result, "call_id": attrs.get("gen_ai.tool.call.id")}


_RESTORE = {"all_messages": "pydantic_ai.all_messages", "system": "gen_ai.system_instructions",
            "output": "final_result", "input": "gen_ai.input.messages"}


def _final_text(v) -> str:
    v = _loads(v) if isinstance(v, str) and v[:1] in "[{" else v
    if isinstance(v, list) and v and all(isinstance(m, dict) and "role" in m for m in v):
        return _text(v[-1].get("parts", v[-1].get("content")))
    return v if isinstance(v, str) else "" if v is None else json.dumps(v)


def _agent_ctx(span, attrs: dict, raw: dict, trace: list) -> dict:
    """Agent Run cards, Metrics and Details attributes. Reads content (new rows) or attributes (rows
    stored before the normalizer moved all_messages out), and gen_ai.input/output.messages as fallback."""
    pick = lambda ck, ak: raw.get(ck, attrs.get(ak))  # noqa: E731
    msgs = pick("all_messages", "pydantic_ai.all_messages")
    if msgs is None:
        parts = [_loads(x) for x in (raw.get("input"), raw.get("output")) if x is not None]
        msgs = [m for p in parts if isinstance(p, list) for m in p]
    cards = conversation(msgs, pick("system", "gen_ai.system_instructions"), _final_text(pick("output", "final_result")))
    full = {**attrs, **{ak: (_loads(raw[ck]) if ck in raw and isinstance(raw[ck], str) and raw[ck][:1] in "[{" else raw[ck])
                        for ck, ak in _RESTORE.items() if ck in raw}}
    for k in ("pydantic_ai.all_messages", "gen_ai.system_instructions", "gen_ai.input.messages"):  # legacy rows: JSON text
        if isinstance(full.get(k), str) and full[k][:1] in "[{" and _loads(full[k]) is not None:
            full[k] = _loads(full[k])
    kids: dict = {}
    for t in trace:
        kids.setdefault(t.parent_span_id, []).append(t)
    llm, stack = [], list(kids.get(span.span_id, []))
    while stack:
        t = stack.pop()
        if t.semantic_kind == "llm":
            llm.append(t)
        stack.extend(kids.get(t.span_id, []))
    failed = {a.get("gen_ai.tool.call.id") for x in trace if x.error and "gen_ai.tool.call.id" in (x.attributes or "")
              for a in [_loads(x.attributes) or {}]}
    failed_names = {x.name for x in trace if x.error and x.semantic_kind == "tool"}  # routes without call ids on tool spans
    for c in cards:
        c["err"] = c["kind"] == "tool" and (c.get("id") in failed or c.get("name") in failed_names)
    return {"cards": cards, "metrics": usage(span, attrs, llm), "full_attrs": full,
            "args_full": {k: v for k, v in full.items() if not k.startswith(("logfire.", "otel."))}}


@router.get("/traces/{trace_id}/spans/{span_id}", response_class=HTMLResponse)
def span_detail(request: Request, trace_id: str, span_id: str, store: Store = Depends(get_store),
                scope: Scope = Depends(ui_scope)):
    ctx = _span_ctx(trace_id, span_id, store, scope, True)
    _add_panels(request, store, scope, ctx, trace_id, span_id)
    return templates.TemplateResponse(request, "span.html", ctx)


@router.get("/traces/{trace_id}/spans/{span_id}/fragment", response_class=HTMLResponse)
def span_fragment(request: Request, trace_id: str, span_id: str, store: Store = Depends(get_store),
                  scope: Scope = Depends(ui_scope)):
    ctx = _span_ctx(trace_id, span_id, store, scope)
    if role_at_least(scope.role, "member"):
        with store.catalog() as c:
            r = c.execute("SELECT token FROM trace_shares WHERE project_id = ? AND trace_id = ?", (scope.project_id, trace_id)).fetchone()
        ctx["share_url"] = f"{request.base_url}share/{r[0]}" if r else ""
    _add_panels(request, store, scope, ctx, trace_id, span_id)
    return templates.TemplateResponse(request, "span_fragment.html", ctx)


def _add_panels(request: Request, store: Store, scope: Scope, ctx: dict, trace_id: str, span_id: str) -> None:
    """Custom panels for this span (Project settings > Custom panels), drawn inside the span view."""
    from .project_settings import panel_links
    sp = ctx.get("span")
    try:
        ctx["panel_links"] = panel_links(store, get_auth(request).accounts, scope.org_id, scope.project_id,
                                         {"trace_id": trace_id, "span_id": span_id, "service_name": getattr(sp, "service_name", ""), "span_name": getattr(sp, "name", "")})
    except Exception:  # a broken panel must not break the span view
        ctx["panel_links"] = []
