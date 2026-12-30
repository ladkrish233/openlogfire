"""Security & access pages (Key policy, MCP access, Trust policies, OAuth apps) and the public endpoints behind them:
token exchange for trust policies, and OAuth 2.0 (metadata, dynamic client registration, authorize, token)."""

from __future__ import annotations

import json
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from . import security_ext as sx
from .project_settings import panel_hosts
from .admin import FLASH_COOKIE, _go, _page, _server_only, pop_flash
from .auth import OrgCtx, current_user, need, read_form, resolve_org
from .tenancy import Conflict, role_at_least

router = APIRouter()
TABS = ("keys", "mcp", "hosts", "trust", "oauth")


def _base(request: Request) -> str:
    return str(request.base_url).rstrip("/")


# -- organization pages ---------------------------------------------------------------------------------------

@router.get("/o/{org}/settings/security", response_class=HTMLResponse)
def security_page(request: Request, tab: str = "keys", org: OrgCtx = Depends(resolve_org)):
    a = _server_only(request)
    need(org, "admin")
    tab = tab if tab in TABS else "keys"
    resp = _page(request, "security.html", {
        "section": "security", "org": org, "tab": tab, "can_admin": True, "is_owner": org.role == "owner", "local": a.local, "base": "", "tq": "",
        "title": "Security & access", "error": request.query_params.get("error"), "sec": sx.settings(a.accounts, org.org_id), "key_days": sx.KEY_DAYS,
        "trust": sx.list_trust(a.accounts, org.org_id) if tab == "trust" else [], "apps": sx.list_apps(a.accounts, org.org_id) if tab == "oauth" else [],
        "projects": [dict(p) for p in a.accounts.projects(org.org_id)], "scopes": sx.SCOPES, "panel_hosts": panel_hosts(a.accounts, org.org_id), "flash": pop_flash(request), "url": _base(request)})
    resp.delete_cookie(FLASH_COOKIE, path="/")
    return resp


def _back(org: OrgCtx, tab: str, error: str = "") -> RedirectResponse:
    return RedirectResponse(f"/o/{org.org_slug}/settings/security?tab={tab}" + (f"&error={quote(error)}" if error else ""), 303)


@router.post("/o/{org}/settings/security/{what}")
async def security_save(request: Request, what: str, org: OrgCtx = Depends(resolve_org)):
    a = _server_only(request)
    need(org, "admin")
    d = await read_form(request)
    try:
        if what == "keys":
            sx.save_settings(a.accounts, org.org_id, max_key_days=int(d.get("max_key_days", "0") or 0))
        elif what == "mcp":
            sx.save_settings(a.accounts, org.org_id, mcp_enabled=d.get("mcp_enabled") == "1")
        elif what == "hosts":
            from .project_settings import PanelError, save_panel_hosts
            try:
                save_panel_hosts(a.accounts, org.org_id, d.get("hosts", ""))
            except PanelError as e:
                raise sx.SecurityError(str(e)) from None
        elif what == "trust":
            p = a.accounts.project(org.org_id, d.get("project", ""))
            if p is None:
                raise sx.SecurityError("pick a project")
            sx.create_trust(a.accounts, org.org_id, p["id"], d.get("name"), d.get("issuer"), d.get("audience"), d.get("subject"), d.get("kind", "write"),
                            int(d.get("ttl_min", "60") or 60))
        elif what == "oauth":
            app, secret = sx.create_app(a.accounts, org.org_id, d.get("name"), d.get("redirect_uris", "").split(), [s for s in sx.SCOPES if d.get(f"scope.{s}")],
                                        public=d.get("public") == "1")
            return _go(request, f"/o/{org.org_slug}/settings/security?tab=oauth", f"oauth~{app['client_id']}" + (f":{secret}" if secret else ""))
        else:
            raise HTTPException(404, "not found")
    except (sx.SecurityError, ValueError) as e:
        return _back(org, what, str(e))
    return _back(org, what)


@router.post("/o/{org}/settings/security/{what}/{item_id}/delete")
async def security_delete(request: Request, what: str, item_id: int, org: OrgCtx = Depends(resolve_org)):
    a = _server_only(request)
    need(org, "admin")
    await read_form(request)
    ok = sx.delete_trust(a.accounts, org.org_id, item_id) if what == "trust" else sx.delete_app(a.accounts, org.org_id, item_id) if what == "oauth" else False
    if not ok:
        raise HTTPException(404, "not found")
    return _back(org, what)


