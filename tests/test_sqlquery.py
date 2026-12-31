"""SQL Workbench: the query sandbox (read-only, one project, bounded) and its page/API."""

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from tenancy_helpers import Server, csrf_of
from traceviewer import sqlquery, tenancy
from traceviewer.models import Span
from traceviewer.store import Store


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)
    sqlquery._hits.clear()


def sp(n, trace=1, name=None, now=None, **kw):
    t = (now or time.time_ns()) - n * 10**6
    d = dict(trace_id=trace.to_bytes(16, "big"), span_id=n.to_bytes(8, "big"), name=name or f"span-{n}", kind=1, start_ns=t, end_ns=t + 5 * 10**6,
             status=0, service_name="svc", attributes=json.dumps({"k": n}), resource="{}", received_at=1, semantic_kind="other", error=False)
    d.update(kw)
    return Span(**d)


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "t.db") as s:
        s.upsert_spans(1, [sp(1), sp(2, name="tool-x", semantic_kind="tool", model=None), sp(3, trace=2, model="gpt-4o", tokens_in=5, tokens_out=2, cost=0.01, error=True)])
        s.upsert_spans(2, [sp(10, trace=9, name="other-project")])
        yield s


def q(store, sql, pid=1, **kw):
    return sqlquery.run(store, pid, sql, **kw)


# -- results ---------------------------------------------------------------------------------------------------
def test_records_view_columns_and_values(store):
    r = q(store, "SELECT span_name, service_name, duration_ms, is_exception, trace_id FROM records ORDER BY start_ns")
    assert r["columns"] == ["span_name", "service_name", "duration_ms", "is_exception", "trace_id"] and len(r["rows"]) == 3
    assert r["rows"][0][2] == pytest.approx(5.0) and sum(x[3] for x in r["rows"]) == 1 and len(r["rows"][0][4]) == 32 and r["shards"] == 1
    t = q(store, "SELECT trace_id, span_count, error_count FROM traces ORDER BY span_count DESC")
    assert t["rows"][0][1] == 2 and sum(x[2] for x in t["rows"]) == 1


def test_logfire_column_names_read_from_attributes(store):
    store.upsert_spans(1, [sp(5, trace=3, name="GET /x", error=True, scope_name="fastapi", resource='{"service.version": "1.2"}', attributes=json.dumps(
        {"logfire.msg": "GET /x failed", "exception.type": "ValueError", "exception.message": "bad", "exception.stacktrace": "Traceback ...",
         "http.request.method": "GET", "http.route": "/x", "http.response.status_code": 500}))])
    r = q(store, "SELECT message, exception_type, exception_message, exception_stacktrace, http_method, http_route, http_response_status_code, "
                 "otel_scope_name, service_version FROM records WHERE http_response_status_code >= 500")
    assert r["rows"] == [["GET /x failed", "ValueError", "bad", "Traceback ...", "GET", "/x", 500, "fastapi", "1.2"]]
    assert q(store, "SELECT message FROM records WHERE span_name = 'tool-x'")["rows"] == [["tool-x"]]  # no logfire.msg: the span name


def test_aggregates_json_and_timestamps(store):
    r = q(store, "SELECT model, count(*), sum(cost) FROM records WHERE model IS NOT NULL GROUP BY model")
    assert r["rows"] == [["gpt-4o", 1, 0.01]]
    assert q(store, "SELECT json_extract(attributes, '$.k') FROM records WHERE span_name = 'tool-x'")["rows"] == [[2]]
    assert q(store, "SELECT start_timestamp FROM records LIMIT 1")["rows"][0][0].endswith("Z")


def test_time_window_filters_old_spans(store):
    old = time.time_ns() - 10 * 86400 * 10**9
    store.upsert_spans(1, [sp(50, now=old, name="ancient")])
    assert q(store, "SELECT count(*) FROM records WHERE span_name = 'ancient'", window="24h")["rows"] == [[0]]
    assert q(store, "SELECT count(*) FROM records WHERE span_name = 'ancient'", window="30d")["rows"] == [[1]]
    assert q(store, "SELECT count(*) FROM records WHERE span_name = 'ancient'", window="all")["rows"] == [[1]]


def test_limit_truncation_and_cell_clip(store, monkeypatch):
    r = q(store, "SELECT span_name FROM records", limit=2)
    assert len(r["rows"]) == 2 and r["truncated"] is True
    assert q(store, "SELECT span_name FROM records", limit=3)["truncated"] is False
    assert q(store, "SELECT span_id FROM records LIMIT 1")["rows"][0][0].isalnum()  # blobs never leak as raw bytes
    monkeypatch.setattr(sqlquery, "MAX_CELL", 5)
    assert q(store, "SELECT 'abcdefghij'")["rows"] == [["abcde…"]]


def test_explain_and_empty_project(store):
    plan = q(store, "SELECT * FROM records WHERE service_name = 'svc'", explain=True)
    assert plan["rows"] and "detail" in plan["columns"]
    empty = q(store, "SELECT count(*), max(start_ns) FROM records", pid=77)
    assert empty["rows"] == [[0, None]] and empty["shards"] == 0
    assert q(store, "SELECT span_name, cost FROM records", pid=77)["columns"] == ["span_name", "cost"]


# -- sandbox ---------------------------------------------------------------------------------------------------
def test_another_projects_data_is_unreachable(store):
    assert q(store, "SELECT count(*) FROM records", pid=1)["rows"] == [[3]]
    assert q(store, "SELECT count(*) FROM records", pid=2)["rows"] == [[1]]
    names = {r[0] for r in q(store, "SELECT span_name FROM records", pid=1)["rows"]}
    assert "other-project" not in names
    assert q(store, "SELECT count(*) FROM s0.spans", pid=1)["rows"] == [[3]]  # the attached shard is this project's own file
    with pytest.raises(sqlquery.QueryError):
        q(store, "SELECT * FROM s5.spans", pid=1)  # no such schema: nothing else is attached


