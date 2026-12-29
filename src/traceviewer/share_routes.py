"""Share a trace by link. Traces are private; sharing is a per-trace opt-in by a member, the link is a long random token, anyone with it
sees a read-only copy of the full trace view (as Logfire shares it: the span tree and each span's details, message bodies included),
and "Stop sharing" kills it at once. Nothing outside that trace is reachable from the link: no service statistics, no links to other
traces, no custom panels."""

from __future__ import annotations

import json
import secrets
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .api import get_store
from .auth import Scope, need, read_form, ui_scope
from .ui import _span_ctx
from .store import Store
from .ui import _hex, _rows, _theme, templates

router = APIRouter()  # project-scoped: create / revoke
public = APIRouter()  # no login: view by token


def share_token(store: Store, project_id: int, trace_hex: str) -> str | None:  # noqa: D103
    with store.catalog() as c:
        r = c.execute("SELECT token FROM trace_shares WHERE project_id = ? AND trace_id = ?", (project_id, trace_hex)).fetchone()
    return r[0] if r else None


@router.post("/traces/{trace_id}/share")
async def create_share(request: Request, trace_id: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    await read_form(request)  # checks the CSRF token
    if not store.get_trace(scope.project_id, _hex(trace_id)):
        raise HTTPException(404, "trace not found")
    if share_token(store, scope.project_id, trace_id) is None:
        with store.catalog() as c:
            c.execute("INSERT INTO trace_shares (token, project_id, trace_id, created_at) VALUES (?, ?, ?, ?)",
                      (secrets.token_urlsafe(24), scope.project_id, trace_id, int(time.time())))
    return RedirectResponse(f"{scope.base}/traces/{trace_id}{scope.tq}", 303)


@router.post("/traces/{trace_id}/unshare")
async def stop_share(request: Request, trace_id: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    await read_form(request)
    with store.catalog() as c:
        c.execute("DELETE FROM trace_shares WHERE project_id = ? AND trace_id = ?", (scope.project_id, trace_id))
    return RedirectResponse(f"{scope.base}/traces/{trace_id}{scope.tq}", 303)


def _shared(store: Store, token: str):
    with store.catalog() as c:
        r = c.execute("SELECT project_id, trace_id FROM trace_shares WHERE token = ?", (token,)).fetchone()
    spans = store.get_trace(r[0], _hex(r[1])) if r else None
    if not spans:
        raise HTTPException(404, "this link is not valid any more")
    return r[0], r[1], spans


def _private(resp):
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@public.get("/share/{token}", response_class=HTMLResponse)
def view_share(request: Request, token: str, theme: str = "", store: Store = Depends(get_store)):
    _, trace_hex, spans = _shared(store, token)
    rows, total = _rows(spans, True)
    first = next((x["span"].span_id.hex() for x in rows), None)
    return _private(templates.TemplateResponse(request, "share.html", {"theme": _theme(theme), "trace_id": trace_hex, "rows": rows, "total_ns": total,
                                                                       "token": token, "first": first}))


@public.get("/share/{token}/spans/{span_id}", response_class=HTMLResponse)
def view_share_span(request: Request, token: str, span_id: str, store: Store = Depends(get_store)):
    """One span's details for the shared view: the same panel as Live, read-only, limited to this trace."""
    pid, trace_hex, _ = _shared(store, token)
    scope = Scope(project_id=pid, project_slug="", project_name="", org_id=0, org_slug="", org_name="", role=None)
    ctx = _span_ctx(trace_hex, span_id, store, scope, standalone=True)  # 404 for a span outside this trace
    ctx.update(stats=None, ds_list=[], panel_links=[], span_url="", can_write=False, base="", tq="")
    return _private(templates.TemplateResponse(request, "span_fragment.html", ctx))
