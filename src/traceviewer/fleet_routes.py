"""Fleet management: Overview, Flows, SDKs, Collectors and Policies (Collector configs published at a tokenized URL)."""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import fleet, opamp, sqlquery
from . import fleet_policies as fp
from .api import get_store
from .auth import Scope, need, read_form, ui_scope
from .explore_routes import _ingest_url
from .store import Store
from .tenancy import role_at_least
from .ui import _theme, templates

router = APIRouter()
TABS = ("overview", "flows", "sdks", "collectors", "policies", "settings")


@router.get("/fleet", response_class=HTMLResponse)
def fleet_page(request: Request, tab: str = "overview", ktype: str = "", kstatus: str = "active", kclient: str = "", saved: str = "", theme: str = "",
               store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    tab = tab if tab in TABS else "overview"
    now = time.time()
    limit = fleet.remove_after(store, scope.project_id)
    sdks = fleet.clients(store, scope.project_id, limit, now)
    cols = fleet.collectors(store, scope.project_id, int((now - sqlquery.WINDOWS[limit]) * 1e9), now)
    keys = []
    if tab == "settings":
        keys = [k for k in fleet.keys(store, scope.project_id) if (not ktype or k["type"] == ktype) and (not kclient or k["client"] == kclient)
                and (kstatus == "all" or k["active"] == (kstatus == "active"))]
    policies = fp.list_all(store, scope.project_id, now)
    for p in policies:
        p["pipes"] = fp.pipelines(p["components"])
    return templates.TemplateResponse(request, "fleet.html", {
        "theme": _theme(theme), "tab": tab, "sdks": sdks, "cols": cols, "vol": fleet.volume(store, scope.project_id, now),
        "issues": sum(len(x["issues"]) for x in sdks + cols), "live": sum(1 for x in sdks + cols if x["health"] == "live"), "endpoint": _ingest_url(request),
        "policies": policies, "published": [p for p in policies if p["published_at"]], "policy_volume": _policy_volume(store, scope.project_id) if tab == "policies" else {},
        "catalog": fp.BY_TYPE, "can_admin": role_at_least(scope.role, "admin"), "limit": limit, "limits": fleet.REMOVE_AFTER, "keys": keys,
        "ktype": ktype, "kstatus": kstatus, "kclient": kclient, "saved": saved == "1",
        "agents": opamp.agents(store, scope.project_id, now) if tab in ("collectors", "overview") else []})


@router.post("/fleet/opamp/{agent_id}/policy")
async def opamp_policy(request: Request, agent_id: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    """Give a Collector (connected over OpAMP) a Fleet policy; it is pushed on the Collector's next poll."""
    need(scope, "admin")
    d = await read_form(request)
    pid = int(d["policy"]) if str(d.get("policy", "")).isdigit() else None
    if pid is not None and fp.get(store, scope.project_id, pid) is None:
        raise HTTPException(404, "policy not found")
    if not opamp.assign(store, scope.project_id, agent_id, pid):
        raise HTTPException(404, "collector not found")
    return RedirectResponse(f"{scope.base}/fleet{scope.tq}{'&' if scope.tq else '?'}tab=collectors", 303)


@router.post("/fleet/opamp/{agent_id}/forget")
async def opamp_forget(request: Request, agent_id: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    await read_form(request)
    if not opamp.forget(store, scope.project_id, agent_id):
        raise HTTPException(404, "collector not found")
    return RedirectResponse(f"{scope.base}/fleet{scope.tq}{'&' if scope.tq else '?'}tab=collectors", 303)


@router.post("/fleet/settings")
async def fleet_settings(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    d = await read_form(request)
    try:
        fleet.set_remove_after(store, scope.project_id, d.get("remove_after", ""))
    except ValueError:
        raise HTTPException(400, "unknown limit")
    return RedirectResponse(f"{scope.base}/fleet{scope.tq}{'&' if scope.tq else '?'}tab=settings&saved=1", 303)


def _policy_volume(store: Store, project_id: int) -> dict[str, dict]:
    """Spans and log records in the last day per policy (the published config tags its data with openlogfire.policy)."""
    out: dict[str, dict] = {}
    try:
        r = sqlquery.run(store, project_id, "SELECT json_extract(resource, '$.\"openlogfire.policy\"') AS p, count(*) FROM records "
                                            "WHERE p IS NOT NULL GROUP BY p", "24h", 100, internal=True)
        for name, n in r["rows"]:
            out.setdefault(name, {"spans": 0, "logs": 0})["spans"] = n
    except sqlquery.QueryError:
        pass
    with store.catalog() as c:
        for name, n in c.execute("SELECT json_extract(attrs, '$.\"resource.openlogfire.policy\"') AS p, count(*) FROM log_records "
                                 "WHERE project_id = ? AND ts_ns >= ? AND p IS NOT NULL GROUP BY p", (project_id, int((time.time() - 86400) * 1e9))):
            out.setdefault(name, {"spans": 0, "logs": 0})["logs"] = n
    return out


def _form_components(d: dict) -> dict:
    """{receivers|processors|exporters: [...]} from the editor's fields: <sec>.<type>.on / .cfg / .sig.<signal>."""
    comp: dict[str, list] = {}
    for sec, by in fp.BY_TYPE.items():
        comp[sec] = [{"type": t, "config": d.get(f"{sec}.{t}.cfg", c["config"]), "signals": [s for s in c["signals"] if d.get(f"{sec}.{t}.sig.{s}")]}
                     for t, c in by.items() if d.get(f"{sec}.{t}.on")]
    return comp


def _editor(request: Request, theme: str, policy: dict | None, kind: str, error: str = "", imported: str = ""):
    comp = policy["components"] if policy else fp.template_components(kind)
    chosen = {sec: {x["type"]: x for x in comp[sec]} for sec in fp.CATALOG}
    return templates.TemplateResponse(request, "fleet_policy_edit.html", {"theme": _theme(theme), "p": policy, "kind": kind, "catalog": fp.CATALOG, "chosen": chosen,
                                                                          "platforms": fp.PLATFORMS, "templates_": fp.TEMPLATES, "error": error, "imported": imported},
                                      status_code=422 if error else 200)


@router.get("/fleet/policies/new", response_class=HTMLResponse)
def new_policy(request: Request, kind: str = "host", theme: str = "", scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    return _editor(request, theme, None, kind if kind in fp.KINDS else "custom")


@router.post("/fleet/policies/import")
async def import_policy(request: Request, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    """Import an existing Collector config as a draft policy, then open it in the editor."""
    need(scope, "admin")
    d = await read_form(request, 400_000)
    try:
        p = fp.create(store, scope.project_id, d.get("name"), "custom", "", "Imported from a Collector config", fp.parse_collector_yaml(d.get("yaml", "")))
    except fp.PolicyError as e:
        return _editor(request, theme, None, "custom", f"Import failed: {e}", imported=d.get("yaml", ""))
    return RedirectResponse(f"{scope.base}/fleet/policies/{p['id']}/edit{scope.tq}", 303)


@router.post("/fleet/policies")
async def create_policy(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    d = await read_form(request, 400_000)
    try:
        p = fp.create(store, scope.project_id, d.get("name"), d.get("kind", "custom"), d.get("platform", ""), d.get("description", ""), _form_components(d))
    except fp.PolicyError as e:
        raise HTTPException(e.status, str(e)) from None
    return RedirectResponse(f"{scope.base}/fleet/policies/{p['id']}{scope.tq}", 303)


@router.get("/fleet/policies/{policy_id}", response_class=HTMLResponse)
def policy_page(request: Request, policy_id: int, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    p = next((x for x in fp.list_all(store, scope.project_id) if x["id"] == policy_id), None)
    if p is None:
        raise HTTPException(404, "policy not found")
    endpoint = _ingest_url(request)
    return templates.TemplateResponse(request, "fleet_policy.html", {"theme": _theme(theme), "p": p, "pipes": fp.pipelines(p["components"]), "yaml": fp.render(p, endpoint),
                                                                     "config_url": f"{endpoint}/v1/fleet/config/{p['token']}", "catalog": fp.BY_TYPE,
                                                                     "can_admin": role_at_least(scope.role, "admin")})


@router.get("/fleet/policies/{policy_id}/edit", response_class=HTMLResponse)
def edit_policy(request: Request, policy_id: int, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    p = fp.get(store, scope.project_id, policy_id)
    if p is None:
        raise HTTPException(404, "policy not found")
    return _editor(request, theme, p, p["kind"])


@router.post("/fleet/policies/{policy_id}")
async def save_policy(request: Request, policy_id: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    d = await read_form(request, 400_000)
    try:
        p = fp.update(store, scope.project_id, policy_id, _form_components(d), d.get("description"))
    except fp.PolicyError as e:
        raise HTTPException(e.status, str(e)) from None
    if p is None:
        raise HTTPException(404, "policy not found")
    return RedirectResponse(f"{scope.base}/fleet/policies/{policy_id}{scope.tq}", 303)


@router.post("/fleet/policies/{policy_id}/{action}")
async def policy_action(request: Request, policy_id: int, action: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    await read_form(request)
    if action == "delete":
        if not fp.delete(store, scope.project_id, policy_id):
            raise HTTPException(404, "policy not found")
        return RedirectResponse(f"{scope.base}/fleet{scope.tq}{'&' if scope.tq else '?'}tab=policies", 303)
    if action not in ("publish", "unpublish"):
        raise HTTPException(404, "unknown action")
    if fp.set_published(store, scope.project_id, policy_id, action == "publish") is None:
        raise HTTPException(404, "policy not found")
    return RedirectResponse(f"{scope.base}/fleet/policies/{policy_id}{scope.tq}", 303)