@pytest.mark.parametrize("sql", [
    "INSERT INTO records VALUES (1)", "UPDATE s0.spans SET name = 'x'", "DELETE FROM s0.spans", "DROP TABLE s0.spans", "CREATE TABLE t (a)",
    "PRAGMA table_info(spans)", "ATTACH DATABASE '/tmp/evil.db' AS evil", "VACUUM", "REPLACE INTO s0.spans (trace_id) VALUES (x'00')",
    "WITH a AS (SELECT 1) DELETE FROM s0.spans", "WITH a AS (SELECT 1) UPDATE s0.spans SET name = 'x'", "SELECT * FROM sqlite_master",
    "SELECT * FROM s0.span_content", "SELECT * FROM main.sqlite_master", "SELECT load_extension('/tmp/x.so')", "SELECT 1; DROP TABLE s0.spans",
    "SELECT 1; SELECT 2", "", "   ", "EXPLAIN SELECT 1", "SELECT readfile('/etc/passwd')"])
def test_everything_but_a_plain_select_is_refused_and_nothing_changes(store, sql):
    with pytest.raises(sqlquery.QueryError):
        q(store, sql)
    assert q(store, "SELECT count(*) FROM records")["rows"] == [[3]]
    assert len(store.get_trace(1, (1).to_bytes(16, "big"))) == 2


def test_runaway_query_is_stopped(store, monkeypatch):
    monkeypatch.setattr(sqlquery, "TIMEOUT_S", 0.3)
    t0 = time.monotonic()
    with pytest.raises(sqlquery.QueryError, match="longer than"):
        q(store, "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT count(*) FROM c")
    assert time.monotonic() - t0 < 5


def test_a_huge_value_is_refused_not_allocated(store):
    with pytest.raises(sqlquery.QueryError):
        q(store, "SELECT length(zeroblob(900000000))")
    assert q(store, "SELECT count(*) FROM records")["rows"] == [[3]]


def test_rate_limit_per_project(store, monkeypatch):
    monkeypatch.setattr(sqlquery, "PER_MINUTE", 3)
    for _ in range(3):
        q(store, "SELECT 1")
    with pytest.raises(sqlquery.QueryError) as e:
        q(store, "SELECT 1")
    assert e.value.status == 429
    q(store, "SELECT 1", pid=2)  # another project has its own allowance


def test_bad_arguments(store):
    for kw in ({"window": "forever"}, {"limit": "x"}):
        with pytest.raises(sqlquery.QueryError):
            q(store, "SELECT 1", **kw)
    with pytest.raises(sqlquery.QueryError, match="limited"):
        q(store, "SELECT '" + "x" * 21_000 + "'")
    assert len(q(store, "SELECT 1", limit=10**9)["rows"]) == 1  # clamped, not an error


# -- page and API ----------------------------------------------------------------------------------------------
@pytest.fixture
def srv(tmp_path):
    s = Server(tmp_path)
    s.user("a@x.io", "acme")
    s.user("b@x.io", "beta")
    s.pid, s.pid_b = s.project("acme", "app"), s.project("beta", "app")
    s.store.upsert_spans(s.pid, [sp(1, name="mine")])
    s.store.upsert_spans(s.pid_b, [sp(2, name="theirs")])
    s.read = s.acc.create_token(s.pid, "read")[1]
    return s


def test_api_query_session_token_and_tenancy(srv):
    a, b = srv.login("a@x.io"), srv.login("b@x.io")
    url = "/o/acme/p/app/api/query"
    r = a.post(url, json={"sql": "SELECT span_name FROM records"})
    assert r.status_code == 200 and r.json()["rows"] == [["mine"]]
    assert srv.client().post(url + f"?token={srv.read}", json={"sql": "SELECT count(*) FROM records"}).json()["rows"] == [[1]]  # a read token may query
    assert srv.client().post(url, json={"sql": "SELECT 1"}).status_code in (401, 303)
    assert b.post(url, json={"sql": "SELECT 1"}).status_code == 404  # another tenant's project
    assert b.post("/o/beta/p/app/api/query", json={"sql": "SELECT span_name FROM records"}).json()["rows"] == [["theirs"]]
    assert a.post(url, json={"sql": "DROP TABLE s0.spans"}).status_code == 400 and a.post(url, json={"sql": "SELECT 1", "window": "x"}).status_code == 400
    assert a.post(url, content="not json", headers={"content-type": "application/json"}).status_code in (400, 422)
    assert a.get("/o/acme/p/app/api/query/schema").json()["records"][0] == "trace_id"


def test_page_renders_examples_reference_and_escapes_the_prefill(srv):
    a = srv.login("a@x.io")
    page = a.get("/o/acme/p/app/sql")
    assert page.status_code == 200 and "SQL Workbench" in page.text and "Data reference" in page.text and "FROM records" in page.text and "Cost by model" in page.text
    assert 'href="/o/acme/p/app/sql"' in page.text  # the sidebar links to it
    evil = a.get("/o/acme/p/app/sql", params={"q": "</textarea><script>alert(1)</script>"})
    assert "<script>alert(1)</script>" not in evil.text and "&lt;/textarea&gt;" in evil.text
    assert srv.client().get("/o/acme/p/app/sql").status_code in (303, 401)


# -- Agents and LLMs overviews --------------------------------------------------------------------------------------
def _agent_world(srv):
    def at(n, trace, name, kind, attrs, **kw):
        return sp(n, trace=trace, name=name, semantic_kind=kind, attributes=json.dumps(attrs), **kw)

    spans = []
    for i, (agent, ok) in enumerate([("support-bot", True), ("support-bot", False), ("<script>alert(1)</script>", True)], start=1):
        t = 100 + i
        spans += [at(i * 10, t, f"invoke_agent {agent}", "agent", {"gen_ai.agent.name": agent}, operation_name="invoke_agent"),
                  at(i * 10 + 1, t, "chat gpt-4o", "llm", {"gen_ai.system": "openai"}, model="gpt-4o", tokens_in=10, tokens_out=5, cost=0.001, error=not ok),
                  at(i * 10 + 2, t, "execute_tool lookup", "tool", {})]
    srv.store.upsert_spans(srv.pid, spans)


