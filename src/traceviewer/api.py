"""Read API: JSON endpoints over the store read queries (ticket #19)."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from . import dashboards, datasets
from .auth import Scope, get_auth, need, resolve_scope, writer_scope
from .models import SessionSummary, Span, TraceFilter, TraceSummary
from .store import Store

router = APIRouter(prefix="/api")


def get_store(request: Request) -> Store:
    # Lazy so importing/creating the app never touches the DB file.
    return get_store_for(request.app)


def get_store_for(app) -> Store:
    if getattr(app.state, "store", None) is None:
        app.state.store = Store(app.state.config.db_path)
    return app.state.store


def get_jobs_for(app):
    from .jobs import JobRunner

    if getattr(app.state, "jobs", None) is None:
        app.state.jobs = JobRunner(get_store_for(app), ttl_s=app.state.config.job_ttl_s)
    return app.state.jobs


def _hex(value: str) -> bytes:
    try:
        return bytes.fromhex(value)
    except ValueError:
        raise HTTPException(422, f"invalid hex id: {value!r}") from None


class TraceSummaryOut(BaseModel):
    trace_id: str
    root_name: str | None
    service_name: str | None
    session_id: str | None
    root_semantic_kind: str | None
    start_ns: int | None
    end_ns: int | None
    duration_ns: int | None
    span_count: int
    error_count: int
    tokens_in: int | None
    tokens_out: int | None
    cost: float | None
    user_id: str | None = None

    @classmethod
    def of(cls, t: TraceSummary) -> TraceSummaryOut:
        return cls(**{**_fields(t), "trace_id": t.trace_id.hex()})


def _fields(obj) -> dict:
    return {s: getattr(obj, s) for s in obj.__slots__}


class TracePage(BaseModel):
    items: list[TraceSummaryOut]
    total: int | None  # only with ?count=1: counting is a scan, so it is opt-in
    limit: int
    offset: int
    next_cursor: str | None = None  # pass as ?cursor= for the next page (keyset, no OFFSET)


class SpanNode(BaseModel):
    span_id: str
    name: str | None
    semantic_kind: str | None
    operation_name: str | None
    model: str | None
    start_ns: int | None
    end_ns: int | None
    duration_ns: int | None
    error: bool
    tokens_in: int | None
    tokens_out: int | None
    cost: float | None
    children: list[SpanNode] = []


class TraceDetail(BaseModel):
    summary: TraceSummaryOut
    roots: list[SpanNode]


class SessionOut(BaseModel):
    session_id: str
    trace_count: int
    span_count: int
    start_ns: int | None
    end_ns: int | None
    error_count: int


class SessionDetail(BaseModel):
    session: SessionOut
    traces: list[TraceSummaryOut]


class SpanContent(BaseModel):
    span_id: str
    content: str


def _node(s: Span) -> SpanNode:
    dur = None if s.start_ns is None or s.end_ns is None else s.end_ns - s.start_ns
    return SpanNode(
        span_id=s.span_id.hex(), name=s.name, semantic_kind=s.semantic_kind,
        operation_name=s.operation_name, model=s.model, start_ns=s.start_ns,
        end_ns=s.end_ns, duration_ns=dur, error=bool(s.error),
        tokens_in=s.tokens_in, tokens_out=s.tokens_out, cost=s.cost,
    )


def build_tree(spans: list[Span]) -> list[SpanNode]:
    """Nest spans by parent; spans whose parent is absent become roots."""
    nodes = {s.span_id: _node(s) for s in spans}
    roots: list[SpanNode] = []
    for s in spans:  # store order is start_ns, so children stay ordered
        parent = nodes.get(s.parent_span_id) if s.parent_span_id else None
        (parent.children if parent else roots).append(nodes[s.span_id])
    return roots


def _cursor(t: TraceSummary) -> str:
    return f"{t.start_ns}.{t.trace_id.hex()}"


def _parse_cursor(c: str) -> tuple[int, bytes]:
    try:
        ns, tid = c.split(".")
        return int(ns), bytes.fromhex(tid)
    except ValueError:
        raise HTTPException(422, "invalid cursor") from None


def _cursor(t: TraceSummary) -> str:
    return f"{t.start_ns if t.start_ns is not None else 0}.{t.trace_id.hex()}"


def _parse_cursor(c: str) -> tuple[int, bytes]:
    try:
        ns, tid = c.split(".")
        return int(ns), bytes.fromhex(tid)
    except ValueError:
        raise HTTPException(422, "invalid cursor") from None


@router.get("/traces", response_model=TracePage)
def list_traces(
    store: Store = Depends(get_store),
    scope: Scope = Depends(resolve_scope),
    start_ns: int | None = None,
    end_ns: int | None = None,
    service: str | None = None,
    error_only: bool = False,
    q: str | None = None,
    user: str | None = None,
    tag: str | None = None,
    session: str | None = None,
    score: str | None = None,
    score_min: float | None = None,
    score_max: float | None = None,
    score_label: str | None = None,
    sort: Literal["score_desc", "score_asc"] | None = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0, le=10_000),
    cursor: str | None = None,
    count: bool = False,
) -> TracePage:
    f = TraceFilter(start_ns, end_ns, service, error_only, q, user_id=user, tag=tag, session_id=session, score_name=score,
                    score_min=score_min, score_max=score_max, score_label=score_label, sort=sort if score else None)
    after = _parse_cursor(cursor) if cursor and not f.sort else None
    # one extra row says whether another page exists, so no COUNT is needed; offset is kept for old callers
    rows = store.list_traces(scope.project_id, f, limit + 1 + (0 if after else offset), after)
    page = (rows if after else rows[offset:])
    more = len(page) > limit
    page = page[:limit]
    return TracePage(items=[TraceSummaryOut.of(t) for t in page], limit=limit, offset=offset,
                     total=store.count_traces(scope.project_id, f) if count else None,
                     next_cursor=_cursor(page[-1]) if more else None)


class UserOut(BaseModel):
    user_id: str
    traces: int
    errors: int
    tokens: int
    cost: float
    last_seen_ns: int | None


@router.get("/users", response_model=list[UserOut])
def list_users(store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope),
               limit: int = Query(500, ge=1, le=5000)) -> list[UserOut]:
    return [UserOut(**u) for u in store.list_users(scope.project_id, limit)]


async def json_body(request: Request) -> dict:
    """The JSON object a write sends. Requiring the JSON content type also keeps cross-site form posts out."""
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "send application/json")
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "invalid JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(422, "body must be a JSON object")
    return body


def author_of(scope: Scope) -> str | None:
    return scope.user["email"] if scope.user else None


@router.post("/traces/{trace_id}/scores", status_code=201)
async def add_score(trace_id: str, request: Request, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> dict:
    """Attach a score (numeric, boolean or categorical) to a trace, or to one span with ``span_id``."""
    body = await json_body(request)
    span = _hex(body["span_id"]) if isinstance(body.get("span_id"), str) else None
    if body.get("source", "api") not in ("api", "eval"):
        raise HTTPException(422, "source must be api or eval")
    try:
        score = store.add_score(scope.project_id, _hex(trace_id), body.get("name"), body.get("data_type"), body.get("value"), body.get("label"),
                                body.get("comment"), body.get("source", "api"), author_of(scope), span)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    if score is None:
        raise HTTPException(404, "trace or span not found")
    return score


@router.get("/traces/{trace_id}/scores")
def list_scores(trace_id: str, store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> list[dict]:
    return store.list_scores(scope.project_id, _hex(trace_id))


@router.delete("/traces/{trace_id}/scores/{score_id}", status_code=204)
def delete_score(trace_id: str, score_id: int, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> None:
    if not store.delete_score(scope.project_id, _hex(trace_id), score_id):
        raise HTTPException(404, "score not found")


@router.get("/traces/{trace_id}", response_model=TraceDetail)
def get_trace(trace_id: str, store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> TraceDetail:
    tid = _hex(trace_id)
    spans = store.get_trace(scope.project_id, tid)
    if not spans:
        raise HTTPException(404, "trace not found")
    summary = store.get_trace_summary(scope.project_id, tid)
    if summary is None:
        raise HTTPException(404, "trace not found")
    return TraceDetail(summary=TraceSummaryOut.of(summary), roots=build_tree(spans))


@router.get("/traces/{trace_id}/spans/{span_id}/content", response_model=SpanContent)
def get_span_content(trace_id: str, span_id: str, store: Store = Depends(get_store),
                     scope: Scope = Depends(resolve_scope)) -> SpanContent:
    sid = _hex(span_id)
    content = store.get_span_content(scope.project_id, _hex(trace_id), sid)
    if content is None:
        raise HTTPException(404, "no content for span")
    return SpanContent(span_id=sid.hex(), content=content)


@router.get("/sessions", response_model=list[SessionOut])
def list_sessions(store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope),
                  limit: int = Query(200, ge=1, le=2000)) -> list[SessionOut]:
    return [SessionOut(**_fields(s)) for s in store.list_sessions(scope.project_id, limit)]


@router.get("/sessions/{session_id}", response_model=SessionDetail)
def get_session(session_id: str, store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> SessionDetail:
    traces = store.get_session(scope.project_id, session_id)
    if not traces:
        raise HTTPException(404, "session not found")
    starts, ends = [t.start_ns for t in traces if t.start_ns is not None], [t.end_ns for t in traces if t.end_ns is not None]
    summary = SessionSummary(session_id, len(traces), sum(t.span_count for t in traces), min(starts, default=None),
                             max(ends, default=None), sum(t.error_count for t in traces))
    return SessionDetail(session=SessionOut(**_fields(summary)),
                         traces=[TraceSummaryOut.of(t) for t in traces])


_MEDIA = {"csv": "text/csv", "json": "application/json"}
DIRECT_EXPORT_MAX = 5000  # items; a bigger dataset exports through a job (POST /jobs, kind export_dataset)


def _ds(call, *a, **kw):
    try:
        return call(*a, **kw)
    except datasets.DatasetError as e:
        raise HTTPException(e.status, str(e)) from None


def _found(x, what: str = "dataset"):
    if x is None:
        raise HTTPException(404, f"{what} not found")
    return x


@router.post("/datasets", status_code=201)
async def create_dataset(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> dict:
    body = await json_body(request)
    return _ds(datasets.create, store, scope.project_id, body.get("name"), body.get("description", ""))


@router.get("/datasets")
def list_datasets(store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> list[dict]:
    return datasets.list_all(store, scope.project_id)


def _dash(call, *a, **kw):
    try:
        return call(*a, **kw)
    except dashboards.DashboardError as e:
        raise HTTPException(e.status, str(e)) from None


@router.get("/dashboards")
def list_dashboards(store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> list[dict]:
    return dashboards.list_all(store, scope.project_id)


@router.post("/dashboards", status_code=201)
async def create_dashboard(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> dict:
    body = await json_body(request)
    return _dash(dashboards.create, store, scope.project_id, body.get("name"), body.get("panels"), body.get("variables"))


@router.get("/dashboards/{dash_id}")
def get_dashboard(dash_id: int, store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> dict:
    return _found(dashboards.get(store, scope.project_id, dash_id), "dashboard")


@router.put("/dashboards/{dash_id}")
async def update_dashboard(dash_id: int, request: Request, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> dict:
    body = await json_body(request)
    return _found(_dash(dashboards.update, store, scope.project_id, dash_id, body.get("name"), body.get("panels"), body.get("variables")), "dashboard")


@router.delete("/dashboards/{dash_id}", status_code=204)
def delete_dashboard(dash_id: int, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> None:
    need(scope, "admin")
    _found(dashboards.delete(store, scope.project_id, dash_id) or None, "dashboard")


@router.get("/datasets/{ds_id}")
def get_dataset(ds_id: int, limit: int = Query(500, ge=1, le=500), after: int = Query(0, ge=0), store: Store = Depends(get_store),
                scope: Scope = Depends(resolve_scope)) -> dict:
    ds = _found(datasets.get(store, scope.project_id, ds_id))
    return {"dataset": ds, "items": datasets.list_items(store, scope.project_id, ds_id, limit, after)}


@router.delete("/datasets/{ds_id}", status_code=204)
def delete_dataset(ds_id: int, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> None:
    need(scope, "admin")
    _found(datasets.delete(store, scope.project_id, ds_id) or None)


@router.post("/datasets/{ds_id}/items", status_code=201)
async def add_dataset_item(ds_id: int, request: Request, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> dict:
    """Add an item; with ``trace_id`` (and optionally ``span_id``) the input and expected output are copied from the trace."""
    b = await json_body(request)
    tr = _hex(b["trace_id"]) if isinstance(b.get("trace_id"), str) else None
    sp = _hex(b["span_id"]) if isinstance(b.get("span_id"), str) else None
    return _found(_ds(datasets.add_item, store, scope.project_id, ds_id, tr, sp, b.get("input"), b.get("expected_output"), b.get("metadata")))


@router.post("/datasets/{ds_id}/import", status_code=201)
async def import_dataset(ds_id: int, request: Request, format: str = "auto", store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> dict:
    """Add items from a CSV, JSON or JSONL body (any content type; up to 5 MB, all rows or none). See docs/features.md."""
    if int(request.headers.get("content-length") or 0) > datasets.IMPORT_MAX_BYTES + 1000:
        raise HTTPException(413, "an import is limited to 5 MB")
    body = (await request.body())[: datasets.IMPORT_MAX_BYTES + 1000].decode("utf-8", "replace")
    return _found(_ds(datasets.import_items, store, scope.project_id, ds_id, body, format))


@router.patch("/datasets/{ds_id}/items/{item_id}")
async def edit_dataset_item(ds_id: int, item_id: int, request: Request, store: Store = Depends(get_store),
                            scope: Scope = Depends(writer_scope)) -> dict:
    b = await json_body(request)
    changes = {k: b[k] for k in ("input", "expected_output") if k in b}
    if not changes:
        raise HTTPException(422, "send input and/or expected_output")
    return _found(_ds(datasets.update_item, store, scope.project_id, ds_id, item_id, **changes), "item")


@router.delete("/datasets/{ds_id}/items/{item_id}", status_code=204)
def delete_dataset_item(ds_id: int, item_id: int, store: Store = Depends(get_store), scope: Scope = Depends(writer_scope)) -> None:
    _found(datasets.delete_item(store, scope.project_id, ds_id, item_id) or None, "item")


@router.get("/datasets/{ds_id}/export")
def export_dataset(ds_id: int, format: str = "json", store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> Response:
    import io

    ds = _found(datasets.get(store, scope.project_id, ds_id))
    if format not in _MEDIA:
        raise HTTPException(422, "format must be json or csv")
    if ds["item_count"] > DIRECT_EXPORT_MAX:
        raise HTTPException(409, f"more than {DIRECT_EXPORT_MAX} items: POST /api/jobs with kind export_dataset and download the result")
    out = io.StringIO()
    _ds(datasets.export, store, scope.project_id, ds_id, format, out)
    return Response(out.getvalue(), media_type=_MEDIA[format], headers={"Content-Disposition": f'attachment; filename="dataset-{ds_id}.{format}"'})


# -- metrics: reads the hourly rollup tables only ---------------------------------------------------------
_INTERVALS = {"hour": 3600, "day": 86400}
MAX_POINTS = 2000


def _when(v: str, name: str) -> int:
    """Epoch seconds (ms/ns are detected by size) or an ISO-8601 timestamp -> epoch seconds."""
    try:
        n = float(v)
        return int(n / 1e9 if n > 1e17 else n / 1e3 if n > 1e11 else n)
    except ValueError:
        pass
    try:
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
        return int((d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp())
    except ValueError:
        raise HTTPException(422, f"{name}: use epoch seconds or ISO-8601") from None


@router.get("/metrics")
def metrics(store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope),
            from_: str | None = Query(None, alias="from"), to: str | None = None, group_by: str = "",
            interval: str = "hour") -> dict:
    from . import rollup

    if interval not in _INTERVALS:
        raise HTTPException(422, f"interval must be one of {', '.join(_INTERVALS)}")
    groups = tuple(g for g in group_by.replace(" ", "").split(",") if g)
    if any(g not in rollup.GROUPS for g in groups) or len(set(groups)) != len(groups):
        raise HTTPException(422, f"group_by: any of {', '.join(rollup.GROUPS)}, comma separated")
    hi = _when(to, "to") if to else int(time.time())
    lo = _when(from_, "from") if from_ else hi - 86400
    step = _INTERVALS[interval]
    if lo >= hi or (hi - lo) / step > MAX_POINTS:
        raise HTTPException(422, f"window must be positive and at most {MAX_POINTS} {interval}s")
    return {"from": lo, "to": hi, "interval": interval, "group_by": list(groups),
            "latency_edges_ms": list(rollup.LATENCY_EDGES_MS), "series": store.metrics(scope.project_id, lo, hi, groups, step)}


# -- jobs: heavy reads run in the background; poll, then download ----------------------------------------
def get_jobs(request: Request, store: Store = Depends(get_store)):
    return get_jobs_for(request.app)


@router.post("/jobs", status_code=202)
async def create_job(request: Request, scope: Scope = Depends(writer_scope), jobs=Depends(get_jobs)) -> dict:
    from .jobs import BadJob

    body = await json_body(request)
    if not isinstance(body.get("kind"), str) or not isinstance(body.get("params", {}), dict):
        raise HTTPException(422, 'body must be {"kind": "export_traces", "params": {...}}')
    if body["kind"] == "run_eval":  # same bar as the eval routes
        need(scope, "admin")
    try:
        return jobs.submit(body["kind"], scope.project_id, body.get("params", {}))
    except BadJob as e:
        raise HTTPException(429 if "too many" in str(e) else 422, str(e)) from None


@router.get("/jobs")
def list_jobs(scope: Scope = Depends(resolve_scope), jobs=Depends(get_jobs)) -> list[dict]:
    return jobs.list(scope.project_id)


@router.get("/jobs/{job_id}")
def get_job(job_id: str, scope: Scope = Depends(resolve_scope), jobs=Depends(get_jobs)) -> dict:
    j = jobs.get(scope.project_id, job_id)
    if j is None:
        raise HTTPException(404, "job not found")
    return j


@router.get("/jobs/{job_id}/result")
def job_result(job_id: str, scope: Scope = Depends(resolve_scope), jobs=Depends(get_jobs)):
    j = jobs.get(scope.project_id, job_id)
    if j is None:
        raise HTTPException(404, "job not found")
    r = jobs.result(scope.project_id, job_id)
    if r is None:
        raise HTTPException(409 if j["status"] in ("queued", "running") else 404, f"no result (status {j['status']})")
    return FileResponse(r[0], filename=r[1], media_type=_MEDIA.get(r[1].rsplit(".", 1)[-1], "application/x-ndjson"))


# -- retention: per-project data-retention settings (issue #27 step A) --------------------------------------
@router.get("/retention")
def get_retention(store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> dict:
    """The project's retention settings; ``null`` means the server default (RETENTION_DAYS etc.). Admin only."""
    need(scope, "admin")
    days, error_days, max_bytes = store.project_retention(scope.project_id)
    return {"days": days, "error_days": error_days, "max_bytes": max_bytes}


@router.post("/retention")
async def set_retention(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(resolve_scope)) -> dict:
    """Set the project's retention. Every field is replaced (same semantics as the CLI): a positive int sets
    it, ``null`` or an omitted field goes back to the server default. Admin only; session-cookie writes
    carry X-CSRF-Token like the other JSON writes."""
    need(scope, "admin")
    if scope.user is not None:
        get_auth(request).require_api_csrf(request)
    body = await json_body(request)
    values = {}
    for name in ("days", "error_days", "max_bytes"):
        v = body.get(name)
        if v is None:
            values[name] = None
        elif isinstance(v, bool) or not isinstance(v, int) or v < 1:
            raise HTTPException(422, f"{name} must be a positive integer or null")
        else:
            values[name] = v
    store.set_project_retention(scope.project_id, values["days"], values["error_days"], values["max_bytes"])
    return values
