"""Login, logout, invites, account and the Settings area (projects, tokens, members, organization).

Every state-changing route is a POST that goes through ``read_form`` (CSRF-checked) and an
authorization check on the *organization the URL names*; ids in the form body (user id, token id)
are only ever applied inside that organization.
"""

from __future__ import annotations

import re
import time
from urllib.parse import quote, unquote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse

from .auth import (NONCE_COOKIE, SESSION_COOKIE, Auth, AuthRequired, OrgCtx, current_user, get_auth, home_url, need,
                   read_form, resolve_org)
from .tenancy import MIN_PASSWORD, ROLES, SESSION_TTL_S, Conflict, role_at_least
from .ui import templates

router = APIRouter()
FLASH_COOKIE = "olf_flash"
CHANGE_URL = "/account?change=1"
_FLASH = re.compile(r"(token|invite|oauth)~([A-Za-z0-9_\-:]{10,200})")


def _page(request: Request, name: str, ctx: dict | None = None, status: int = 200) -> HTMLResponse:
    resp = templates.TemplateResponse(request, name, ctx or {}, status_code=status)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _go(request: Request, url: str, flash: str | None = None):
    resp = RedirectResponse(url, status_code=303)
    if flash:  # shown once on the next page, then deleted (plaintext tokens are never stored server side)
        resp.set_cookie(FLASH_COOKIE, flash, max_age=600, httponly=True, samesite="lax", path="/",
                        secure=get_auth(request).config.cookie_secure)
    return resp


def pop_flash(request: Request) -> tuple[str, str] | None:
    m = _FLASH.fullmatch(request.cookies.get(FLASH_COOKIE, ""))
    return (m.group(1), m.group(2)) if m else None


def _safe_next(url: str | None) -> str | None:
    u = unquote(url or "")
    return url if url and url.startswith("/") and not u.startswith(("//", "/\\")) and "\n" not in u and "\r" not in u else None


def _set_session(request: Request, resp, a: Auth, user_id: int) -> None:
    sid = a.accounts.create_session(user_id)
    resp.set_cookie(SESSION_COOKIE, sid, max_age=SESSION_TTL_S, httponly=True, samesite="lax", path="/",
                    secure=a.config.cookie_secure)
    resp.delete_cookie(NONCE_COOKIE, path="/")


def _server_only(request: Request) -> Auth:
    a = get_auth(request)
    if a.local:
        raise HTTPException(404, "not found")
    return a


# -- login / logout / invite / account ------------------------------------------------------------------

@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = ""):
    a = get_auth(request)
    if a.local:
        return RedirectResponse(home_url(a, None), status_code=303)
    user = current_user(request)
    if user:
        return RedirectResponse(_safe_next(next) or home_url(a, user), status_code=303)
    return _page(request, "login.html", {"next": _safe_next(next) or "", "title": "Sign in"})


@router.post("/login")
async def login(request: Request):
    a = _server_only(request)
    data = await read_form(request)
    email, password, nxt = data.get("email", "").strip().lower(), data.get("password", ""), _safe_next(data.get("next"))
    key = (email, request.client.host if request.client else "?")
    generic = {"next": nxt or "", "title": "Sign in", "email": email}
    if a.limiter.blocked(key):
        return _page(request, "login.html", {**generic, "error": "Too many attempts. Try again in a few minutes."}, 429)
    user = await run_in_threadpool(a.accounts.authenticate, email, password)
    if user is None:
        a.limiter.fail(key)
        return _page(request, "login.html", {**generic, "error": "Invalid email or password."}, 401)
    if a.accounts.password_login_blocked(user["id"]):
        return _page(request, "login.html", {**generic, "error": "Your organization requires single sign-on. Use the SSO button."}, 403)
    a.limiter.ok(key)
    resp = _go(request, CHANGE_URL if user["must_change_password"] else nxt or home_url(a, user))
    _set_session(request, resp, a, user["id"])  # fresh session id on every login (no fixation)
    return resp


@router.post("/logout")
async def logout(request: Request):
    a = get_auth(request)
    await read_form(request)
    if not a.local:
        a.accounts.delete_session(request.cookies.get(SESSION_COOKIE, ""))
    resp = _go(request, "/login" if not a.local else "/")
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