def test_agents_page_groups_runs_by_agent_and_escapes_names(srv):
    _agent_world(srv)
    a = srv.login("a@x.io")
    page = a.get("/o/acme/p/app/agents")
    assert page.status_code == 200 and "support-bot" in page.text and "<script>alert(1)</script>" not in page.text and "&lt;script&gt;" in page.text
    assert "Last active" in page.text and "Add an agent" in page.text and "$0.002" in page.text  # support-bot: 2 runs x $0.001 (cost is shown with enough digits)
    grouped = a.get("/o/acme/p/app/agents", params={"group": "provider", "sort": "cost"}).text
    assert 'class="agrp"' in grouped and ">OpenAI<" in grouped
    assert "support-bot" not in a.get("/o/acme/p/app/agents", params={"q": "nomatch"}).text and "No agents detected" in a.get("/o/acme/p/app/agents", params={"q": "nomatch"}).text
    assert a.get("/o/acme/p/app/agents", params={"sort": "evil", "window": "evil", "group": "x"}).status_code == 200  # bad values fall back


def test_agents_page_sort_direction_and_list_view(srv):
    _agent_world(srv)
    a = srv.login("a@x.io")

    def order(**p):
        t = a.get("/o/acme/p/app/agents", params={"sort": "name", **p}).text
        return t.index("support-bot") < t.index("&lt;script&gt;")

    assert order(dir="desc") != order(dir="asc")  # the arrow button flips the order
    assert "agtable" in a.get("/o/acme/p/app/agents", params={"view": "list"}).text
    assert "agtable" not in a.get("/o/acme/p/app/agents", params={"view": "bogus"}).text  # unknown view falls back to cards
    assert "Docs" in a.get("/o/acme/p/app/agents").text and 'aria-label="Refresh"' in a.get("/o/acme/p/app/agents").text


def test_llms_page_models_and_providers(srv):
    _agent_world(srv)
    a = srv.login("a@x.io")
    prov = a.get("/o/acme/p/app/llms").text  # Providers is the default tab, as in Logfire
    assert "<th>Provider</th>" in prov and "<th>Model</th>" not in prov and "openai" in prov
    assert "1 model" in prov and "See models" in prov and "Exceptions" in prov and "tok/s" in prov and "max " in prov
    models = a.get("/o/acme/p/app/llms", params={"tab": "models"}).text
    assert "gpt-4o" in models and "<td>OpenAI</td>" in models and "<th>Model</th>" in models
    assert "gpt-4o" not in a.get("/o/acme/p/app/llms", params={"tab": "models", "q": "nomatch"}).text  # search filters rows
    assert "gpt-4o" in a.get("/o/acme/p/app/llms", params={"tab": "models", "q": "OPENAI"}).text  # provider name matches too, any case
    assert 'class="cards"' in a.get("/o/acme/p/app/llms", params={"view": "grid"}).text
    empty = srv.login("b@x.io").get("/o/beta/p/app/llms").text
    assert "No model calls in the selected window" in empty and "gpt-4o" not in empty


def test_overview_pages_are_tenant_scoped_and_listed_in_the_sidebar(srv):
    _agent_world(srv)
    b = srv.login("b@x.io")
    assert b.get("/o/acme/p/app/agents").status_code == 404 and b.get("/o/acme/p/app/llms").status_code == 404
    assert "support-bot" not in b.get("/o/beta/p/app/agents").text
    page = srv.login("a@x.io").get("/o/acme/p/app/agents").text
    for label in ("Explore", "AI Inference", "AI Evaluations", "Reliability", "SQL Workbench", "LLMs and providers", "Agents"):
        assert label in page
    assert 'id="menu-btn"' in page and "Infrastructure" in page
    assert srv.client().get("/o/acme/p/app/agents").status_code in (303, 401)


# -- Live search box: "Search & filter with SQL" ---------------------------------------------------------------------
def test_live_filters_traces_with_an_sql_condition(srv):
    _agent_world(srv)
    srv.store.upsert_spans(srv.pid_b, [sp(500, trace=500, name="invoke_agent theirs", semantic_kind="agent", operation_name="invoke_agent")])
    a = srv.login("a@x.io")
    base = "/o/acme/p/app/"
    assert a.get(base).text.count('<section class="grp"') == 4  # Live shows every trace, like Logfire (agent runs are one click away on Agents)
    only_err = a.get(base, params={"sql": "is_exception = 1"}).text
    assert only_err.count('<section class="grp"') == 1 and "Clear filter" in only_err and '>is_exception = 1</textarea>' in only_err
    assert a.get(base, params={"sql": "span_name LIKE 'chat%' AND model = 'gpt-4o'"}).text.count('<section class="grp"') == 3
    assert a.get(base, params={"sql": "span_name = 'nothing matches'"}).text.count('<section class="grp"') == 0
    assert "theirs" not in a.get(base, params={"sql": "1 = 1"}).text  # another project's data is not reachable
    srv.store.upsert_spans(srv.pid, [sp(1, trace=600, name="old failure", error=True, now=time.time_ns() - 3 * 3600 * 10**9)])  # 3 hours ago
    last_hour = a.get(base, params={"sql": "span_name = 'old failure'", "window": "1h"}).text
    assert last_hour.count('<section class="grp"') == 0 and "(last hour)" in last_hour  # the filter searches the range that is picked
    day = a.get(base, params={"sql": "span_name = 'old failure'", "window": "24h"}).text
    assert day.count('<section class="grp"') == 1 and "(last 24 hours)" in day


