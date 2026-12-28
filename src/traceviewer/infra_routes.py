"""The Docker page (container health and resource use; host-wide, so admins only) and SLOs."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import dockerwatch, infra, slos
from .api import get_store
from .auth import Scope, need, read_form, resolve_scope, ui_scope
from .store import Store
from .tenancy import role_at_least
from .ui import _theme, templates

router = APIRouter()


@router.get("/infrastructure", response_class=HTMLResponse)
def infrastructure(request: Request, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    tab = "containers"  # Logfire's Docker page has no tabs
    admin = role_at_least(scope.role, "admin")
    boxes, found, docker_error = [], [], None
    if admin:
        try:
            raw = dockerwatch.inspect_all()
            boxes, found = dockerwatch.statuses(raw), dockerwatch.findings(raw)
        except dockerwatch.DockerError as e:
            docker_error = str(e)
    return templates.TemplateResponse(request, "infrastructure.html", {
        "theme": _theme(theme), "tab": tab, "can_admin": admin, "boxes": boxes, "found": found, "docker_error": docker_error,
        "alert_project": infra.alert_project(store) is not None})


@router.get("/api/infra/stats")
def container_stats(scope: Scope = Depends(resolve_scope)) -> dict:
    """Live CPU/memory of running containers (admins only; sampling takes about a second per batch of 8)."""
    need(scope, "admin")
    try:
        ids = [c["Id"] for c in dockerwatch._get("/containers/json")]
        return dockerwatch.stats_all(ids)
    except dockerwatch.DockerError as e:
        raise HTTPException(503, str(e)) from None


@router.get("/slos", response_class=HTMLResponse)
def slos_page(request: Request, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    rows = [slos.status(store, scope.project_id, s) for s in slos.list_all(store, scope.project_id)]
    return templates.TemplateResponse(request, "slos.html", {"theme": _theme(theme), "rows": rows, "can_admin": role_at_least(scope.role, "admin"),
                                                             "fast": slos.FAST_BURN})


@router.post("/slos")
async def add_slo(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    d = await read_form(request)
    try:
        slos.create(store, scope.project_id, d)
    except slos.SloError as e:
        raise HTTPException(e.status, str(e)) from None
    return RedirectResponse(f"{scope.base}/slos{scope.tq}", 303)


@router.post("/slos/{slo_id}/delete")
async def delete_slo(request: Request, slo_id: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    await read_form(request)
    if not slos.delete(store, scope.project_id, slo_id):
        raise HTTPException(404, "SLO not found")
    return RedirectResponse(f"{scope.base}/slos{scope.tq}", 303)
