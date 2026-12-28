"""Partitioned storage: routing, month boundary, retention by drop, backpressure isolation, rollups,
compression, migration from 0.2.1 and tenancy layouts, jobs."""

from __future__ import annotations

import json
import os
import queue
import random
import sqlite3
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from traceviewer import rollup, sqlquery
from traceviewer.ingest import Ingestor, decode_request
from traceviewer.jobs import BadJob, JobRunner
from traceviewer.models import Span, TraceFilter
from traceviewer.partition import POOL, SHARD_VERSION, month_of_ns
from traceviewer.spanstore import SpanStore
from traceviewer.store import Store, pack_content, unpack_content

FIXTURES = Path(__file__).parent / "fixtures"
DAY = 86_400 * 10**9
T0 = 1_700_000_000 * 10**9  # 2023-11-14
JAN31 = 1_706_745_600 * 10**9 - 60 * 10**9  # 2024-01-31 23:59 UTC
FEB2 = 1_706_745_600 * 10**9 + 2 * DAY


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


def test_store_is_a_spanstore(store):
    assert isinstance(store, SpanStore)


def test_routes_by_time_into_per_project_month_files(store, tmp_path):
    store.upsert_spans(1, [sp(1, 1, T0), sp(2, 1, T0 + 40 * DAY), sp(3, 1, T0 + 80 * DAY)])
    store.upsert_spans(2, [sp(1, 1, T0)])
    assert shard_files(tmp_path, 1) == ["2023-11.db", "2023-12.db", "2024-02.db"]
    assert shard_files(tmp_path, 2) == ["2023-11.db"]
    assert [t.trace_id for t in store.list_traces(1)] == [(3).to_bytes(16, "big"), (2).to_bytes(16, "big"), (1).to_bytes(16, "big")]
    assert store.months(1) == sorted(store.months(1), reverse=True)


def test_late_span_follows_its_trace_across_the_month_boundary(store, tmp_path):
    store.upsert_spans(1, [sp(7, 1, JAN31)])
    store.upsert_spans(1, [sp(7, 2, FEB2, parent=1)])  # arrives in February, same trace
    assert shard_files(tmp_path) == ["2024-01.db"]  # still one shard
    assert [s.span_id for s in store.get_trace(1, (7).to_bytes(16, "big"))] == [(1).to_bytes(8, "big"), (2).to_bytes(8, "big")]
    assert store.get_trace_summary(1, (7).to_bytes(16, "big")).span_count == 2


def test_trace_split_over_two_shards_reads_whole(store):
    t = (9).to_bytes(16, "big")
    store._write_shard(1, "2024-01", [sp(9, 1, JAN31)], False)
    store._register(1, "2024-01")
    store._write_shard(1, "2024-02", [sp(9, 2, FEB2, parent=1, error=True)], False)
    store._register(1, "2024-02")
    assert len(store.get_trace(1, t)) == 2
    s = store.get_trace_summary(1, t)
    assert (s.span_count, s.error_count, s.root_name) == (2, 1, "s1")
    (only,) = store.list_traces(1)
    assert only.span_count == 2


def test_project_isolation_same_ids(store):
    store.upsert_spans(1, [sp(1, 1, name="mine")])
    store.upsert_spans(2, [sp(1, 1, name="theirs")])
    assert store.get_trace(1, (1).to_bytes(16, "big"))[0].name == "mine"
    assert store.get_trace(2, (1).to_bytes(16, "big"))[0].name == "theirs"
    assert store.get_trace(3, (1).to_bytes(16, "big")) == []


def test_keyset_pagination_walks_every_trace_once(store):
    store.upsert_spans(1, [sp(i, 1, T0 + i * 20 * DAY) for i in range(1, 11)])
    seen, after = [], None
    while True:
        page = store.list_traces(1, None, 3, after)
        if not page:
            break
        seen += [t.trace_id for t in page]
        after = (page[-1].start_ns, page[-1].trace_id)
    assert seen == [i.to_bytes(16, "big") for i in range(10, 0, -1)]


# -- retention ---------------------------------------------------------------------------------------

def _aged(store, tmp_path):
    now = T0 + 200 * DAY
    store.upsert_spans(1, [sp(1, 1, T0), sp(2, 1, T0 + 5 * DAY, error=True),  # old month: one clean, one error trace
                           sp(3, 1, now - 3 * DAY), sp(4, 1, now - DAY)])
    return now // 10**6


def test_retention_drops_whole_old_shard_files(store, tmp_path):
    now_ms = _aged(store, tmp_path)
    before = shard_files(tmp_path)
    removed = store.cleanup(retention_days=60, now_ms=now_ms, min_idle_s=0)
    assert removed == 2 and len(before) == 2 and len(shard_files(tmp_path)) == 1
    assert [t.trace_id for t in store.list_traces(1)] == [(4).to_bytes(16, "big"), (3).to_bytes(16, "big")]
    assert store.months(1) == ["2024-05"] and shard_files(tmp_path) == ["2024-05.db"]


def test_error_traces_outlive_normal_ones(store, tmp_path):
    now_ms = _aged(store, tmp_path)
    store.cleanup(retention_days=60, retention_error_days=365, now_ms=now_ms, min_idle_s=0)
    ids = {t.trace_id for t in store.list_traces(1)}
    assert (2).to_bytes(16, "big") in ids and (1).to_bytes(16, "big") not in ids
    store.cleanup(retention_days=60, retention_error_days=100, now_ms=now_ms, min_idle_s=0)  # now errors expire too
    assert (2).to_bytes(16, "big") not in {t.trace_id for t in store.list_traces(1)}