def test_live_sql_errors_are_shown_not_raised_and_input_is_escaped(srv):
    _agent_world(srv)
    a = srv.login("a@x.io")
    base = "/o/acme/p/app/"
    for bad in ("nonsense (", "1=1); DROP TABLE s0.spans; --", "1=1) UNION SELECT name FROM sqlite_master --", "x" * 3000):
        r = a.get(base, params={"sql": bad})
        assert r.status_code == 200 and 'role="alert"' in r.text and r.text.count('<section class="grp"') == 0
    assert len(srv.store.get_trace(srv.pid, (101).to_bytes(16, "big"))) == 3  # nothing was changed
    xss = a.get(base, params={"sql": "</textarea><script>alert(1)</script>"}).text
    assert "<script>alert(1)</script>" not in xss
    assert a.get(base).status_code == 200 and a.get(base, params={"sql": ""}).text.count('<section class="grp"') == 4


def test_live_sql_filter_widens_the_time_range_to_the_24_hours_it_searches(srv):
    _agent_world(srv)
    a = srv.login("a@x.io")
    assert 'data-default="3600"' in a.get("/o/acme/p/app/").text
    assert 'data-default="86400"' in a.get("/o/acme/p/app/", params={"sql": "is_exception = 1"}).text


def test_sql_workbench_page_is_a_notebook_shell(srv):
    _agent_world(srv)
    page = srv.login("a@x.io").get("/o/acme/p/app/sql", params={"q": "SELECT 1"}).text
    for part in ('id="nb"', 'id="tabs"', 'id="add-sql"', 'id="add-md"', 'data-p="ref"', 'data-p="hist"', 'data-p="keys"', 'data-examples='):
        assert part in page
    assert "<th>" not in page and "/static/sql.js" in page  # the table is drawn in the browser from the query API


def test_agent_detail_page_runs_and_metrics_tabs(tmp_path):
    from tenancy_helpers import Server
    s = Server(tmp_path); s.user("a@a.test", "acme"); s.project("acme", "p"); c = s.login("a@a.test")
    assert c.get("/o/acme/p/p/agents/nobody").status_code == 404
    assert c.get("/o/acme/p/p/agents/nobody?tab=metrics&window=bogus").status_code == 404
    s.app.state.ingest.stop()


def test_services_and_error_tracking_pages(tmp_path):
    s = Server(tmp_path); s.user("a@a.test", "acme"); pid = s.project("acme", "p"); c = s.login("a@a.test")
    base = "/o/acme/p/p"
    assert "No services yet" in c.get(f"{base}/services").text and "No errors in this period" in c.get(f"{base}/errors").text
    tok = s.acc.create_token(pid, "write")[1]
    ok = {"resourceSpans": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "api"}}]}, "scopeSpans": [{"scope": {"name": "t"}, "spans": [
        {"traceId": "0" * 31 + "1", "spanId": "0" * 15 + "1", "name": "GET /x", "kind": 1, "startTimeUnixNano": str(int(time.time() * 1e9)), "endTimeUnixNano": str(int(time.time() * 1e9) + 5_000_000),
         "status": {"code": 2, "message": "boom"}, "attributes": [{"key": "exception.type", "value": {"stringValue": "ValueError"}}, {"key": "exception.message", "value": {"stringValue": "<b>bad</b>"}}]}]}]}]}
    ok["resourceSpans"][0]["resource"]["attributes"].append({"key": "deployment.environment.name", "value": {"stringValue": "staging"}})
    assert s.client().post("/v1/traces", json=ok, headers={"authorization": f"Bearer {tok}"}).status_code == 200
    s.app.state.ingest.flush()
    live = c.get(f"{base}/?all=1").text
    assert 'id="f-env"' in live and "<option>staging</option>" in live and "Any env" in live and 'data-envs="staging"' in live
    svc, err = c.get(f"{base}/services?window=all").text, c.get(f"{base}/errors?window=all").text
    assert ">api</a>" in svc and "No services yet" not in svc
    assert "Activity over time" in svc and 'class="actsvg"' in svc and "Latency p95" in svc and "100%" in svc  # 1 request, it failed
    assert "ValueError" in c.get(f"{base}/issues?window=all").text  # Logfire's URL for the same page
    assert "ValueError" in err and "&lt;b&gt;bad&lt;/b&gt;" in err and "<b>bad</b>" not in err
    s.app.state.ingest.stop()


def test_annotation_queue_rates_runs_one_verdict_per_reviewer(srv):
    from tenancy_helpers import csrf_of
    _agent_world(srv)
    a = srv.login("a@x.io")
    base = "/o/acme/p/app/annotations"
    page = a.get(base).text
    assert "Quick annotate" in page and "support-bot" in page and "2 runs (7d)" in page and "No annotations yet" in page and "&lt;script&gt;" in page
    run = a.get(f"{base}/agent/support-bot")
    assert run.status_code == 200 and "Run 1 of 2" in run.text and "Was this run good?" in run.text
    tid = run.text.split('name="trace_id" value="')[1].split('"')[0]
    post = lambda **d: a.post(f"{base}/agent/support-bot/rate", data={"csrf": csrf_of(a.get("/account").text), "trace_id": tid, "i": "0", **d})
    r = post(verdict="fail", comment="wrong answer")
    assert r.status_code == 303 and r.headers["location"].endswith("i=1")
    assert post(verdict="pass").status_code == 303  # changing my mind replaces the verdict
    scores = [s for s in srv.store.list_scores(srv.pid, bytes.fromhex(tid)) if s["name"] == "annotation"]
    assert len(scores) == 1 and scores[0]["value"] in (1, True)
    listed = a.get(base).text
    assert "No annotations yet" not in listed and "Pass</span>" in listed
    assert "Pass</span>" not in a.get(base, params={"verdict": "fail"}).text
    assert post(verdict="maybe").status_code == 422
    assert a.get(f"{base}/agent/nobody").status_code == 404
    assert "Run 2 of 2" in a.get(f"{base}/agent/support-bot", params={"i": 99}).text  # past the end: the last run


