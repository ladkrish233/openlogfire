"""Span-data shards: one SQLite file per project per UTC month, plus the connection pool around them.

Layout: ``<data dir>/spans/<project_id>/<YYYY-MM>.db``. Every shard holds the same tables for one project,
so there is no project_id column: the path is the tenancy boundary. Retention drops whole files.

Write connections are cached (one per shard, used under that shard's lock). Read connections are
read-only (``query_only``), cached per thread, and never touch the write lock, so dashboards and exports
cannot block the writer (WAL gives readers a snapshot).
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path

from . import rollup

logger = logging.getLogger(__name__)

SHARD_VERSION = 3  # 1 = spans, summaries, hourly rollups; 2 = + trace_summary.user_id, trace_tag, score, rollup_tool;
# 3 = + rollup_hourly.dur_ms/.error_traces, rollup_model, rollup_agent, rollup_error
MAX_WRITERS_OPEN = 64  # LRU cap on cached write connections (file descriptors)
MAX_READERS_PER_THREAD = 12

# Free space to leave untouched on top of the shard's own size when making the .pre-v3 backup.
_BACKUP_MARGIN_BYTES = 256 << 20


def _backup_before_upgrade(path: str) -> None:
    """Snapshot the shard to <name>.pre-v3 before upgrading it, once, when the disk has room for it.

    Uses SQLite's online backup API, so the copy is a consistent database that includes what is still in the WAL (a plain
    file copy would miss it). The room needed is the shard's size (database plus WAL) and a margin, checked against the
    FREE space of the disk. The copy is written under a temporary name and renamed, so a half-written backup is never
    mistaken for a good one. The backup is kept until the user removes it."""
    backup = path + ".pre-v3"
    if os.path.exists(backup):
        return  # already backed up
    tmp = backup + ".tmp"
    try:
        size = sum(os.path.getsize(p) for p in (path, path + "-wal") if os.path.exists(p))
        free = shutil.disk_usage(os.path.dirname(path) or ".").free
        if free < size + _BACKUP_MARGIN_BYTES:
            logger.warning("shard upgrade: skipping backup of %s (needs %d MiB, only %d MiB free)", path,
                           (size + _BACKUP_MARGIN_BYTES) >> 20, free >> 20)
            return
        src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            dst = sqlite3.connect(tmp)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        os.replace(tmp, backup)
        logger.info("shard upgrade: backed up %s to %s", path, backup)
    except (OSError, sqlite3.Error) as e:
        logger.warning("shard upgrade: backup of %s failed (%s); proceeding with upgrade", path, e)
        try:
            os.remove(tmp)
        except OSError:
            pass


SCHEMA = """
CREATE TABLE IF NOT EXISTS spans (
    trace_id BLOB NOT NULL,
    span_id BLOB NOT NULL,
    parent_span_id BLOB,
    name TEXT,
    kind INTEGER,
    start_ns INTEGER,
    end_ns INTEGER,
    status INTEGER,
    service_name TEXT,
    scope_name TEXT,
    session_id TEXT,
    semantic_kind TEXT,
    operation_name TEXT,
    model TEXT,
    tokens_in INTEGER,
    tokens_out INTEGER,
    cost REAL,
    error INTEGER,
    attributes TEXT,
    resource TEXT,
    received_at INTEGER,
    PRIMARY KEY (trace_id, span_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_spans_service ON spans (service_name, start_ns);
CREATE TABLE IF NOT EXISTS span_content (
    id INTEGER PRIMARY KEY,
    trace_id BLOB NOT NULL,
    span_id BLOB NOT NULL,
    content,
    content_bytes INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_content ON span_content (trace_id, span_id);
CREATE TABLE IF NOT EXISTS trace_summary (
    trace_id BLOB PRIMARY KEY,
    root_name TEXT,
    service_name TEXT,
    session_id TEXT,
    root_semantic_kind TEXT,
    start_ns INTEGER,
    end_ns INTEGER,
    duration_ns INTEGER,
    span_count INTEGER NOT NULL,
    error_count INTEGER NOT NULL,
    tokens_in INTEGER,
    tokens_out INTEGER,
    cost REAL,
    is_agent INTEGER NOT NULL DEFAULT 0,
    user_id TEXT
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_ts_start ON trace_summary (start_ns DESC, trace_id);
CREATE INDEX IF NOT EXISTS idx_ts_service ON trace_summary (service_name, start_ns DESC, trace_id);
CREATE INDEX IF NOT EXISTS idx_ts_errors ON trace_summary (start_ns DESC, trace_id) WHERE error_count > 0;
CREATE INDEX IF NOT EXISTS idx_ts_agent ON trace_summary (start_ns DESC, trace_id) WHERE is_agent = 1;
CREATE INDEX IF NOT EXISTS idx_ts_session ON trace_summary (session_id) WHERE session_id IS NOT NULL;
CREATE VIEW IF NOT EXISTS session_summary AS
SELECT session_id, COUNT(*) AS trace_count, SUM(span_count) AS span_count, MIN(start_ns) AS start_ns,
       MAX(end_ns) AS end_ns, SUM(error_count) AS error_count
FROM trace_summary WHERE session_id IS NOT NULL GROUP BY session_id;
CREATE TABLE IF NOT EXISTS trace_tag (
    tag TEXT NOT NULL,
    trace_id BLOB NOT NULL,
    PRIMARY KEY (tag, trace_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS score (
    id INTEGER PRIMARY KEY,
    trace_id BLOB NOT NULL,
    span_id BLOB,
    name TEXT NOT NULL,
    data_type TEXT NOT NULL CHECK (data_type IN ('numeric', 'boolean', 'categorical')),
    value REAL,
    label TEXT,
    comment TEXT,
    source TEXT NOT NULL CHECK (source IN ('api', 'ui', 'eval')),
    author TEXT,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_score_trace ON score (trace_id);
CREATE INDEX IF NOT EXISTS idx_score_name ON score (name, value);
""" + rollup.DDL + rollup.TOOL_DDL + rollup.MODEL_DDL + rollup.AGENT_DDL + rollup.ERROR_DDL


MAX_GMTIME_S = 32503679999  # 2999-12-31: Windows' gmtime rejects later dates (and negative ones); callers pass "far future" bounds


def month_of_ns(ns: int) -> str:
    t = time.gmtime(min(max(ns // 10**9, 0), MAX_GMTIME_S))
    return f"{t.tm_year:04d}-{t.tm_mon:02d}"


def month_bounds_ns(month: str) -> tuple[int, int]:
    """[start, end) of a UTC month in unix nanoseconds."""
    y, m = int(month[:4]), int(month[5:7])
    lo = datetime(y, m, 1, tzinfo=timezone.utc)
    hi = datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=timezone.utc)
    return int(lo.timestamp()) * 10**9, int(hi.timestamp()) * 10**9


def add_months(month: str, n: int) -> str:
    i = int(month[:4]) * 12 + int(month[5:7]) - 1 + n
    return f"{i // 12:04d}-{i % 12 + 1:02d}"


def valid_month(month: str) -> bool:
    return len(month) == 7 and month[4] == "-" and month[:4].isdigit() and month[5:].isdigit() and 1 <= int(month[5:]) <= 12


def _configure(conn: sqlite3.Connection, writer: bool) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA mmap_size=268435456")
    if writer:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")  # WAL + NORMAL: survives an app crash; a power cut may lose the last commits
        conn.execute("PRAGMA cache_size=-32768")
        conn.execute("PRAGMA wal_autocheckpoint=8000")
        conn.execute("PRAGMA journal_size_limit=8388608")  # a checkpoint shrinks the WAL back to 8 MiB instead of leaving it
    else:
        conn.execute("PRAGMA cache_size=-8192")
        conn.execute("PRAGMA query_only=ON")


def open_writer(path: str) -> sqlite3.Connection:
    """A configured write connection to a shard file, creating the file and its schema if needed."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0, isolation_level=None, check_same_thread=False)
    _configure(conn, True)
    if conn.execute("PRAGMA user_version").fetchone()[0] < SHARD_VERSION:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' LIMIT 1").fetchone():  # a new, empty shard has nothing to protect
            _backup_before_upgrade(path)
        conn.execute("BEGIN IMMEDIATE")
        try:
            upgrade(conn)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute(f"PRAGMA user_version = {SHARD_VERSION}")
        conn.execute("COMMIT")
    return conn


def upgrade(conn: sqlite3.Connection) -> None:
    """Create or upgrade the shard schema in the caller's transaction. Idempotent. A version 1 shard gets the new
    tables, the user_id column and one backfill pass over its spans (identity, tool rollup); a version 2 shard
    gets the v3 rollup columns (dur_ms, error_traces), their backfills, and the rollup_model/agent/error tables
    filled from the existing span rows — so the >=24h summary pages show pre-upgrade data without a manual
    rebuild-rollups."""
    for stmt in _statements(SCHEMA):
        conn.execute(stmt)
    if not any(r[1] == "user_id" for r in conn.execute("PRAGMA table_info(trace_summary)")):
        conn.execute("ALTER TABLE trace_summary ADD COLUMN user_id TEXT")
        rollup.backfill_identity(conn)
        rollup.rebuild_tools(conn)
    if not any(r[1] == "dur_ms" for r in conn.execute("PRAGMA table_info(rollup_hourly)")):
        conn.execute("ALTER TABLE rollup_hourly ADD COLUMN dur_ms REAL NOT NULL DEFAULT 0")
        conn.execute("ALTER TABLE rollup_hourly ADD COLUMN error_traces INTEGER NOT NULL DEFAULT 0")
        rollup.backfill_dur_ms(conn)
        rollup.rebuild_error_traces(conn)
        # the three new summary tables are created empty by SCHEMA above; fill them from the existing
        # span rows so the >=24h pages show pre-upgrade data without a manual rebuild-rollups
        rollup.rebuild_model(conn)
        rollup.rebuild_agent(conn)
        rollup.rebuild_error(conn)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ts_user ON trace_summary (user_id, start_ns DESC) WHERE user_id IS NOT NULL")


class ShardPool:
    """Process-wide: every Store in this process shares the same connections, so a drop reaches them all."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._wlocks: dict[str, threading.RLock] = {}
        self._writers: OrderedDict[str, sqlite3.Connection] = OrderedDict()
        self._inodes: dict[str, int] = {}
        self._tl = threading.local()
        self._gen = 0  # bumped by drop/close so cached readers reopen
        self._readers: dict[str, set] = {}  # every open read connection per shard, so drop() can close them (Windows cannot delete an open file)

    def wlock(self, path: str) -> threading.RLock:
        with self._lock:
            return self._wlocks.setdefault(path, threading.RLock())

    def writer(self, path: str) -> sqlite3.Connection:
        """Caller holds ``wlock(path)``. Creates the file and schema on first use."""
        with self._lock:
            conn = self._writers.get(path)
            if conn is not None:
                ino = self._inodes.get(path)
                try:
                    same = os.stat(path).st_ino == ino
                except OSError:
                    same = False
                if same:  # the file may have been dropped by a retention run in another process: then start a fresh shard
                    self._writers.move_to_end(path)
                    return conn
                self._writers.pop(path).close()
            self._evict()
        conn = open_writer(path)
        with self._lock:
            self._writers[path] = conn
            self._inodes[path] = os.stat(path).st_ino
        return conn

    def _evict(self) -> None:
        while len(self._writers) >= MAX_WRITERS_OPEN:
            for p in list(self._writers):
                lk = self._wlocks.setdefault(p, threading.RLock())
                if lk.acquire(blocking=False):
                    try:
                        self._writers.pop(p).close()
                    finally:
                        lk.release()
                    break
            else:
                return

    def reader(self, path: str) -> sqlite3.Connection | None:
        """Read-only connection for this thread, or None when the shard file does not exist."""
        try:
            ino = os.stat(path).st_ino
        except OSError:
            return None
        cache: OrderedDict = self._tl.__dict__.setdefault("c", OrderedDict())
        hit = cache.get(path)
        if hit is not None and hit[0] == ino and hit[2] == self._gen:
            cache.move_to_end(path)
            return hit[1]
        if hit is not None:
            hit[1].close()
            with self._lock:
                self._readers.get(path, set()).discard(hit[1])
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0, isolation_level=None, check_same_thread=False)
            _configure(conn, False)
            if conn.execute("PRAGMA user_version").fetchone()[0] < SHARD_VERSION:  # created, schema not committed yet
                conn.close()
                return None
        except sqlite3.Error:
            return None
        cache[path] = (ino, conn, self._gen)
        with self._lock:
            self._readers.setdefault(path, set()).add(conn)
        while len(cache) > MAX_READERS_PER_THREAD:
            old_path, (_, old, _) = cache.popitem(last=False)
            old.close()
            with self._lock:
                self._readers.get(old_path, set()).discard(old)
        return conn

    def drop(self, path: str) -> int:
        """Delete a shard (and its WAL/SHM) under its write lock; returns bytes freed."""
        with self.wlock(path):
            with self._lock:
                conn = self._writers.pop(path, None)
                readers = self._readers.pop(path, set())
                self._gen += 1
            if conn is not None:
                conn.close()
            for r in readers:  # other threads' cached readers: on Windows an open handle blocks the delete
                try:
                    r.close()
                except sqlite3.Error:
                    pass
            freed = 0
            for suffix in ("", "-wal", "-shm"):
                try:
                    size = os.stat(path + suffix).st_size
                    os.remove(path + suffix)
                    freed += size
                except FileNotFoundError:
                    pass
                except OSError as e:  # still open elsewhere (another process on Windows): say so instead of silently keeping the data
                    logging.getLogger(__name__).warning("could not delete %s: %s", path + suffix, e)
            return freed

    def close_under(self, directory: str) -> None:
        prefix = str(directory).rstrip(os.sep) + os.sep
        with self._lock:
            for p in [p for p in self._writers if p.startswith(prefix)]:
                with self.wlock(p):
                    self._writers.pop(p).close()
            for p in [p for p in self._readers if p.startswith(prefix)]:
                for r in self._readers.pop(p):
                    try:
                        r.close()
                    except sqlite3.Error:
                        pass
            self._gen += 1


def _statements(script: str) -> list[str]:
    out, buf = [], ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            out.append(buf)
            buf = ""
    return out


POOL = ShardPool()
