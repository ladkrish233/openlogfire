"""Annotation queues, like Logfire's: pick an agent and step through its recent runs, rating each Pass or Fail with an optional
comment. A rating is an ordinary score named "annotation" on the trace (boolean), so it shows up next to the other scores."""

from __future__ import annotations

import csv
import io
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from urllib.parse import quote

from .api import get_store
from .auth import Scope, need, read_form, ui_scope
from .explore_routes import AGENTS_SQL, _agent_runs_sql, _rows
from .store import Store
from .ui import _hex, _span_ctx, _theme, templates

router = APIRouter()
NAME = "annotation"


def _who(scope: Scope) -> str:
    return scope.user["email"] if scope.user else "local"


@router.get("/annotations", response_class=HTMLResponse)
def annotations_page(request: Request, theme: str = "", verdict: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    agents = sorted(_rows(store, scope, AGENTS_SQL, "7d"), key=lambda r: -(r["runs"] or 0))
    recent = store.recent_scores(scope.project_id, NAME, 100)
    if verdict in ("pass", "fail"):
        recent = [r for r in recent if bool(r["value"]) == (verdict == "pass")]
    return templates.TemplateResponse(request, "annotations.html", {"theme": _theme(theme), "agents": agents, "recent": recent, "verdict": verdict})


@router.get("/annotations/agent/{name:path}/export.csv")
def export_annotations(name: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    """This agent's annotations (newest first) as CSV: trace, verdict, comment, reviewer, time."""
    traces = {r["trace_id"] for r in _rows(store, scope, _agent_runs_sql(name), "all")}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["trace_id", "verdict", "comment", "reviewer", "annotated_at"])
    for s in store.recent_scores(scope.project_id, NAME, 10_000):
        if s["trace_id"] in traces:
            w.writerow([s["trace_id"], "pass" if s["value"] else "fail", s["comment"] or "", s["author"] or "",
                        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(s["created_at"]))])
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in name)[:60] or "agent"
    return Response(buf.getvalue(), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="annotations-{safe}.csv"'})


@router.get("/annotations/agent/{name:path}", response_class=HTMLResponse)
def annotate_run(request: Request, name: str, i: int = 0, trace: str = "", theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    runs = _rows(store, scope, _agent_runs_sql(name), "7d")
    if trace and not any(r["trace_id"] == trace for r in runs):  # an older run picked from the agent page: widen to all time
        runs = _rows(store, scope, _agent_runs_sql(name), "all")
    if not runs:
        raise HTTPException(404, "no runs for this agent in the last 7 days")
    if trace:
        i = next((k for k, r in enumerate(runs) if r["trace_id"] == trace), i)
    i = max(0, min(i, len(runs) - 1))
    run = runs[i]
    spans = store.get_trace(scope.project_id, _hex(run["trace_id"]))
    agent = next((s for s in spans if s.operation_name == "invoke_agent" or s.semantic_kind == "agent"), spans[0] if spans else None)
    if agent is None:
        raise HTTPException(404, "trace not found")
    ctx = _span_ctx(run["trace_id"], agent.span_id.hex(), store, scope)
    mine = [s for s in store.list_scores(scope.project_id, _hex(run["trace_id"])) if s["name"] == NAME and s["author"] == _who(scope)]
    return templates.TemplateResponse(request, "annotate.html", {**ctx, "theme": _theme(theme), "agent": name, "i": i, "n": len(runs), "run": run,
                                                                 "current": mine[-1] if mine else None})


@router.post("/annotations/agent/{name:path}/rate")
async def rate_run(request: Request, name: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "member")
    d = await read_form(request)
    verdict, tid = d.get("verdict"), d.get("trace_id", "")
    if verdict not in ("pass", "fail"):
        raise HTTPException(422, "verdict must be pass or fail")
    try:
        i = int(d.get("i", 0))
    except ValueError:
        raise HTTPException(422, "i must be a number") from None
    trace = _hex(tid)
    for s in store.list_scores(scope.project_id, trace):  # one verdict per reviewer and run: a new one replaces the old
        if s["name"] == NAME and s["author"] == _who(scope):
            store.delete_score(scope.project_id, trace, s["id"])
    got = store.add_score(scope.project_id, trace, name=NAME, data_type="boolean", value=verdict == "pass",
                          comment=(d.get("comment") or "").strip()[:2000] or None, source="ui", author=_who(scope))
    if got is None:
        raise HTTPException(404, "trace not found")
    return RedirectResponse(f"{scope.base}/annotations/agent/{quote(name)}{scope.tq}{'&' if scope.tq else '?'}i={i + 1}", 303)