def test_slos_compute_budget_and_burn_and_alert_once(srv, monkeypatch):
    from tenancy_helpers import csrf_of
    from traceviewer import infra, slos
    # 10 requests in the last hour on "api": 2 failed, 3 slower than 100 ms
    T = time.time_ns()
    spans = []
    for i in range(10):
        start = T - (500 + i) * 10**6
        spans.append(sp(500 + i, trace=500 + i, name="GET /x", now=T, service_name="api", error=i < 2, end_ns=start + (200 if i in (7, 8, 9) else 50) * 10**6))
    srv.store.upsert_spans(srv.pid, spans)
    a = srv.login("a@x.io")
    assert "No SLOs yet" in a.get("/o/acme/p/app/slos").text
    form = lambda path, **d: a.post(path, data={"csrf": csrf_of(a.get("/account").text), **d})
    assert form("/o/acme/p/app/slos", name="api up", kind="availability", target="99", service="api", window_days="30").status_code == 303
    assert form("/o/acme/p/app/slos", name="api fast", kind="latency", target="90", threshold_ms="100", service="api", window_days="7").status_code == 303
    assert form("/o/acme/p/app/slos", name="bad", kind="latency", target="90", window_days="7").status_code == 422  # latency needs a threshold
    assert form("/o/acme/p/app/slos", name="bad2", kind="availability", target="100", window_days="7").status_code == 422
    by = {s["name"]: slos.status(srv.store, srv.pid, s) for s in slos.list_all(srv.store, srv.pid)}
    up, fast = by["api up"], by["api fast"]
    assert (up["total"], up["bad"]) == (10, 2) and round(up["sli"]) == 80 and up["budget_left"] < 0 and up["state"] == "breached"
    assert (fast["total"], fast["bad"]) == (10, 3) and fast["budget_left"] < 0 and round(fast["burn_1h"], 1) == 3.0
    page = a.get("/o/acme/p/app/slos").text
    assert "api up" in page and "breached" in page and "80.00%" in page
    sent = []
    monkeypatch.setattr(infra.alerts, "_enqueue", lambda store, pid, rid, event, payload, now, hook_id=None: sent.append(event) or [1])
    assert slos.sweep(srv.store, time.time()) == 2 and set(sent) == {"slo.budget_spent"}
    assert slos.sweep(srv.store, time.time() + 60) == 0  # cooldown: not again right away
    sid = by["api up"]["id"]
    assert form(f"/o/acme/p/app/slos/{sid}/delete").status_code == 303 and form(f"/o/acme/p/app/slos/{sid}/delete").status_code == 404


def test_agent_detail_page_survives_a_window_that_misses_its_runs(srv):
    """The agents list defaults to 7 days. A card for an agent whose runs are 3 days old used to 404 on click because the
    detail page defaulted to 1 day. The link now carries the list's window, and a window with no runs widens to all time."""
    old = time.time_ns() - 3 * 86400 * 10**9
    srv.store.upsert_spans(srv.pid, [sp(900, trace=900, name="invoke_agent oldbot", now=old, semantic_kind="agent", operation_name="invoke_agent",
                                       attributes=json.dumps({"gen_ai.agent.name": "oldbot"}))])
    a = srv.login("a@x.io")
    base = "/o/acme/p/app"
    lst = a.get(f"{base}/agents?window=7d").text
    assert "oldbot" in lst and "/agents/oldbot?window=7d" in lst
    assert a.get(f"{base}/agents/oldbot?window=7d").status_code == 200
    page = a.get(f"{base}/agents/oldbot?window=1h")  # no run in the last hour: widened, not a 404
    assert page.status_code == 200 and "this shows all time" in page.text
    assert a.get(f"{base}/agents/nobody").status_code == 404  # an agent that never ran is still a 404


def test_agent_detail_tabs_icon_optimizer_and_annotation_export(srv):
    """Logfire's agent page: Metrics stat cards and charts, Runs with the first question and final answer, Info with the system
    prompt, tools and models, a custom icon, the optimizer (model call injected) and an annotations CSV."""
    from traceviewer import agents_detail
    msgs = [{"role": "user", "parts": [{"type": "text", "content": "Where is order 7?"}]},
            {"role": "assistant", "parts": [{"type": "text", "content": "It shipped today."}]}]
    srv.store.upsert_spans(srv.pid, [
        sp(500, trace=500, name="invoke_agent helper", semantic_kind="agent", operation_name="invoke_agent",
           attributes=json.dumps({"gen_ai.agent.name": "helper", "pydantic_ai.all_messages": msgs, "gen_ai.system_instructions": "Be brief."})),
        sp(501, trace=500, name="chat gpt-4o", semantic_kind="llm", model="gpt-4o", tokens_in=10, tokens_out=5, cost=0.002, attributes=json.dumps({"gen_ai.system": "openai"})),
        sp(502, trace=500, name="execute_tool find_order", semantic_kind="tool", attributes=json.dumps({"gen_ai.tool.name": "find_order"}))])
    a = srv.login("a@x.io")
    base = "/o/acme/p/app/agents/helper"
    m = a.get(base).text  # Metrics is the default tab, like Logfire
    assert "Reported model cost" in m and "Cost Over Time" in m and "Latency Trends" in m and "View in live" in m and "Optimize" in m
    runs = a.get(base, params={"tab": "runs"}).text
    assert "Where is order 7?" in runs and "It shipped today." in runs and "Export annotations" in runs and "gpt-4o" in runs
    assert "Where is order 7?" not in a.get(base, params={"tab": "runs", "q": "refund"}).text  # search runs by message text
    info = a.get(base, params={"tab": "info"}).text
    assert "Be brief." in info and "find_order" in info and "gpt-4o" in info
    tok = csrf_of(a.get("/account").text)
    assert a.post(f"{base}/icon", data={"csrf": tok, "icon": "🤖", "hue": "30"}).status_code == 303
    assert "🤖" in a.get(base).text and "🤖" in a.get("/o/acme/p/app/agents", params={"view": "honeycomb"}).text
    assert a.post(f"{base}/icon", data={"csrf": tok, "icon": "toolong", "hue": "30"}).status_code == 422
    assert a.post(f"{base}/icon", data={"csrf": tok, "icon": "", "hue": "0"}).status_code == 303 and "🤖" not in a.get(base).text  # reset
    # no gateway model: the optimizer explains what is missing instead of failing
    assert a.post(f"{base}/optimize", data={"csrf": tok}).status_code == 409
    nomodel = a.get(base, params={"tab": "optimize"}).text  # and the tab says so up front, with no button that can only fail
    assert "The optimizer needs a model" in nomodel and "/gateway" in nomodel and "Run optimizer" not in nomodel
    seen = {}
    def fake(model, msgs_):
        seen["prompt"] = msgs_[1]["content"]
        return "- answers are terse\n---\nBe brief but always give the order date."
    agents_detail.optimize(srv.store, srv.pid, "helper", fake, "m1", "a@x.io")
    assert "Where is order 7?" in seen["prompt"] and "Be brief." in seen["prompt"]
    opt = a.get(base, params={"tab": "optimize"}).text
    assert "answers are terse" in opt and "always give the order date" in opt and "1 runs reviewed" in opt
    csv_ = a.get(f"/o/acme/p/app/annotations/agent/helper/export.csv")
    assert csv_.status_code == 200 and csv_.text.startswith("trace_id,verdict") and "attachment" in csv_.headers["content-disposition"]
    honey = a.get("/o/acme/p/app/agents", params={"view": "honeycomb", "color": "cost"}).text
    assert "Agent Honeycomb" in honey and 'class="hex' in honey and "$0.00" in honey and "OpenAI" in honey


