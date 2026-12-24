"""Tests for the SQLite store seam (ticket #16).

Everything is driven through the public store API against a temp SQLite file.
"""

from __future__ import annotations

import json

import pytest

from traceviewer.models import Span, TraceFilter
from traceviewer.store import Store


def _tid(n: int) -> bytes:
    return n.to_bytes(16, "big")


def _sid(n: int) -> bytes:
    return n.to_bytes(8, "big")


def make_span(**overrides) -> Span:
    defaults = dict(
        trace_id=_tid(1),
        span_id=_sid(1),
        parent_span_id=None,
        name="invoke_agent",
        kind=1,
        start_ns=1_000,
        end_ns=2_000,
        status=0,
        service_name="agent-runner",
        scope_name="pydantic_ai",
        session_id=None,
        semantic_kind="agent",
        operation_name="invoke_agent",
        model=None,
        tokens_in=None,
        tokens_out=None,
        cost=None,
        error=False,
        attributes=json.dumps({"gen_ai.operation.name": "invoke_agent"}),
        resource=json.dumps({"service.name": "agent-runner"}),
        received_at=1_700_000_000_000,
    )
    defaults.update(overrides)
    return Span(**defaults)


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "traces.db")
    try:
        yield s
    finally:
        s.close()


def test_upsert_then_get_trace_returns_spans_ordered_by_start(store):
    root = make_span(span_id=_sid(1), name="root", start_ns=100, end_ns=900)
    child = make_span(
        span_id=_sid(2), parent_span_id=_sid(1), name="child", start_ns=200, end_ns=400
    )
    store.upsert_spans(1, [child, root])

    spans = store.get_trace(1, _tid(1))

    assert [s.name for s in spans] == ["root", "child"]
    assert spans[1].parent_span_id == _sid(1)


def test_upsert_is_idempotent_and_overwrites_on_reingest(store):
    store.upsert_spans(1, [make_span(span_id=_sid(1), end_ns=500)])
    store.upsert_spans(1, [make_span(span_id=_sid(1), end_ns=999)])

    spans = store.get_trace(1, _tid(1))

    assert len(spans) == 1
    assert spans[0].end_ns == 999


def test_upsert_returns_count_of_spans_written(store):
    written = store.upsert_spans(1, [make_span(span_id=_sid(1)), make_span(span_id=_sid(2))])
    assert written == 2


def test_trace_summary_reports_root_name_duration_and_counts(store):
    store.upsert_spans(1, 
        [
            make_span(span_id=_sid(1), name="invoke_agent", start_ns=100, end_ns=1_000),
            make_span(
                span_id=_sid(2),
                parent_span_id=_sid(1),
                name="chat",
                start_ns=200,
                end_ns=700,
                error=True,
                tokens_in=10,
                tokens_out=5,
            ),
            make_span(
                span_id=_sid(3),
                parent_span_id=_sid(1),
                name="execute_tool",
                start_ns=800,
                end_ns=900,
                error=False,
            ),
        ]
    )

    [summary] = store.list_traces(1)

    assert summary.root_name == "invoke_agent"
    assert summary.span_count == 3
    assert summary.error_count == 1
    assert summary.duration_ns == 900
    assert summary.tokens_in == 10
    assert summary.tokens_out == 5


def test_list_traces_filters_by_time_range(store):
    store.upsert_spans(1, 
        [
            make_span(trace_id=_tid(1), span_id=_sid(1), start_ns=1_000, end_ns=2_000),
            make_span(trace_id=_tid(2), span_id=_sid(2), start_ns=5_000, end_ns=6_000),
        ]
    )

    recent = store.list_traces(1, TraceFilter(start_ns=4_000))

    assert [t.trace_id for t in recent] == [_tid(2)]


def test_list_traces_filters_by_service(store):
    store.upsert_spans(1, 
        [
            make_span(trace_id=_tid(1), span_id=_sid(1), service_name="alpha"),
            make_span(trace_id=_tid(2), span_id=_sid(2), service_name="beta"),
        ]
    )

    [only] = store.list_traces(1, TraceFilter(service_name="beta"))

    assert only.trace_id == _tid(2)


def test_list_traces_error_only_excludes_clean_traces(store):
    store.upsert_spans(1, 
        [
            make_span(trace_id=_tid(1), span_id=_sid(1), error=False),
            make_span(trace_id=_tid(2), span_id=_sid(2), error=True),
        ]
    )

    [only] = store.list_traces(1, TraceFilter(error_only=True))

    assert only.trace_id == _tid(2)


