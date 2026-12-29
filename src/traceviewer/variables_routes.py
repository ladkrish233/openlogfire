"""Managed variables: the pages (list, one variable with its versions and rollout) and GET /api/variables/<name> for apps."""

from __future__ import annotations

import json
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import variables
from .api import get_store
from .api import json_body
from .auth import Scope, need, read_form, resolve_scope, ui_scope, writer_scope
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
    return templates.TemplateResponse(request, "variables.html", {"theme": _theme(theme), "rows": rows, "q": q, "kinds": variables.KINDS,
                                                                  "types": variables.list_types(store, scope.project_id)})


@router.post("/variables")
async def create_variable(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    d = await read_form(request)
    v = _call(variables.create, store, scope.project_id, d.get("name"), d.get("kind"), d.get("value", ""), d.get("description", ""), _who(scope), d.get("type_name", ""))
    return _back(scope, v["name"])


# -- Types: reusable JSON schemas (registered before /variables/{name} so "types" is not taken for a variable) --
@router.get("/variables/types", response_class=HTMLResponse)
def types_page(request: Request, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    rows = variables.list_types(store, scope.project_id)
    for r in rows:
        r["pretty"] = json.dumps(json.loads(r["schema"]), indent=2) if r["schema"] else ""
    return templates.TemplateResponse(request, "variable_types.html", {"theme": _theme(theme), "rows": rows, "new": False,
                                                                       "can_admin": role_at_least(scope.role, "admin")})


@router.get("/variables/types/new", response_class=HTMLResponse)
def new_type_page(request: Request, theme: str = "", scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    return templates.TemplateResponse(request, "variable_types.html", {"theme": _theme(theme), "rows": [], "new": True})


@router.post("/variables/types")
async def create_type(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    d = await read_form(request)
    _call(variables.save_type, store, scope.project_id, d.get("name"), d.get("description", ""), d.get("schema", ""))
    return RedirectResponse(f"{scope.base}/variables/types{scope.tq}", 303)


@router.post("/variables/types/{name}/delete")
async def delete_type(request: Request, name: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    await read_form(request)
    if not _call(variables.delete_type, store, scope.project_id, name):
        raise HTTPException(404, "type not found")
    return RedirectResponse(f"{scope.base}/variables/types{scope.tq}", 303)


@router.post("/api/variables/types")
async def push_types(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> dict:
    """For code: ``{"types": [{"name", "description", "json_schema"}]}`` creates or updates each type (a write token works),
    e.g. from Pydantic: ``{"name": M.__name__, "json_schema": M.model_json_schema()}``."""
    need(scope, "member")
    b = await json_body(request)
    items = b.get("types") if isinstance(b.get("types"), list) else [b]
    if not items or len(items) > 100:
        raise HTTPException(422, "send 1-100 types")
    saved = [_call(variables.save_type, store, scope.project_id, t.get("name"), t.get("description", ""), t.get("json_schema", t.get("schema")), "sdk", True)
             for t in items if isinstance(t, dict)]
    return {"types": [t["name"] for t in saved]}


@router.get("/variables/{name}", response_class=HTMLResponse)
def variable_page(request: Request, name: str, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    v = variables.get(store, scope.project_id, name)
    if v is None:
        raise HTTPException(404, "variable not found")
    for x in v["versions"]:
        x["pretty"] = json.dumps(json.loads(x["value"]), indent=2, ensure_ascii=False)
    rules = json.loads(v.get("overrides") or "[]")
    return templates.TemplateResponse(request, "variable.html", {"theme": _theme(theme), "v": v, "can_admin": role_at_least(scope.role, "admin"),
                                                                 "rules": rules, "ops": list(variables.OPS)})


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


@router.post("/variables/{name}/overrides")
async def overrides(request: Request, name: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    """Add or remove an override rule (form: action=add with attribute/op/value/version, or action=remove with index)."""
    need(scope, "member")
    d = await read_form(request)
    v = variables.get(store, scope.project_id, name)
    if v is None:
        raise HTTPException(404, "variable not found")
    rules = json.loads(v.get("overrides") or "[]")
    if d.get("action") == "remove":
        try:
            rules.pop(int(d.get("index", "")))
        except (ValueError, IndexError):
            raise HTTPException(422, "no such rule") from None
    else:
        rules.append({"conditions": [{"attribute": d.get("attribute", ""), "op": d.get("op", "equals"), "value": d.get("value", "")}], "version": d.get("version")})
    _call(variables.set_overrides, store, scope.project_id, name, rules)
    return _back(scope, name)


@router.post("/variables/{name}/delete")
async def delete_variable(request: Request, name: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    await read_form(request)
    if not variables.delete(store, scope.project_id, name):
        raise HTTPException(404, "variable not found")
    return _back(scope)


@router.get("/api/variables/{name}")
def read_variable(request: Request, name: str, key: str = "", store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> dict:
    """For apps: a read token (or a session) gets the value this key should see. Attributes for override rules come as
    ``attr.<name>=value`` query parameters (e.g. ?key=u1&attr.plan=enterprise)."""
    attrs = {k[5:]: v[:200] for k, v in request.query_params.items() if k.startswith("attr.") and len(k) <= 205}
    r = variables.resolve(store, scope.project_id, name, key[:200], attrs or None)
    if r is None:
        raise HTTPException(404, "variable not found")
    return r
