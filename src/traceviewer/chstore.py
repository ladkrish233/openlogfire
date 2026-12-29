"""Optional ClickHouse tier, for when one machine is outgrown. Set CLICKHOUSE_URL (for example
http://openlogfire:secret@clickhouse:8123/openlogfire; the path names the database) and every span the viewer stores is
also written to ClickHouse, in the background and in batches, so ingest never waits on it. ClickHouse then answers:

- SQL Workbench, dashboard and alert queries over any window (SQLite SQL is translated, see chquery.py);
- trace and span-body reads once SQLite's own retention has removed a trace (ClickHouse keeps CLICKHOUSE_RETENTION_DAYS).

SQLite stays the store the pages read from. Talks to ClickHouse's HTTP interface with the standard library only."""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .models import Span

logger = logging.getLogger(__name__)
BATCH_ROWS, FLUSH_S, MAX_QUEUED = 20_000, 1.0, 200  # rows per INSERT, longest wait before one, batches held while ClickHouse is away
MAX_CONTENT = 2_000_000  # span bodies longer than this are cut in the ClickHouse copy

COLUMNS = ("project_id", "trace_id", "span_id", "parent_span_id", "name", "kind", "start_ns", "end_ns", "status", "service_name", "scope_name",
           "session_id", "semantic_kind", "operation_name", "model", "tokens_in", "tokens_out", "cost", "error", "attributes", "resource",
           "received_at", "content")


class ChError(Exception):
    pass


def url() -> str:
    return os.environ.get("CLICKHOUSE_URL", "").strip()


def enabled() -> bool:
    return bool(url())


def _conn() -> tuple[str, str, dict]:
    """(base URL, database, auth headers) from CLICKHOUSE_URL; credentials go in headers, never in a logged URL."""
    u = urllib.parse.urlsplit(url())
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ChError("CLICKHOUSE_URL must look like http://user:password@host:8123/database")
    db = u.path.strip("/") or "openlogfire"
    if not db.replace("_", "").isalnum():
        raise ChError("the database name in CLICKHOUSE_URL may use letters, digits and _ only")
    base = urllib.parse.urlunsplit((u.scheme, u.hostname + (f":{u.port}" if u.port else ""), "/", "", ""))
    auth = {"X-ClickHouse-User": urllib.parse.unquote(u.username or "default")}
    if u.password:
        auth["X-ClickHouse-Key"] = urllib.parse.unquote(u.password)
    return base, db, auth


def request(sql: str, data: bytes | None = None, settings: dict | None = None, timeout: float = 30) -> bytes:
    base, db, auth = _conn()
    params = {"database": db, **{k: str(v) for k, v in (settings or {}).items()}}
    if data is None:
        body = sql.encode()
    else:
        params["query"] = sql
        body = data
    req = urllib.request.Request(base + "?" + urllib.parse.urlencode(params), body, auth)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace").strip()
        try:  # an error found mid-query arrives as a JSON body with an "exception" field
            text = json.loads(text).get("exception", text)
        except ValueError:
            pass
        raise ChError(str(text).split(" (version ")[0][:2000]) from None
    except (urllib.error.URLError, OSError) as e:
        raise ChError(f"ClickHouse is not reachable: {e}") from None


def retention_days() -> int:
    try:
        return max(1, int(os.environ.get("CLICKHOUSE_RETENTION_DAYS", "365")))
    except ValueError:
        return 365


def setup() -> None:
    """Create the database and table (idempotent); the TTL follows CLICKHOUSE_RETENTION_DAYS."""
    base, db, auth = _conn()
    request(f"CREATE DATABASE IF NOT EXISTS {db}", settings={"database": "default"})
    request(f"CREATE DATABASE IF NOT EXISTS {db}_query", settings={"database": "default"})  # empty: the default database of Workbench queries
    ttl = f"toDateTime(intDiv(start_ns, 1000000000)) + INTERVAL {retention_days()} DAY"
    request(f"""CREATE TABLE IF NOT EXISTS spans (
        project_id UInt32, trace_id FixedString(32), span_id FixedString(16), parent_span_id Nullable(FixedString(16)),
        name String, kind Nullable(Int32), start_ns Int64, end_ns Nullable(Int64), status Nullable(Int32),
        service_name Nullable(String), scope_name Nullable(String), session_id Nullable(String), semantic_kind Nullable(String),
        operation_name Nullable(String), model Nullable(String), tokens_in Nullable(Int64), tokens_out Nullable(Int64), cost Nullable(Float64),
        error UInt8, attributes String CODEC(ZSTD(3)), resource String CODEC(ZSTD(3)), received_at Int64, content String CODEC(ZSTD(3)),
        INDEX by_name name TYPE bloom_filter GRANULARITY 4)
    ENGINE = ReplacingMergeTree(received_at)
    PARTITION BY toYYYYMM(toDateTime(intDiv(start_ns, 1000000000)))
    ORDER BY (project_id, trace_id, span_id)
    TTL {ttl}""")
    request(f"ALTER TABLE spans MODIFY TTL {ttl}")  # a changed retention applies to an existing table too