def test_list_traces_filters_by_span_name_text(store):
    store.upsert_spans(1, 
        [
            make_span(trace_id=_tid(1), span_id=_sid(1), name="invoke_agent"),
            make_span(trace_id=_tid(2), span_id=_sid(2), name="execute_tool"),
        ]
    )

    [only] = store.list_traces(1, TraceFilter(span_name_text="tool"))

    assert only.trace_id == _tid(2)


def test_list_traces_orders_most_recent_first(store):
    store.upsert_spans(1, 
        [
            make_span(trace_id=_tid(1), span_id=_sid(1), start_ns=1_000),
            make_span(trace_id=_tid(2), span_id=_sid(2), start_ns=9_000),
        ]
    )

    assert [t.trace_id for t in store.list_traces(1)] == [_tid(2), _tid(1)]


def test_list_sessions_groups_by_session_id(store):
    store.upsert_spans(1, 
        [
            make_span(trace_id=_tid(1), span_id=_sid(1), session_id="conv-1", start_ns=100),
            make_span(trace_id=_tid(2), span_id=_sid(2), session_id="conv-1", start_ns=500),
            make_span(trace_id=_tid(3), span_id=_sid(3), session_id="conv-2", start_ns=300),
        ]
    )

    sessions = {s.session_id: s for s in store.list_sessions(1)}

    assert set(sessions) == {"conv-1", "conv-2"}
    assert sessions["conv-1"].trace_count == 2
    assert sessions["conv-2"].trace_count == 1


def test_get_session_returns_its_traces_ordered_by_start(store):
    store.upsert_spans(1, 
        [
            make_span(trace_id=_tid(1), span_id=_sid(1), session_id="conv-1", start_ns=500),
            make_span(trace_id=_tid(2), span_id=_sid(2), session_id="conv-1", start_ns=100),
            make_span(trace_id=_tid(3), span_id=_sid(3), session_id="other", start_ns=200),
        ]
    )

    traces = store.get_session(1, "conv-1")

    assert [t.trace_id for t in traces] == [_tid(2), _tid(1)]


def test_content_is_stored_separately_and_not_loaded_by_trace_reads(store):
    store.upsert_spans(1, 
        [make_span(span_id=_sid(1), content='{"messages": ["hello"]}')]
    )

    [span] = store.get_trace(1, _tid(1))
    [summary] = store.list_traces(1)

    assert span.content is None
    assert summary.span_count == 1
    assert store.get_span_content(1, _tid(1), _sid(1)) == '{"messages": ["hello"]}'


def test_get_span_content_returns_none_when_absent(store):
    store.upsert_spans(1, [make_span(span_id=_sid(1))])
    assert store.get_span_content(1, _tid(1), _sid(1)) is None


def test_upsert_records_content_byte_length(store):
    payload = "x" * 42
    store.upsert_spans(1, [make_span(span_id=_sid(1), content=payload)])

    size = store.get_span_content_size(1, _tid(1), _sid(1))

    assert size == 42


def test_store_uses_wal_journal_mode(store):
    assert store.journal_mode().lower() == "wal"


# --- retention cleanup (ticket #21) ---------------------------------------

DAY_MS = 86_400_000


def _seed_cleanup(store, now):
    """Two traces by data time: one 10 days old, one 1 day old (retention follows when the trace happened)."""
    old, new = (now - 10 * DAY_MS) * 10**6, (now - DAY_MS) * 10**6
    store.upsert_spans(1, [
        make_span(trace_id=_tid(1), span_id=_sid(1), start_ns=old, end_ns=old + 5, received_at=now, content="old"),
        make_span(trace_id=_tid(2), span_id=_sid(2), start_ns=new, end_ns=new + 5, received_at=now, content="new"),
    ])


def test_cleanup_default_deletes_nothing(tmp_path):
    with Store(tmp_path / "t.db") as store:
        _seed_cleanup(store, 10**12)
        assert store.cleanup() == 0
        assert len(store.get_trace(1, _tid(1))) == 1


def test_cleanup_retention_days_removes_old_spans_and_content(tmp_path):
    now = 10**12
    with Store(tmp_path / "t.db") as store:
        _seed_cleanup(store, now)
        assert store.cleanup(retention_days=5, now_ms=now, min_idle_s=0) == 1
        assert store.get_trace(1, _tid(1)) == []
        assert store.get_span_content(1, _tid(1), _sid(1)) is None
        assert store.get_span_content(1, _tid(2), _sid(2)) == "new"