@router.get("/invite/{token}", response_class=HTMLResponse)
def invite_page(request: Request, token: str):
    a = _server_only(request)
    inv = a.accounts.invite(token)
    return _page(request, "invite.html", {"inv": inv, "token": token, "title": "Accept invite"}, 200 if inv else 404)


@router.post("/invite/{token}")
async def invite_accept(request: Request, token: str):
    a = _server_only(request)
    data = await read_form(request)
    inv = a.accounts.invite(token)
    try:
        if data.get("password") != data.get("password2"):
            raise Conflict("passwords do not match")
        uid = await run_in_threadpool(a.accounts.accept_invite, token, data.get("password", ""))
    except Conflict as e:
        return _page(request, "invite.html", {"inv": inv, "token": token, "error": str(e), "title": "Accept invite"}, 400)
    resp = _go(request, home_url(a, a.accounts.user_by_id(uid)))
    _set_session(request, resp, a, uid)
    return resp


@router.get("/account", response_class=HTMLResponse)
def account_page(request: Request):
    _server_only(request)
    if current_user(request) is None:
        raise AuthRequired
    return _page(request, "account.html", {"title": "Account"})


@router.post("/account/password")
async def account_password(request: Request):
    a = _server_only(request)
    user = current_user(request)
    if user is None:
        raise AuthRequired
    data = await read_form(request)
    try:
        if not await run_in_threadpool(a.accounts.authenticate, user["email"], data.get("current", "")):
            raise Conflict("current password is incorrect")
        if data.get("password") != data.get("password2"):
            raise Conflict("new passwords do not match")
        a.accounts.set_password(user["id"], data.get("password", ""))  # also signs out every session
    except Conflict as e:
        return _page(request, "account.html", {"error": str(e), "title": "Account"}, 400)
    resp = _go(request, "/account")
    _set_session(request, resp, a, user["id"])
    return resp


# -- organization home + settings ------------------------------------------------------------------------

@router.get("/o/{org}/")
def org_home(request: Request, org: OrgCtx = Depends(resolve_org)):
    a = get_auth(request)
    ps = a.accounts.projects(org.org_id)
    return RedirectResponse(f"/o/{org.org_slug}/p/{ps[0]['slug']}/" if ps else f"/o/{org.org_slug}/settings/projects", status_code=303)


@router.get("/o/{org}/settings")
def settings_home(request: Request, org: OrgCtx = Depends(resolve_org)):
    """General first, as in Logfire (local mode has no General page)."""
    return RedirectResponse(f"/o/{org.org_slug}/settings/{'projects' if get_auth(request).local else 'organization'}", status_code=303)


def _settings(request: Request, org: OrgCtx, section: str, ctx: dict | None = None, error: str | None = None, status: int = 200):
    a = get_auth(request)
    base = {"section": section, "error": error, "title": "Settings", "can_admin": role_at_least(org.role, "admin"),
            "is_owner": org.role == "owner", "org": org, "roles": ROLES, "local": a.local, "base": "", "tq": "",
            "endpoint": f"{request.url.scheme}://{request.url.hostname}:{a.config.otlp_port}"}
    if section == "organization":
        from .sso import configured

        base["sso"] = {"configured": configured(a.config), "issuer": a.config.oidc_issuer, "require": a.accounts.require_sso(org.org_id),
                       "default_org": a.config.oidc_default_org, "default_role": a.config.oidc_default_role}
    resp = _page(request, "settings.html", {**base, **(ctx or {})}, status)
    return resp


def _projects_ctx(a: Auth, org: OrgCtx) -> dict:
    return {"projects": [dict(p) for p in a.accounts.projects(org.org_id)]}


@router.get("/o/{org}/settings/projects", response_class=HTMLResponse)
def projects_page(request: Request, org: OrgCtx = Depends(resolve_org)):
    return _settings(request, org, "projects", _projects_ctx(get_auth(request), org))


@router.post("/o/{org}/settings/projects")
async def project_create(request: Request, org: OrgCtx = Depends(resolve_org)):
    a = get_auth(request)
    need(org, "admin")
    data = await read_form(request)
    try:
        p = a.accounts.create_project(org.org_id, data.get("name", ""))
    except Conflict as e:
        return _settings(request, org, "projects", _projects_ctx(a, org), str(e), 409)
    flash = None
    if not a.local:  # a first write token, shown once on the new project's empty page
        flash = "token~" + a.accounts.create_token(p["id"], "write", "first token")[1]
    return _go(request, f"/o/{org.org_slug}/p/{p['slug']}/", flash)