def test_logs_summary_covers_the_live_container_lines_the_page_shows(srv, monkeypatch):
    """Summarize must read the rows on screen, live Docker output included (it is shown but never stored)."""
    import time as _t
    from traceviewer import dockerwatch, explore_routes, sqlai
    line = {"ts_ns": _t.time_ns() - 10**9, "level": "error", "source": "docker", "service": "web", "body": "container web crashed: OOM", "attrs": {}}
    monkeypatch.setattr(dockerwatch, "container_logs", lambda secs: [dict(line)])
    seen = {}
    monkeypatch.setattr(sqlai, "default_model", lambda gw, pid: "m1")
    monkeypatch.setattr(sqlai, "_complete", lambda gw, pid, model, msgs, n: seen.setdefault("prompt", msgs[-1]["content"]) and "- web ran out of memory")
    a = srv.login("a@x.io")
    tok = csrf_of(a.get("/account").text)
    r = a.post("/o/acme/p/app/api/logs/summarize", json={"window": "1h"}, headers={"x-csrf-token": tok})
    assert r.status_code == 200 and r.json()["count"] == 1 and "container web crashed" in seen["prompt"]


def test_logs_page_columns_timeline_shift_and_ai_summary(srv):
    """Logs like Logfire: Choose columns (Time/Message defaults plus attribute columns), a histogram strip whose arrows shift the
    window back and forward, and Summarize with AI (no Gateway model -> a clear 409, not a crash)."""
    import time as _t
    from traceviewer import logs as logs_mod
    now = _t.time_ns()
    old = now - 20 * 60 * 10**9
    logs_mod.store_records(srv.app.state.ingest.db_path, srv.pid, [
        (now - 10**9, "error", "hosts", "api", "payment provider returned 502", json.dumps({"http.route": "/pay"})),
        (old, "info", "hosts", "api", "an older line", "{}")])
    a = srv.login("a@x.io")
    page = a.get("/o/acme/p/app/logs").text
    for part in ("Summarize with AI", "Shift timeline back", "Choose columns", "Scroll to newest", 'class="loghist"', "http.route", "Default columns"):
        assert part in page
    assert "payment provider returned 502" in page and "an older line" not in page
    cols = a.get("/o/acme/p/app/logs", params={"cols": "time,message,http.route"}).text
    assert "<th>http.route</th>" in cols and ">/pay<" in cols
    assert "<th>Time</th>" not in a.get("/o/acme/p/app/logs", params={"cols": "message"}).text  # Time switched off
    back = a.get("/o/acme/p/app/logs", params={"window": "15m", "end": int(_t.time()) - 15 * 60}).text  # shifted one window back
    assert "an older line" in back and "payment provider returned 502" not in back and "Shift timeline forward" in back
    r = a.post("/o/acme/p/app/api/logs/summarize", json={"window": "5m"})
    assert r.status_code == 409 and "Gateway" in r.json()["detail"]
    assert a.post("/o/acme/p/app/api/logs/summarize", json={"window": "5m", "q": "nothing-matches"}).status_code == 404
    msgs = logs_mod.summarize_prompt(logs_mod.query(srv.store, srv.pid, "all", "", "", now - 60 * 10**9))
    assert "payment provider returned 502" in msgs[1]["content"] and "ERROR" in msgs[1]["content"]


