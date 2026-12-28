"""Project settings, laid out like Logfire's: General, Members, Security & access, Add data, Fleet, Public traces, Delivery and
Custom panels. Custom panels are links from a span's details to another tool (an admin UI, a ticket search...) with the
record's fields filled into the URL; they may only point at the organization's allowed Panel hosts."""

from __future__ import annotations

import fnmatch
import time
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import alerts
from .api import get_store
from .auth import Scope, get_auth, need, read_form, ui_scope
from .store import Store
from .tenancy import role_at_least
from .ui import _theme, templates

router = APIRouter()
SECTIONS = ("general", "members", "security", "public", "delivery", "panels")
FIELDS = ("trace_id", "span_id", "service_name", "span_name")


class PanelError(ValueError):
    pass


# -- Panel hosts (organization) and custom panels (project) ----------------------------------------------------------

def panel_hosts(acc, org_id: int) -> list[str]:
    r = acc._one("SELECT hosts FROM panel_hosts WHERE org_id = ?", (org_id,))
    return [h for h in (r[0] if r else "").split() if h]


def save_panel_hosts(acc, org_id: int, text: str) -> list[str]:
    hosts = []
    for h in str(text or "").replace(",", " ").split()[:50]:
        h = h.strip().rstrip("/")
        if h != "*" and not (h.startswith(("https://", "http://", "wss://")) and urlsplit(h).hostname):
            raise PanelError(f"use origins like https://api.example.com, https://*.example.com or *: {h[:60]}")
        hosts.append(h)
    acc._exec("INSERT INTO panel_hosts (org_id, hosts) VALUES (?, ?) ON CONFLICT (org_id) DO UPDATE SET hosts = excluded.hosts", (org_id, " ".join(hosts)))
    return hosts


def host_allowed(url: str, hosts: list[str]) -> bool:
    if "*" in hosts:
        return True
    p = urlsplit(url)
    origin = f"{p.scheme}://{p.netloc}"
    return any(fnmatch.fnmatchcase(origin, h) for h in hosts)


def list_panels(store: Store, project_id: int) -> list[dict]:
    with store.catalog() as c:
        return [dict(r) for r in c.execute("SELECT * FROM custom_panels WHERE project_id = ? ORDER BY name", (project_id,))]


def create_panel(store: Store, acc, org_id: int, project_id: int, name: str, url: str) -> None:
    name, url = str(name or "").strip()[:60], str(url or "").strip()[:1000]
    if not name:
        raise PanelError("a name is required")
    if urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).hostname:
        raise PanelError("the URL must start with https:// (or http://)")
    if not host_allowed(url, panel_hosts(acc, org_id)):
        raise PanelError("that host is not an allowed panel host: add it under Organization > Security & access > Panel hosts first")
    with store.catalog() as c:
        c.execute("INSERT INTO custom_panels (project_id, name, url, created_at) VALUES (?, ?, ?, ?)", (project_id, name, url, int(time.time())))


def panel_links(store: Store, acc, org_id: int, project_id: int, rec: dict) -> list[tuple[str, str]]:
    """(name, url) for each panel, with {trace_id} {span_id} {service_name} {span_name} filled (URL-encoded); panels whose
    host is no longer allowed are skipped."""
    hosts = panel_hosts(acc, org_id)
    out = []
    for p in list_panels(store, project_id):
        if not host_allowed(p["url"], hosts):
            continue
        url = p["url"]
        for f in FIELDS:
            url = url.replace("{" + f + "}", quote(str(rec.get(f) or ""), safe=""))
        out.append((p["name"], url))
    return out


# -- pages ------------------------------------------------------------------------------------------------------------

@router.get("/settings")
def settings_home(scope: Scope = Depends(ui_scope)):
    return RedirectResponse(f"{scope.base}/settings/general{scope.tq}", 303)