@router.post("/o/{org}/settings/projects/{slug}/delete")
async def project_delete(request: Request, slug: str, org: OrgCtx = Depends(resolve_org)):
    a = get_auth(request)
    need(org, "admin")
    await read_form(request)
    p = a.accounts.project(org.org_id, slug)
    if p is None:
        raise HTTPException(404, "not found")
    a.accounts.delete_project(p["id"])
    return _go(request, f"/o/{org.org_slug}/settings/projects")


def _tokens_ctx(a: Auth, org: OrgCtx, slug: str | None, request: Request) -> dict:
    ps = a.accounts.projects(org.org_id)
    proj = next((p for p in ps if p["slug"] == slug), None) if slug else (ps[0] if ps else None)
    if slug and proj is None:
        raise HTTPException(404, "not found")
    return {"projects": [dict(p) for p in ps], "project": dict(proj) if proj else None,
            "tokens": [dict(t) for t in a.accounts.tokens(proj["id"])] if proj else [], "flash": pop_flash(request)}


@router.get("/o/{org}/settings/tokens", response_class=HTMLResponse)
def tokens_page(request: Request, project: str | None = None, org: OrgCtx = Depends(resolve_org)):
    a = _server_only(request)
    need(org, "admin")
    resp = _settings(request, org, "tokens", _tokens_ctx(a, org, project, request))
    resp.delete_cookie(FLASH_COOKIE, path="/")
    return resp


@router.post("/o/{org}/settings/tokens")
async def token_create(request: Request, org: OrgCtx = Depends(resolve_org)):
    a = _server_only(request)
    need(org, "admin")
    data = await read_form(request)
    p = a.accounts.project(org.org_id, data.get("project", ""))
    if p is None:
        raise HTTPException(404, "not found")
    try:
        days = int(data.get("expires_days", "0")) if data.get("expires_days", "0").isdigit() else 0
        _, token = a.accounts.create_token(p["id"], data.get("kind", "write"), data.get("name", ""), int(time.time()) + days * 86400 if days > 0 else None)
    except Conflict as e:
        return _settings(request, org, "tokens", _tokens_ctx(a, org, p["slug"], request), str(e), 400)
    return _go(request, f"/o/{org.org_slug}/settings/tokens?project={quote(p['slug'])}", "token~" + token)


@router.post("/o/{org}/settings/tokens/{token_id}/revoke")
async def token_revoke(request: Request, token_id: int, org: OrgCtx = Depends(resolve_org)):
    a = _server_only(request)
    need(org, "admin")
    data = await read_form(request)
    p = a.accounts.project(org.org_id, data.get("project", ""))  # the token id only counts inside this org's project
    if p is None:
        raise HTTPException(404, "not found")
    a.accounts.revoke_token(p["id"], token_id)
    return _go(request, f"/o/{org.org_slug}/settings/tokens?project={quote(p['slug'])}")


# -- retention: per-project data-retention settings (issue #27 step A) --------------------------------------
def _human_bytes(n: int) -> str:
    v = float(n)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if v < 1024:
            return f"{v:.0f} {unit}" if unit == "B" else f"{v:.1f} {unit}"
        v /= 1024
    return f"{v:.1f} TiB"


def _retention_ctx(a: Auth, org: OrgCtx, slug: str | None, request: Request) -> dict:
    ps = a.accounts.projects(org.org_id)
    proj = next((p for p in ps if p["slug"] == slug), None) if slug else (ps[0] if ps else None)
    if slug and proj is None:
        raise HTTPException(404, "not found")
    info = None
    if proj:
        from .api import get_store_for

        store = get_store_for(request.app)
        parts = store.partitions(proj["id"])
        days, error_days, max_bytes = store.project_retention(proj["id"])
        info = {"shards": len(parts), "used": _human_bytes(sum(p["bytes"] for p in parts)),
                "days": f"{days} days" if days else None,
                "error_days": f"{error_days} days" if error_days else None,
                "max_bytes": _human_bytes(max_bytes) if max_bytes else None}
    cfg = a.config
    return {"projects": [dict(p) for p in ps], "project": dict(proj) if proj else None, "info": info,
            "defaults": {"days": f"{cfg.retention_days} days" if cfg.retention_days else None,
                         "error_days": f"{cfg.retention_error_days} days" if cfg.retention_error_days else None,
                         "max_bytes": _human_bytes(cfg.max_bytes) if cfg.max_bytes else None},
            "defaults_raw": {"days": cfg.retention_days, "error_days": cfg.retention_error_days, "max_bytes": cfg.max_bytes},
            "flash": pop_flash(request)}