@router.get("/o/{org}/settings/connections", response_class=HTMLResponse)
def connections_page(request: Request, q: str = "", org: OrgCtx = Depends(resolve_org)):
    """Connections, as in Logfire: the chat, incident and email tools alerts can reach, and the projects using each."""
    from .auth import get_auth
    from .alerts import KINDS
    a = get_auth(request)
    projects = {p["id"]: dict(p) for p in a.accounts.projects(org.org_id)}
    used: dict[str, list] = {}
    if projects:
        marks = ",".join("?" * len(projects))
        for kind, pid, n in a.accounts._all(f"SELECT kind, project_id, count(*) FROM webhooks WHERE project_id IN ({marks}) GROUP BY kind, project_id", tuple(projects)):
            used.setdefault(kind, []).append({"project": projects[pid], "n": n})
    groups = [("Chat", ["slack", "teams"]), ("Incident management", ["pagerduty"]), ("Email", ["email", "admins"]), ("Developer", ["webhook"])]
    rows = [(g, [(k, KINDS[k], used.get(k, [])) for k in ks if k in KINDS and (not q or q.lower() in KINDS[k].lower())]) for g, ks in groups]
    first = next(iter(projects.values()), None)
    return _page(request, "connections.html", {"section": "connections", "org": org, "can_admin": role_at_least(org.role, "admin"), "is_owner": org.role == "owner",
                                               "local": a.local, "base": "", "tq": "", "title": "Connections", "error": None, "groups": [r for r in rows if r[1]],
                                               "q": q, "first": first})


# -- trust policies: token exchange ---------------------------------------------------------------------------

@router.post("/v1/token/exchange")
async def token_exchange(request: Request):
    """Body: {"token": "<OIDC JWT>"} (or form token=...). Returns {"access_token", "token_type", "expires_in", "scope"}."""
    a = _server_only(request)
    body = await request.body()
    if len(body) > 20_000:
        raise HTTPException(413, "request too large")
    try:
        jwt = json.loads(body).get("token") if body.strip().startswith(b"{") else dict(x.split("=", 1) for x in body.decode().split("&") if "=" in x).get("token")
        return sx.exchange(a.accounts, jwt or "")
    except (sx.SecurityError, ValueError, AttributeError) as e:
        return JSONResponse({"error": "invalid_grant", "error_description": str(e)}, status_code=400)


# -- OAuth 2.0 --------------------------------------------------------------------------------------------------

