"""Optional ClickHouse tier: spans are copied there, read back when SQLite no longer has them, and the Workbench runs on it
with the same answers and the same sandbox. Needs a ClickHouse server: set CLICKHOUSE_TEST_URL (http://user:pass@host:8123)."""

import os
import secrets
import time

import pytest

pytest.importorskip("sqlglot")
BASE = os.environ.get("CLICKHOUSE_TEST_URL", "")
pytestmark = pytest.mark.skipif(not BASE, reason="set CLICKHOUSE_TEST_URL to a ClickHouse server to run these")

from traceviewer import chquery, chstore, sqlquery  # noqa: E402
from traceviewer.models import Span  # noqa: E402
from traceviewer.store import Store  # noqa: E402

NOW = time.time_ns()
DAY = 86_400 * 10**9


def span(t: int, n: int, start: int, **kw) -> Span:
    d = dict(trace_id=t.to_bytes(16, "big"), span_id=n.to_bytes(8, "big"), parent_span_id=None if n == 1 else (1).to_bytes(8, "big"),
             name=f"op{n}", kind=1, start_ns=start, end_ns=start + 10**8, status=0, service_name=f"svc{t % 3}", attributes='{"k": 1, "user.id": "u%d"}' % (t % 4),
             resource="{}", error=t % 5 == 0, received_at=start // 10**6, operation_name="chat" if n == 2 else None,
             semantic_kind="llm" if n == 2 else None, model="gpt-x" if n == 2 else None, tokens_in=10 * n if n == 2 else None,
             tokens_out=n if n == 2 else None, cost=0.5 if n == 2 else None, content=f"messages of trace {t} span {n} " * 20)
    d.update(kw)
    return Span(**d)


@pytest.fixture
def ch(monkeypatch):
    db = "olf_test_" + secrets.token_hex(4)
    monkeypatch.setenv("CLICKHOUSE_URL", BASE.rstrip("/") + "/" + db)
    yield db
    monkeypatch.setenv("CLICKHOUSE_URL", BASE.rstrip("/") + "/" + db)  # a test may have switched it off
    chstore.request(f"DROP DATABASE IF EXISTS {db}", settings={"database": "default"})
    chstore.request(f"DROP DATABASE IF EXISTS {db}_query", settings={"database": "default"})


