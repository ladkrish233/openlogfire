"""Agent Sandboxes page and API."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse

from . import sandbox
from .api import get_store, json_body
from .auth import Scope, need, read_form, resolve_scope, ui_scope
from .store import Store
from .tenancy import role_at_least
from .ui import _theme, templates

router = APIRouter()


@router.get("/sandboxes", response_class=HTMLResponse)
def sandboxes_page(request: Request, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    return templates.TemplateResponse(request, "sandboxes.html", {
        "theme": _theme(theme), "configured": bool(sandbox.image()), "image": sandbox.image(), "on": sandbox.enabled(store, scope.project_id),
        "runs": sandbox.recent(store, scope.project_id), "can_admin": role_at_least(scope.role, "admin"), "env": sandbox.IMAGE_ENV,
        "timeout": sandbox.TIMEOUT_S})


@router.post("/sandboxes/enable")
async def enable(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    d = await read_form(request)
    if not sandbox.image():
        raise HTTPException(409, f"set {sandbox.IMAGE_ENV} on the server first")
    sandbox.set_enabled(store, scope.project_id, d.get("on") != "0")
    return RedirectResponse(f"{scope.base}/sandboxes{scope.tq}", 303)


@router.post("/api/sandbox/run")
async def run_code(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> dict:
    """``{"code": "print(1)"}`` -> ``{stdout, stderr, exit_code, ms, timed_out}``. Members and above."""
    need(scope, "member")
    b = await json_body(request)
    try:
        return await run_in_threadpool(sandbox.run, store, scope.project_id, b.get("code"), scope.user["email"] if scope.user else "local")
    except sandbox.SandboxError as e:
        raise HTTPException(e.status, str(e)) from None