def test_variable_types_validate_values_and_sdk_push(srv):
    """Managed variables Types like Logfire: reusable JSON schemas, pushed from code (write token) or made in the UI; a variable
    with a type rejects values that do not match it, on create and on every new version."""
    from traceviewer import variables as V
    schema = {"type": "object", "properties": {"enabled": {"type": "boolean"}, "max_retries": {"type": "integer", "minimum": 0}}, "required": ["enabled"],
              "additionalProperties": False}
    assert V.validate({"enabled": True, "max_retries": 3}, schema) == []
    assert V.validate({"max_retries": -1, "x": 1}, schema) == ["$.enabled is required", "$.max_retries should be at least 0", "$.x is not allowed"]
    assert V.validate([1, "a"], {"type": "array", "items": {"type": "integer"}}) == ["$[1] should be integer"]
    assert V.validate({"m": {"n": "s"}}, {"$defs": {"N": {"type": "integer"}}, "properties": {"m": {"properties": {"n": {"$ref": "#/$defs/N"}}}}}) == ["$.m.n should be integer"]
    assert V.validate(None, {"anyOf": [{"type": "string"}, {"type": "null"}]}) == []
    tok = srv.acc.create_token(srv.pid, "write")[1]
    r = srv.client().post("/o/acme/p/app/api/variables/types", json={"types": [{"name": "FeatureConfig", "json_schema": schema}]}, headers={"authorization": f"Bearer {tok}"})
    assert r.status_code == 200 and r.json() == {"types": ["FeatureConfig"]}
    a = srv.login("a@x.io")
    page = a.get("/o/acme/p/app/variables/types").text
    assert "FeatureConfig" in page and "SDK" in page and "View schema" in page and "New type" in page
    assert "FeatureConfig" in a.get("/o/acme/p/app/variables").text  # offered in the create form
    form = lambda path, **d: a.post(path, data={"csrf": csrf_of(a.get("/account").text), **d})
    assert form("/o/acme/p/app/variables", name="flags", kind="json", value='{"enabled": "yes"}', type_name="FeatureConfig").status_code == 422
    assert form("/o/acme/p/app/variables", name="flags", kind="json", value='{"enabled": true}', type_name="FeatureConfig").status_code == 303
    assert form("/o/acme/p/app/variables/flags/versions", value='{"enabled": true, "extra": 1}').status_code == 422
    assert form("/o/acme/p/app/variables/flags/versions", value='{"enabled": false, "max_retries": 2}').status_code == 303
    assert form("/o/acme/p/app/variables", name="types", kind="string", value="x").status_code == 422  # the Types tab owns that path
    assert form("/o/acme/p/app/variables/types", name="Free", schema="").status_code == 303
    assert form("/o/acme/p/app/variables/types", name="Bad", schema="{not json").status_code == 422
    assert form("/o/acme/p/app/variables/types/FeatureConfig/delete").status_code == 422  # still used by "flags"
    assert form("/o/acme/p/app/variables/types/Free/delete").status_code == 303
    assert "New variable type" in a.get("/o/acme/p/app/variables/types/new").text


def test_integrations_catalog_install_alerts_and_detect(srv):
    """Every catalog item installs a dashboard plus alert rules whose SQL really runs; Detect and Install picks only the
    integrations whose data is arriving; the toast says when nothing was found."""
    from traceviewer.integrations_catalog import CATALOG, alert_rules
    from traceviewer import alerts
    assert len(CATALOG) >= 24 and all(alert_rules(i) for i in CATALOG)
    a = srv.login("a@x.io")
    form = lambda path, **d: a.post(path, data={"csrf": csrf_of(a.get("/account").text), **d})
    r = form("/o/acme/p/app/integrations/detect")
    assert r.status_code == 303 and "detected=none" in r.headers["location"]
    assert "No supported infrastructure detected yet" in a.get(r.headers["location"]).text
    with srv.store.catalog() as c:
        c.execute("INSERT INTO metric_points (project_id, name, unit, service, ts_ns, value, attrs) VALUES (?, 'redis.keys.evicted', '', 'cache', ?, 5, '{}')", (srv.pid, time.time_ns()))
    r = form("/o/acme/p/app/integrations/detect")
    assert "detected=redis" in r.headers["location"]
    page = a.get(r.headers["location"]).text
    assert "Installed Redis" in page and "Detect and Install" in page and "Beta" in page and "alerts" in page
    names = {x["name"] for x in alerts.list_rules(srv.store, srv.pid)}
    assert "Redis stopped reporting" in names and "Redis evicting keys" in names
    for item in CATALOG:  # each install runs every alert query through the SQL engine (create_rule rejects one that does not run)
        assert form(f"/o/acme/p/app/integrations/{item['key']}/install").status_code == 303, item["key"]
    assert len(alerts.list_rules(srv.store, srv.pid)) == sum(len(alert_rules(i)) for i in CATALOG)
    assert form("/o/acme/p/app/integrations/redis/install").status_code == 303 and \
        len(alerts.list_rules(srv.store, srv.pid)) == sum(len(alert_rules(i)) for i in CATALOG)  # idempotent
    setup = a.get("/o/acme/p/app/integrations/fastapi/setup").text
    assert "instrument_fastapi" in setup and "Dashboards (1)" in setup
    # RunsOn: two dashboards, the stale rule on and the rest installed switched off (Logfire's "Off by default")
    rules = {x["name"]: x for x in alerts.list_rules(srv.store, srv.pid)}
    assert rules["No RunsOn control-plane telemetry"]["enabled"] and not rules["RunsOn provisioning failures"]["enabled"]
    tab = a.get("/o/acme/p/app/integrations/runs_on/setup?tab=alerts").text
    assert "Off by default" in tab and "RunsOn cost estimate coverage is low" in tab and "Not installed" not in tab
    assert "RunsOn Runner Resources" in a.get("/o/acme/p/app/integrations/runs_on/setup?tab=dashboards").text
    assert "otel_exporter_temporality" in a.get("/o/acme/p/app/integrations/runs_on/setup").text