@router.get("/settings/{section}", response_class=HTMLResponse)
def settings_page(request: Request, section: str, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    if section == "fleet":
        return RedirectResponse(f"{scope.base}/fleet{scope.tq}", 303)
    if section not in SECTIONS:
        raise HTTPException(404, "not found")
    a = get_auth(request)
    ctx = {"theme": _theme(theme), "psection": section, "local": a.local, "can_admin": role_at_least(scope.role, "admin"), "error": request.query_params.get("error")}
    if section == "general":
        from .admin import _human_bytes
        days, err_days, max_bytes = store.project_retention(scope.project_id)
        parts, cfg = store.partitions(scope.project_id), a.config
        proj = a.accounts.project_by_id(scope.project_id)
        ctx["description"] = (proj["description"] if proj is not None and "description" in proj.keys() else "") or ""
        ctx["saved"] = request.query_params.get("saved") == "1"
        ctx.update(days=days, err_days=err_days, max_bytes=max_bytes, traces=len(store.list_traces(scope.project_id, None, 1)) > 0,
                   shards=len(parts), used=_human_bytes(sum(x["bytes"] for x in parts)), max_h=_human_bytes(max_bytes) if max_bytes else None,
                   defaults={"days": cfg.retention_days, "error_days": cfg.retention_error_days, "max_bytes": _human_bytes(cfg.max_bytes) if cfg.max_bytes else None})
    elif section == "members":
        ctx["members"] = [] if a.local else [dict(m) for m in a.accounts.members(scope.org_id)]
    elif section == "security":
        kind = request.query_params.get("kind", "")
        ctx["kind"] = kind if kind in ("write", "read") else ""
        ctx["tokens"] = [] if a.local else [dict(t) for t in a.accounts.tokens(scope.project_id) if not ctx["kind"] or t["kind"] == ctx["kind"]]
    elif section == "public":
        with store.catalog() as c:
            ctx["shares"] = [dict(r) for r in c.execute("SELECT token, trace_id, created_at FROM trace_shares WHERE project_id = ? ORDER BY created_at DESC", (scope.project_id,))]
        ctx["share_base"] = str(request.base_url) + "share/"
    elif section == "delivery":
        from .ui_ext import HOOK_COOKIE, _HOOK
        secret = request.cookies.get(HOOK_COOKIE, "")
        ctx.update(hooks=alerts.list_webhooks(store, scope.project_id), deliveries=alerts.deliveries(store, scope.project_id, 50), kinds=alerts.KINDS,
                   secret=secret if _HOOK.fullmatch(secret) else None)
        resp = templates.TemplateResponse(request, "project_settings.html", ctx)
        if secret:  # shown once
            resp.delete_cookie(HOOK_COOKIE, path="/")
        return resp
    elif section == "panels":
        ctx["panels"] = list_panels(store, scope.project_id)
        ctx["hosts"] = panel_hosts(a.accounts, scope.org_id)
    return templates.TemplateResponse(request, "project_settings.html", ctx)


@router.post("/settings/general/details")
async def save_details(request: Request, scope: Scope = Depends(ui_scope)):
    from .tenancy import Conflict
    need(scope, "admin")
    d = await read_form(request)
    try:
        get_auth(request).accounts.update_project(scope.project_id, d.get("name", ""), d.get("description", ""))
    except Conflict as e:
        return RedirectResponse(f"{scope.base}/settings/general{scope.tq}{'&' if scope.tq else '?'}error={quote(str(e))}", 303)
    return RedirectResponse(f"{scope.base}/settings/general{scope.tq}{'&' if scope.tq else '?'}saved=1", 303)


@router.post("/settings/general/retention")
async def save_retention(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    """Data retention for this project (blank = the server default), as in Logfire's project settings."""
    from .admin import _retention_values
    from .tenancy import Conflict
    need(scope, "admin")
    d = await read_form(request)
    try:
        days, error_days, max_bytes = _retention_values(d)
    except Conflict as e:
        return RedirectResponse(f"{scope.base}/settings/general{scope.tq}{'&' if scope.tq else '?'}error={quote(str(e))}", 303)
    from .api import get_store_for
    store = get_store_for(request.app)  # the same store the retention sweep reads
    store.set_project_retention(scope.project_id, days, error_days, max_bytes)
    return RedirectResponse(f"{scope.base}/settings/general{scope.tq}", 303)


@router.post("/settings/public/{token}/revoke")
async def revoke_share(request: Request, token: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    await read_form(request)
    with store.catalog() as c:
        c.execute("DELETE FROM trace_shares WHERE project_id = ? AND token = ?", (scope.project_id, token))
    return RedirectResponse(f"{scope.base}/settings/public{scope.tq}", 303)


@router.post("/settings/panels")
async def add_panel(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    d = await read_form(request)
    try:
        create_panel(store, get_auth(request).accounts, scope.org_id, scope.project_id, d.get("name"), d.get("url"))
    except PanelError as e:
        return RedirectResponse(f"{scope.base}/settings/panels{scope.tq}{'&' if scope.tq else '?'}error={quote(str(e))}", 303)
    return RedirectResponse(f"{scope.base}/settings/panels{scope.tq}", 303)


@router.post("/settings/panels/hosts")
async def set_hosts(request: Request, scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    d = await read_form(request)
    try:
        save_panel_hosts(get_auth(request).accounts, scope.org_id, d.get("hosts", ""))
    except PanelError as e:
        return RedirectResponse(f"{scope.base}/settings/panels{scope.tq}{'&' if scope.tq else '?'}error={quote(str(e))}", 303)
    return RedirectResponse(f"{scope.base}/settings/panels{scope.tq}", 303)


@router.post("/settings/panels/{panel_id}/delete")
async def delete_panel(request: Request, panel_id: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    await read_form(request)
    with store.catalog() as c:
        c.execute("DELETE FROM custom_panels WHERE id = ? AND project_id = ?", (panel_id, scope.project_id))
    return RedirectResponse(f"{scope.base}/settings/panels{scope.tq}", 303)
