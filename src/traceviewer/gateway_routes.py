"""Gateway HTTP surface. Callers use the project's *write token* as the OpenAI ``api_key`` and
``<viewer>/o/<org>/p/<project>/gateway/v1`` (or ``<viewer>/gateway/v1`` with a token) as the ``base_url``; the provider key stays on the
server. The health page and API are per project (read) with the check-now action for admins."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse

from . import gateway, gateway_models
from .api import get_store, json_body
from .auth import Scope, need, read_form, resolve_scope, ui_scope, writer_scope
from .gateway import Gateway, GatewayError
from .gateway_models import ModelError
from .store import Store
from .ui import _theme, templates

router = APIRouter()


def get_gateway(request: Request) -> Gateway:
    app = request.app
    if getattr(app.state, "gateway", None) is None:
        app.state.gateway = Gateway(get_store(request), getattr(app.state, "ingest", None))
    return app.state.gateway


def _error(e: GatewayError) -> JSONResponse:
    h = {"Retry-After": str(e.retry_after)} if e.retry_after else {}
    return JSONResponse({"error": {"message": str(e), "type": "gateway_error"}}, e.status, headers=h)


async def _proxy(request: Request, path: str, scope: Scope, gw: Gateway):
    meta = {"traceparent": request.headers.get("traceparent"), "user": request.headers.get("x-openlogfire-user"),
            "session": request.headers.get("x-openlogfire-session")}
    try:
        r = await run_in_threadpool(gw.handle, scope.project_id, path, await request.body(), meta)
    except GatewayError as e:
        return _error(e)
    if r.stream is not None:
        return StreamingResponse(r.stream, r.status, r.headers)
    return Response(r.body, r.status, headers=r.headers)


@router.post("/gateway/v1/chat/completions")
async def chat_completions(request: Request, scope: Scope = Depends(writer_scope), gw: Gateway = Depends(get_gateway)):
    return await _proxy(request, "chat/completions", scope, gw)


@router.post("/gateway/v1/embeddings")
async def embeddings(request: Request, scope: Scope = Depends(writer_scope), gw: Gateway = Depends(get_gateway)):
    return await _proxy(request, "embeddings", scope, gw)


@router.get("/gateway/v1/models")
def models(scope: Scope = Depends(writer_scope), gw: Gateway = Depends(get_gateway)):
    try:
        names = gw.model_names(scope.project_id)
    except GatewayError as e:
        return _error(e)
    return {"object": "list", "data": [{"id": n, "object": "model", "owned_by": "openlogfire"} for n in names]}


def _rows(store: Store, scope: Scope) -> list[dict]:
    rows = gateway.health_rows(store, scope.project_id)
    if scope.role not in ("owner", "admin"):  # provider hosts are for admins; others see the model name
        for r in rows:
            r["target"] = r["target"].split("@", 1)[0]
    return rows


@router.get("/api/gateway/health")
def health(store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> list[dict]:
    return _rows(store, scope)


@router.post("/api/gateway/health/check")
async def check_now(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> dict:
    need(scope, "admin")
    try:
        return {"results": await run_in_threadpool(gateway.check_now, store, scope.project_id)}
    except GatewayError as e:
        raise HTTPException(e.status, str(e)) from None


def _when(ts) -> str:
    from . import timefmt
    return timefmt.strf(ts, "%Y-%m-%d %H:%M %Z")


templates.env.filters["utc"] = _when


TABS = {"overview": "", "providers": "/providers", "models": "/models", "limits": "/limits", "health": "/health"}


def _page(request: Request, theme: str, store: Store, scope: Scope, tab: str):
    admin = scope.role in ("owner", "admin")
    try:
        cfg, problem = gateway.effective_config(store, scope.project_id), None
    except GatewayError as e:
        cfg, problem = {"models": []}, str(e)
    creds, models, rows = gateway_models.list_credentials(store, scope.project_id, admin), gateway_models.list_models(store, scope.project_id, admin), _rows(store, scope)
    with store.catalog() as c:
        u = c.execute("SELECT usd, calls FROM gateway_spend WHERE project_id = ? AND day = ?", (scope.project_id, gateway._day(time.time()))).fetchone()
    latest: dict[str, dict] = {}
    for r in rows:  # newest first: the first row per target is its current state
        latest.setdefault(r["target"], r)
    stats = {"providers": len(creds), "models": len({m["name"] for m in models} | {d["name"] for d in cfg["models"] if d["name"] != "*"}), "calls": u["calls"] if u else 0,
             "spend": u["usd"] if u else 0.0, "ok": sum(1 for r in latest.values() if r["ok"]), "bad": sum(1 for r in latest.values() if not r["ok"])}
    return templates.TemplateResponse(request, "gateway.html", {
        "tab": tab, "gw_tab": tab, "rows": rows, "names": sorted({d["name"] for d in cfg["models"]}), "configured": bool(cfg["models"]), "problem": problem, "stats": stats,
        "limits": {k: cfg.get(k) for k in ("rpm", "daily_budget_usd", "cache_ttl_s", "retries")} if cfg["models"] else {},
        "can_check": admin, "theme": _theme(theme), "models": models, "credentials": creds, "presets": gateway_models.PRESETS,
        "hours": gateway.health_hours(store, scope.project_id), "mine": gateway.project_limits(store, scope.project_id), "use": gateway.usage(store, scope.project_id),
        "eff": {k: cfg.get(k) for k in gateway.LIMIT_KEYS} if cfg["models"] else {k: 0 for k in gateway.LIMIT_KEYS}, "api_base": f"{scope.base}/gateway/v1", "checked": request.query_params.get("checked"),
        "msg": (request.query_params.get("msg") or "")[:300]})


@router.get("/gateway", response_class=HTMLResponse)
def gateway_page(request: Request, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    return _page(request, theme, store, scope, "overview")


@router.get("/gateway/providers", response_class=HTMLResponse)
def gateway_providers(request: Request, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    return _page(request, theme, store, scope, "providers")


@router.get("/gateway/models", response_class=HTMLResponse)
def gateway_models_page(request: Request, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    return _page(request, theme, store, scope, "models")


@router.get("/gateway/limits", response_class=HTMLResponse)
def gateway_limits_page(request: Request, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    return _page(request, theme, store, scope, "limits")


@router.get("/gateway/health", response_class=HTMLResponse)
def gateway_health_page(request: Request, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    return _page(request, theme, store, scope, "health")


@router.post("/gateway/check")
async def gateway_check(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    await read_form(request)
    need(scope, "admin")
    try:
        res = await run_in_threadpool(gateway.check_now, store, scope.project_id)
    except GatewayError as e:
        raise HTTPException(e.status, str(e)) from None
    return RedirectResponse(f"{scope.base}/gateway/health{scope.tq}{'&' if scope.tq else '?'}checked={len(res)}", 303)


# -- models: add / test / remove (admins) --------------------------------------------------------------------
def _gw(fn, *a):
    try:
        return fn(*a)
    except (GatewayError, ModelError) as e:
        raise HTTPException(e.status, str(e)) from None


@router.get("/api/gateway/models")
def api_models(store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> list[dict]:
    return gateway_models.list_models(store, scope.project_id, scope.role in ("owner", "admin"))


@router.post("/api/gateway/models", status_code=201)
async def api_add_model(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> dict:
    need(scope, "admin")
    body = await json_body(request)
    return _gw(gateway_models.add_model, store, scope.project_id, body)


@router.delete("/api/gateway/models/{model_id}", status_code=204)
def api_remove_model(model_id: int, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)):
    need(scope, "admin")
    if not gateway_models.remove_model(store, scope.project_id, model_id):
        raise HTTPException(404, "model not found")


@router.post("/api/gateway/models/{model_id}/test")
async def api_test_model(model_id: int, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> dict:
    need(scope, "admin")
    r = await run_in_threadpool(gateway.probe_model, store, scope.project_id, model_id)
    if r is None:
        raise HTTPException(404, "model not found")
    return r


def _back(scope: Scope, msg: str = "", tab: str = ""):
    sep = "&" if scope.tq else "?"
    return RedirectResponse(f"{scope.base}/gateway{TABS.get(tab, '')}{scope.tq}{sep + 'msg=' + quote(msg) if msg else ''}", 303)


@router.post("/gateway/models")
async def ui_add_model(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    form = await read_form(request)
    need(scope, "admin")
    m = _gw(gateway_models.add_model, store, scope.project_id, form)
    return _back(scope, f"Added {m['name']}. Use Test to check the key and URL.", "models")


@router.post("/gateway/models/{model_id}/delete")
async def ui_remove_model(model_id: int, request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    await read_form(request)
    need(scope, "admin")
    if not gateway_models.remove_model(store, scope.project_id, model_id):
        raise HTTPException(404, "model not found")
    return _back(scope, "Model removed.", "models")


@router.post("/gateway/models/{model_id}/test")
async def ui_test_model(model_id: int, request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    await read_form(request)
    need(scope, "admin")
    r = await run_in_threadpool(gateway.probe_model, store, scope.project_id, model_id)
    if r is None:
        raise HTTPException(404, "model not found")
    return _back(scope, f"{r['target']}: ok, {r['latency_ms']} ms" if r["ok"] else f"{r['target']}: FAILED - {r['error']}", "models")


# -- credentials (admins) --------------------------------------------------------------------------------------
@router.get("/api/gateway/credentials")
def api_credentials(store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> list[dict]:
    return gateway_models.list_credentials(store, scope.project_id, scope.role in ("owner", "admin"))


@router.post("/api/gateway/credentials", status_code=201)
async def api_add_credential(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> dict:
    need(scope, "admin")
    return _gw(gateway_models.add_credential, store, scope.project_id, await json_body(request))


@router.post("/api/gateway/credentials/{cid}/key")
async def api_rotate_credential(cid: int, request: Request, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> dict:
    need(scope, "admin")
    if not _gw(gateway_models.rotate_credential, store, scope.project_id, cid, (await json_body(request)).get("key")):
        raise HTTPException(404, "credential not found")
    return {"ok": True}


@router.delete("/api/gateway/credentials/{cid}", status_code=204)
def api_remove_credential(cid: int, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)):
    need(scope, "admin")
    if not _gw(gateway_models.remove_credential, store, scope.project_id, cid):
        raise HTTPException(404, "credential not found")


@router.post("/gateway/credentials")
async def ui_add_credential(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    form = await read_form(request)
    need(scope, "admin")
    c = _gw(gateway_models.add_credential, store, scope.project_id, form)
    return _back(scope, f"Saved credential {c['name']} (the key is encrypted). Now add a model that uses it.", "providers")


@router.post("/gateway/credentials/{cid}/rotate")
async def ui_rotate_credential(cid: int, request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    form = await read_form(request)
    need(scope, "admin")
    if not _gw(gateway_models.rotate_credential, store, scope.project_id, cid, form.get("key")):
        raise HTTPException(404, "credential not found")
    return _back(scope, "Key replaced.", "providers")


@router.post("/gateway/credentials/{cid}/delete")
async def ui_remove_credential(cid: int, request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    await read_form(request)
    need(scope, "admin")
    if not _gw(gateway_models.remove_credential, store, scope.project_id, cid):
        raise HTTPException(404, "credential not found")
    return _back(scope, "Credential removed.", "providers")


# -- health interval (admins) ----------------------------------------------------------------------------------
@router.get("/api/gateway/settings")
def api_settings(store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> dict:
    return {"health_hours": gateway.health_hours(store, scope.project_id)}


@router.post("/api/gateway/settings")
async def api_set_settings(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> dict:
    need(scope, "admin")
    return {"health_hours": _gw(gateway.set_health_hours, store, scope.project_id, (await json_body(request)).get("health_hours"))}


@router.post("/gateway/settings")
async def ui_settings(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    form = await read_form(request)
    need(scope, "admin")
    h = _gw(gateway.set_health_hours, store, scope.project_id, form.get("health_hours"))
    return _back(scope, "Automatic health checks are off." if h == 0 else f"The health check will run every {h:g} hours.", "health")


# -- limits (admins) -------------------------------------------------------------------------------------------
@router.get("/api/gateway/limits")
def api_limits(store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> dict:
    try:
        eff = {k: gateway.effective_config(store, scope.project_id).get(k) for k in gateway.LIMIT_KEYS}
    except GatewayError:
        eff = {k: None for k in gateway.LIMIT_KEYS}
    return {"limits": gateway.project_limits(store, scope.project_id), "effective": eff, "usage": gateway.usage(store, scope.project_id)}


@router.post("/api/gateway/limits")
async def api_set_limits(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> dict:
    need(scope, "admin")
    return {"limits": _gw(gateway.set_limits, store, scope.project_id, await json_body(request))}


@router.post("/gateway/limits")
async def ui_set_limits(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    form = await read_form(request)
    need(scope, "admin")
    _gw(gateway.set_limits, store, scope.project_id, form)
    return _back(scope, "Limits saved.", "limits")
