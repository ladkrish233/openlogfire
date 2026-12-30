"""Optional ClickHouse tier: spans are copied there, read back when SQLite no longer has them, and the Workbench runs on it
with the same answers and the same sandbox. Needs a ClickHouse server: set CLICKHOUSE_TEST_URL (http://user:pass@host:8123)."""

import os
import secrets
import time

import pytest

pytest.importorskip("sqlglot")
BASE = os.environ.get("CLICKHOUSE_TEST_URL", "")
CLUSTER = os.environ.get("CLICKHOUSE_TEST_CLUSTER", "")  # also run everything on a sharded cluster (tables ON CLUSTER + Distributed)
pytestmark = pytest.mark.skipif(not BASE, reason="set CLICKHOUSE_TEST_URL to a ClickHouse server to run these")

from traceviewer import chquery, chstore, sqlquery  # noqa: E402
from traceviewer.models import Span  # noqa: E402
from traceviewer.store import Store  # noqa: E402

NOW = time.time_ns() // 10**6 * 10**6  # whole ms: SQLite versions round half-ms edges differently
DAY = 86_400 * 10**9


def span(t: int, n: int, start: int, **kw) -> Span:
    d = dict(trace_id=t.to_bytes(16, "big"), span_id=n.to_bytes(8, "big"), parent_span_id=None if n == 1 else (1).to_bytes(8, "big"),
             name=f"op{n}", kind=1, start_ns=start, end_ns=start + 10**8, status=0, service_name=f"svc{t % 3}", attributes='{"k": 1, "user.id": "u%d", "exception.type": "E%d", "http.response.status_code": %d}' % (t % 4, t % 2, 200 + t % 3),
             resource="{}", error=t % 5 == 0, received_at=start // 10**6, operation_name="chat" if n == 2 else None,
             semantic_kind="llm" if n == 2 else None, model="gpt-x" if n == 2 else None, tokens_in=10 * n if n == 2 else None,
             tokens_out=n if n == 2 else None, cost=0.5 if n == 2 else None, content=f"messages of trace {t} span {n} " * 20)
    d.update(kw)
    return Span(**d)


@pytest.fixture
def ch(monkeypatch):
    db = "olf_test_" + secrets.token_hex(4)
    monkeypatch.setenv("CLICKHOUSE_URL", BASE.rstrip("/") + "/" + db)
    if CLUSTER:
        monkeypatch.setenv("CLICKHOUSE_CLUSTER", CLUSTER)
    yield db
    monkeypatch.setenv("CLICKHOUSE_URL", BASE.rstrip("/") + "/" + db)  # a test may have switched it off
    on = f" ON CLUSTER `{CLUSTER}`" if CLUSTER else ""
    for d in (db, db + "_query"):
        chstore.request(f"DROP DATABASE IF EXISTS {d}{on} SYNC", settings={"database": "default"})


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
    "SELECT message, otel_scope_name, exception_type, http_response_status_code, count(*) FROM records GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3, 4",  # Logfire's names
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
    # an output named like a column that other aggregates read (ClickHouse would read the alias), ORDER BY on that output
    "SELECT service_name, min(start_ns) AS start_ns, count(DISTINCT trace_id) AS n, max(start_ns) - min(start_ns) AS spread FROM records GROUP BY service_name ORDER BY start_ns",
    "SELECT max(json_extract(attributes, '$.\"user.id\"')) AS u, sum(json_extract(attributes, '$.k')) AS k FROM records",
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


