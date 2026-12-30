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
             name=f"op{n}", kind=1, start_ns=start, end_ns=start + 10**8, status=0, service_name=f"svc{t % 3}", attributes='{"k": 1, "exception.type": "E%d", "http.response.status_code": %d}' % (t % 2, 200 + t % 3),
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


QUERIES = [
    "SELECT message, otel_scope_name, exception_type, http_response_status_code, count(*) FROM records GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3, 4",  # Logfire's names
    "SELECT count(*) FROM records",
    "SELECT service_name, count(*) AS n FROM records GROUP BY service_name ORDER BY service_name",
    "SELECT count(*) FROM records WHERE span_name LIKE 'OP1%'",  # SQLite LIKE ignores case
    "SELECT count(*) FROM records WHERE json_extract(attributes, '$.k') = 1",
    "SELECT strftime('%Y-%m-%d', start_ns / 1e9, 'unixepoch') AS day, count(*) FROM records GROUP BY day ORDER BY day",
    "SELECT count(*), sum(error_count), sum(span_count) FROM traces",
    "SELECT 7 / 2, count(*) / 2 FROM records",  # integer division stays integer
    "SELECT service_name, kind, count(*), max(span_name) FROM records GROUP BY 1, 2 ORDER BY 1, 2",  # positional GROUP BY
    "WITH t AS (SELECT trace_id, count(*) AS n FROM records GROUP BY trace_id) SELECT n, count(*) FROM t GROUP BY n ORDER BY n",
    "SELECT trace_id, span_id, start_timestamp, is_exception FROM records ORDER BY start_ns, span_id LIMIT 5",
    "SELECT max(tokens_in, 3), min(start_ns, 1), iif(is_exception, 'err', 'ok'), likely(span_name) FROM records ORDER BY start_ns, span_id LIMIT 5",
    "SELECT total(cost), total(tokens_in), typeof(span_name), typeof(cost), json_type(attributes) FROM records GROUP BY 3, 4, 5",
    "SELECT round(avg(duration_ms), 2), count(*) FROM records",
]


@pytest.fixture
def ext():
    from traceviewer import coldquery
    if not coldquery.ready():
        try:
            coldquery.setup()  # one-time download of DuckDB's sqlite extension
        except Exception:
            pytest.skip("DuckDB's sqlite extension is not available here")
    return coldquery


def test_workbench_answers_the_same_over_cold_days(store, ext):
    from traceviewer import sqlquery
    run = lambda q: sqlquery.run(store, 1, q, "30d", 100, internal=True)
    before = [run(q)["rows"] for q in QUERIES]
    coldstore.compact(store, NOW / 1e9)
    after = [run(q) for q in QUERIES]
    assert all(r["engine"] == "duckdb" and r["cold_days"] > 0 for r in after)
    for q, b, a in zip(QUERIES, before, after):
        assert a["rows"] == b, q
    assert "engine" not in sqlquery.run(store, 1, "SELECT count(*) FROM records", "24h", 10, internal=True)  # recent window: plain SQLite


def test_workbench_on_cold_days_stays_sandboxed(store, ext, tmp_path):
    from traceviewer import sqlquery
    coldstore.compact(store, NOW / 1e9)
    secret = tmp_path / "secret.csv"
    secret.write_text("a\n1\n")
    store.upsert_spans(2, [span(99, 1, NOW - 9 * DAY, name="OTHER PROJECT")])  # another project's cold data must stay out of reach
    coldstore.compact(store, NOW / 1e9)
    other = [str(p) for p in (coldstore.root(store) / "2").rglob("spans-*.parquet")]
    attacks = [f"SELECT * FROM read_csv('{secret}')", f"SELECT * FROM read_text('{secret}')", f"SELECT * FROM '{secret}'", f"SELECT * FROM '{other[0]}'",
               f"SELECT * FROM read_parquet('{other[0]}')", f"SELECT * FROM sqlite_scan('{store.path_of(2, store.months(2)[0])}', 'spans')",
               f"SELECT * FROM sqlite_scan('{store.db_path}', 'tokens')", "SELECT current_setting('allowed_paths')", "SELECT * FROM duckdb_settings()",
               "SELECT * FROM glob('/*')", "SELECT * FROM query('SELECT 1')", "SELECT * FROM main.records", "SELECT * FROM information_schema.tables",
               "DELETE FROM records", "ATTACH 'x.db'", "SELECT 1; SELECT 2", f"COPY (SELECT 1) TO '{tmp_path / 'out.csv'}'"]
    for bad in attacks:  # refused outright, or answered by the SQLite sandbox for this project's hot days: never anything else
        try:
            r = sqlquery.run(store, 1, bad, "30d", 50, internal=True)
        except sqlquery.QueryError:
            continue
        seen = repr(r["rows"])
        assert "OTHER PROJECT" not in seen and "a\\n1" not in seen and str(tmp_path) not in seen and "cold" not in seen, bad
        assert r.get("engine") != "duckdb", bad  # nothing refused by the cold engine ran on it
    assert not (tmp_path / "out.csv").exists() and not (tmp_path / "x.db").exists()