@router.get("/o/{org}/settings/retention", response_class=HTMLResponse)
def retention_page(request: Request, project: str | None = None, org: OrgCtx = Depends(resolve_org)):
    # readable by any member (like the projects page), and it works in local mode too
    a = get_auth(request)
    return _settings(request, org, "retention", _retention_ctx(a, org, project, request))


def _retention_values(data: dict[str, str]) -> tuple[int | None, int | None, int | None]:
    """Form values -> (days, error_days, max_bytes); a blank field means 'server default'."""
    out = []
    for name in ("days", "error_days", "max_bytes"):
        v = data.get(name, "").strip()
        if not v:
            out.append(None)
            continue
        try:
            n = int(v)
        except ValueError:
            raise Conflict(f"{name.replace('_', ' ')} must be a whole number") from None
        if n < 1:
            raise Conflict(f"{name.replace('_', ' ')} must be at least 1")
        out.append(n)
    return tuple(out)


@router.post("/o/{org}/settings/retention")
async def retention_save(request: Request, org: OrgCtx = Depends(resolve_org)):
    a = get_auth(request)
    need(org, "admin")
    data = await read_form(request)
    p = a.accounts.project(org.org_id, data.get("project", ""))
    if p is None:
        raise HTTPException(404, "not found")
    try:
        days, error_days, max_bytes = _retention_values(data)
    except Conflict as e:
        return _settings(request, org, "retention", _retention_ctx(a, org, p["slug"], request), str(e), 400)
    from .api import get_store_for

    get_store_for(request.app).set_project_retention(p["id"], days, error_days, max_bytes)
    return _go(request, f"/o/{org.org_slug}/settings/retention?project={quote(p['slug'])}")


def _members_ctx(a: Auth, org: OrgCtx, request: Request) -> dict:
    return {"members": [dict(m) for m in a.accounts.members(org.org_id)], "flash": pop_flash(request)}


def _may_set(actor: str, target: str | None, new: str | None) -> bool:
    """Admins manage members, viewers... but only an owner touches owners or makes one."""
    return actor == "owner" or (actor == "admin" and target != "owner" and new != "owner")


@router.get("/o/{org}/settings/members", response_class=HTMLResponse)
def members_page(request: Request, org: OrgCtx = Depends(resolve_org)):
    a = _server_only(request)
    need(org, "admin")
    resp = _settings(request, org, "members", _members_ctx(a, org, request))
    resp.delete_cookie(FLASH_COOKIE, path="/")
    return resp


@router.post("/o/{org}/settings/members")
async def member_add(request: Request, org: OrgCtx = Depends(resolve_org)):
    a = _server_only(request)
    need(org, "admin")
    data = await read_form(request)
    email, role, temp = data.get("email", "").strip().lower(), data.get("role", "member"), data.get("password", "")
    try:
        if role not in ROLES or not _may_set(org.role, None, role):
            raise Conflict("you cannot assign that role")
        if temp and len(temp) < MIN_PASSWORD:
            raise Conflict(f"password must be at least {MIN_PASSWORD} characters")
        user = a.accounts.user_by_email(email)
        # Same response whether or not the email has an account (no account enumeration): an existing user is
        # added directly and its password never touched; the invite link shown in that case is simply unused.
        if user is not None:
            a.accounts.add_member(org.org_id, user["id"], role)
        elif temp:
            uid = await run_in_threadpool(a.accounts.create_user, email, temp, True)
            a.accounts.add_member(org.org_id, uid, role)
        if temp:
            return _go(request, f"/o/{org.org_slug}/settings/members")
        token = a.accounts.create_invite(org.org_id, email, role)
    except Conflict as e:
        return _settings(request, org, "members", _members_ctx(a, org, request), str(e), 400)
    return _go(request, f"/o/{org.org_slug}/settings/members", "invite~" + token)


