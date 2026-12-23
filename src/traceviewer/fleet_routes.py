"""Fleet management page: Overview, SDKs, Collectors."""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from . import fleet
from .api import get_store
from .auth import Scope, ui_scope
from .explore_routes import _ingest_url
from .store import Store
from .ui import _theme, templates

router = APIRouter()
TABS = ("overview", "sdks", "collectors")


@router.get("/fleet", response_class=HTMLResponse)
def fleet_page(request: Request, tab: str = "overview", theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    tab = tab if tab in TABS else "overview"
    now = time.time()
    sdks = fleet.clients(store, scope.project_id, "7d", now)
    cols = fleet.collectors(store, scope.project_id, int((now - 7 * 86400) * 1e9), now)
    return templates.TemplateResponse(request, "fleet.html", {
        "theme": _theme(theme), "tab": tab, "sdks": sdks, "cols": cols, "vol": fleet.volume(store, scope.project_id, now),
        "issues": sum(len(x["issues"]) for x in sdks + cols), "live": sum(1 for x in sdks + cols if x["health"] == "live"), "endpoint": _ingest_url(request)})
