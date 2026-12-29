"""Cold tier (scale step B, docs/scale-parquet.md): spans and message bodies of days older than OPENLOGFIRE_HOT_DAYS
move from the SQLite shards into per-day Parquet files, read back with DuckDB. Everything the pages list from
(trace summaries, rollups, scores, tags) stays in SQLite, so only opening a trace or a span body touches Parquet.

Off unless OPENLOGFIRE_COLD=1 and the optional packages are installed (``pip install "openlogfire[cold]"``).

Safety: a day's rows are deleted from SQLite only after its Parquet files are written, renamed into place, read back
and counted equal, and the day is recorded in ``cold_days``. Reads drop duplicate span ids (hot wins), so a crash
between steps never shows a span twice; a rerun converges. Spans that arrive late for a cold day stay hot and are
moved on the next run as an extra file for that day."""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)
DAY_NS = 86_400 * 10**9
SPAN_COLS = ("trace_id", "span_id", "parent_span_id", "name", "kind", "start_ns", "end_ns", "status", "service_name", "scope_name",
             "session_id", "semantic_kind", "operation_name", "model", "tokens_in", "tokens_out", "cost", "error", "attributes",
             "resource", "received_at")
BATCH = 100_000      # rows per spans file part, keeps memory flat on busy days
SPANS_ROW_GROUP = 131_072
CONTENT_ROW_GROUP = 512  # small groups so fetching one body reads little (the spike measured 27 ms at 2k)
_local = threading.local()


def available() -> bool:
    try:
        import duckdb  # noqa: F401
        import pyarrow  # noqa: F401
        return True
    except ImportError:
        return False


def enabled() -> bool:
    return os.environ.get("OPENLOGFIRE_COLD", "").strip() in ("1", "true", "yes") and available()


def hot_days() -> int:
    try:
        return max(1, int(os.environ.get("OPENLOGFIRE_HOT_DAYS", "7")))
    except ValueError:
        return 7


def root(store) -> Path:
    stem = Path(store.db_path).stem
    return store.data_dir / ("cold" if stem == "traces" else f"cold-{stem}")