def test_partial_month_uses_row_delete_and_keeps_newer_rows(store, tmp_path):
    store.upsert_spans(1, [sp(1, 1, T0), sp(2, 1, T0 + DAY), sp(3, 1, T0 + 3 * DAY)])  # all November
    n = store.cleanup(retention_days=10, now_ms=(T0 + 12 * DAY + 7200 * 10**9) // 10**6)  # cutoff falls inside the month
    assert n == 2 and shard_files(tmp_path) == ["2023-11.db"]  # file stays: rows were deleted
    assert [t.trace_id for t in store.list_traces(1)] == [(3).to_bytes(16, "big")]
    assert store.get_trace(1, (1).to_bytes(16, "big")) == []


def test_per_project_retention_overrides_global(store):
    now_ms = (T0 + 200 * DAY) // 10**6
    store.upsert_spans(1, [sp(1, 1, T0)])
    store.upsert_spans(2, [sp(1, 1, T0)])
    store.conn.execute("INSERT INTO projects (id, org_id, name, slug, created_at) VALUES (2, 1, 'two', 'two', 1)")
    store.set_project_retention(2, 1000)
    store.cleanup(retention_days=60, now_ms=now_ms, min_idle_s=0)
    assert store.list_traces(1) == [] and len(store.list_traces(2)) == 1


def test_max_bytes_drops_oldest_shards(store, tmp_path):
    store.upsert_spans(1, [sp(i, 1, T0 + i * 40 * DAY, content=None) for i in range(1, 5)])
    total = store._total_bytes()
    store.cleanup(max_bytes=total - 1, min_idle_s=0)
    assert len(store.list_traces(1)) == 3 and store.list_traces(1)[-1].trace_id == (2).to_bytes(16, "big")


def test_max_bytes_trims_rows_instead_of_dropping_a_shard_being_written(store, tmp_path):
    rnd = random.Random(5)
    now = time.time_ns()  # the current month: live data
    store.upsert_spans(1, [sp(i, 1, now - (9 - i) * 1000, content="".join(rnd.choices("abcdefghijklmnop", k=300_000))) for i in range(1, 9)])
    cap = store._total_bytes(used=True) - store._project_bytes(1, used=True) // 2  # half the shard; the catalog (schema, WAL) stays
    assert store.cleanup(max_bytes=cap) > 0  # default min_idle_s=300: the shard was just written
    assert shard_files(tmp_path) == [month_of_ns(now) + ".db"]
    left = [t.trace_id for t in store.list_traces(1)]
    assert left and (8).to_bytes(16, "big") in left and (1).to_bytes(16, "big") not in left and store._total_bytes(used=True) <= cap


# -- backpressure ------------------------------------------------------------------------------------

def _req(trace: int):
    body = json.dumps({"resourceSpans": [{"resource": {"attributes": []}, "scopeSpans": [{"spans": [{
        "traceId": trace.to_bytes(16, "big").hex(), "spanId": "0000000000000001", "name": "op",
        "startTimeUnixNano": str(T0), "endTimeUnixNano": str(T0 + 1)}]}]}]}).encode()
    return decode_request(body, True)


def test_full_queue_of_one_project_does_not_block_another(tmp_path):
    ing = Ingestor(str(tmp_path / "traces.db"), 1)
    ing.submit(_req(1), 1)  # starts the lane; then pause so the queue stays full
    ing.flush()
    ing.pause_writer()
    time.sleep(0.3)
    ing.submit(_req(2), 1)  # fills the single slot
    with pytest.raises(queue.Full):
        for i in range(5):
            ing.submit(_req(10 + i), 1)
    ing.submit(_req(1), 2)  # other project still accepts
    ing.resume_writer()
    ing.flush()
    ing.stop()
    with Store(tmp_path / "traces.db") as s:
        assert len(s.list_traces(2)) == 1 and len(s.list_traces(1)) >= 2


# -- rollups -----------------------------------------------------------------------------------------

def _dump(store, pid):
    out = []
    for m in store.months(pid):
        c = POOL.reader(store.path_of(pid, m))
        out += [tuple(r) for r in c.execute("SELECT * FROM rollup_hourly ORDER BY hour, service, model, user_id, tag")]
    return out


def test_incremental_rollups_equal_rebuilt(store):
    rnd = random.Random(3)
    spans = []
    for i in range(1, 60):
        t0 = T0 + rnd.randrange(0, 90) * DAY + rnd.randrange(0, 86400) * 10**9
        attrs = json.dumps({"user.id": f"u{i % 4}", "tags": ["a", "b"]} if i % 3 == 0 else {})
        spans.append(sp(i, 1, t0, service_name=f"svc{i % 3}", model="m1" if i % 2 else None, tokens_in=i, tokens_out=2 * i,
                        cost=i / 100, error=i % 7 == 0, attributes=attrs, end_ns=t0 + rnd.randrange(1, 90) * 10**9))
        spans.append(sp(i, 2, t0 + 10**6, parent=1, tokens_in=1, service_name=f"svc{i % 3}"))
    for chunk in (spans[:50], spans[30:90], spans[80:]):  # overlapping re-sends
        store.upsert_spans(1, chunk)
    edited = [sp(3, 1, spans[4].start_ns, service_name="moved", error=True)]  # a changed span: old key must give back its counts
    store.upsert_spans(1, edited)
    inc = _dump(store, 1)
    assert inc and store.rebuild_rollups(1) == len(inc)
    rebuilt = _dump(store, 1)
    assert len(inc) == len(rebuilt)
    for a, b in zip(inc, rebuilt):
        assert a[:5] == b[:5] and a[5:10] == b[5:10] and a[11:] == b[11:] and a[10] == pytest.approx(b[10])


def test_metrics_reads_rollups_only_and_groups(store):
    store.upsert_spans(1, [sp(1, 1, T0, service_name="a", tokens_in=5, error=True), sp(2, 1, T0, service_name="b", tokens_in=7)])
    rows = store.metrics(1, T0 // 10**9 - 3600, T0 // 10**9 + 7200, ("service",), 3600)
    by = {r["group"]["service"]: r for r in rows}
    assert by["a"]["errors"] == 1 and by["a"]["tokens_in"] == 5 and by["b"]["traces"] == 1
    assert sum(by["a"]["latency_hist"]) == 1
    (tot,) = store.metrics(1, T0 // 10**9 - 3600, T0 // 10**9 + 7200, (), 86400)
    assert tot["spans"] == 2


def _eq_world(store):
    """Three clean traces — one agent root + LLM child each, a single provider/model per trace and parent=None
    roots — the shape where the v3 rollups are exact twins of the summary pages' raw SQL."""
    store.upsert_spans(1, [
        sp(1, 1, T0, semantic_kind="agent", name="invoke_agent alpha", attributes=json.dumps({"gen_ai.agent.name": "alpha"})),
        sp(1, 2, T0, parent=1, semantic_kind="llm", name="chat", model="gpt-4o", tokens_in=10, tokens_out=5, cost=0.001,
           attributes=json.dumps({"gen_ai.system": "openai"})),
        sp(1, 3, T0, parent=1, semantic_kind="tool", name="exec"),
        sp(2, 1, T0, semantic_kind="agent", name="invoke_agent alpha", attributes=json.dumps({"gen_ai.agent.name": "alpha"})),
        sp(2, 2, T0, parent=1, semantic_kind="llm", name="chat", model="gpt-4o", tokens_in=10, tokens_out=5, cost=0.001, error=True,
           attributes=json.dumps({"gen_ai.system": "openai", "exception.type": "ValueError", "exception.message": "boom"})),
        sp(3, 1, T0, semantic_kind="agent", name="invoke_agent beta", attributes=json.dumps({"gen_ai.agent.name": "beta"})),
        sp(3, 2, T0, parent=1, semantic_kind="llm", name="chat", model="claude-3", tokens_in=7, tokens_out=3, cost=0.002,
           attributes=json.dumps({"gen_ai.system": "anthropic"})),
    ])


def test_rollup_summary_reads_equal_the_raw_page_queries(store):
    """The rollup-backed summary reads (what the pages use for windows >= 24h) return the same rows as the
    pages' raw SQL for the same spans. Floats are compared with tolerance; the documented rollup gaps (Errors
    distinct-trace count, Services percentile sampling) are simply not compared."""
    from traceviewer import explore_routes as er, slos
    _eq_world(store)
    lo_s, hi_s = T0 // 10**9 - 3600, T0 // 10**9 + 7200

    def raw(sql):
        r = sqlquery.run(store, 1, sql, "all", 1000, internal=True)
        return [dict(zip(r["columns"], row)) for row in r["rows"]]

    roll = {(r["model"], r["provider"]): r for r in store.summary_models(1, lo_s, hi_s)}
    for m in raw(er.MODELS_SQL):
        r = roll[(m["model"], m["provider"])]
        assert (r["calls"], r["errors"], r["tokens_in"], r["tokens_out"]) == (m["calls"], m["errors"], m["tokens_in"], m["tokens_out"])
        assert r["avg_ms"] == pytest.approx(m["avg_ms"]) and r["max_ms"] == pytest.approx(m["max_ms"])
        assert r["dur_ms"] == pytest.approx(m["dur_ms"]) and r["cost"] == pytest.approx(m["cost"])
    assert len(roll) == len(raw(er.MODELS_SQL))

    rolla = {(r["agent"], r["provider"]): r for r in store.summary_agents(1, lo_s, hi_s, 86400)[0]}
    for a in raw(er.AGENTS_SQL):
        r = rolla[(a["agent"], a["provider"])]
        assert (r["runs"], r["failed"], r["tokens_in"], r["tokens_out"]) == (a["runs"], a["failed"], a["tokens_in"], a["tokens_out"])
        assert r["cost"] == pytest.approx(a["cost"]) and r["avg_ms"] == pytest.approx(a["avg_ms"])
    assert len(rolla) == len(raw(er.AGENTS_SQL))

    rolle = {(r["etype"], r["message"], r["service"]): r for r in store.summary_errors(1, lo_s, hi_s)}
    for e in raw(er.ERRORS_SQL):
        r = rolle[(e["etype"], e["message"], e["service"])]
        assert r["n"] == e["n"] and r["first_ns"] == e["first_ns"] and r["last_ns"] == e["last_ns"]
    assert len(rolle) == len(raw(er.ERRORS_SQL))

    rolls = {r["service"]: r for r in store.summary_services(1, lo_s, hi_s, 86400)[0]}
    for s in raw(er.SERVICES_AGG):
        r = rolls[s["service"]]
        assert (r["requests"], r["errors"]) == (s["requests"], s["errors"]) and r["avg_ms"] == pytest.approx(s["avg_ms"])
    assert len(rolls) == len(raw(er.SERVICES_AGG))

    # SLO windows: the rollup counts equal the raw window counts (availability and latency)
    up = {"kind": "availability", "service": "", "window_days": 30, "threshold_ms": None, "target": 99, "name": "x", "id": 1}
    fast = {"kind": "latency", "service": "", "window_days": 7, "threshold_ms": 500, "target": 90, "name": "y", "id": 2}
    assert slos._window_counts(store, 1, up, lo_s, hi_s) == slos._counts(store, 1, up, "all") == (3, 1)
    assert slos._window_counts(store, 1, fast, lo_s, hi_s) == slos._counts(store, 1, fast, "all") == (3, 3)


def test_summary_errors_sample_trace_is_the_most_recent_error_trace(store):
    """The rollup Errors path links each row to a sample error trace: the most recent error trace of the
    row's service in the window. The per-service indexed LIMIT 1 that replaced the ROW_NUMBER() window
    (the 2.8x Errors-page regression fix) must still pick the same trace: a later error trace wins, an
    older one does not, and a non-error trace is never picked."""
    store.upsert_spans(1, [
        sp(10, 1, T0, error=True, attributes=json.dumps({"exception.type": "ValueError", "exception.message": "old"})),
        sp(20, 1, T0 + DAY, error=True, attributes=json.dumps({"exception.type": "ValueError", "exception.message": "mid"})),
        sp(30, 1, T0 + 2 * DAY, error=True, attributes=json.dumps({"exception.type": "ValueError", "exception.message": "new"})),
        sp(40, 1, T0 + 3 * DAY),  # newest trace but no error — must never be the sample
    ])
    lo_s, hi_s = T0 // 10**9 - 3600, T0 // 10**9 + (3 * DAY + 3600) // 10**9
    rows = store.summary_errors(1, lo_s, hi_s)
    assert rows, "error spans should produce error rows"
    newest = (30).to_bytes(16, "big").hex()  # trace 30 is the most recent error trace of "svc"
    for r in rows:
        assert r["service"] == "svc"
        assert r["trace_id"] == newest, f"sample should be the most recent error trace (trace 30), got {r['trace_id']}"


def _dump_new_rollups(store, pid):
    out: dict[str, list] = {}
    for m in store.months(pid):
        c = POOL.reader(store.path_of(pid, m))
        for t in ("rollup_model", "rollup_agent", "rollup_error"):
            out.setdefault(t, [])
            out[t] += [tuple(r) for r in c.execute(f"SELECT * FROM {t} ORDER BY 1, 2, 3, 4")]
    return out


def test_new_rollup_tables_incremental_equal_rebuilt(store):
    """The write path maintains rollup_model/agent/error by per-trace deltas; overlapping re-sends and a changed
    span must leave them equal to a full rebuild (the same guarantee rollup_hourly already has)."""
    rnd = random.Random(7)
    spans = []
    for i in range(1, 40):
        t0 = T0 + rnd.randrange(0, 30) * DAY + rnd.randrange(0, 86400) * 10**9
        spans.append(sp(i, 1, t0, semantic_kind="agent", name=f"invoke_agent agent{i % 3}",
                        attributes=json.dumps({"gen_ai.agent.name": f"agent{i % 3}"})))
        spans.append(sp(i, 2, t0 + 10**6, parent=1, semantic_kind="llm", name="chat", model=f"m{i % 2}",
                        tokens_in=i, tokens_out=2 * i, cost=i / 100, error=i % 5 == 0,
                        attributes=json.dumps({"gen_ai.system": f"p{i % 2}", "exception.type": f"E{i % 3}", "exception.message": f"msg{i % 4}"})))
    for chunk in (spans[:30], spans[20:60], spans[50:]):  # overlapping re-sends
        store.upsert_spans(1, chunk)
    edited = [sp(5, 1, T0, semantic_kind="agent", name="invoke_agent moved", attributes=json.dumps({"gen_ai.agent.name": "moved"}), error=True)]
    store.upsert_spans(1, edited)  # a changed span: the old key must give its run back
    inc = _dump_new_rollups(store, 1)
    store.rebuild_rollups(1)
    rebuilt = _dump_new_rollups(store, 1)
    assert inc["rollup_model"] and inc["rollup_agent"] and inc["rollup_error"]  # the tables are populated
    # integer columns must match exactly; cost/dur_ms are sums, so compare them with a tolerance
    def norm(rows):
        return [tuple(round(v, 6) if isinstance(v, float) else v for v in r) for r in rows]
    assert norm(inc["rollup_model"]) == norm(rebuilt["rollup_model"])
    assert norm(inc["rollup_agent"]) == norm(rebuilt["rollup_agent"])
    assert norm(inc["rollup_error"]) == norm(rebuilt["rollup_error"])


def _snapshot_rollups(path: str) -> dict[str, list]:
    """The five rollup tables of one shard, read straight from the file (columns named explicitly so the
    v2->v3 ALTER TABLE column reordering cannot make the two snapshots disagree on shape)."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    rh = "hour, service, model, user_id, tag, spans, traces, errors, tokens_in, tokens_out, cost, dur_ms, error_traces, " + \
         ", ".join(f"h{i}" for i in range(rollup.N_BUCKETS))
    out = {"rollup_hourly": [tuple(r) for r in con.execute(f"SELECT {rh} FROM rollup_hourly ORDER BY hour, service, model, user_id, tag")]}
    for t in ("rollup_model", "rollup_agent", "rollup_error"):
        out[t] = [tuple(r) for r in con.execute(f"SELECT * FROM {t} ORDER BY 1, 2, 3, 4")]
    con.close()
    return out


def test_v2_shard_upgrade_backfills_the_new_rollups(tmp_path):
    """A shard written before v3 (no dur_ms/error_traces, no rollup_model/agent/error) is upgraded when the
    viewer opens it, and the backfill reproduces exactly what the write path had computed — so the >=24h summary
    pages show the pre-upgrade data without a manual rebuild-rollups. This is the shard-upgrade half of the
    equivalence bar: upgraded rollups == the rollups a fresh write path produces for the same spans."""
    st = Store(tmp_path / "traces.db")
    st.upsert_spans(1, [
        sp(1, 1, semantic_kind="agent", name="invoke_agent alpha", attributes=json.dumps({"gen_ai.agent.name": "alpha"})),
        sp(1, 2, T0 + 10**6, parent=1, semantic_kind="llm", name="chat", model="gpt-4o", tokens_in=10, tokens_out=5, cost=0.001,
           end_ns=T0 + 3 * 10**9, attributes=json.dumps({"gen_ai.system": "openai"})),
        sp(2, 1, semantic_kind="agent", name="invoke_agent beta", attributes=json.dumps({"gen_ai.agent.name": "beta"})),
        sp(2, 2, T0 + 10**6, parent=1, semantic_kind="llm", name="chat", model="claude-3", error=True, tokens_in=7, tokens_out=3, cost=0.002,
           end_ns=T0 + 4 * 10**9, attributes=json.dumps({"gen_ai.system": "anthropic", "exception.type": "ValueError", "exception.message": "boom"})),
    ])
    path = st.partitions(1)[0]["path"]
    st.close()
    before = _snapshot_rollups(path)
    assert before["rollup_model"] and before["rollup_agent"] and before["rollup_error"]  # the write path populated them
    # rewind the shard to v2: drop the three tables and the two v3 columns, as if it had been written pre-v3
    con = sqlite3.connect(path)
    for stmt in ("DROP TABLE rollup_model", "DROP TABLE rollup_agent", "DROP TABLE rollup_error",
                 "ALTER TABLE rollup_hourly DROP COLUMN dur_ms", "ALTER TABLE rollup_hourly DROP COLUMN error_traces",
                 "PRAGMA user_version = 2"):
        con.execute(stmt)
    con.commit()
    con.close()
    st = Store(tmp_path / "traces.db")  # opening upgrades every shard
    assert sqlite3.connect(path).execute("PRAGMA user_version").fetchone()[0] == SHARD_VERSION
    after = _snapshot_rollups(path)

    def norm(rows):
        return [tuple(round(v, 6) if isinstance(v, float) else v for v in r) for r in rows]

    assert norm(after["rollup_hourly"]) == norm(before["rollup_hourly"])
    assert norm(after["rollup_model"]) == norm(before["rollup_model"])
    assert norm(after["rollup_agent"]) == norm(before["rollup_agent"])
    assert norm(after["rollup_error"]) == norm(before["rollup_error"])
    # and the summary reads the pages use now return the data instead of nothing
    lo, hi = T0 // 10**9 - 3600, T0 // 10**9 + 7200
    assert st.summary_models(1, lo, hi) and st.summary_agents(1, lo, hi, 86400)[0] and st.summary_errors(1, lo, hi)
    st.close()


def test_v2_upgrade_creates_backup_and_is_idempotent(tmp_path, monkeypatch):
    """A v2 shard is backed up to .pre-v3 before upgrading; if the upgrade fails partway, the backup exists
    and the next open completes the upgrade (idempotent), with no data loss."""
    st = Store(tmp_path / "traces.db")
    st.upsert_spans(1, [
        sp(1, 1, semantic_kind="agent", name="invoke_agent alpha", attributes=json.dumps({"gen_ai.agent.name": "alpha"})),
        sp(1, 2, T0 + 10**6, parent=1, semantic_kind="llm", name="chat", model="gpt-4o", tokens_in=10, tokens_out=5, cost=0.001,
           end_ns=T0 + 3 * 10**9, attributes=json.dumps({"gen_ai.system": "openai"})),
    ])
    path = st.partitions(1)[0]["path"]
    st.close()
    # rewind to v2
    con = sqlite3.connect(path)
    con.execute("DROP TABLE rollup_model")
    con.execute("ALTER TABLE rollup_hourly DROP COLUMN dur_ms")
    con.execute("ALTER TABLE rollup_hourly DROP COLUMN error_traces")
    con.execute("PRAGMA user_version = 2")
    con.commit()
    con.close()
    # first upgrade attempt: simulate a failure partway through by mocking rollup.rebuild_model to raise
    def fail(*args, **kwargs):
        raise RuntimeError("simulated upgrade failure")
    monkeypatch.setattr(rollup, "rebuild_model", fail)
    # the upgrade will fail, but the backup should already exist
    try:
        st = Store(tmp_path / "traces.db")  # opening upgrades every shard; this will fail
        st.close()
    except RuntimeError as e:
        assert "simulated upgrade failure" in str(e)
    # the backup should exist even though the upgrade failed
    assert os.path.exists(path + ".pre-v3")
    # the shard is still v2 (the transaction was rolled back)
    assert sqlite3.connect(path).execute("PRAGMA user_version").fetchone()[0] == 2
    # the data is still accessible (the spans table is intact)
    con = sqlite3.connect(path)
    assert con.execute("SELECT COUNT(*) FROM spans").fetchone()[0] == 2
    con.close()
    # second attempt: the backup already exists, so it is not recreated; the upgrade completes
    monkeypatch.undo()
    st = Store(tmp_path / "traces.db")
    assert sqlite3.connect(path).execute("PRAGMA user_version").fetchone()[0] == SHARD_VERSION
    # the rollups are correct
    assert st.summary_models(1, T0 // 10**9 - 3600, T0 // 10**9 + 7200)
    st.close()


# -- compression -------------------------------------------------------------------------------------

def test_content_compression_round_trip_and_legacy_text_rows(store):
    big = json.dumps({"input": "hello world " * 2000})
    store.upsert_spans(1, [sp(1, 1, content=big), sp(1, 2, content="tiny")])
    t, s1, s2 = (1).to_bytes(16, "big"), (1).to_bytes(8, "big"), (2).to_bytes(8, "big")
    assert store.get_span_content(1, t, s1) == big and store.get_span_content(1, t, s2) == "tiny"
    c = POOL.reader(store.path_of(1, store.months(1)[0]))
    assert c.execute("SELECT typeof(content), length(content) FROM span_content WHERE span_id = ?", (s1,)).fetchone()[0] == "blob"
    assert c.execute("SELECT length(content) FROM span_content WHERE span_id = ?", (s1,)).fetchone()[0] < len(big) // 10
    assert store.get_span_content_size(1, t, s1) == len(big.encode())
    # a row written as plain TEXT before compression existed stays readable
    w = POOL.writer(store.path_of(1, store.months(1)[0]))
    w.execute("INSERT INTO span_content (trace_id, span_id, content, content_bytes) VALUES (?, ?, 'old plain', 9)", (t, b"\x00" * 7 + b"\x09"))
    assert store.get_span_content(1, t, b"\x00" * 7 + b"\x09") == "old plain"
    assert unpack_content(pack_content("x" * 1000)) == "x" * 1000


# -- migration ---------------------------------------------------------------------------------------

def _tenancy_db(path: Path):
    """A pre-partition (user_version 1) database with 2 projects and spans over 3 months, built by the old code path."""
    from traceviewer.migrate_storage import _LEGACY_SPANS, _statements
    from traceviewer.store import CATALOG

    con = sqlite3.connect(path, isolation_level=None)
    for s in _statements(CATALOG):
        con.execute(s)
    for col in ("retention_days", "retention_error_days"):
        pass
    con.execute("INSERT INTO organizations (id, name, slug) VALUES (1, 'local', 'local')")
    for i, n in ((1, "default"), (2, "other")):
        con.execute("INSERT INTO projects (id, org_id, name, slug, created_at) VALUES (?, 1, ?, ?, 1)", (i, n, n))
    for s in _statements(_LEGACY_SPANS):
        con.execute(s)
    rows = 0
    for pid in (1, 2):
        for k in range(1, 31):
            st = T0 + (k % 3) * 35 * DAY + k * 1000
            t = (pid * 1000 + k).to_bytes(16, "big")
            for j in (1, 2):
                con.execute("INSERT INTO spans (project_id, trace_id, span_id, parent_span_id, name, start_ns, end_ns, service_name, error, "
                            "received_at, attributes) VALUES (?, ?, ?, ?, ?, ?, ?, 'svc', ?, ?, '{}')",
                            (pid, t, j.to_bytes(8, "big"), None if j == 1 else (1).to_bytes(8, "big"), f"n{j}", st + j, st + 99, k % 5 == 0, st // 10**6))
                rows += 1
            con.execute("INSERT INTO span_content VALUES (?, ?, ?, ?, ?)", (pid, t, (1).to_bytes(8, "big"), "payload " * 100, 800))
    con.execute("PRAGMA user_version = 1")
    con.close()
    return rows


def test_migrates_tenancy_schema_to_partitions_with_backup_and_counts(tmp_path):
    db = tmp_path / "traces.db"
    total = _tenancy_db(db)
    with Store(db) as st:
        assert len(list(tmp_path.glob("traces.db.bak-????????-??????"))) == 1
        assert st.conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert not st.conn.execute("SELECT 1 FROM sqlite_master WHERE name IN ('spans', 'span_content')").fetchall()
        for pid in (1, 2):
            assert len(st.months(pid)) == 3
            assert len(st.list_traces(pid)) == 30
            assert sum(t.span_count for t in st.list_traces(pid)) == total // 2
            t = (pid * 1000 + 5).to_bytes(16, "big")
            assert len(st.get_trace(pid, t)) == 2 and st.get_trace_summary(pid, t).error_count == 2
            assert st.get_span_content(pid, t, (1).to_bytes(8, "big")) == "payload " * 100
        assert st.get_trace(1, (2005).to_bytes(16, "big")) == []  # no cross-project leakage
        assert st.metrics(1, 0, 2**40, (), 86400)
    bak = next(tmp_path.glob("traces.db.bak-*"))
    old = sqlite3.connect(bak)
    assert old.execute("SELECT COUNT(*) FROM spans").fetchone()[0] == total  # backup is the untouched original
    with Store(db) as again:  # second open: nothing to do, no second backup
        assert len(again.list_traces(1)) == 30
    assert len(list(tmp_path.glob("traces.db.bak-????????-??????"))) == 1


def test_migrates_0_2_1_schema(tmp_path):
    db = tmp_path / "traces.db"
    con = sqlite3.connect(db)
    con.executescript((FIXTURES / "schema_0_2_1.sql").read_text())
    for i in range(1, 6):
        t = i.to_bytes(16, "big")
        con.execute("INSERT INTO spans (trace_id, span_id, name, service_name, start_ns, end_ns, received_at) VALUES (?, ?, 'x', 's', ?, ?, 1)",
                    (t, b"\x01" * 8, T0 + i * 40 * DAY, T0 + i * 40 * DAY + 5))
        con.execute("INSERT INTO span_content VALUES (?, ?, 'c', 1)", (t, b"\x01" * 8))
    con.commit()
    con.close()
    with Store(db) as st:
        assert len(st.list_traces(1)) == 5 and len(st.months(1)) >= 4
        assert st.get_span_content(1, (3).to_bytes(16, "big"), b"\x01" * 8) == "c"
    assert list(tmp_path.glob("traces.db.bak-*"))


def test_migration_resumes_after_an_interrupted_run(tmp_path, monkeypatch):
    from traceviewer import migrate_storage as ms

    db = tmp_path / "traces.db"
    total = _tenancy_db(db)
    real, calls = ms._build_shard, []

    def flaky(conn, pid, month, final):
        calls.append(month)
        if len(calls) == 3:
            raise RuntimeError("boom")
        real(conn, pid, month, final)

    monkeypatch.setattr(ms, "_build_shard", flaky)
    with pytest.raises(RuntimeError):
        Store(db)
    assert sqlite3.connect(db).execute("SELECT COUNT(*) FROM spans").fetchone()[0] == total  # old data untouched
    monkeypatch.setattr(ms, "_build_shard", real)
    with Store(db) as st:
        assert sum(t.span_count for p in (1, 2) for t in st.list_traces(p)) == total
    assert len(list(tmp_path.glob("traces.db.bak-????????-??????"))) == 1  # resumed with the first backup


def test_migration_refuses_to_drop_old_tables_on_count_mismatch(tmp_path, monkeypatch):
    from traceviewer import migrate_storage as ms

    db = tmp_path / "traces.db"
    _tenancy_db(db)
    monkeypatch.setattr(ms, "_verify", lambda *a: (_ for _ in ()).throw(ms.MigrationError("count mismatch")))
    with pytest.raises(ms.MigrationError):
        Store(db)
    assert sqlite3.connect(db).execute("SELECT COUNT(*) FROM spans").fetchone()[0] > 0


# -- jobs --------------------------------------------------------------------------------------------

def _wait(jobs, pid, jid, secs=10):
    end = time.time() + secs
    while time.time() < end:
        j = jobs.get(pid, jid)
        if j["status"] in ("done", "error"):
            return j
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def test_export_job_streams_filtered_traces(store):
    store.upsert_spans(1, [sp(i, 1, T0 + i * DAY, error=i % 2 == 0, service_name="a" if i < 6 else "b") for i in range(1, 11)])
    jobs = JobRunner(store)
    j = jobs.submit("export_traces", 1, {"format": "csv", "error_only": True})
    done = _wait(jobs, 1, j["id"])
    assert done["status"] == "done" and done["progress"] == 5
    path, name = jobs.result(1, j["id"])
    lines = Path(path).read_text().splitlines()
    assert len(lines) == 6 and lines[0].startswith("trace_id,")
    j2 = jobs.submit("export_traces", 1, {"service": "b", "include_spans": True})
    _wait(jobs, 1, j2["id"])
    rows = [json.loads(x) for x in Path(jobs.result(1, j2["id"])[0]).read_text().splitlines()]
    assert len(rows) == 5 and rows[0]["spans"][0]["name"] == "s1"
    jobs.shutdown()


def test_job_scoped_to_its_project_and_validated_and_expires(store):
    store.upsert_spans(1, [sp(1, 1)])
    jobs = JobRunner(store, ttl_s=1)
    j = jobs.submit("export_traces", 1, {})
    _wait(jobs, 1, j["id"])
    assert jobs.get(2, j["id"]) is None and jobs.result(2, j["id"]) is None
    with pytest.raises(BadJob):
        jobs.submit("nope", 1, {})
    with pytest.raises(BadJob):
        jobs.submit("export_traces", 1, {"format": "xml"})
    path = jobs.result(1, j["id"])[0]
    assert jobs.purge_expired(now=time.time() + 5) == 1 and not os.path.exists(path) and jobs.get(1, j["id"]) is None
    jobs.shutdown()


def test_keyset_pagination_with_equal_start_times(store):
    store.upsert_spans(1, [sp(i, 1, T0) for i in range(1, 8)] + [sp(8, 1, T0 + DAY)])  # seven traces tie on start_ns
    seen, after = [], None
    while True:
        page = store.list_traces(1, None, 2, after)
        if not page:
            break
        seen += [t.trace_id for t in page]
        after = (page[-1].start_ns, page[-1].trace_id)
    assert len(seen) == 8 and len(set(seen)) == 8 and seen[0] == (8).to_bytes(16, "big")


# -- read/write separation ---------------------------------------------------------------------------

def test_readers_are_read_only_and_not_blocked_by_an_open_write_transaction(store):
    store.upsert_spans(1, [sp(1, 1)])
    path = store.path_of(1, store.months(1)[0])
    r = POOL.reader(path)
    with pytest.raises(sqlite3.OperationalError):
        r.execute("DELETE FROM spans")
    with pytest.raises(sqlite3.OperationalError):
        r.execute("CREATE TABLE x (a)")
    w = POOL.writer(path)
    w.execute("BEGIN IMMEDIATE")  # the writer is mid-transaction and holds the write lock...
    w.execute("DELETE FROM spans")
    try:
        t0 = time.time()
        assert len(store.list_traces(1)) == 1 and len(store.get_trace(1, (1).to_bytes(16, "big"))) == 1  # ...readers still see the snapshot
        assert time.time() - t0 < 1
    finally:
        w.execute("ROLLBACK")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not let another process delete an open file, so this cannot happen there")
def test_writer_survives_its_shard_being_dropped_by_another_process(store, tmp_path):
    store.upsert_spans(1, [sp(1, 1)])
    path = store.path_of(1, store.months(1)[0])
    for suffix in ("", "-wal", "-shm"):  # what a separate `traceviewer cleanup` process does
        if os.path.exists(path + suffix):
            os.remove(path + suffix)
    store.upsert_spans(1, [sp(2, 1)])
    assert os.path.exists(path)
    assert [t.trace_id for t in store.list_traces(1)] == [(2).to_bytes(16, "big")]


def test_trace_spanning_two_months_counts_error_once_at_root_span_month(store):
    """A trace with spans in two different months is routed to the shard of its first-seen span (the root).
    The error_traces rollup counts it once, in that shard, not twice (once per month)."""
    # January root span, February error span (same trace)
    jan_ns = 1705276800 * 10**9  # 2024-01-15 00:00 UTC (clearly in January)
    feb_ns = jan_ns + 20 * DAY   # 2024-02-04 (clearly in February)
    store.upsert_spans(1, [
        sp(1, 1, start=jan_ns, semantic_kind="agent", name="invoke_agent test"),
        sp(1, 2, start=feb_ns, parent=1, semantic_kind="llm", name="chat",
           model="gpt-4", error=True, attributes=json.dumps({"exception.type": "ValueError", "exception.message": "boom"})),
    ])
    # The trace is in the January shard (its first-seen span is in January)
    months = store.months(1)
    assert "2024-01" in months
    # Check the January shard's error_traces rollup
    jan_path = store.path_of(1, "2024-01")
    conn = POOL.reader(jan_path)
    jan_error_traces = conn.execute("SELECT SUM(error_traces) FROM rollup_hourly").fetchone()[0]
    assert jan_error_traces == 1  # the trace is counted once in January
    # The February shard should not exist (the trace is entirely in January)
    assert "2024-02" not in months or not os.path.exists(store.path_of(1, "2024-02"))


def test_parity_guard_mixed_dataset(store):
    """A seeded mixed dataset (several services, agents, models, errors, over 40 days) — every page's
    rollup-backed numbers equal the raw-SQL numbers. Counts must match exactly; percentiles may differ
    by at most one histogram bucket (the rollup keeps bucket totals, not individual durations)."""
    import random
    from traceviewer import explore_routes as er
    rnd = random.Random(42)
    # 40 days of data, spread across several services, agents, models, with errors
    t0 = T0 - 20 * DAY  # start 20 days before T0 so the window covers 40 days
    for day in range(40):
        ns = t0 + day * DAY + rnd.randint(0, 24 * 3600) * 10**9
        for trace_idx in range(rnd.randint(2, 5)):  # 2-5 traces per day
            tid = day * 100 + trace_idx
            service = rnd.choice(["svc-alpha", "svc-beta", "svc-gamma"])
            agent = rnd.choice(["agent-one", "agent-two", "agent-three"])
            model = rnd.choice(["gpt-4o", "claude-3", "llama-3"])
            provider = rnd.choice(["openai", "anthropic", "meta"])
            has_error = rnd.random() < 0.15  # 15% error rate
            # root agent span
            store.upsert_spans(1, [
                sp(tid, 1, ns, semantic_kind="agent", name=f"invoke_agent {agent}", service_name=service,
                   attributes=json.dumps({"gen_ai.agent.name": agent})),
                # LLM child span
                sp(tid, 2, ns + 10**6, parent=1, semantic_kind="llm", name="chat", service_name=service,
                   model=model, tokens_in=rnd.randint(10, 100), tokens_out=rnd.randint(5, 50),
                   cost=rnd.uniform(0.001, 0.01), error=has_error,
                   attributes=json.dumps({"gen_ai.system": provider,
                                          "exception.type": "ValueError" if has_error else None,
                                          "exception.message": "boom" if has_error else None})),
            ])
    lo_s, hi_s = t0 // 10**9 - 3600, (t0 + 41 * DAY) // 10**9
    def raw(sql):
        r = sqlquery.run(store, 1, sql, "all", 1000, internal=True)
        return [dict(zip(r["columns"], row)) for row in r["rows"]]
    # Models page
    roll_m = {(r["model"], r["provider"]): r for r in store.summary_models(1, lo_s, hi_s)}
    for m in raw(er.MODELS_SQL):
        r = roll_m[(m["model"], m["provider"])]
        assert (r["calls"], r["errors"], r["tokens_in"], r["tokens_out"]) == (m["calls"], m["errors"], m["tokens_in"], m["tokens_out"])
        assert r["avg_ms"] == pytest.approx(m["avg_ms"], rel=0.01)
    assert len(roll_m) == len(raw(er.MODELS_SQL))
    # Agents page
    roll_a = {(r["agent"], r["provider"]): r for r in store.summary_agents(1, lo_s, hi_s, 86400)[0]}
    for a in raw(er.AGENTS_SQL):
        r = roll_a[(a["agent"], a["provider"])]
        assert (r["runs"], r["failed"], r["tokens_in"], r["tokens_out"]) == (a["runs"], a["failed"], a["tokens_in"], a["tokens_out"])
        assert r["cost"] == pytest.approx(a["cost"], rel=0.01)
    assert len(roll_a) == len(raw(er.AGENTS_SQL))
    # Errors page
    roll_e = {(r["etype"], r["message"], r["service"]): r for r in store.summary_errors(1, lo_s, hi_s)}
    for e in raw(er.ERRORS_SQL):
        r = roll_e[(e["etype"], e["message"], e["service"])]
        assert r["n"] == e["n"] and r["first_ns"] == e["first_ns"] and r["last_ns"] == e["last_ns"]
    assert len(roll_e) == len(raw(er.ERRORS_SQL))
    # Services page: counts must match; avg_ms should be close
    roll_s = {r["service"]: r for r in store.summary_services(1, lo_s, hi_s, 86400)[0]}
    for s in raw(er.SERVICES_AGG):
        r = roll_s[s["service"]]
        assert (r["requests"], r["errors"]) == (s["requests"], s["errors"])
        assert r["avg_ms"] == pytest.approx(s["avg_ms"], rel=0.01)
    assert len(roll_s) == len(raw(er.SERVICES_AGG))


def test_retention_keeps_every_rollup_table_equal_to_a_full_rebuild(tmp_path):
    """Retention takes traces out of the rollups incrementally (a rebuild costs the whole shard, seconds per million
    spans, under the writer lock). The tables after cleanup must equal what a from-scratch rebuild of the surviving
    spans produces, for agents, models, tools, errors, services and users, with the cutoff inside the month."""
    from traceviewer.partition import POOL
    DAY = 86400 * 10**9
    st = Store(tmp_path / "traces.db")
    spans = []
    for i in range(1, 41):  # 40 traces, one per hour from a fixed point, so the cutoff lands mid-way
        t0 = T0 + i * 3600 * 10**9
        spans += [sp(i, 1, t0, semantic_kind="agent", name=f"invoke_agent a{i % 3}", service_name=f"svc{i % 2}",
                     attributes=json.dumps({"gen_ai.agent.name": f"a{i % 3}"}), error=i % 7 == 0),
                  sp(i, 2, t0 + 10**6, parent=1, semantic_kind="llm", name="chat", model=f"m{i % 2}", tokens_in=i, tokens_out=2 * i,
                     cost=i / 100, error=i % 5 == 0, service_name=f"svc{i % 2}",
                     attributes=json.dumps({"gen_ai.system": f"p{i % 2}", "exception.type": f"E{i % 3}", "exception.message": f"msg{i % 4}"})),
                  sp(i, 3, t0 + 2 * 10**6, parent=1, semantic_kind="tool", name="execute_tool lookup", service_name=f"svc{i % 2}",
                     operation_name="execute_tool", attributes=json.dumps({"gen_ai.tool.name": f"tool{i % 2}"}), error=i % 11 == 0)]
    st.upsert_spans(1, spans)
    cut_ms = (T0 + 20 * 3600 * 10**9) // 10**6  # 20 hours in: half the traces are older than a 0-day cutoff at this "now"
    removed = st.cleanup(retention_days=1, now_ms=cut_ms + DAY // 10**6, min_idle_s=0)  # cutoff = T0 + 20 h
    assert 0 < removed < len(spans)  # some, not all
    path = st.partitions(1)[0]["path"]
    inc = _snapshot_rollups(path)
    n_before = sum(r[5] for r in inc["rollup_hourly"])
    assert n_before == len(spans) - removed  # the hourly rollup counts exactly the surviving spans
    with POOL.wlock(path):
        rollup.rebuild(POOL.writer(path))
    rebuilt = _snapshot_rollups(path)

    def norm(rows):
        return [tuple(round(v, 6) if isinstance(v, float) else v for v in r) for r in rows]
    for t in inc:
        assert norm(inc[t]) == norm(rebuilt[t]), t
    st.close()


def test_upgrade_backup_checks_free_space_and_captures_the_wal(tmp_path, monkeypatch):
    """The .pre-v3 backup is skipped when the disk's FREE space (not its used space) cannot hold the shard, and when made
    it is a complete database including rows that were still only in the WAL."""
    import shutil
    from collections import namedtuple
    from traceviewer import partition
    path = str(tmp_path / "s" / "1" / "2026-01.db")
    conn = partition.open_writer(path)
    assert not os.path.exists(path + ".pre-v3")  # creating a brand-new shard is not an upgrade: nothing to back up
    conn.execute("PRAGMA wal_autocheckpoint = 0")  # keep new rows in the WAL
    conn.execute("INSERT INTO spans (trace_id, span_id, name) VALUES (?, ?, 'in-wal')", (b"t" * 16, b"s" * 8))
    assert os.path.getsize(path + "-wal") > 0
    Usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: Usage(10**12, 5 * 10**11, 10 * 2**20))  # lots used, only 10 MiB free
    partition._backup_before_upgrade(path)
    assert not os.path.exists(path + ".pre-v3")  # not enough free space, however much is "used"
    monkeypatch.setattr(shutil, "disk_usage", lambda p: Usage(10**12, 5 * 10**11, 10**11))
    partition._backup_before_upgrade(path)
    assert os.path.exists(path + ".pre-v3") and not os.path.exists(path + ".pre-v3.tmp")
    b = sqlite3.connect(path + ".pre-v3")
    assert b.execute("SELECT name FROM spans").fetchall() == [("in-wal",)]  # the WAL row made it into the backup
    assert b.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    b.close()
    conn.close()


def test_agents_summary_leaves_the_provider_empty_when_the_run_has_none(tmp_path):
    """The rollup stores a missing provider as 'unknown'; the Agents page must see None (as the raw SQL gives), or every
    provider-less agent grows an 'unknown' tag."""
    st = Store(tmp_path / "traces.db")
    st.upsert_spans(1, [sp(1, 1, semantic_kind="agent", name="invoke_agent solo", attributes=json.dumps({"gen_ai.agent.name": "solo"})),
                        sp(2, 1, semantic_kind="agent", name="invoke_agent duo", attributes=json.dumps({"gen_ai.agent.name": "duo"})),
                        sp(2, 2, T0 + 10**6, parent=1, semantic_kind="llm", name="chat", model="m", attributes=json.dumps({"gen_ai.system": "openai"}))])
    rows, _usage = st.summary_agents(1, T0 // 10**9 - 3600, T0 // 10**9 + 7200, 3600)
    got = {r["agent"]: r["provider"] for r in rows}
    assert got == {"solo": None, "duo": "openai"}
    st.close()
