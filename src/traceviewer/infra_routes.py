"""Infrastructure page: Docker container health, Docker security findings and API health probes. Docker data is host-wide, so only
admins see it; probes belong to the project (anyone with read access sees them, admins change them)."""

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
TABS = ("containers", "security", "api")


def _go(scope: Scope, tab: str) -> RedirectResponse:
    return RedirectResponse(f"{scope.base}/infrastructure{scope.tq}{'&' if scope.tq else '?'}tab={tab}", 303)


@router.get("/infrastructure", response_class=HTMLResponse)
def infrastructure(request: Request, tab: str = "containers", theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    tab = tab if tab in TABS else "containers"
    admin = role_at_least(scope.role, "admin")
    boxes, found, docker_error = [], [], None
    if admin and tab in ("containers", "security"):
        try:
            raw = dockerwatch.inspect_all()
            boxes, found = dockerwatch.statuses(raw), dockerwatch.findings(raw)
        except dockerwatch.DockerError as e:
            docker_error = str(e)
    return templates.TemplateResponse(request, "infrastructure.html", {
        "theme": _theme(theme), "tab": tab, "can_admin": admin, "boxes": boxes, "found": found, "docker_error": docker_error,
        "probes": infra.list_probes(store, scope.project_id), "alert_project": infra.alert_project(store) is not None})


@router.get("/api/infra/stats")
def container_stats(scope: Scope = Depends(resolve_scope)) -> dict:
    """Live CPU/memory of running containers (admins only; sampling takes about a second per batch of 8)."""
    need(scope, "admin")
    try:
        ids = [c["Id"] for c in dockerwatch._get("/containers/json")]
        return dockerwatch.stats_all(ids)
    except dockerwatch.DockerError as e:
        raise HTTPException(503, str(e)) from None


@router.post("/infrastructure/probes")
async def add_probe(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    d = await read_form(request)
    try:
        infra.create_probe(store, scope.project_id, d)
    except infra.InfraError as e:
        raise HTTPException(e.status, str(e)) from None
    return _go(scope, "api")


@router.post("/infrastructure/probes/{probe_id}/check")
async def check_probe(request: Request, probe_id: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    await read_form(request)
    p = infra.get_probe(store, scope.project_id, probe_id)
    if p is None:
        raise HTTPException(404, "probe not found")
    infra.run_probe(store, p)
    return _go(scope, "api")


@router.post("/infrastructure/probes/{probe_id}/delete")
async def remove_probe(request: Request, probe_id: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    await read_form(request)
    if not infra.delete_probe(store, scope.project_id, probe_id):
        raise HTTPException(404, "probe not found")
    return _go(scope, "api")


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
