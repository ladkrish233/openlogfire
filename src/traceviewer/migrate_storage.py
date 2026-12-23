"""Move a single-file database (0.2.1, or the tenancy schema) onto the partitioned layout.

Safe by construction:
  1. a consistent backup ``<db>.bak-<timestamp>`` is taken (SQLite online backup) before anything changes;
  2. the old tables stay untouched while every (project, month) shard is built as ``<month>.db.partial`` and
     renamed only when complete, so a crash leaves nothing half-visible and a re-run resumes;
  3. counts (spans and content rows per project) are compared old vs new; only on a match are the old tables
     dropped. On a mismatch nothing is dropped, the backup stays, and an error is raised.

``ensure_layout`` runs this automatically the first time a ``Store`` opens a legacy file (guarded by a file
lock so a viewer and a CLI cannot race); ``openlogfire migrate-storage`` runs it on demand.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

from . import rollup
from .partition import SCHEMA, SHARD_VERSION, _statements, open_writer
from .store import CATALOG, DEFAULT_ORG_ID, DEFAULT_PROJECT_ID, SCHEMA_VERSION, Store, _agent_sql, pack_content

logger = logging.getLogger(__name__)
_LOCKS: dict[str, threading.Lock] = {}
CHUNK = 5000

_OLD_COLS = (
    "trace_id, span_id, parent_span_id, name, kind, start_ns, end_ns, status, "
    "service_name, scope_name, session_id, semantic_kind, operation_name, model, "
    "tokens_in, tokens_out, cost, error, attributes, resource, received_at"
)
_LEGACY_SPANS = """
CREATE TABLE spans (
    project_id INTEGER NOT NULL, trace_id BLOB NOT NULL, span_id BLOB NOT NULL, parent_span_id BLOB, name TEXT,
    kind INTEGER, start_ns INTEGER, end_ns INTEGER, status INTEGER, service_name TEXT, scope_name TEXT,
    session_id TEXT, semantic_kind TEXT, operation_name TEXT, model TEXT, tokens_in INTEGER, tokens_out INTEGER,
    cost REAL, error INTEGER, attributes TEXT, resource TEXT, received_at INTEGER,
    PRIMARY KEY (project_id, trace_id, span_id)
) WITHOUT ROWID;
CREATE TABLE span_content (
    project_id INTEGER NOT NULL, trace_id BLOB NOT NULL, span_id BLOB NOT NULL, content TEXT, content_bytes INTEGER,
    PRIMARY KEY (project_id, trace_id, span_id)
) WITHOUT ROWID;
"""

_SUMMARY_FILL = (
    "INSERT INTO trace_summary (trace_id, root_name, service_name, session_id, root_semantic_kind, start_ns, end_ns, "
    "duration_ns, span_count, error_count, tokens_in, tokens_out, cost, is_agent) "
    "SELECT a.trace_id, r.name, r.service_name, r.session_id, r.semantic_kind, a.start_ns, a.end_ns, a.end_ns - a.start_ns, "
    "a.span_count, a.error_count, a.tokens_in, a.tokens_out, a.cost, a.is_agent FROM ("
    "SELECT trace_id, MIN(start_ns) AS start_ns, MAX(end_ns) AS end_ns, COUNT(*) AS span_count, "
    "COALESCE(SUM(CASE WHEN error THEN 1 ELSE 0 END), 0) AS error_count, SUM(tokens_in) AS tokens_in, "
    f"SUM(tokens_out) AS tokens_out, SUM(cost) AS cost, MAX(CASE WHEN {_agent_sql('spans')} THEN 1 ELSE 0 END) AS is_agent "
    "FROM spans GROUP BY trace_id) a LEFT JOIN (SELECT trace_id, name, service_name, session_id, semantic_kind, "
    "ROW_NUMBER() OVER (PARTITION BY trace_id ORDER BY start_ns, span_id) AS rn FROM spans s WHERE NOT EXISTS ("
    "SELECT 1 FROM spans p WHERE p.trace_id = s.trace_id AND p.span_id = s.parent_span_id)) r "
    "ON r.trace_id = a.trace_id AND r.rn = 1"
)


class MigrationError(RuntimeError):
    pass


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _has_col(conn: sqlite3.Connection, table: str, col: str) -> bool:
    return any(r[1] == col for r in conn.execute(f"PRAGMA table_info({table})"))


@contextlib.contextmanager
def _file_lock(path: Path):
    """Cross-process (flock / msvcrt) plus in-process exclusion for the migration."""
    mem = _LOCKS.setdefault(str(path), threading.Lock())
    with mem:
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "a+b")
        try:
            try:
                import fcntl

                fcntl.flock(fh, fcntl.LOCK_EX)
            except ImportError:  # Windows
                import msvcrt

                fh.seek(0)
                while True:
                    try:
                        msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                        break
                    except OSError:
                        time.sleep(0.2)
            yield
        finally:
            fh.close()


def ensure_layout(store: Store, delete_backup: bool = False) -> dict | None:
    """Bring the catalog to SCHEMA_VERSION: migrate a legacy file, or add the catalog tables to a new/older one."""
    conn = store.conn
    if conn.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
        _catalog_additions(conn)
        return None
    with _file_lock(store.data_dir / f".{Path(store.db_path).stem}.migrate.lock"):
        if conn.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
            return None
        if _has_table(conn, "spans") or _has_table(conn, "span_content"):
            return migrate_storage(store, delete_backup)
        _catalog_additions(conn)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        return None


def _catalog_additions(conn: sqlite3.Connection) -> None:
    """Idempotent: catalog tables, retention columns, and the implicit local organization/project."""
    for stmt in _statements(CATALOG):
        conn.execute(stmt)
    for col in ("retention_days", "retention_error_days"):
        if not _has_col(conn, "projects", col):
            with contextlib.suppress(sqlite3.OperationalError):  # a concurrent opener added it first
                conn.execute(f"ALTER TABLE projects ADD COLUMN {col} INTEGER")
    # backfill project_retention from the legacy projects columns, once (INSERT OR IGNORE: idempotent on the PK)
    conn.execute("""INSERT OR IGNORE INTO project_retention (project_id, days, error_days)
                    SELECT id, retention_days, retention_error_days FROM projects
                    WHERE retention_days IS NOT NULL OR retention_error_days IS NOT NULL""")
    conn.execute("INSERT OR IGNORE INTO organizations (id, name, slug) VALUES (?, 'local', 'local')", (DEFAULT_ORG_ID,))
    conn.execute("INSERT OR IGNORE INTO projects (id, org_id, name, slug, created_at) VALUES (?, ?, 'default', 'default', ?)",
                 (DEFAULT_PROJECT_ID, DEFAULT_ORG_ID, int(time.time())))


def _backup(store: Store) -> str:
    done = store.conn.execute("SELECT value FROM meta WHERE key = 'migration.backup'").fetchone() if _has_table(store.conn, "meta") else None
    if done and os.path.exists(done[0]):
        return done[0]  # resuming: the first run's backup is the pristine one
    path = f"{store.db_path}.bak-{time.strftime('%Y%m%d-%H%M%S')}"
    dst = sqlite3.connect(path)
    try:
        store.conn.backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")  # the copy inherits WAL mode: make it one plain file
    finally:
        dst.close()
    store.conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID")
    store.conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('migration.backup', ?)", (path,))
    return path


def _upgrade_to_tenancy(conn: sqlite3.Connection) -> None:
    """Legacy file -> tenancy schema (project_id on spans/span_content), keeping rows. Idempotent."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        for v in ("trace_summary", "session_summary"):
            conn.execute(f"DROP VIEW IF EXISTS {v}")
        if _has_col(conn, "span_content", "span_id") and not _has_col(conn, "span_content", "trace_id"):
            conn.execute("DROP TABLE span_content")  # pre-0.1 span_id-only table cannot be re-keyed
        for stmt in _statements(CATALOG):
            conn.execute(stmt)
        conn.execute("INSERT OR IGNORE INTO organizations (id, name, slug) VALUES (?, 'local', 'local')", (DEFAULT_ORG_ID,))
        conn.execute("INSERT OR IGNORE INTO projects (id, org_id, name, slug, created_at) VALUES (?, ?, 'default', 'default', ?)",
                     (DEFAULT_PROJECT_ID, DEFAULT_ORG_ID, int(time.time())))
        old_spans = _has_col(conn, "spans", "trace_id") and not _has_col(conn, "spans", "project_id")
        old_content = _has_col(conn, "span_content", "trace_id") and not _has_col(conn, "span_content", "project_id")
        if old_spans:
            conn.execute("ALTER TABLE spans RENAME TO spans_old")
        if old_content:
            conn.execute("ALTER TABLE span_content RENAME TO span_content_old")
        if old_spans or old_content or not _has_table(conn, "spans") or not _has_col(conn, "spans", "project_id"):
            for stmt in _statements(_LEGACY_SPANS):
                conn.execute(stmt)
        if old_spans:
            conn.execute(f"INSERT INTO spans (project_id, {_OLD_COLS}) SELECT ?, {_OLD_COLS} FROM spans_old", (DEFAULT_PROJECT_ID,))
            conn.execute("DROP TABLE spans_old")
        if old_content:
            conn.execute("INSERT INTO span_content (project_id, trace_id, span_id, content, content_bytes) "
                         "SELECT ?, trace_id, span_id, content, content_bytes FROM span_content_old", (DEFAULT_PROJECT_ID,))
            conn.execute("DROP TABLE span_content_old")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def migrate_storage(store: Store, delete_backup: bool = False) -> dict:
    """Run the whole migration (resumable). Returns {'backup', 'spans', 'content', 'shards'}."""
    conn = store.conn
    t0 = time.time()
    backup = _backup(store)
    logger.info("storage migration: backup written to %s", backup)
    _upgrade_to_tenancy(conn)
    conn.execute("PRAGMA temp_store=FILE")
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS mig_trace (project_id INTEGER NOT NULL, trace_id BLOB NOT NULL, month TEXT NOT NULL, "
                 "PRIMARY KEY (project_id, trace_id)) WITHOUT ROWID")
    conn.execute("DELETE FROM mig_trace")
    # a trace goes to the month of its earliest span, like live routing does
    conn.execute("INSERT INTO mig_trace SELECT project_id, trace_id, "
                 "strftime('%Y-%m', COALESCE(MIN(start_ns) / 1000000000, MIN(received_at) / 1000, 0), 'unixepoch') "
                 "FROM spans GROUP BY project_id, trace_id")
    # content rows whose spans are gone still need a home: file them by their own trace
    conn.execute("INSERT OR IGNORE INTO mig_trace SELECT project_id, trace_id, strftime('%Y-%m', 0, 'unixepoch') "
                 "FROM span_content GROUP BY project_id, trace_id")
    buckets = conn.execute("SELECT project_id, month FROM mig_trace GROUP BY project_id, month ORDER BY month, project_id").fetchall()
    shards = 0
    for pid, month in buckets:
        key = f"mig.done.{pid}.{month}"
        path = store.path_of(pid, month)
        if conn.execute("SELECT 1 FROM meta WHERE key = ?", (key,)).fetchone() and os.path.exists(path):
            continue
        _build_shard(conn, pid, month, path)
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, '1')", (key,))
        shards += 1
        logger.info("storage migration: project %s %s done", pid, month)
    result = _verify(store, buckets)
    result.update(backup=backup, shards=len(buckets))
    conn.execute("BEGIN IMMEDIATE")
    try:
        for t in ("span_content", "spans"):
            conn.execute(f"DROP TABLE IF EXISTS {t}")
        conn.execute("DELETE FROM meta WHERE key LIKE 'mig.done.%'")
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('storage.layout', 'partitioned')")
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    conn.execute("DROP TABLE IF EXISTS mig_trace")
    store._reconcile() if hasattr(store, "_reg") else None
    with contextlib.suppress(sqlite3.OperationalError):
        conn.execute("VACUUM")  # give the file the old span pages back
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    if delete_backup:
        with contextlib.suppress(OSError):
            os.remove(backup)
    logger.info("storage migration finished in %.1fs: %s", time.time() - t0, result)
    return result


