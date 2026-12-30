"""Experiments: JSON API and pages (list + new run, detail with per-item results, compare two runs). Reading needs a session or the project's
read token; starting a run needs the member role (or a write token); deleting needs admin. Every id is scoped to the project."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import datasets, experiments
from .api import get_store, json_body
from .auth import Scope, need, read_form, resolve_scope, ui_scope, writer_scope
from .gateway import Gateway, GatewayError
from .gateway_routes import get_gateway
from .store import Store
from .tenancy import role_at_least
from .ui import _theme, templates

router = APIRouter()


def _x(fn, *a):
    try:
        return fn(*a)
    except experiments.ExperimentError as e:
        raise HTTPException(e.status, str(e)) from None


def _need(store: Store, scope: Scope, eid: int) -> dict:
    e = experiments.get(store, scope.project_id, eid)
    if e is None:
        raise HTTPException(404, "experiment not found")
    return e


@router.get("/api/experiments")
def api_list(store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> list[dict]:
    return experiments.list_all(store, scope.project_id)


@router.post("/api/experiments", status_code=201)
async def api_create(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope), gw: Gateway = Depends(get_gateway)) -> dict:
    return _x(experiments.create, store, gw, scope.project_id, await json_body(request))


@router.get("/api/experiments/{eid}")
def api_get(eid: int, store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> dict:
    e = _need(store, scope, eid)
    return {**e, **experiments.summary(store, eid), "results": experiments.results(store, scope.project_id, eid)}


@router.delete("/api/experiments/{eid}", status_code=204)
def api_delete(eid: int, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)):
    need(scope, "admin")
    if not experiments.delete(store, scope.project_id, eid):
        raise HTTPException(404, "experiment not found")


@router.get("/experiments", response_class=HTMLResponse)
def page_list(request: Request, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope), gw: Gateway = Depends(get_gateway)):
    try:
        models = gw.model_names(scope.project_id)
    except GatewayError:
        models = []
    return templates.TemplateResponse(request, "experiments.html", {
        "theme": _theme(theme), "items": experiments.list_all(store, scope.project_id), "code_runs": experiments.code_runs(store, scope.project_id), "datasets": datasets.list_all(store, scope.project_id), "models": models,
        "can_run": role_at_least(scope.role, "member"), "can_admin": role_at_least(scope.role, "admin"), "msg": (request.query_params.get("msg") or "")[:200]})


@router.post("/experiments")
async def page_create(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope), gw: Gateway = Depends(get_gateway)):
    form = await read_form(request)
    need(scope, "member")
    try:
        did = int(form.get("dataset_id") or 0)
    except ValueError:
        did = 0
    e = _x(experiments.create, store, gw, scope.project_id, {**form, "dataset_id": did})
    return RedirectResponse(f"{scope.base}/experiments/{e['id']}{scope.tq}", 303)


@router.get("/experiments/compare", response_class=HTMLResponse)
def page_compare(request: Request, a: int = 0, b: int = 0, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    runs = experiments.list_all(store, scope.project_id)
    ea, eb = (experiments.get(store, scope.project_id, a) if a else None), (experiments.get(store, scope.project_id, b) if b else None)
    if (a and ea is None) or (b and eb is None):
        raise HTTPException(404, "experiment not found")
    rows = []
    if ea and eb:
        if ea["dataset_id"] != eb["dataset_id"]:
            raise HTTPException(422, "compare two runs of the same dataset")
        ra, rb = {r["item_id"]: r for r in experiments.results(store, scope.project_id, a)}, {r["item_id"]: r for r in experiments.results(store, scope.project_id, b)}
        rows = [{"a": ra[i], "b": rb.get(i, {})} for i in ra]
    return templates.TemplateResponse(request, "experiment_compare.html", {
        "theme": _theme(theme), "runs": runs, "a": ea, "b": eb, "rows": rows, "sa": experiments.summary(store, a) if ea else None, "sb": experiments.summary(store, b) if eb else None})


@router.get("/experiments/code/{trace_id}/{span_id}", response_class=HTMLResponse)
def page_code_run(request: Request, trace_id: str, span_id: str, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    run, cases = experiments.code_run(store, scope.project_id, trace_id.lower(), span_id.lower())
    if run is None:
        raise HTTPException(404, "experiment not found (runs from code are listed for 90 days)")
    return templates.TemplateResponse(request, "experiment_code.html", {"theme": _theme(theme), "r": run, "cases": cases})


@router.get("/experiments/{eid}", response_class=HTMLResponse)
def page_detail(request: Request, eid: int, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    e = _need(store, scope, eid)
    return templates.TemplateResponse(request, "experiment.html", {
        "theme": _theme(theme), "e": e, "s": experiments.summary(store, eid), "rows": experiments.results(store, scope.project_id, eid), "can_admin": role_at_least(scope.role, "admin")})


@router.post("/experiments/{eid}/delete")
async def page_delete(eid: int, request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    await read_form(request)
    need(scope, "admin")
    if not experiments.delete(store, scope.project_id, eid):
        raise HTTPException(404, "experiment not found")
    return RedirectResponse(f"{scope.base}/experiments{scope.tq}", 303)