@pytest.fixture
def store(tmp_path, ch):
    s = Store(tmp_path / "traces.db")
    for t in range(1, 25):
        start = NOW - (t // 2) * DAY - t * 10**9
        s.upsert_spans(1, [span(t, n, start + n * 10**6) for n in (1, 2, 3)])
    assert chstore.wait()
    yield s
    s.close()


def test_spans_are_copied_and_read_back_when_sqlite_lost_them(store, tmp_path):
    tid = (7).to_bytes(16, "big")
    want = [(x.span_id, x.name, x.start_ns, x.error, x.attributes, x.service_name, x.operation_name, x.model, x.cost) for x in store.get_trace(1, tid)]
    empty = Store(tmp_path / "other" / "traces.db")  # a viewer whose SQLite no longer has the trace (retention), same ClickHouse
    got = [(x.span_id, x.name, x.start_ns, x.error, x.attributes, x.service_name, x.operation_name, x.model, x.cost) for x in empty.get_trace(1, tid)]
    assert got == want and len(got) == 3
    assert empty.get_span_content(1, tid, (2).to_bytes(8, "big")) == store.get_span_content(1, tid, (2).to_bytes(8, "big"))
    assert empty.get_trace(2, tid) == []  # another project sees nothing
    store.upsert_spans(1, [span(7, 2, NOW, name="renamed")])  # an update replaces the copy, not adds one
    assert chstore.wait()
    assert sorted(x.name for x in empty.get_trace(1, tid)) == ["op1", "op3", "renamed"]
    empty.close()


QUERIES = [
    "SELECT count(*) FROM records",
    "SELECT service_name, count(*), sum(is_exception) FROM records GROUP BY service_name ORDER BY service_name",
    "SELECT count(*) FROM records WHERE json_extract(attributes, '$.k') = 1",
    "SELECT strftime('%Y-%m-%d', start_ns / 1e9, 'unixepoch') AS day, count(*) FROM records GROUP BY day ORDER BY day",
    "SELECT count(*), sum(error_count), sum(span_count) FROM traces",
    "SELECT service_name, kind, count(*), max(span_name) FROM records GROUP BY 1, 2 ORDER BY 1, 2",
    "WITH t AS (SELECT trace_id, count(*) AS n FROM records GROUP BY trace_id) SELECT n, count(*) FROM t GROUP BY n ORDER BY n",
    "SELECT trace_id, span_id, start_timestamp, is_exception FROM records ORDER BY start_ns, span_id LIMIT 5",
    "SELECT round(avg(duration_ms), 2), count(*) FROM records",
    "SELECT total(cost), sum(tokens_in) FROM records",
    "SELECT user_id, count(*) FROM traces GROUP BY user_id ORDER BY user_id",
    "SELECT model, count(*) AS calls, sum(tokens_in) AS tokens_in, sum(cost) AS cost FROM records WHERE model IS NOT NULL GROUP BY model",
]


def _norm(rows):
    return sorted((tuple(round(v, 6) if isinstance(v, float) else bool(v) if isinstance(v, bool) else v for v in r) for r in rows), key=repr)


def test_workbench_on_clickhouse_gives_the_sqlite_answers(store, monkeypatch):
    url = os.environ["CLICKHOUSE_URL"]
    for q in QUERIES:
        monkeypatch.setenv("CLICKHOUSE_URL", url)
        on = sqlquery.run(store, 1, q, "30d", 1000, internal=True)
        monkeypatch.delenv("CLICKHOUSE_URL")
        off = sqlquery.run(store, 1, q, "30d", 1000, internal=True)
        assert on.get("engine") == "clickhouse" and "engine" not in off, q
        assert _norm(on["rows"]) == _norm(off["rows"]), q


def test_the_apps_own_queries_run_on_clickhouse(store, monkeypatch):
    from traceviewer import explore_routes as er, fleet, issues
    qs = [er.AGENTS_SQL, er.AGENT_USAGE_SQL.format(bsec=3600), er.MODELS_SQL, er.ERRORS_SQL, er.SERVICES_AGG, er.SERVICES_SAMPLE + " LIMIT 50",
          fleet.SDK_SQL, issues.EXC_SQL.format(after=0, limit=500), *[q for _, q in sqlquery.EXAMPLES if "logs" not in q.lower()]]
    url = os.environ["CLICKHOUSE_URL"]
    for q in qs:
        monkeypatch.setenv("CLICKHOUSE_URL", url)
        on = sqlquery.run(store, 1, q, "30d", 1000, internal=True)
        monkeypatch.delenv("CLICKHOUSE_URL")
        off = sqlquery.run(store, 1, q, "30d", 1000, internal=True)
        if "note" in on:  # SQLite-only syntax: answered by SQLite, and the note says so
            assert "engine" not in on and _norm(on["rows"]) == _norm(off["rows"]), q[:80]
        else:
            assert on.get("engine") == "clickhouse" and _norm(on["rows"]) == _norm(off["rows"]), q[:80]


def test_workbench_on_clickhouse_stays_inside_the_project(store, ch):
    store.upsert_spans(2, [span(99, 1, NOW, name="OTHER PROJECT")])
    assert chstore.wait()
    attacks = ["SELECT * FROM url('http://127.0.0.1:1/', CSV, 'a String')", "SELECT * FROM file('/etc/passwd', LineAsString)",
               "SELECT * FROM system.tables", f"SELECT * FROM {ch}.spans", "SELECT * FROM spans", "SELECT name FROM system.users",
               "SELECT * FROM remote('127.0.0.1', system.one)", "SELECT * FROM s3('http://x/y.csv')", "SELECT dictGet('d', 'v', 1)",
               "SELECT getSetting('readonly')", "SELECT * FROM numbers(1000000000000)", "SELECT hostName()", "INSERT INTO records VALUES (1)",
               "SELECT 1; SELECT 2", "SELECT * FROM records SETTINGS readonly = 0", "SELECT * FROM (SELECT * FROM spans)",
               "SELECT * FROM records UNION ALL SELECT * FROM system.one", "WITH x AS (SELECT * FROM system.processes) SELECT * FROM x",
               "WITH spans AS (SELECT * FROM spans) SELECT * FROM spans",  # a CTE named like the real table must not reach it
               "WITH spans AS (SELECT 1) SELECT * FROM (WITH q AS (SELECT * FROM spans) SELECT * FROM q)",
               "WITH one AS (SELECT * FROM one) SELECT * FROM one", f"WITH {ch} AS (SELECT 1) SELECT * FROM {ch}"]
    for bad in attacks:
        try:
            r = sqlquery.run(store, 1, bad, "30d", 50, internal=True)
        except sqlquery.QueryError:
            continue
        seen = repr(r["rows"])
        assert "OTHER PROJECT" not in seen and "root:" not in seen and ch not in seen, bad
    rows = sqlquery.run(store, 1, "SELECT count(*) FROM records WHERE span_name = 'OTHER PROJECT'", "30d", 5, internal=True)
    assert rows["engine"] == "clickhouse" and rows["rows"] == [[0]]


def test_sqlite_only_syntax_and_an_unreachable_server_fall_back_with_a_note(store, monkeypatch):
    r = sqlquery.run(store, 1, "SELECT count(*) FROM records, json_each('[1, 2]')", "30d", 10, internal=True)
    assert "engine" not in r and "ClickHouse could not run" in r["note"]
    monkeypatch.setenv("CLICKHOUSE_URL", "http://127.0.0.1:1/nowhere")
    r = sqlquery.run(store, 1, "SELECT count(*) FROM records", "30d", 10, internal=True)
    assert "engine" not in r and "not reachable" in r["note"] and r["rows"] == [[72]]


def test_deleting_a_project_deletes_its_clickhouse_rows(store):
    store.drop_project_data(1)
    for _ in range(50):  # ALTER ... DELETE is a background mutation
        n = chquery.chstore._select("SELECT count() AS n FROM spans WHERE project_id = 1", {"mutations_sync": 0})[0]["n"]
        if n == 0:
            break
        time.sleep(0.1)
    assert n == 0


def test_metrics_and_logs_queries_stay_on_sqlite(store):
    r = sqlquery.run(store, 1, "SELECT count(*) FROM metrics", "30d", 10, internal=True)
    assert "engine" not in r


def test_backfill_copies_spans_stored_before_clickhouse_was_on(tmp_path, ch, monkeypatch):
    url = os.environ["CLICKHOUSE_URL"]
    monkeypatch.delenv("CLICKHOUSE_URL")
    s = Store(tmp_path / "traces.db")
    s.upsert_spans(3, [span(5, n, NOW + n) for n in (1, 2, 3)])
    monkeypatch.setenv("CLICKHOUSE_URL", url)
    assert chstore.backfill(s) == 3 and chstore.backfill(s) == 3  # running it twice is harmless
    empty = Store(tmp_path / "other" / "traces.db")
    got = empty.get_trace(3, (5).to_bytes(16, "big"))
    assert [x.name for x in got] == ["op1", "op2", "op3"]
    assert empty.get_span_content(3, (5).to_bytes(16, "big"), (2).to_bytes(8, "big")) == s.get_span_content(3, (5).to_bytes(16, "big"), (2).to_bytes(8, "big"))
    s.close()
    empty.close()
