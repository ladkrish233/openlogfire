"""Cold tier (scale step B): old days move from SQLite to Parquet and every read still returns the same thing."""

import os
import time

import pytest

pytest.importorskip("duckdb")
pytest.importorskip("pyarrow")

from traceviewer import coldstore  # noqa: E402
from traceviewer.models import Span  # noqa: E402
from traceviewer.partition import POOL  # noqa: E402
from traceviewer.store import Store  # noqa: E402

DAY = 86_400 * 10**9
NOW = (int(time.time()) // 86400) * 86400 * 10**9 + 12 * 3600 * 10**9  # noon today, UTC


def span(t: int, n: int, start: int, **kw) -> Span:
    d = dict(trace_id=t.to_bytes(16, "big"), span_id=n.to_bytes(8, "big"), parent_span_id=None if n == 1 else (1).to_bytes(8, "big"),
             name=f"op{n}", kind=1, start_ns=start, end_ns=start + 10**8, status=0, service_name=f"svc{t % 3}", attributes='{"k": 1}',
             resource="{}", error=t % 5 == 0, received_at=start // 10**6, operation_name="chat" if n == 2 else None,
             semantic_kind="llm" if n == 2 else None, content=f"messages of trace {t} span {n} " * 20)
    d.update(kw)
    return Span(**d)


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENLOGFIRE_HOT_DAYS", "3")
    s = Store(tmp_path / "traces.db")
    for t in range(1, 25):  # one trace a day going back 12 days, two a day; three spans each
        start = NOW - (t // 2) * DAY - t * 10**9
        s.upsert_spans(1, [span(t, n, start + n * 10**6) for n in (1, 2, 3)])
    yield s
    s.close()


def snapshot(s: Store) -> dict:
    out = {}
    for t in range(1, 25):
        tid = t.to_bytes(16, "big")
        out[t] = ([(x.span_id, x.name, x.start_ns, x.error, x.attributes, x.service_name, x.operation_name) for x in s.get_trace(1, tid)],
                  [s.get_span_content(1, tid, n.to_bytes(8, "big")) for n in (1, 2, 3)])
    return out


def test_compacted_days_read_back_identically_and_leave_sqlite(store):
    before = snapshot(store)
    listed = [t.trace_id for t in store.list_traces(1, None, 100)]
    days = coldstore.due_days(store, 1, NOW / 1e9)
    assert days and all(d < coldstore.day_of(NOW - 3 * DAY) for d in days)
    moved = coldstore.compact(store, NOW / 1e9)
    assert moved == 3 * len(range(8, 25))  # traces 8..24 are four or more days old (hot window: 3 days)
    assert coldstore.due_days(store, 1, NOW / 1e9) == []  # nothing old left in SQLite
    assert snapshot(store) == before  # every trace and every body reads the same
    assert [t.trace_id for t in store.list_traces(1, None, 100)] == listed  # lists come from the summaries, untouched
    path = store.path_of(1, store.months(1)[0])
    old = POOL.reader(path).execute("SELECT count(*) FROM spans WHERE start_ns < ?", ((NOW // DAY - 3) * DAY,)).fetchone()[0]
    assert old == 0
    assert coldstore.compact(store, NOW / 1e9) == 0  # a rerun has nothing to do


def test_late_spans_for_a_cold_day_are_merged_and_moved_later(store):
    coldstore.compact(store, NOW / 1e9)
    t = 20  # ten days old, already cold
    tid = t.to_bytes(16, "big")
    start = NOW - (t // 2) * DAY - t * 10**9
    store.upsert_spans(1, [span(t, 9, start + 9 * 10**6), span(t, 2, start + 2 * 10**6, name="op2-resent")])
    names = sorted(x.name for x in store.get_trace(1, tid))
    assert names == ["op1", "op2-resent", "op3", "op9"]  # hot wins over the cold copy of span 2, no duplicates
    assert coldstore.compact(store, NOW / 1e9) == 2  # the late spans become a second file for that day
    assert sorted(x.name for x in store.get_trace(1, tid)) == names  # both copies of span 2 cold now: the newer file wins


def test_retention_drops_whole_cold_days(store):
    coldstore.compact(store, NOW / 1e9)
    n_days = len(coldstore.cold_days(store, 1))
    before = coldstore.cold_days(store, 1)
    store.cleanup(retention_days=6, now_ms=NOW // 10**6)
    left = coldstore.cold_days(store, 1)
    gone = before - left
    assert 0 < len(left) < n_days and gone
    assert all(coldstore._day_lo(d) + DAY > NOW - 6 * DAY for d in left)  # only days wholly past the cutoff went
    assert not any((coldstore.root(store) / "1" / d).exists() for d in gone)  # as files


def test_project_delete_removes_cold_files(store):
    coldstore.compact(store, NOW / 1e9)
    assert (coldstore.root(store) / "1").is_dir()
    store.drop_project_data(1)
    assert not (coldstore.root(store) / "1").exists() and coldstore.cold_days(store, 1) == set()


def test_a_failed_copy_deletes_nothing(store, monkeypatch):
    day = coldstore.due_days(store, 1, NOW / 1e9)[0]
    before = snapshot(store)
    real = coldstore._write

    def broken(path, table, row_group):  # simulate a short write: the file lands with fewer rows
        real(path, table.slice(0, max(0, table.num_rows - 1)) if path.name.startswith("spans-") else table, row_group)
    monkeypatch.setattr(coldstore, "_write", broken)
    with pytest.raises(RuntimeError):
        coldstore.compact_day(store, 1, day)
    assert day not in coldstore.cold_days(store, 1) and snapshot(store) == before  # SQLite untouched, no cold copy used
    assert not any(p.name.startswith("spans-") for p in (coldstore.root(store) / "1" / day).glob("*.parquet"))


def test_off_without_the_switch(monkeypatch):
    monkeypatch.delenv("OPENLOGFIRE_COLD", raising=False)
    assert not coldstore.enabled()
    monkeypatch.setenv("OPENLOGFIRE_COLD", "1")
    assert coldstore.enabled()