def test_sqlite_only_queries_fall_back_to_the_hot_days_with_a_note(store, ext):
    from traceviewer import sqlquery
    coldstore.compact(store, NOW / 1e9)
    q = "SELECT count(*) FROM records, json_each('[1, 2]')"  # json_each is SQLite-only
    r = sqlquery.run(store, 1, q, "30d", 10, internal=True)
    assert "engine" not in r and "cannot run" in r["note"] and "cold storage" in r["note"]
    hot = sum(POOL.reader(store.path_of(1, m)).execute("SELECT count(*) FROM spans").fetchone()[0] for m in store.months(1))
    assert hot > 0 and r["rows"][0][0] == 2 * hot  # every hot span, once per json_each row; the cold days are not in it (and the note says so)


def test_without_the_extension_the_workbench_says_what_is_missing(store, monkeypatch):
    from traceviewer import coldquery, sqlquery
    coldstore.compact(store, NOW / 1e9)
    monkeypatch.setattr(coldquery, "ready", lambda: False)
    r = sqlquery.run(store, 1, "SELECT count(*) FROM records", "30d", 10, internal=True)
    assert "cold-setup" in r["note"] and "engine" not in r


def test_the_apps_own_queries_run_over_cold_days(store, ext):
    """Pages run built-in SQLite queries through the same path; over a window that reaches cold days they must translate
    and give the same answer as before the days were moved."""
    from traceviewer import explore_routes as er, fleet, issues, sqlquery
    qs = [er.AGENTS_SQL, er.AGENT_USAGE_SQL.format(bsec=3600), er.MODELS_SQL, er.ERRORS_SQL, er.SERVICES_AGG, er.SERVICES_SAMPLE + " LIMIT 50",
          fleet.SDK_SQL, issues.EXC_SQL.format(after=0, limit=500), *[q for _, q in sqlquery.EXAMPLES if "logs" not in q.lower()],
          f"SELECT service_name AS service, cast(start_ns / {3600 * 10**9} AS INTEGER) AS b, count(*) AS n {er.ROOTS} GROUP BY service_name, b ORDER BY b, service"]
    norm = lambda rows: sorted((tuple(round(v, 6) if isinstance(v, float) else v for v in r) for r in rows), key=repr)
    before = [norm(sqlquery.run(store, 1, q, "30d", 1000, internal=True)["rows"]) for q in qs]
    coldstore.compact(store, NOW / 1e9)
    for q, b in zip(qs, before):
        r = sqlquery.run(store, 1, q, "30d", 1000, internal=True)
        assert r.get("engine") == "duckdb" and norm(r["rows"]) == b, q[:80]


def test_restore_brings_every_cold_day_back_unchanged(store):
    before = snapshot(store)
    plan = coldstore.plan(store, NOW / 1e9)
    assert plan and sum(n for *_, n in plan) == 3 * len(range(8, 25))
    coldstore.compact(store, NOW / 1e9)
    assert coldstore.plan(store, NOW / 1e9) == []
    t = 20  # a span re-sent while its day was cold must survive the restore
    store.upsert_spans(1, [span(t, 2, NOW - (t // 2) * DAY - t * 10**9 + 2 * 10**6, name="op2-resent")])
    restored = coldstore.restore(store)
    assert restored == 3 * len(range(8, 25))
    assert coldstore.cold_days(store, 1) == set() and not any((coldstore.root(store) / "1").glob("*/*.parquet"))
    after = snapshot(store)
    assert after[t][0] != before[t][0] and "op2-resent" in repr(after[t][0])  # the newer copy won
    after[t] = before[t]
    assert after == before  # everything else is exactly as it was before compaction


def test_restore_one_day_only(store):
    coldstore.compact(store, NOW / 1e9)
    days = sorted(coldstore.cold_days(store, 1))
    assert coldstore.restore(store, 1, days[0]) > 0
    assert sorted(coldstore.cold_days(store, 1)) == days[1:]


def test_lookups_open_only_the_file_that_holds_the_trace(store, monkeypatch):
    monkeypatch.setattr(coldstore, "BATCH", 3)  # one trace (3 spans) per part file
    before = snapshot(store)
    coldstore.compact(store, NOW / 1e9)
    day = max(coldstore.cold_days(store, 1), key=lambda d: len(coldstore._files(store, 1, d, "spans")))
    every = coldstore._files(store, 1, day, "spans")
    assert len(every) > 1
    tid = next(t.to_bytes(16, "big") for t in range(8, 25) if coldstore.day_of(NOW - (t // 2) * DAY - t * 10**9) == day)
    assert len(coldstore._files(store, 1, day, "spans", tid)) == 1  # the index picks the one file
    assert snapshot(store) == before  # and reads are unchanged


@pytest.mark.skipif(not os.path.exists("/proc/self/maps"), reason="reads the Linux memory map")
def test_the_server_process_never_loads_duckdbs_own_sqlite(store, ext):
    """Two SQLite libraries opening the same file in one process defeat each other's locks (SQLite warns of corruption;
    a benchmark crashed with a bus error). Cold queries therefore run in a child process; writes here keep working."""
    from traceviewer import sqlquery
    coldstore.compact(store, NOW / 1e9)
    for _ in range(3):
        assert sqlquery.run(store, 1, "SELECT count(*) FROM records", "30d", 10, internal=True)["engine"] == "duckdb"
        store.upsert_spans(1, [span(40 + _, 1, NOW - 9 * DAY)])  # a write to a shard the query just read
    assert "sqlite_scanner" not in open("/proc/self/maps").read()
    assert coldstore.restore(store) > 0  # the step that crashed in-process
