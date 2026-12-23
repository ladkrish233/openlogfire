"""Per-project retention (issue #27 step A): the project_retention catalog table is the source of
truth, the legacy projects columns are the read fallback, and cleanup enforces per-project day and
byte limits. Driven through the public store API against a temp SQLite file."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from traceviewer.models import Span
from traceviewer.scheduler import Scheduler
from traceviewer.store import Store

DAY = 86_400 * 10**9
T0 = 1_700_000_000 * 10**9  # 2023-11-14


def sp(trace: int, n: int, start: int = T0, parent: int | None = None, **kw) -> Span:
    d = dict(trace_id=trace.to_bytes(16, "big"), span_id=n.to_bytes(8, "big"),
             parent_span_id=parent.to_bytes(8, "big") if parent else None, name=f"s{n}", kind=1, start_ns=start,
             end_ns=start + 10**9, status=0, service_name="svc", attributes="{}", resource="{}", error=False,
             received_at=start // 10**6)
    d.update(kw)
    return Span(**d)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "traces.db")
    yield s
    s.close()


def shard_files(tmp_path, pid=1):
    return sorted(p.name for p in (tmp_path / "spans" / str(pid)).glob("*.db"))


def _add_project(store, pid: int, slug: str) -> None:
    store.conn.execute("INSERT INTO projects (id, org_id, name, slug, created_at) VALUES (?, 1, ?, ?, 1)", (pid, slug, slug))


# -- the catalog table is written and read back ------------------------------------------------------

def test_set_project_retention_writes_table_and_legacy_columns(store):
    _add_project(store, 5, "p5")
    store.set_project_retention(5, 10, 20, 1024)
    with store.catalog() as c:
        t = c.execute("SELECT days, error_days, max_bytes FROM project_retention WHERE project_id = 5").fetchone()
        col = c.execute("SELECT retention_days, retention_error_days FROM projects WHERE id = 5").fetchone()
    assert tuple(t) == (10, 20, 1024)          # the table is the source of truth
    assert tuple(col) == (10, 20)              # the legacy columns stay in sync for rollback
    assert store.project_retention(5) == (10, 20, 1024)


def test_reader_falls_back_to_legacy_columns(store):
    _add_project(store, 5, "p5")
    store.conn.execute("UPDATE projects SET retention_days = 7, retention_error_days = 30 WHERE id = 5")
    assert store.project_retention(5) == (7, 30, None)   # no table row: the columns are the fallback
    assert store.project_retention(99) == (None, None, None)  # unknown project


def test_legacy_columns_backfill_into_the_table_on_open(tmp_path):
    # an old catalog that only has the projects columns set
    s = Store(tmp_path / "traces.db")
    _add_project(s, 5, "p5")
    s.conn.execute("UPDATE projects SET retention_days = 7, retention_error_days = 30 WHERE id = 5")
    s.close()
    # reopening runs the idempotent backfill: the column values carry over into project_retention
    s2 = Store(tmp_path / "traces.db")
    with s2.catalog() as c:
        row = c.execute("SELECT days, error_days, max_bytes FROM project_retention WHERE project_id = 5").fetchone()
    assert tuple(row) == (7, 30, None)
    assert s2.project_retention(5) == (7, 30, None)
    s2.close()


# -- cleanup enforces the per-project day limits -----------------------------------------------------

def test_per_project_days_drops_the_old_shard(store, tmp_path):
    now = T0 + 200 * DAY
    store.upsert_spans(1, [sp(1, 1, T0), sp(2, 1, now - 3 * DAY)])
    store.set_project_retention(1, 60)
    removed = store.cleanup(now_ms=now // 10**6, min_idle_s=0)  # no server-wide arguments
    assert removed == 1
    assert shard_files(tmp_path) == ["2024-05.db"]             # the 2023-11 shard is gone
    assert [t.trace_id for t in store.list_traces(1)] == [(2).to_bytes(16, "big")]


def test_per_project_error_days_keep_error_traces(store, tmp_path):
    now = T0 + 200 * DAY
    store.upsert_spans(1, [sp(1, 1, T0), sp(2, 1, T0 + 5 * DAY, error=True)])
    store.set_project_retention(1, 60, 365)                    # normal 60 days, errors 365 days
    store.cleanup(now_ms=now // 10**6, min_idle_s=0)
    ids = {t.trace_id for t in store.list_traces(1)}
    assert (2).to_bytes(16, "big") in ids and (1).to_bytes(16, "big") not in ids


# -- cleanup enforces the per-project byte cap -------------------------------------------------------

def test_per_project_max_bytes_drops_oldest_shards(store, tmp_path):
    store.upsert_spans(1, [sp(i, 1, T0 + i * 40 * DAY, content=None) for i in range(1, 5)])
    _add_project(store, 2, "two")
    store.upsert_spans(2, [sp(1, 1, T0)])
    before = len(store.months(1))
    cap = store._project_bytes(1) // 2
    store.set_project_retention(1, None, None, max_bytes=cap)
    store.cleanup(min_idle_s=0)
    assert len(store.months(1)) < before                       # at least one shard dropped
    assert store._project_bytes(1) <= cap
    assert len(store.months(2)) == 1                           # the other project is untouched


def test_deleting_a_project_removes_its_retention_row(store):
    # drop_project_data must clear the table too, so a reused project id cannot inherit a stale cap
    _add_project(store, 5, "p5")
    store.set_project_retention(5, 10)
    store.drop_project_data(5)
    with store.catalog() as c:
        assert c.execute("SELECT COUNT(*) FROM project_retention WHERE project_id = 5").fetchone()[0] == 0


# -- the scheduler enforces retention on its tick -----------------------------------------------------

def test_scheduler_tick_enforces_per_project_retention(store):
    # T0 (2023-11) is far older than any 60-day window, so the scheduler's retention step must drop it
    store.upsert_spans(1, [sp(1, 1, T0)])
    store.set_project_retention(1, 60)
    assert store.list_traces(1)  # present before the scheduler runs
    Scheduler(store, lambda: None).tick()
    assert store.list_traces(1) == []  # the retention step enforced the per-project limit


def test_scheduler_retention_step_runs_at_most_hourly(store):
    ran = []
    real = store.cleanup

    def counting(*a, **k):
        ran.append(1)
        return real(*a, **k)

    store.cleanup = counting
    s = Scheduler(store, lambda: None)
    s.tick(0)      # first tick: retention is due
    s.tick(30)     # 30 s later: not due again
    s.tick(60)
    assert len(ran) == 1
    s.tick(3600)   # an hour later: due again
    assert len(ran) == 2