def day_of(ns: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(max(ns, 0) // 10**9))


def _day_lo(day: str) -> int:
    import calendar
    return calendar.timegm(time.strptime(day, "%Y-%m-%d")) * 10**9


def _duck():
    con = getattr(_local, "con", None)
    if con is None:
        import duckdb
        con = _local.con = duckdb.connect()
        con.execute("SET threads = 2; SET memory_limit = '512MB'; SET enable_progress_bar = false")
    return con


def has_cold(store, project_id: int) -> bool:
    """Cheap check before any cold read: this project has a cold directory (reads work even if OPENLOGFIRE_COLD is now off)."""
    return (root(store) / str(project_id)).is_dir() and available()


def days_between(start_ns: int | None, end_ns: int | None) -> list[str]:
    if start_ns is None:
        return []
    end_ns = max(end_ns or start_ns, start_ns)
    days, t = [], start_ns - start_ns % DAY_NS
    while t <= end_ns and len(days) < 8:
        days.append(day_of(t))
        t += DAY_NS
    return days


def cold_days(store, project_id: int) -> set[str]:
    with store.catalog() as c:
        return {r[0] for r in c.execute("SELECT day FROM cold_days WHERE project_id = ?", (project_id,))}


def _files(store, project_id: int, day: str, family: str, trace_id: bytes | None = None) -> list[str]:
    """The day's files of one family; with ``trace_id``, only those whose trace-id range (index.json) can hold it.
    Files are written in trace-id order, so one lookup opens one file instead of every part of a busy day. A file the
    index does not know (an older layout, an interrupted run) is always included."""
    d = root(store) / str(project_id) / day
    if not d.is_dir():
        return []
    files = sorted(d.glob(f"{family}-*.parquet"))
    if trace_id is not None:
        idx = _index(d)
        h = trace_id.hex()
        files = [p for p in files if p.name not in idx or idx[p.name][0] <= h <= idx[p.name][1]]
    return [str(p) for p in files]


def _index(d: Path) -> dict:
    import json
    try:
        return json.loads((d / "index.json").read_text())
    except (OSError, ValueError):
        return {}


def _save_index(d: Path, add: dict) -> None:
    import json
    idx = {**_index(d), **add}
    tmp = d / "index.json.tmp"
    tmp.write_text(json.dumps(idx, sort_keys=True))
    os.replace(tmp, d / "index.json")


# -- reads ---------------------------------------------------------------------------------------------------

def trace_rows(store, project_id: int, trace_id: bytes, days: list[str]) -> list[dict]:
    """Span rows of one trace from the cold files of these days (only days recorded as cold are read)."""
    known = cold_days(store, project_id)
    files = [f for d in days if d in known for f in _files(store, project_id, d, "spans", trace_id)]
    if not files:
        return []
    cur = _duck().cursor()
    try:
        # newest file first: a span re-sent after its day went cold lands in a later file and must win
        res = cur.execute(f"SELECT {', '.join(SPAN_COLS)} FROM read_parquet(?, filename = true) WHERE trace_id = ? ORDER BY filename DESC", [files, trace_id])
        return [dict(zip(SPAN_COLS, r)) for r in res.fetchall()]
    finally:
        cur.close()


def content_row(store, project_id: int, trace_id: bytes, span_id: bytes, days: list[str], col: str = "content"):
    known = cold_days(store, project_id)
    files = [f for d in days if d in known for f in _files(store, project_id, d, "content", trace_id)]
    if not files:
        return None
    cur = _duck().cursor()
    try:
        r = cur.execute(f"SELECT {col} FROM read_parquet(?, filename = true) WHERE trace_id = ? AND span_id = ? ORDER BY filename DESC LIMIT 1",
                        [files, trace_id, span_id]).fetchone()
        return r[0] if r else None
    finally:
        cur.close()


# -- compaction ----------------------------------------------------------------------------------------------

def _write(path: Path, table, row_group: int) -> None:
    import pyarrow.parquet as pq
    tmp = path.with_name(path.name + ".tmp")
    pq.write_table(table, tmp, compression="zstd", row_group_size=row_group)
    with open(tmp, "r+b") as f:  # Windows fsync needs a writable handle
        os.fsync(f.fileno())
    os.replace(tmp, path)


def compact_day(store, project_id: int, day: str) -> int:
    """Move one day's spans (and their bodies) from the SQLite shard to Parquet; returns spans moved."""
    import pyarrow as pa
    from .partition import POOL, month_of_ns
    lo = _day_lo(day)
    hi = lo + DAY_NS
    path = store.path_of(project_id, month_of_ns(lo))
    if not os.path.exists(path):
        return 0
    out = root(store) / str(project_id) / day
    out.mkdir(parents=True, exist_ok=True)
    n0 = len(_files(store, project_id, day, "spans"))
    moved, written, ranges = 0, [], {}
    with POOL.wlock(path):  # no writes to this shard while its rows are copied and removed
        conn = POOL.writer(path)
        cur = conn.execute(f"SELECT {', '.join(SPAN_COLS)} FROM spans WHERE start_ns >= ? AND start_ns < ? ORDER BY trace_id, span_id", (lo, hi))
        part = n0
        while True:
            rows = cur.fetchmany(BATCH)
            if not rows:
                break
            cols = list(zip(*rows))
            table = pa.table({c: pa.array(cols[i]) for i, c in enumerate(SPAN_COLS)})
            f = out / f"spans-{part:05d}.parquet"
            _write(f, table, SPANS_ROW_GROUP)
            written.append(f)
            ranges[f.name] = [cols[0][0].hex(), cols[0][-1].hex()]  # rows are in trace-id order
            moved += len(rows)
            part += 1
        if not moved:
            return 0
        bodies = conn.execute("SELECT c.trace_id, c.span_id, c.content, c.content_bytes FROM span_content c JOIN spans s "
                              "ON s.trace_id = c.trace_id AND s.span_id = c.span_id WHERE s.start_ns >= ? AND s.start_ns < ? "
                              "ORDER BY c.trace_id, c.span_id", (lo, hi))
        k = 0
        while True:
            body = bodies.fetchmany(BATCH // 10)  # bodies are big: smaller batches
            if not body:
                break
            cols = list(zip(*body))
            content = [x if isinstance(x, (bytes, type(None))) else str(x).encode() for x in cols[2]]
            table = pa.table({"trace_id": pa.array(cols[0], pa.binary()), "span_id": pa.array(cols[1], pa.binary()),
                              "content": pa.array(content, pa.binary()), "content_bytes": pa.array(cols[3], pa.int64())})
            f = out / f"content-{n0:05d}-{k:05d}.parquet"
            _write(f, table, CONTENT_ROW_GROUP)
            written.append(f)
            ranges[f.name] = [cols[0][0].hex(), cols[0][-1].hex()]
            k += 1
        _save_index(out, ranges)
        # read back before anything is deleted
        check = _duck().cursor()
        try:
            got = check.execute("SELECT count(*) FROM read_parquet(?)", [[str(p) for p in written if p.name.startswith("spans-")]]).fetchone()[0]
        finally:
            check.close()
        if got != moved:
            for p in written:
                p.unlink(missing_ok=True)
            raise RuntimeError(f"cold copy of {day} has {got} spans, expected {moved}; nothing deleted")
        with store.catalog() as c:
            c.execute("INSERT INTO cold_days (project_id, day, spans, created_at) VALUES (?, ?, ?, ?) ON CONFLICT (project_id, day) "
                      "DO UPDATE SET spans = spans + excluded.spans", (project_id, day, moved, int(time.time())))
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM span_content WHERE rowid IN (SELECT c.rowid FROM span_content c JOIN spans s ON s.trace_id = c.trace_id "
                         "AND s.span_id = c.span_id WHERE s.start_ns >= ? AND s.start_ns < ?)", (lo, hi))
            conn.execute("DELETE FROM spans WHERE start_ns >= ? AND start_ns < ?", (lo, hi))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    logger.info("cold: moved %d spans of %s (project %s)", moved, day, project_id)
    return moved


def due_days(store, project_id: int, now: float | None = None) -> list[str]:
    """Days older than the hot window that still have span rows in SQLite."""
    from .partition import POOL, month_of_ns
    cut = ((int((now or time.time()) // 86400)) - hot_days()) * DAY_NS
    days: set[str] = set()
    for m in store.months(project_id):
        if m > month_of_ns(cut):
            continue
        conn = POOL.reader(store.path_of(project_id, m))
        if conn is None:
            continue
        for (d,) in conn.execute(f"SELECT DISTINCT start_ns / {DAY_NS} FROM spans WHERE start_ns < ? AND start_ns >= 0", (cut,)):
            days.add(day_of(int(d) * DAY_NS))
    return sorted(days)


def compact(store, now: float | None = None, max_days: int = 31) -> int:
    """Move every due day of every project (oldest first, at most ``max_days`` per run so one run stays short)."""
    moved, done = 0, 0
    for pid in sorted({p["project_id"] for p in store.partitions()}):
        for day in due_days(store, pid, now):
            if done >= max_days:
                return moved
            moved += compact_day(store, pid, day)
            done += 1
    return moved


def drop_before(store, project_id: int, cut_ns: int) -> int:
    """Retention for the cold tier: whole days before ``cut_ns`` go, files first. Returns days removed."""
    gone = 0
    for day in sorted(cold_days(store, project_id)):
        if _day_lo(day) + DAY_NS > cut_ns:
            continue
        shutil.rmtree(root(store) / str(project_id) / day, ignore_errors=True)
        with store.catalog() as c:
            c.execute("DELETE FROM cold_days WHERE project_id = ? AND day = ?", (project_id, day))
        gone += 1
    return gone


def restore_day(store, project_id: int, day: str) -> int:
    """Move one cold day back into its SQLite shard (the rollback of compact_day); returns spans restored. Rows already in
    SQLite (re-sent later) win. The day's files go only after its rows are back and counted."""
    from .partition import POOL, month_of_ns
    if day not in cold_days(store, project_id):
        return 0
    path = store.path_of(project_id, month_of_ns(_day_lo(day)))
    files = _files(store, project_id, day, "spans")
    if not os.path.exists(path):  # the month was dropped by retention: its traces are gone, so are the summaries; drop the day too
        shutil.rmtree(root(store) / str(project_id) / day, ignore_errors=True)
        with store.catalog() as c:
            c.execute("DELETE FROM cold_days WHERE project_id = ? AND day = ?", (project_id, day))
        return 0
    cur = _duck().cursor()
    try:
        spans = cur.execute(f"SELECT {', '.join(SPAN_COLS)} FROM read_parquet(?, filename = true) ORDER BY filename DESC", [files]).fetchall() if files else []
        bfiles = _files(store, project_id, day, "content")
        bodies = cur.execute("SELECT trace_id, span_id, content, content_bytes FROM read_parquet(?, filename = true) ORDER BY filename DESC", [bfiles]).fetchall() if bfiles else []
    finally:
        cur.close()
    with POOL.wlock(path):
        conn = POOL.writer(path)
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.executemany(f"INSERT OR IGNORE INTO spans ({', '.join(SPAN_COLS)}) VALUES ({', '.join('?' * len(SPAN_COLS))})", spans)
            conn.executemany("INSERT OR IGNORE INTO span_content (trace_id, span_id, content, content_bytes) VALUES (?, ?, ?, ?)", bodies)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        lo = _day_lo(day)
        have = conn.execute("SELECT count(*) FROM spans WHERE start_ns >= ? AND start_ns < ?", (lo, lo + DAY_NS)).fetchone()[0]
    unique = len({(r[0], r[1]) for r in spans})
    if have < unique:
        raise RuntimeError(f"restore of {day}: {have} spans in SQLite, expected at least {unique}; the cold files are kept")
    with store.catalog() as c:
        c.execute("DELETE FROM cold_days WHERE project_id = ? AND day = ?", (project_id, day))
    shutil.rmtree(root(store) / str(project_id) / day, ignore_errors=True)
    logger.info("cold: restored %d spans of %s (project %s)", unique, day, project_id)
    return unique


def restore(store, project_id: int | None = None, day: str | None = None) -> int:
    with store.catalog() as c:
        rows = c.execute("SELECT project_id, day FROM cold_days" + (" WHERE project_id = ?" if project_id is not None else "") + " ORDER BY project_id, day",
                         (project_id,) if project_id is not None else ()).fetchall()
    return sum(restore_day(store, pid, d) for pid, d in rows if day is None or d == day)


def plan(store, now: float | None = None) -> list[tuple[int, str, int]]:
    """What compact() would move: (project, day, spans), without changing anything."""
    from .partition import POOL, month_of_ns
    out = []
    for pid in sorted({p["project_id"] for p in store.partitions()}):
        for day in due_days(store, pid, now):
            lo = _day_lo(day)
            conn = POOL.reader(store.path_of(pid, month_of_ns(lo)))
            n = conn.execute("SELECT count(*) FROM spans WHERE start_ns >= ? AND start_ns < ?", (lo, lo + DAY_NS)).fetchone()[0] if conn else 0
            out.append((pid, day, n))
    return out
