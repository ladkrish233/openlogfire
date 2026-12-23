"""Frontend page (browser monitoring): applications, and Overview / Web Vitals / Requests / Errors over their events."""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import rum
from .api import get_store
from .auth import Scope, need, read_form, ui_scope
from .explore_routes import WINDOW_LABELS, WINDOW_SECS, _ingest_url
from .store import Store
from .tenancy import role_at_least
from .ui import _theme, templates

router = APIRouter()
TABS = ("overview", "vitals", "requests", "errors")


@router.get("/frontend", response_class=HTMLResponse)
def frontend_page(request: Request, tab: str = "overview", app: int = 0, window: str = "7d", theme: str = "",
                  store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    tab = tab if tab in TABS else "overview"
    window = window if window in WINDOW_SECS else "7d"
    apps = rum.list_apps(store, scope.project_id)
    data = rum.summary(store, scope.project_id, app or None, int((time.time() - WINDOW_SECS[window]) * 1e9)) if apps else None
    return templates.TemplateResponse(request, "frontend.html", {
        "theme": _theme(theme), "tab": tab, "apps": apps, "app": app, "window": window, "window_labels": {k: v for k, v in WINDOW_LABELS.items() if k in WINDOW_SECS},
        "d": data, "can_admin": role_at_least(scope.role, "admin"), "endpoint": _ingest_url(request) + "/v1/browser",
        "script": str(request.base_url).rstrip("/") + "/static/olf-browser.js", "vitals": rum.VITALS})


@router.post("/frontend/apps")
async def create_app(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    d = await read_form(request)
    try:
        a = rum.create_app(store, scope.project_id, d.get("name"), d.get("origins", ""))
    except rum.RumError as e:
        raise HTTPException(e.status, str(e)) from None
    return RedirectResponse(f"{scope.base}/frontend{scope.tq}{'&' if scope.tq else '?'}app={a['id']}", 303)


@router.post("/frontend/apps/{app_id}/delete")
async def delete_app(request: Request, app_id: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    await read_form(request)
    if not rum.delete_app(store, scope.project_id, app_id):
        raise HTTPException(404, "application not found")
    return RedirectResponse(f"{scope.base}/frontend{scope.tq}", 303)