def test_mcp_server_initialize_tools_and_read_token_scope(srv):
    """MCP over Streamable HTTP: initialize returns a session id, tools/list lists the read-only tools, tools/call runs them
    against the token's project only, notifications get 202, bad input gets JSON-RPC errors; Dev Sessions records the client."""
    _agent_world(srv)
    c = srv.client()
    h = {"authorization": f"Bearer {srv.read}", "content-type": "application/json"}
    assert c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code in (401, 303, 404)  # no token, no data
    init = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "claude-code", "version": "2.1"}}})
    assert init.status_code == 200 and init.json()["result"]["protocolVersion"] == "2025-06-18" and init.json()["result"]["capabilities"]["tools"] is not None
    sid = init.headers["mcp-session-id"]
    h2 = {**h, "mcp-session-id": sid}
    assert c.post("/mcp", headers=h2, json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
    tools = c.post("/mcp", headers=h2, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).json()["result"]["tools"]
    assert {t["name"] for t in tools} >= {"query", "schema", "find_exceptions", "get_trace", "list_agents", "trace_link"}
    call = lambda name, **a: c.post("/mcp", headers=h2, json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": name, "arguments": a}}).json()
    q = call("query", sql="SELECT span_name FROM records ORDER BY span_name", window="all")
    text = q["result"]["content"][0]["text"]
    assert "support-bot" in text and "theirs" not in text  # pinned to the token's project
    assert call("query", sql="DELETE FROM records")["result"]["isError"] is True
    agents = call("list_agents", window="all")["result"]["content"][0]["text"]
    assert "support-bot" in agents
    tid = format(101, "032x")
    assert "chat gpt-4o" in call("get_trace", trace_id=tid)["result"]["content"][0]["text"]
    assert call("get_trace", trace_id="nope")["error"]["code"] == -32602
    assert call("trace_link", trace_id=tid)["result"]["content"][0]["text"].endswith(f"/o/acme/p/app/traces/{tid}")
    assert call("nosuch")["error"]["code"] == -32602
    assert c.post("/mcp", headers=h2, json={"jsonrpc": "2.0", "id": 9, "method": "resources/list"}).json()["error"]["code"] == -32601
    assert c.post("/mcp", headers=h2, content="{bad").json()["error"]["code"] == -32700
    assert c.get("/mcp", headers=h).status_code == 405
    a = srv.login("a@x.io")
    sess = a.get("/o/acme/p/app/mcp/setup", params={"tab": "sessions"}).text
    assert "claude-code" in sess and ">7<" in sess, sess[sess.find("<table"):][:600]  # seven tools/call requests above
    setup = a.get("/o/acme/p/app/mcp/setup", params={"client": "Cursor"}).text
    assert "mcpServers" in setup and "/mcp" in setup and "Dev Sessions" in setup
    assert "claude mcp add --transport http openlogfire" in a.get("/o/acme/p/app/mcp/setup").text
    assert "name: openlogfire" in a.get("/o/acme/p/app/mcp/SKILL.md").text
    assert "/mcp/setup" in a.get("/o/acme/p/app/agents").text  # top bar link


def test_issues_enable_fingerprint_states_regression_and_notify(srv):
    """Error tracking Issues like Logfire: off until enabled (backfill, no notifications), one issue per fingerprint (ids and
    numbers ignored), resolve/ignore/reopen, a resolved issue that happens again reopens as a regression and notifies."""
    from traceviewer import alerts, issues
    now = time.time_ns()
    exc = lambda n, msg, t=now: sp(n, trace=n, name="GET /pay", now=t, error=True, semantic_kind=None,
                                   attributes=json.dumps({"exception.type": "KeyError", "exception.message": msg}))
    srv.store.upsert_spans(srv.pid, [exc(700, "order 4471 missing"), exc(701, "order 9 missing")])
    a = srv.login("a@x.io")
    form = lambda path, **d: a.post(path, data={"csrf": csrf_of(a.get("/account").text), **d})
    page = a.get("/o/acme/p/app/errors").text
    assert "Enable Issues" in page and "Issues are off" in page
    with srv.store.catalog() as c:  # a channel (create_webhook would resolve the host)
        c.execute("INSERT INTO webhooks (project_id, name, url, secret, created_at) VALUES (?, 'ops', 'https://hooks.example.com/x', 's', 0)", (srv.pid,))
    assert form("/o/acme/p/app/errors/issues/enable").status_code == 303
    open_ = issues.list_issues(srv.store, srv.pid, "open")
    assert len(open_) == 1 and open_[0]["count"] == 2 and open_[0]["etype"] == "KeyError"  # same fingerprint despite different ids
    assert alerts.deliveries(srv.store, srv.pid) == []  # backfill does not notify
    page = a.get("/o/acme/p/app/errors").text
    assert "KeyError" in page and "Resolve" in page and "All exceptions" in page
    iid = open_[0]["id"]
    assert "order 4471 missing" in a.get(f"/o/acme/p/app/errors/issues/{iid}").text or "order 9 missing" in a.get(f"/o/acme/p/app/errors/issues/{iid}").text
    assert form(f"/o/acme/p/app/errors/issues/{iid}/state", state="resolved").status_code == 303
    assert issues.counts(srv.store, srv.pid) == {"open": 0, "resolved": 1, "ignored": 0}
    srv.store.upsert_spans(srv.pid, [exc(702, "order 55 missing", now + 10**9), sp(703, trace=703, name="x", now=now + 10**9, error=True,
                                                                                    attributes=json.dumps({"exception.type": "ValueError", "exception.message": "bad"}))])
    assert issues.sweep(srv.store) == 2
    it = issues.get(srv.store, srv.pid, iid)
    assert it["state"] == "open" and it["regressed"] == 1 and it["count"] == 3
    events = sorted(d["event"] for d in alerts.deliveries(srv.store, srv.pid))
    assert events == ["issue.new", "issue.regressed"]
    assert "Regressed" in a.get("/o/acme/p/app/errors").text
    assert issues.sweep(srv.store) == 0  # nothing new
    assert form(f"/o/acme/p/app/errors/issues/{iid}/state", state="bogus").status_code == 422
    assert form("/o/acme/p/app/errors/issues/disable").status_code == 303 and "Enable Issues" in a.get("/o/acme/p/app/errors").text


def test_assistant_reports_a_reasoning_model_that_wrote_no_answer():
    """Reasoning models spend max_tokens on thinking; the assistants get headroom, and an empty answer is an error, not a blank."""
    import json as _json
    from types import SimpleNamespace
    from traceviewer import sqlai
    sent = {}

    class Gw:
        def __init__(self, reply):
            self.reply = reply

        def handle(self, pid, path, raw, meta):
            sent.update(_json.loads(raw))
            return SimpleNamespace(status=200, body=_json.dumps(self.reply).encode())

    empty = {"choices": [{"finish_reason": "length", "message": {"content": "", "reasoning_content": "thinking..."}}]}
    with pytest.raises(sqlai.SqlAiError, match="ran out of tokens while thinking"):
        sqlai._complete(Gw(empty), 1, "qwen", [{"role": "user", "content": "x"}], 700)
    assert sent["max_tokens"] == 700 + sqlai.REASONING_ROOM
    assert sqlai._complete(Gw({"choices": [{"message": {"content": "ok"}}]}), 1, "m", [], 10) == "ok"
