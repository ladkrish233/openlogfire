"""OTLP/HTTP ingest: raw decode, minimal span mapping, single writer thread.

Decoding is isolated from storage. #18 plugs classification / content split in
through the ``normalize`` hook of :func:`to_spans`.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import queue
import threading
import time
import zlib
from typing import Any, Callable

from google.protobuf import json_format
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)

from .models import Span
from .normalizer import normalize_span, resolve_sessions
from .store import Store, pack_span

logger = logging.getLogger(__name__)

# Hook: (mapped Span, raw protobuf span) -> Span. Default is identity.
Normalizer = Callable[[Span, Any], Span]


class DecodeError(ValueError):
    pass


class TooLarge(Exception):
    pass


def inflate(body: bytes, max_bytes: int) -> bytes:
    """Gunzip with an output cap so a small bomb cannot exhaust memory."""
    try:
        d = zlib.decompressobj(wbits=31)
        out = d.decompress(body, max_bytes + 1)
        if len(out) > max_bytes or d.unconsumed_tail:
            raise TooLarge
        if not d.eof:
            raise DecodeError("truncated gzip body")
        return out
    except zlib.error as e:
        raise DecodeError(f"bad gzip body: {e}") from e


def _hex_ids_to_b64(node: Any) -> None:
    # OTLP/JSON ids are hex; protobuf JSON expects base64.
    if isinstance(node, dict):
        for k, v in node.items():
            if k in ("traceId", "spanId", "parentSpanId") and isinstance(v, str):
                try:
                    node[k] = base64.b64encode(bytes.fromhex(v)).decode()
                except ValueError as e:
                    raise DecodeError(f"bad hex id in {k}") from e
            else:
                _hex_ids_to_b64(v)
    elif isinstance(node, list):
        for v in node:
            _hex_ids_to_b64(v)


def decode_request(body: bytes, is_json: bool) -> ExportTraceServiceRequest:
    req = ExportTraceServiceRequest()
    try:
        if is_json:
            doc = json.loads(body)
            _hex_ids_to_b64(doc)
            json_format.ParseDict(doc, req, ignore_unknown_fields=True)
        else:
            req.ParseFromString(body)
    except DecodeError:
        raise
    except Exception as e:  # json / protobuf parse errors are all permanent
        raise DecodeError(str(e)) from e
    return req


def _any(v) -> Any:
    which = v.WhichOneof("value")
    if which is None:
        return None
    val = getattr(v, which)
    if which == "bytes_value":
        return base64.b64encode(val).decode()
    if which == "array_value":
        return [_any(x) for x in val.values]
    if which == "kvlist_value":
        return _attrs(val.values)
    return val


def _attrs(kvs) -> dict[str, Any]:
    return {kv.key: _any(kv.value) for kv in kvs}


def _with_exception(raw) -> dict[str, Any]:
    """Span attributes plus the last "exception" event's exception.* fields: OTel SDKs (the Logfire SDK too) record a raised
    exception as a span event, and the trace view reads the type, message and traceback from the span."""
    attrs = _attrs(raw.attributes)
    for ev in reversed(raw.events):
        if ev.name == "exception":
            for k, v in _attrs(ev.attributes).items():
                attrs.setdefault(k, v)
            break
    return attrs


def to_spans(
    req: ExportTraceServiceRequest,
    received_at: int,
    normalize: Normalizer | None = None,
) -> tuple[list[Span], int]:
    """Map a request to Spans. Returns (spans, rejected_count)."""
    spans: list[Span] = []
    rejected = 0
    for rs in req.resource_spans:
        resource = _attrs(rs.resource.attributes)
        resource_json = json.dumps(resource)
        service = resource.get("service.name")
        for ss in rs.scope_spans:
            for raw in ss.spans:
                if len(raw.trace_id) != 16 or len(raw.span_id) != 8:
                    rejected += 1
                    continue
                attrs = _with_exception(raw)
                if attrs.get("logfire.span_type") == "pending_span":
                    # the Logfire SDK's "still running" copy of a span; the real span follows and would show twice.
                    # shortcut: dropped, so a span appears when it ends (its finished children show before); keep them to
                    # show running spans, replacing them when the real one arrives
                    continue
                span = Span(
                    trace_id=raw.trace_id,
                    span_id=raw.span_id,
                    parent_span_id=raw.parent_span_id or None,
                    name=raw.name,
                    kind=raw.kind,
                    start_ns=raw.start_time_unix_nano,
                    end_ns=raw.end_time_unix_nano,
                    status=raw.status.code,
                    service_name=service if isinstance(service, str) else None,
                    scope_name=ss.scope.name or None,
                    error=raw.status.code == 2,
                    attributes=json.dumps(attrs),
                    resource=resource_json,
                    received_at=received_at,
                )
                try:
                    spans.append(pack_span(normalize(span, raw) if normalize else span))
                except Exception:
                    logger.exception("ingest: normalizer failed, rejecting span")
                    rejected += 1
    return spans, rejected


MAX_QUEUED_SPANS = int(os.environ.get("INGEST_MAX_QUEUED_SPANS", "250000"))  # per project: a safety net against runaway memory, not hit by normal bursts
TRIM_AFTER_SPANS = 20000  # once the queue drains after this many spans, hand freed memory back to the system


def _malloc_trim() -> None:
    """Return freed heap to the OS (glibc). A burst parks many spans in the queue; without this the process keeps the
    peak size after it drains. No-op where glibc is not available."""
    global _TRIM
    if _TRIM is None:
        try:
            import ctypes
            _TRIM = ctypes.CDLL("libc.so.6").malloc_trim
        except Exception:
            _TRIM = False
    if _TRIM:
        try:
            _TRIM(0)
        except Exception:
            pass


_TRIM = None


class _Lane:
    """One project's bounded queue (by batches and by spans) and its writer thread."""

    def __init__(self, size: int):
        self.q: queue.Queue[list[Span] | None] = queue.Queue(maxsize=size)
        self.thread: threading.Thread | None = None
        self.spans = 0          # spans waiting in the queue
        self.since_trim = 0     # spans written since memory was last handed back
        self.lock = threading.Lock()

    def put(self, spans: list[Span]) -> None:
        with self.lock:
            if self.spans and self.spans + len(spans) > MAX_QUEUED_SPANS:
                raise queue.Full
            self.q.put_nowait(spans)
            self.spans += len(spans)


