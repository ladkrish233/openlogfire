"""Phase 3 pages: prompts, evals, alerts and webhooks. Routes live under /o/<org>/p/<project>/ like the other pages; every POST goes
through ``read_form`` (CSRF) and a role check (member for prompts, admin for evals/alerts/webhooks); lookups are scoped by project."""

from __future__ import annotations

import json
import re
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import alerts, datasets, evals, netguard, prompts
from .api import get_jobs_for, get_store
from .auth import Scope, get_auth, need, read_form, ui_scope
from .jobs import BadJob
from .store import Store
from .tenancy import role_at_least
from .ui import _theme, templates

router = APIRouter()
HOOK_COOKIE = "olf_hook"
_HOOK = re.compile(r"whsec_[A-Za-z0-9_\-]{10,80}")
ERRORS = (prompts.PromptError, evals.EvalError, alerts.AlertError, netguard.Blocked)


def _try(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except ERRORS as e:
        raise HTTPException(getattr(e, "status", 422), str(e)) from None


def _go(scope: Scope, path: str, resp=None):
    return RedirectResponse(f"{scope.base}{path}{scope.tq}", 303)


def _who(scope: Scope) -> str:
    return scope.user["email"] if scope.user else "local"


# -- prompts ----------------------------------------------------------------------------------------------
@router.get("/prompts", response_class=HTMLResponse)
def prompts_page(request: Request, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    return templates.TemplateResponse(request, "prompts.html", {"prompts": prompts.list_all(store, scope.project_id), "theme": _theme(theme)})


def _template_of(data: dict):
    kind, text = data.get("kind", "text"), data.get("template", "")
    if kind == "chat":
        try:
            return kind, json.loads(text)
        except ValueError:
            raise HTTPException(422, "a chat template is a JSON list of {role, content}") from None
    return kind, text


def _labels(data: dict) -> list[str]:
    return [x for x in re.split(r"[,\s]+", data.get("labels", "")) if x]


@router.post("/prompts")
async def create_prompt_form(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    data = await read_form(request)
    kind, tpl = _template_of(data)
    v = _try(prompts.create_version, store, scope.project_id, data.get("name", "").strip(), kind, tpl, data.get("message", ""), _who(scope), _labels(data))
    return _go(scope, f"/prompts/{quote(v['name'])}")


@router.get("/prompts/{name}", response_class=HTMLResponse)
def prompt_page(request: Request, name: str, a: int | None = None, b: int | None = None, theme: str = "", store: Store = Depends(get_store),
                scope: Scope = Depends(ui_scope)):
    vs = prompts.versions(store, scope.project_id, name)
    if not vs:
        raise HTTPException(404, "prompt not found")
    d = prompts.diff(store, scope.project_id, name, a, b) if a and b else None
    if a and b and d is None:
        raise HTTPException(404, "version not found")
    latest = vs[0]
    prefill = json.dumps(latest["template"], indent=2) if latest["type"] == "chat" else latest["template"]
    return templates.TemplateResponse(request, "prompt.html", {
        "name": name, "versions": vs, "latest": latest, "prefill": prefill, "diff": d, "a": a, "b": b,
        "can_admin": role_at_least(scope.role, "admin"), "theme": _theme(theme)})


@router.post("/prompts/{name}")
async def new_version_form(request: Request, name: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    data = await read_form(request)
    if prompts.get(store, scope.project_id, name) is None:
        raise HTTPException(404, "prompt not found")
    kind, tpl = _template_of(data)
    _try(prompts.create_version, store, scope.project_id, name, kind, tpl, data.get("message", ""), _who(scope), _labels(data))
    return _go(scope, f"/prompts/{quote(name)}")


@router.post("/prompts/{name}/labels")
async def move_label_form(request: Request, name: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    data = await read_form(request)
    try:
        ver = int(data.get("version", ""))
    except ValueError:
        raise HTTPException(422, "choose a version") from None
    if _try(prompts.set_label, store, scope.project_id, name, data.get("label", "").strip(), ver) is None:
        raise HTTPException(404, "prompt not found")
    return _go(scope, f"/prompts/{quote(name)}")


@router.post("/prompts/{name}/labels/{label}/delete")
async def delete_label_form(request: Request, name: str, label: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    await read_form(request)
    if not prompts.delete_label(store, scope.project_id, name, label):
        raise HTTPException(404, "label not found")
    return _go(scope, f"/prompts/{quote(name)}")


@router.post("/prompts/{name}/delete")
async def delete_prompt_form(request: Request, name: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    await read_form(request)
    if not prompts.delete(store, scope.project_id, name):
        raise HTTPException(404, "prompt not found")
    return _go(scope, "/prompts")


# -- evals ------------------------------------------------------------------------------------------------
@router.get("/evals", response_class=HTMLResponse)
def evals_page(request: Request, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    try:
        configured = evals.judge_config(store, scope.project_id) is not None
    except evals.EvalError:
        configured = False
    jobs = [j for j in get_jobs_for(request.app).list(scope.project_id, 50) if j["kind"] == "run_eval"][:10]
    return templates.TemplateResponse(request, "evals.html", {
        "evals": evals.list_all(store, scope.project_id), "datasets": datasets.list_all(store, scope.project_id), "configured": configured,
        "jobs": jobs, "can_admin": role_at_least(scope.role, "admin"), "theme": _theme(theme)})


@router.post("/evals")
async def create_eval_form(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    d = await read_form(request)
    try:
        rate = float(d.get("sample_rate") or 1)
    except ValueError:
        raise HTTPException(422, "sample rate must be a number") from None
    flt = {k: v.strip() for k, v in (("service", d.get("service", "")), ("tag", d.get("tag", "")), ("q", d.get("q", ""))) if v.strip()}
    if d.get("error_only"):
        flt["error_only"] = True
    _try(evals.create, store, scope.project_id, {"name": d.get("name"), "judge_prompt": d.get("judge_prompt"), "score_type": d.get("score_type"),
                                                 "sample_rate": rate, "filter": flt, "model": d.get("model", "")})
    return _go(scope, "/evals")


@router.post("/evals/{eval_id}/toggle")
async def toggle_eval_form(request: Request, eval_id: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    d = await read_form(request)
    if _try(evals.set_enabled, store, scope.project_id, eval_id, d.get("enabled") == "1") is None:
        raise HTTPException(404, "eval not found")
    return _go(scope, "/evals")


@router.post("/evals/{eval_id}/delete")
async def delete_eval_form(request: Request, eval_id: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    await read_form(request)
    if not evals.delete(store, scope.project_id, eval_id):
        raise HTTPException(404, "eval not found")
    return _go(scope, "/evals")


@router.post("/evals/{eval_id}/run")
async def run_eval_form(request: Request, eval_id: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    """Run an eval over a dataset of this project now (a job; the page lists its progress)."""
    need(scope, "admin")
    d = await read_form(request)
    if evals.get(store, scope.project_id, eval_id) is None:
        raise HTTPException(404, "eval not found")
    try:
        params = {"eval_id": eval_id, "mode": "dataset", "dataset_id": int(d.get("dataset_id", ""))}
    except ValueError:
        raise HTTPException(422, "choose a dataset") from None
    try:
        get_jobs_for(request.app).submit("run_eval", scope.project_id, params)
    except BadJob as e:
        raise HTTPException(429 if "too many" in str(e) else 422, str(e)) from None
    return _go(scope, "/evals")


# -- alerts and webhooks ----------------------------------------------------------------------------------
@router.get("/alerts", response_class=HTMLResponse)
def alerts_page(request: Request, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    secret = request.cookies.get(HOOK_COOKIE, "")
    resp = templates.TemplateResponse(request, "alerts.html", {
        "rules": alerts.list_rules(store, scope.project_id), "hooks": alerts.list_webhooks(store, scope.project_id),
        "deliveries": alerts.deliveries(store, scope.project_id, 30), "metrics": alerts.METRICS, "kinds": alerts.KINDS, "secret": secret if _HOOK.fullmatch(secret) else None,
        "can_admin": role_at_least(scope.role, "admin"), "theme": _theme(theme)})
    if secret:
        resp.delete_cookie(HOOK_COOKIE, path="/")
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _num(d: dict, k: str, default: str, what: str) -> float:
    try:
        return float(d.get(k) or default)
    except ValueError:
        raise HTTPException(422, f"{what} must be a number") from None


@router.post("/alerts")
async def create_rule_form(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    d = await read_form(request)
    if d.get("type") == "sql":
        _try(alerts.create_rule, store, scope.project_id, {"name": d.get("name"), "sql": d.get("sql"), "sql_window": d.get("sql_window") or "1h",
                                                          "interval_min": d.get("interval_min") or 5, "cooldown_s": int(_num(d, "cooldown_h", "1", "cooldown") * 3600)})
        return _go(scope, "/alerts")
    _try(alerts.create_rule, store, scope.project_id, {
        "name": d.get("name"), "metric": d.get("metric"), "op": d.get("op", ">"), "threshold": _num(d, "threshold", "", "threshold"),
        "window_s": int(_num(d, "window_h", "1", "window") * 3600), "cooldown_s": int(_num(d, "cooldown_h", "1", "cooldown") * 3600)})
    return _go(scope, "/alerts")


@router.post("/alerts/{rule_id}/delete")
async def delete_rule_form(request: Request, rule_id: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    await read_form(request)
    if not alerts.delete_rule(store, scope.project_id, rule_id):
        raise HTTPException(404, "alert rule not found")
    return _go(scope, "/alerts")


@router.post("/alerts/{rule_id}/toggle")
async def toggle_rule_form(request: Request, rule_id: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    d = await read_form(request)
    if not alerts.set_rule_enabled(store, scope.project_id, rule_id, d.get("enabled") == "1"):
        raise HTTPException(404, "alert rule not found")
    return _go(scope, "/alerts")


@router.post("/webhooks")
async def create_webhook_form(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    d = await read_form(request)
    h = _try(alerts.create_webhook, store, scope.project_id, d.get("name"), d.get("url"), d.get("kind") or "webhook")
    resp = _go(scope, "/alerts")
    if h["secret"]:
        resp.set_cookie(HOOK_COOKIE, h["secret"], max_age=600, httponly=True, samesite="lax", path="/", secure=get_auth(request).config.cookie_secure)
    return resp


@router.post("/webhooks/{hook_id}/delete")
async def delete_webhook_form(request: Request, hook_id: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    await read_form(request)
    if not alerts.delete_webhook(store, scope.project_id, hook_id):
        raise HTTPException(404, "webhook not found")
    return _go(scope, "/alerts")


@router.post("/webhooks/{hook_id}/test")
async def test_webhook_form(request: Request, hook_id: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    await read_form(request)
    if alerts.send_test(store, scope.project_id, hook_id, scope.org_slug, scope.project_slug) is None:
        raise HTTPException(404, "webhook not found")
    return _go(scope, "/alerts")  # the delivery log on that page shows the outcome