def test_milliseconds_round_the_way_sqlite_rounds_them(ch, tmp_path, monkeypatch):
    # SQLite turns unixepoch seconds into ms through a julian-day double, so times near a half millisecond round either way.
    # SQLite versions disagree at those edges (3.53 and the CI runner's older one differ by 1 ms), so ClickHouse is held to
    # the formula itself (chquery._SQLITE_MS), not to whichever SQLite runs the test.
    jd = chquery._JD_MS

    def ts(ns, fmt):
        ms = int(ns / 1e9 * 1000.0 + float(jd) + 0.5) - jd
        return time.strftime(fmt, time.gmtime(ms // 1000)) + ".%03dZ" % (ms % 1000)
    base = NOW // 10**6 * 10**6
    starts = [base + i * 10**6 + o for i, o in enumerate(range(480_000, 520_001, 500))]
    exact = {time.strftime("%H:%M:%S", time.gmtime(ms // 1000)) + ".%03dZ" % (ms % 1000) for ms in ((x + 500_000) // 10**6 for x in starts)}
    s = Store(tmp_path / "ms.db")
    s.upsert_spans(1, [span(1, n + 1, x) for n, x in enumerate(starts)])
    assert chstore.wait()
    monkeypatch.setenv("CLICKHOUSE_URL", os.environ["CLICKHOUSE_URL"])
    want = {
        "SELECT start_ns, start_timestamp, end_timestamp FROM records":
            [(x, ts(x, "%Y-%m-%dT%H:%M:%S"), ts(x + 10**8, "%Y-%m-%dT%H:%M:%S")) for x in starts],
        "SELECT start_ns, strftime('%H:%M:%fZ', start_ns / 1e9, 'unixepoch') AS t FROM records": [(x, ts(x, "%H:%M:%S")) for x in starts]}
    for q, rows in want.items():
        on = sqlquery.run(s, 1, q, "30d", 1000, internal=True)
        assert on.get("engine") == "clickhouse" and "note" not in on, on.get("note")
        assert _norm(on["rows"]) == _norm(rows), q
    assert {r[1][-13:] for r in want[q]} != exact  # the case is real: plain rounding would print other times
    s.close()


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
        assert on.get("engine") == "clickhouse" and "note" not in on, (q[:80], on.get("note"))  # every page query runs there
        assert _norm(on["rows"]) == _norm(off["rows"]), q[:80]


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
    r = sqlquery.run(store, 1, "SELECT min(coalesce(json_extract(attributes, '$.k'), 0)) FROM records", "30d", 10, internal=True)
    assert "engine" not in r and "ClickHouse could not run" in r["note"] and r["rows"] == [[1]]
    r = sqlquery.run(store, 1, "SELECT count(*) FROM records, json_each('[1, 2]')", "30d", 10, internal=True)
    assert "engine" not in r and "ClickHouse could not run" in r["note"]
    monkeypatch.setenv("CLICKHOUSE_URL", "http://127.0.0.1:1/nowhere")
    r = sqlquery.run(store, 1, "SELECT count(*) FROM records", "30d", 10, internal=True)
    assert "engine" not in r and "not reachable" in r["note"] and r["rows"] == [[72]]


def test_deleting_a_project_deletes_its_clickhouse_rows(store):
    _signals(store.db_path, 1, "prod")
    assert chstore.wait()
    store.drop_project_data(1)
    for _ in range(50):  # ALTER ... DELETE is a background mutation
        n = chquery.chstore._select("SELECT (SELECT count() FROM spans WHERE project_id = 1) + (SELECT count() FROM metric_points WHERE project_id = 1) "
                                    "+ (SELECT count() FROM log_records WHERE project_id = 1) AS n")[0]["n"]
        if n == 0:
            break
        time.sleep(0.1)
    assert n == 0


def _signals(db, pid, env):
    import json as _j
    from traceviewer import logs, metrics
    attrs = _j.dumps({"http.route": "/a", "resource.deployment.environment.name": env})
    metrics.store_points(db, pid, [("http.server.duration", "ms", "api", NOW - i * 10**9, float(10 * i), 1, attrs, "gauge") for i in range(1, 6)])
    logs.store_records(db, pid, [(NOW - i * 10**9, "error" if i % 2 else "info", "hosts", "api", f"line {i} in {env}", attrs) for i in range(1, 5)])


def test_metrics_and_logs_queries_run_on_clickhouse_with_the_sqlite_answers(store, monkeypatch):
    from traceviewer import sqlquery as sq
    _signals(store.db_path, 1, "prod")
    _signals(store.db_path, 1, "dev")
    _signals(store.db_path, 2, "OTHER PROJECT")
    assert chstore.wait()
    url = os.environ["CLICKHOUSE_URL"]
    qs = ["SELECT metric_name, unit, service_name, count(*), sum(scalar_value), max(point_count) FROM metrics GROUP BY 1, 2, 3",
          "SELECT recorded_timestamp, scalar_value FROM metrics ORDER BY recorded_ns DESC, scalar_value LIMIT 3",
          "SELECT level, count(*) FROM logs GROUP BY level ORDER BY level", "SELECT timestamp, body FROM logs ORDER BY ts_ns DESC, body LIMIT 3",
          "SELECT json_extract(attributes, '$.\"http.route\"') AS r, count(*) FROM logs GROUP BY r"]
    for env in ("", "prod"):
        token = sq.ENV.set(env)
        try:
            for q in qs:
                monkeypatch.setenv("CLICKHOUSE_URL", url)
                on = sq.run(store, 1, q, "1h", 100, internal=True)
                monkeypatch.delenv("CLICKHOUSE_URL")
                off = sq.run(store, 1, q, "1h", 100, internal=True)
                assert on.get("engine") == "clickhouse" and _norm(on["rows"]) == _norm(off["rows"]), (env, q)
                assert "OTHER PROJECT" not in repr(on["rows"]) and (env != "prod" or "in dev" not in repr(on["rows"]))
        finally:
            sq.ENV.reset(token)
    monkeypatch.setenv("CLICKHOUSE_URL", url)


def test_backfill_copies_spans_stored_before_clickhouse_was_on(tmp_path, ch, monkeypatch):
    url = os.environ["CLICKHOUSE_URL"]
    monkeypatch.delenv("CLICKHOUSE_URL")
    s = Store(tmp_path / "traces.db")
    s.upsert_spans(3, [span(5, n, NOW + n) for n in (1, 2, 3)])
    _signals(s.db_path, 3, "prod")
    monkeypatch.setenv("CLICKHOUSE_URL", url)
    assert chstore.backfill(s) == 3
    counts = chstore._select("SELECT (SELECT count() FROM metric_points WHERE project_id = 3) AS m, (SELECT count() FROM log_records WHERE project_id = 3) AS l")[0]
    assert counts == {"m": 5, "l": 4}
    empty = Store(tmp_path / "other" / "traces.db")
    got = empty.get_trace(3, (5).to_bytes(16, "big"))
    assert [x.name for x in got] == ["op1", "op2", "op3"]
    assert empty.get_span_content(3, (5).to_bytes(16, "big"), (2).to_bytes(8, "big")) == s.get_span_content(3, (5).to_bytes(16, "big"), (2).to_bytes(8, "big"))
    s.close()
    empty.close()


@pytest.mark.skipif(not CLUSTER, reason="set CLICKHOUSE_TEST_CLUSTER to a cluster name to run this")
def test_on_a_cluster_spans_spread_over_the_shards_and_traces_stay_whole(store, tmp_path):
    shards = chstore._select("SELECT _shard_num AS s, count() AS n, uniqExact(trace_id) AS t FROM spans GROUP BY s ORDER BY s")
    assert len(shards) >= 2 and all(x["n"] > 0 for x in shards) and sum(x["n"] for x in shards) == 72
    whole = chstore._select("SELECT count() AS n FROM (SELECT trace_id FROM spans GROUP BY trace_id HAVING uniqExact(_shard_num) > 1)")
    assert whole == [{"n": 0}]  # every trace on one shard
    empty = Store(tmp_path / "other" / "traces.db")
    assert all(len(empty.get_trace(1, t.to_bytes(16, "big"))) == 3 for t in range(1, 25))
    empty.close()