def _build_shard(conn: sqlite3.Connection, pid: int, month: str, final: str) -> None:
    partial = final + ".partial"
    for suffix in ("", "-wal", "-shm"):
        with contextlib.suppress(OSError):
            os.remove(partial + suffix)
    out = open_writer(partial)
    try:
        out.execute("BEGIN IMMEDIATE")
        ins = f"INSERT INTO spans ({_OLD_COLS}) VALUES ({', '.join('?' * 21)})"
        cur = conn.execute(f"SELECT {', '.join('s.' + c.strip() for c in _OLD_COLS.split(','))} FROM mig_trace m JOIN spans s "
                           "ON s.project_id = m.project_id AND s.trace_id = m.trace_id WHERE m.project_id = ? AND m.month = ?",
                           (pid, month))
        for rows in iter(lambda: cur.fetchmany(CHUNK), []):
            out.executemany(ins, [tuple(r) for r in rows])
        cur = conn.execute("SELECT c.trace_id, c.span_id, c.content, c.content_bytes FROM mig_trace m JOIN span_content c "
                           "ON c.project_id = m.project_id AND c.trace_id = m.trace_id WHERE m.project_id = ? AND m.month = ?",
                           (pid, month))
        for rows in iter(lambda: cur.fetchmany(1000), []):
            out.executemany("INSERT INTO span_content (trace_id, span_id, content, content_bytes) VALUES (?, ?, ?, ?)",
                            [(r[0], r[1], pack_content(r[2]) if isinstance(r[2], str) else r[2], r[3]) for r in rows])
        out.execute(_SUMMARY_FILL)
        out.execute("COMMIT")
        rollup.rebuild(out)
        out.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except BaseException:
        out.close()
        raise
    out.close()
    for suffix in ("-wal", "-shm"):
        with contextlib.suppress(OSError):
            os.remove(partial + suffix)
    os.replace(partial, final)