@router.get("/.well-known/oauth-authorization-server")
def oauth_metadata(request: Request):
    _server_only(request)
    b = _base(request)
    return {"issuer": b, "authorization_endpoint": f"{b}/oauth/authorize", "token_endpoint": f"{b}/oauth/token", "registration_endpoint": f"{b}/oauth/register",
            "scopes_supported": list(sx.SCOPES), "response_types_supported": ["code"], "grant_types_supported": ["authorization_code"],
            "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["client_secret_post", "none"]}


@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/mcp")
def protected_resource(request: Request):
    _server_only(request)
    b = _base(request)
    return {"resource": f"{b}/mcp", "authorization_servers": [b], "scopes_supported": ["project:read"], "bearer_methods_supported": ["header"]}


@router.post("/oauth/register")
async def oauth_register(request: Request):
    """Dynamic client registration (RFC 7591) for public clients such as MCP clients; they still need a user's consent.
    shortcut: open registration with no per-IP limit; add one if this server is exposed to the internet and abused."""
    a = _server_only(request)
    body = await request.body()
    if len(body) > 10_000:
        raise HTTPException(413, "request too large")
    try:
        d = json.loads(body)
        app, _ = sx.create_app(a.accounts, 0, d.get("client_name") or "MCP client", d.get("redirect_uris") or [], (d.get("scope") or "project:read").split(), public=True)
    except (sx.SecurityError, ValueError, AttributeError, TypeError) as e:
        return JSONResponse({"error": "invalid_client_metadata", "error_description": str(e)}, status_code=400)
    return JSONResponse({"client_id": app["client_id"], "client_name": app["name"], "redirect_uris": app["redirect_uris"], "scope": " ".join(app["scopes"]),
                         "grant_types": ["authorization_code"], "response_types": ["code"], "token_endpoint_auth_method": "none"}, status_code=201)


def _orgs_for(a, user, app: dict) -> list:
    return [o for o in a.accounts.orgs_for_user(user["id"]) if not app["org_id"] or o["id"] == app["org_id"]]


def _projects_for(a, user, app: dict) -> list[dict]:
    return [{"id": p["id"], "label": f"{o['name']} / {p['name']}", "org_id": o["id"]} for o in _orgs_for(a, user, app) for p in a.accounts.projects(o["id"])]


def _creatable(a, user, app: dict) -> list[dict]:
    """Organizations where this user may add a project (admins), offered as "New project in ..." like `logfire init`."""
    return [{"id": o["id"], "name": o["name"]} for o in _orgs_for(a, user, app) if role_at_least(a.accounts.role_of(user["id"], o["id"]), "admin")]


@router.get("/oauth/authorize", response_class=HTMLResponse)
def oauth_authorize(request: Request):
    a = _server_only(request)
    q = dict(request.query_params)
    try:
        app, scopes = sx.check_authorize(a.accounts, q)
    except sx.SecurityError as e:  # never redirect to an unchecked redirect_uri
        return _page(request, "oauth_consent.html", {"title": "Authorize", "error": str(e)}, 400)
    user = current_user(request)
    if user is None:
        return RedirectResponse("/login?next=" + quote(str(request.url.path) + "?" + str(request.url.query), safe=""), 303)
    request.state.form_targets = [q["redirect_uri"]]  # checked against the app's registered URIs above
    return _page(request, "oauth_consent.html", {"title": "Authorize", "app": app, "scopes": [(s, sx.SCOPES[s]) for s in scopes], "q": q,
                                                 "choices": _projects_for(a, user, app), "creatable": _creatable(a, user, app), "user": user, "error": None})


@router.post("/oauth/authorize")
async def oauth_approve(request: Request):
    a = _server_only(request)
    user = current_user(request)
    if user is None:
        raise HTTPException(401, "sign in first")
    d = await read_form(request)
    try:
        app, scopes = sx.check_authorize(a.accounts, d)
    except sx.SecurityError as e:
        raise HTTPException(400, str(e)) from None
    sep = "&" if "?" in d["redirect_uri"] else "?"
    state = {"state": d["state"]} if d.get("state") else {}
    if d.get("decision") != "approve":
        return RedirectResponse(d["redirect_uri"] + sep + urlencode({"error": "access_denied", **state}), 303)
    pick = str(d.get("project") or "")
    if pick.startswith("new:"):
        org = next((o for o in _creatable(a, user, app) if str(o["id"]) == pick[4:]), None)
        if org is None:
            raise HTTPException(403, "only an organization admin can add a project there")
        try:
            p = a.accounts.create_project(org["id"], str(d.get("new_name") or ""))
        except Conflict as e:
            raise HTTPException(409, str(e)) from None
        pick = str(p["id"])
    proj = next((p for p in _projects_for(a, user, app) if str(p["id"]) == pick), None)
    if proj is None:
        raise HTTPException(400, "pick one of your projects")
    if "project:write_otlp" in scopes and not role_at_least(a.accounts.role_of(user["id"], proj["org_id"]), "member"):
        scopes = [s for s in scopes if s != "project:write_otlp"] or ["project:read"]  # viewers may only grant read
    code = sx.issue_code(a.accounts, app, user["id"], proj["id"], scopes, d["redirect_uri"], d.get("code_challenge", ""))
    return RedirectResponse(d["redirect_uri"] + sep + urlencode({"code": code, **state}), 303)


@router.post("/oauth/token")
async def oauth_token(request: Request):
    a = _server_only(request)
    body = await request.body()
    if len(body) > 20_000:
        raise HTTPException(413, "request too large")
    from urllib.parse import parse_qs
    form = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}
    try:
        return JSONResponse(sx.redeem(a.accounts, form), headers={"Cache-Control": "no-store"})
    except sx.SecurityError as e:
        code = str(e) if str(e) in ("invalid_client", "unsupported_grant_type") else "invalid_grant"
        return JSONResponse({"error": code}, status_code=401 if code == "invalid_client" else 400)
