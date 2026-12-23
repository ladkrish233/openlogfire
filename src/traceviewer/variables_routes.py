"""Managed variables: the pages (list, one variable with its versions and rollout) and GET /api/variables/<name> for apps."""

from __future__ import annotations

import json
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import variables
from .api import get_store
from .auth import Scope, need, read_form, resolve_scope, ui_scope
from .store import Store
from .tenancy import role_at_least
from .ui import _theme, templates

router = APIRouter()


def _who(scope: Scope) -> str:
    return scope.user["email"] if scope.user else "local"


def _back(scope: Scope, name: str = "") -> RedirectResponse:
    return RedirectResponse(f"{scope.base}/variables{'/' + quote(name) if name else ''}{scope.tq}", 303)


def _call(fn, *a):
    try:
        r = fn(*a)
    except variables.VariableError as e:
        raise HTTPException(e.status, str(e)) from None
    if r is None:
        raise HTTPException(404, "variable not found")
    return r


@router.get("/variables", response_class=HTMLResponse)
def variables_page(request: Request, theme: str = "", q: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    rows = [r for r in variables.list_all(store, scope.project_id) if not q or q.lower() in r["name"].lower()]
    return templates.TemplateResponse(request, "variables.html", {"theme": _theme(theme), "rows": rows, "q": q, "kinds": variables.KINDS})


@router.post("/variables")
async def create_variable(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    d = await read_form(request)
    v = _call(variables.create, store, scope.project_id, d.get("name"), d.get("kind"), d.get("value", ""), d.get("description", ""), _who(scope))
    return _back(scope, v["name"])


@router.get("/variables/{name}", response_class=HTMLResponse)
def variable_page(request: Request, name: str, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    v = variables.get(store, scope.project_id, name)
    if v is None:
        raise HTTPException(404, "variable not found")
    for x in v["versions"]:
        x["pretty"] = json.dumps(json.loads(x["value"]), indent=2, ensure_ascii=False)
    return templates.TemplateResponse(request, "variable.html", {"theme": _theme(theme), "v": v, "can_admin": role_at_least(scope.role, "admin")})


@router.post("/variables/{name}/versions")
async def new_version(request: Request, name: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    d = await read_form(request)
    _call(variables.add_version, store, scope.project_id, name, d.get("value", ""), _who(scope))
    return _back(scope, name)


@router.post("/variables/{name}/live")
async def make_live(request: Request, name: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    d = await read_form(request)
    try:
        version = int(d.get("version", ""))
    except ValueError:
        raise HTTPException(422, "version must be a number") from None
    _call(variables.set_live, store, scope.project_id, name, version)
    return _back(scope, name)


@router.post("/variables/{name}/rollout")
async def rollout(request: Request, name: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    d = await read_form(request)
    try:
        version = int(d.get("version") or 0) or None
    except ValueError:
        raise HTTPException(422, "version must be a number") from None
    _call(variables.set_rollout, store, scope.project_id, name, version, d.get("pct", 0))
    return _back(scope, name)


@router.post("/variables/{name}/delete")
async def delete_variable(request: Request, name: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    await read_form(request)
    if not variables.delete(store, scope.project_id, name):
        raise HTTPException(404, "variable not found")
    return _back(scope)


@router.get("/api/variables/{name}")
def read_variable(name: str, key: str = "", store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> dict:
    """For apps: a read token (or a session) gets the value this key should see."""
    r = variables.resolve(store, scope.project_id, name, key[:200])
    if r is None:
        raise HTTPException(404, "variable not found")
    return r