@router.post("/o/{org}/settings/members/{user_id}/role")
async def member_role(request: Request, user_id: int, org: OrgCtx = Depends(resolve_org)):
    a = _server_only(request)
    need(org, "admin")
    data = await read_form(request)
    cur, new = a.accounts.role_of(user_id, org.org_id), data.get("role", "")
    if cur is None:
        raise HTTPException(404, "not found")
    try:
        if new not in ROLES or not _may_set(org.role, cur, new):
            raise Conflict("you cannot change that member")
        a.accounts.set_role(org.org_id, user_id, new)
    except Conflict as e:
        return _settings(request, org, "members", _members_ctx(a, org, request), str(e), 400)
    return _go(request, f"/o/{org.org_slug}/settings/members")


@router.post("/o/{org}/settings/members/{user_id}/remove")
async def member_remove(request: Request, user_id: int, org: OrgCtx = Depends(resolve_org)):
    a = _server_only(request)
    need(org, "admin")
    await read_form(request)
    cur = a.accounts.role_of(user_id, org.org_id)
    if cur is None:
        raise HTTPException(404, "not found")
    try:
        if not _may_set(org.role, cur, None):
            raise Conflict("you cannot remove that member")
        a.accounts.remove_member(org.org_id, user_id)
    except Conflict as e:
        return _settings(request, org, "members", _members_ctx(a, org, request), str(e), 400)
    return _go(request, f"/o/{org.org_slug}/settings/members")


@router.get("/o/{org}/settings/organization", response_class=HTMLResponse)
def organization_page(request: Request, org: OrgCtx = Depends(resolve_org)):
    _server_only(request)
    return _settings(request, org, "organization")


@router.post("/o/{org}/settings/organization")
async def organization_rename(request: Request, org: OrgCtx = Depends(resolve_org)):
    a = _server_only(request)
    need(org, "owner")
    data = await read_form(request)
    try:
        a.accounts.rename_org(org.org_id, data.get("name", ""))
    except Conflict as e:
        return _settings(request, org, "organization", None, str(e), 400)
    return _go(request, f"/o/{org.org_slug}/settings/organization")


@router.post("/o/{org}/settings/organization/sso")
async def organization_sso(request: Request, org: OrgCtx = Depends(resolve_org)):
    from .sso import configured

    a = _server_only(request)
    need(org, "owner")
    data = await read_form(request)
    on = data.get("require_sso") == "1"
    if on and not configured(a.config):
        return _settings(request, org, "organization", None, "SSO is not configured on this server (set OIDC_ISSUER and OIDC_CLIENT_ID)", 400)
    a.accounts.set_require_sso(org.org_id, on)
    return _go(request, f"/o/{org.org_slug}/settings/organization")


@router.post("/o/{org}/settings/organization/delete")
async def organization_delete(request: Request, org: OrgCtx = Depends(resolve_org)):
    a = _server_only(request)
    need(org, "owner")
    data = await read_form(request)
    if data.get("confirm") != org.org_slug:
        return _settings(request, org, "organization", None, "type the organization slug to confirm", 400)
    a.accounts.delete_org(org.org_id)
    return _go(request, "/")


# -- audit log and roles reference ---------------------------------------------------------------------------
@router.get("/o/{org}/settings/audit", response_class=HTMLResponse)
def audit_page(request: Request, action: str = "", org: OrgCtx = Depends(resolve_org)):
    need(org, "admin")
    from . import audit
    from .api import get_store_for

    a = get_auth(request)
    events = audit.recent(get_store_for(request.app), org.org_id, 300, action[:40])
    return _page(request, "audit.html", {"section": "audit", "org": org, "can_admin": True, "is_owner": org.role == "owner", "local": a.local, "base": "", "tq": "",
                                         "events": events, "action": action[:40], "title": "Audit log", "error": None})


@router.get("/o/{org}/settings/roles", response_class=HTMLResponse)
def roles_page(request: Request, org: OrgCtx = Depends(resolve_org)):
    a = get_auth(request)
    return _page(request, "roles.html", {"section": "roles", "org": org, "can_admin": role_at_least(org.role, "admin"), "is_owner": org.role == "owner", "local": a.local,
                                         "base": "", "tq": "", "roles": ROLES, "title": "Roles", "error": None})