def _verify(store: Store, buckets) -> dict:
    """Old counts per project == new counts summed over that project's shards (spans and content rows)."""
    conn = store.conn
    old_spans = dict(conn.execute("SELECT project_id, COUNT(*) FROM spans GROUP BY project_id").fetchall())
    old_content = dict(conn.execute("SELECT project_id, COUNT(*) FROM span_content GROUP BY project_id").fetchall())
    new_spans: dict[int, int] = {}
    new_content: dict[int, int] = {}
    for pid, month in buckets:
        c = sqlite3.connect(f"file:{store.path_of(pid, month)}?mode=ro", uri=True)
        try:
            new_spans[pid] = new_spans.get(pid, 0) + c.execute("SELECT COUNT(*) FROM spans").fetchone()[0]
            new_content[pid] = new_content.get(pid, 0) + c.execute("SELECT COUNT(*) FROM span_content").fetchone()[0]
            if c.execute("SELECT COALESCE(SUM(span_count), 0) FROM trace_summary").fetchone()[0] != c.execute("SELECT COUNT(*) FROM spans").fetchone()[0]:
                raise MigrationError(f"project {pid} {month}: trace_summary does not add up to the spans")
        finally:
            c.close()
    for name, a, b in (("spans", old_spans, new_spans), ("span_content", old_content, new_content)):
        if {k: v for k, v in a.items() if v} != {k: v for k, v in b.items() if v}:
            raise MigrationError(f"count mismatch for {name}: old {a} vs new {b}; old tables kept, backup retained")
    return {"spans": sum(old_spans.values()), "content": sum(old_content.values())}