_set_up: set[str] = set()


def ensure() -> None:
    """setup() once per CLICKHOUSE_URL in this process."""
    if url() not in _set_up:
        setup()
        _set_up.add(url())


def _row(project_id: int, s: Span) -> dict:
    from .store import unpack_content
    h = lambda b: b.hex() if b else None  # noqa: E731
    content = unpack_content(s.content) if s.content is not None else ""
    return {"project_id": project_id, "trace_id": s.trace_id.hex(), "span_id": s.span_id.hex(), "parent_span_id": h(s.parent_span_id),
            "name": s.name or "", "kind": s.kind, "start_ns": s.start_ns or 0, "end_ns": s.end_ns, "status": s.status, "service_name": s.service_name,
            "scope_name": s.scope_name, "session_id": s.session_id, "semantic_kind": s.semantic_kind, "operation_name": s.operation_name,
            "model": s.model, "tokens_in": s.tokens_in, "tokens_out": s.tokens_out, "cost": s.cost, "error": 1 if s.error else 0,
            "attributes": s.attributes or "{}", "resource": s.resource or "{}", "received_at": s.received_at or 0, "content": (content or "")[:MAX_CONTENT]}


def insert(project_id: int, spans: list[Span]) -> None:
    rows = "\n".join(json.dumps(_row(project_id, s), ensure_ascii=False) for s in spans)
    request("INSERT INTO spans FORMAT JSONEachRow", rows.encode(), {"input_format_skip_unknown_fields": 1})


class _Mirror:
    """Background writer: batches spans into large INSERTs (ClickHouse wants few big inserts), retries while ClickHouse
    is away and, once MAX_QUEUED batches wait, drops the oldest with a warning rather than holding memory or ingest."""

    def __init__(self) -> None:
        self.q: queue.Queue = queue.Queue()
        self.dropped = 0
        self.pending = 0  # spans queued or being written; wait() watches it
        self._lk = threading.Lock()
        threading.Thread(target=self._run, name="clickhouse-mirror", daemon=True).start()

    def put(self, project_id: int, spans: list[Span]) -> None:
        if self.q.qsize() >= MAX_QUEUED:
            try:
                _, old = self.q.get_nowait()
                self._count(-len(old), dropped=len(old))
                logger.warning("ClickHouse is behind: %d spans not copied so far", self.dropped)
            except queue.Empty:
                pass
        self._count(len(spans))
        self.q.put((project_id, list(spans)))

    def _count(self, n: int, dropped: int = 0) -> None:
        with self._lk:
            self.pending += n
            self.dropped += dropped

    def _run(self) -> None:
        while True:
            first = self.q.get()
            batch: dict[int, list[Span]] = {first[0]: list(first[1])}
            n, until = len(first[1]), time.monotonic() + FLUSH_S
            while n < BATCH_ROWS and time.monotonic() < until:
                try:
                    pid, spans = self.q.get(timeout=max(0.01, until - time.monotonic()))
                except queue.Empty:
                    break
                batch.setdefault(pid, []).extend(spans)
                n += len(spans)
            delay = 1.0
            while True:
                try:
                    ensure()
                    for pid, spans in batch.items():
                        insert(pid, spans)  # a retry may insert some rows twice: ReplacingMergeTree + FINAL keeps one
                    break
                except ChError as e:
                    logger.warning("could not copy %d spans to ClickHouse (retrying in %.0f s): %s", n, delay, e)
                    time.sleep(delay)
                    delay = min(delay * 2, 30)
                    if self.q.qsize() >= MAX_QUEUED:  # far behind: give this batch up so newer spans get through
                        self._count(0, dropped=n)
                        break
            self._count(-n)