class Ingestor:
    """Per-project bounded queues, one writer thread each. A full queue raises ``queue.Full`` for that project
    only (HTTP 429); other projects keep ingesting. Writers coalesce what is already queued into one
    transaction per shard."""

    COALESCE_SPANS = 4000

    def __init__(self, db_path: str, queue_size: int, normalize: Normalizer | None = None):
        self._db_path = db_path
        self._size = queue_size
        self._normalize = normalize or normalize_span
        self._lock = threading.Lock()
        self._lanes: dict[int, _Lane] = {}
        self._store: Store | None = None
        self._stop = threading.Event()
        self._run = threading.Event()
        self._run.set()

    @property
    def store(self) -> Store:
        with self._lock:
            if self._store is None:
                self._store = Store(self._db_path)
            return self._store

    def _lane(self, project_id: int) -> _Lane:
        with self._lock:
            lane = self._lanes.get(project_id)
            if lane is None:
                lane = self._lanes[project_id] = _Lane(self._size)
            if lane.thread is None:
                lane.thread = threading.Thread(target=self._loop, args=(project_id, lane), name=f"ingest-{project_id}", daemon=True)
                lane.thread.start()
            return lane

    def _loop(self, project_id: int, lane: _Lane) -> None:
        store = self.store
        while True:
            self._run.wait()
            batch = lane.q.get()
            if batch is None:
                lane.q.task_done()
                return
            taken, n = 1, len(batch)
            stop_after = False
            while n < self.COALESCE_SPANS:
                try:
                    nxt = lane.q.get_nowait()
                except queue.Empty:
                    break
                taken += 1
                if nxt is None:
                    stop_after = True
                    break
                batch = batch + nxt
                n += len(nxt)
            try:
                store.write_batch(project_id, batch, resolve=True)
            except Exception:
                logger.exception("ingest: dropped batch of %d spans (project %s)", len(batch), project_id)
            finally:
                with lane.lock:
                    lane.spans = max(0, lane.spans - n)
                    lane.since_trim += n
                    drained = lane.spans == 0
                for _ in range(taken):
                    lane.q.task_done()
            batch = None
            if drained and lane.since_trim >= TRIM_AFTER_SPANS:
                lane.since_trim = 0
                _malloc_trim()
            if stop_after:
                return

    @property
    def db_path(self) -> str:
        return self._db_path

    def submit(self, req: ExportTraceServiceRequest, project_id: int) -> int:
        """Enqueue for one project; returns rejected-span count. Raises queue.Full on that project's backpressure."""
        spans, rejected = to_spans(req, time.time_ns() // 1_000_000, self._normalize)
        if spans:
            self._lane(project_id).put(spans)
        return rejected

    def submit_spans(self, spans: list[Span], project_id: int, normalize: bool = True) -> None:
        """Enqueue spans built in-process (the gateway). ``normalize=False``: already normalized, only packed.
        Raises queue.Full on that project's backpressure."""
        out = [pack_span(self._normalize(s, None) if normalize else s) for s in spans]
        self._lane(project_id).put(out)

    def flush(self) -> None:
        for lane in list(self._lanes.values()):
            lane.q.join()

    def pause_writer(self) -> None:  # test hook
        self._run.clear()

    def resume_writer(self) -> None:
        self._run.set()

    def stop(self) -> None:
        self._run.set()
        self._stop.set()
        for lane in list(self._lanes.values()):
            lane.q.put(None)  # blocks only if that queue is still full; writers are draining
        for lane in list(self._lanes.values()):
            if lane.thread:
                lane.thread.join(timeout=10)
        if self._store is not None:
            self._store.close()