def test_cleanup_max_bytes_trims_oldest_first(tmp_path):
    path = tmp_path / "t.db"
    with Store(path) as store:
        # one month, one shard that is still "being written": rows are trimmed oldest first (random text: incompressible)
        import random
        rnd = random.Random(1)
        import time
        now = time.time_ns()  # the current month: live data, so rows are trimmed rather than the shard dropped
        store.upsert_spans(1, [make_span(trace_id=_tid(i), span_id=_sid(i), start_ns=now - (11 - i) * 1000,
                                         content="".join(rnd.choices("abcdefghij0123456789", k=400_000))) for i in range(1, 11)])  # big enough that the fixed schema pages and the catalog WAL do not eat the budget
        cap = store._total_bytes(used=True) // 2
        assert store.cleanup(max_bytes=cap) > 0
        remaining = {t.trace_id for t in store.list_traces(1)}
        assert remaining and _tid(10) in remaining and _tid(1) not in remaining
        assert store._total_bytes(used=True) <= cap


def test_agent_only_filters_traces_and_service_spans_like_is_agent_span(tmp_path):
    from traceviewer.agentrun import is_agent_span
    with Store(tmp_path / "ag.db") as st:
        spans = [make_span(trace_id=_tid(1), span_id=_sid(1), name="PUT", semantic_kind="other", operation_name=None),
                 make_span(trace_id=_tid(2), span_id=_sid(2), name="invoke_agent a"),
                 make_span(trace_id=_tid(2), span_id=_sid(3), name="GET", semantic_kind="other", operation_name=None),
                 make_span(trace_id=_tid(3), span_id=_sid(4), name="x", semantic_kind="retriever", operation_name=None)]
        st.upsert_spans(1, spans)
        assert {t.trace_id for t in st.list_traces(1, TraceFilter(agent_only=True))} == {_tid(2), _tid(3)}
        assert len(st.list_traces(1)) == 3
        got = {s.span_id for s in st.service_spans(1, "agent-runner")}
        assert got == {s.span_id for s in spans if is_agent_span(s)}


def test_cleanup_rebuilds_rollups_so_reads_match_spans(tmp_path):
    """Retention deletes spans; the rollup tables must be rebuilt so rollup-backed reads don't count deleted spans."""
    from traceviewer import rollup
    from traceviewer.partition import POOL
    now = 10**12  # 10^12 ms = September 2001; use a fixed time so the test is deterministic
    with Store(tmp_path / "t.db") as store:
        # Two traces in the same month: one 6 days old (past 5-day cutoff), one 1 day old (stays)
        old_ns = (now - 6 * 86400 * 1000) * 10**6  # 6 days ago
        new_ns = (now - 1 * 86400 * 1000) * 10**6  # 1 day ago
        store.upsert_spans(1, [
            make_span(trace_id=_tid(1), span_id=_sid(1), start_ns=old_ns, end_ns=old_ns + 1000,
                      service_name="old-service", semantic_kind="llm", model="gpt-4", error=True,
                      tokens_in=100, tokens_out=50, cost=0.01),
            make_span(trace_id=_tid(2), span_id=_sid(2), start_ns=new_ns, end_ns=new_ns + 1000,
                      service_name="new-service", semantic_kind="llm", model="gpt-4", error=False,
                      tokens_in=200, tokens_out=100, cost=0.02),
        ])
        # Verify rollups are populated before cleanup
        month = store.months(1)[0]
        conn = POOL.reader(store.path_of(1, month))
        before_hourly = tuple(conn.execute("SELECT SUM(spans), SUM(traces), SUM(errors) FROM rollup_hourly").fetchone())
        assert before_hourly == (2, 2, 1)  # 2 spans, 2 traces, 1 error
        # Run cleanup with 5-day retention: the 6-day-old trace should be deleted
        removed = store.cleanup(retention_days=5, now_ms=now, min_idle_s=0)
        assert removed == 1
        # Verify the old trace is gone
        assert store.get_trace(1, _tid(1)) == []
        assert len(store.get_trace(1, _tid(2))) == 1
        # Verify rollups were rebuilt: now should be 1 span, 1 trace, 0 errors
        conn = POOL.reader(store.path_of(1, month))
        after_hourly = tuple(conn.execute("SELECT SUM(spans), SUM(traces), SUM(errors) FROM rollup_hourly").fetchone())
        assert after_hourly == (1, 1, 0)
        # Also verify rollup_model was rebuilt (the old trace had an LLM span)
        after_model = tuple(conn.execute("SELECT SUM(calls), SUM(tokens_in), SUM(tokens_out) FROM rollup_model").fetchone())
        assert after_model == (1, 200, 100)  # only the new trace's LLM span remains