_mirror: _Mirror | None = None
_mlock = threading.Lock()


def mirror(project_id: int, spans: list[Span]) -> None:
    """Queue spans for ClickHouse (no-op unless CLICKHOUSE_URL is set). Never raises into the ingest path."""
    global _mirror
    if not spans or not enabled():
        return
    with _mlock:
        if _mirror is None:
            _mirror = _Mirror()
    _mirror.put(project_id, spans)


def wait(timeout: float = 30) -> bool:
    """Block until every queued span is in ClickHouse (tests, backfill); False on timeout."""
    end = time.monotonic() + timeout
    while _mirror is not None and _mirror.pending > 0:
        if time.monotonic() > end:
            return False
        time.sleep(0.05)
    return True


def _select(sql: str, settings: dict | None = None) -> list[dict]:
    out = request(sql + " FORMAT JSONEachRow", settings={"output_format_json_quote_64bit_integers": 0, **(settings or {})})
    return [json.loads(line) for line in out.decode().splitlines() if line]


def _id(x: str) -> str:
    if len(x) not in (16, 32) or any(c not in "0123456789abcdef" for c in x):
        raise ValueError("bad id")
    return x


def get_trace(project_id: int, trace_id: bytes) -> list[Span]:
    rows = _select(f"SELECT * EXCEPT content FROM spans FINAL WHERE project_id = {int(project_id)} AND trace_id = '{_id(trace_id.hex())}'")
    b = lambda x: bytes.fromhex(x) if x else None  # noqa: E731
    return [Span(trace_id=b(r["trace_id"]), span_id=b(r["span_id"]), parent_span_id=b(r["parent_span_id"]), name=r["name"], kind=r["kind"],
                 start_ns=r["start_ns"], end_ns=r["end_ns"], status=r["status"], service_name=r["service_name"], scope_name=r["scope_name"],
                 session_id=r["session_id"], semantic_kind=r["semantic_kind"], operation_name=r["operation_name"], model=r["model"],
                 tokens_in=r["tokens_in"], tokens_out=r["tokens_out"], cost=r["cost"], error=bool(r["error"]), attributes=r["attributes"],
                 resource=r["resource"], received_at=r["received_at"]) for r in rows]


def get_content(project_id: int, trace_id: bytes, span_id: bytes) -> str | None:
    rows = _select(f"SELECT content FROM spans FINAL WHERE project_id = {int(project_id)} AND trace_id = '{_id(trace_id.hex())}' "
                   f"AND span_id = '{_id(span_id.hex())}' LIMIT 1")
    return rows[0]["content"] or None if rows else None


def backfill(store, chunk: int = BATCH_ROWS) -> int:
    """Copy every span already in SQLite to ClickHouse (run once when turning ClickHouse on; running it again is harmless:
    ReplacingMergeTree keeps one row per span). Returns spans copied."""
    from .partition import POOL
    from .store import _SPAN_COLUMNS, _span_from_row
    setup()
    cols = ", ".join("s." + c.strip() for c in _SPAN_COLUMNS.split(","))
    n = 0
    for p in store.partitions():
        conn = POOL.reader(p["path"])
        if conn is None:
            continue
        cur = conn.execute(f"SELECT {cols}, c.content FROM spans s LEFT JOIN span_content c ON c.trace_id = s.trace_id AND c.span_id = s.span_id")
        while rows := cur.fetchmany(chunk):
            spans = []
            for r in rows:
                sp = _span_from_row(r)
                sp.content = r["content"]
                spans.append(sp)
            insert(p["project_id"], spans)
            n += len(spans)
    return n


def query_db() -> tuple[str, str]:
    """(data database, empty sandbox database). Workbench queries run with the sandbox as their default database, so a
    table name the user slips past the checks (a CTE named like a real table, say) finds nothing; the project-pinned views
    name the data table in full."""
    db = _conn()[1]
    return db, db + "_query"


def drop_project(project_id: int) -> None:
    """A deleted project's spans go from ClickHouse too."""
    request(f"ALTER TABLE spans DELETE WHERE project_id = {int(project_id)}")

