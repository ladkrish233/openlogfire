"""Phase 3 UI routes (prompts, evals, alerts, webhooks) in traceviewer/ui_ext.py: role checks, CSRF,
form validation and the not-found branches. Written like test_views.py -- pytest only, local helpers, a
Server-backed client fixture, no network and no sleeping."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from tenancy_helpers import Server, csrf_of  # noqa: E402

from traceviewer import tenancy  # noqa: E402
from traceviewer.jobs import BadJob  # noqa: E402


@pytest.fixture(autouse=True)
def fast_scrypt(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)


@pytest.fixture
def srv(tmp_path):
    s = Server(tmp_path)
    s.user("owner@a.test", "acme")          # creates the org; owners are admin-level for their projects
    s.user("admin@a.test", "acme", "admin")
    s.user("mem@a.test", "acme", "member")
    s.user("view@a.test", "acme", "viewer")
    s.pid = s.project("acme", "app")
    s.a, s.m, s.v = (s.login(e) for e in ("admin@a.test", "mem@a.test", "view@a.test"))
    yield s


def form(srv, c, path, **data):
    """POST a form the way a browser does: grab a fresh CSRF token from /account first.

    Calls ``c.post`` directly (not ``Server.post``) so a webhook's own ``url`` field is not
    swallowed by ``Server.post``'s ``url`` parameter."""
    tok = csrf_of(c.get("/account").text)
    return c.post(path, data={"csrf": tok, **data})


# -- prompts ----------------------------------------------------------------------------------------------

def test_chat_template_is_parsed_as_json_and_rejected_when_not(srv):
    """kind=chat must be a JSON list of {role,content}; anything else is a 422 (ui_ext lines 51-54)."""
    base = f"/o/acme/p/app"
    ok = srv.m.get(base + "/prompts")
    good = form(srv, srv.m, base + "/prompts", name="chatp", kind="chat", template='[{"role": "user", "content": "hi"}]')
    assert good.status_code == 303 and good.headers["location"] == base + "/prompts/chatp"
    bad = form(srv, srv.m, base + "/prompts", name="badchat", kind="chat", template="{not json")
    assert bad.status_code == 422 and "JSON list" in bad.text


def test_prompt_page_reports_a_missing_version(srv):
    """Two versions exist but only one was made: ?a=1&b=2 has no second version -> 404 (line 79)."""
    from traceviewer import prompts
    base = f"/o/acme/p/app"
    form(srv, srv.m, base + "/prompts", name="vp", kind="text", template="only one")
    assert srv.m.get(base + "/prompts/vp?a=1&b=2").status_code == 404


def test_new_version_on_a_missing_prompt_is_404(srv):
    """The prompt must exist before a new version is accepted (line 92)."""
    base = f"/o/acme/p/app"
    assert form(srv, srv.m, base + "/prompts/ghost", kind="text", template="x").status_code == 404


def test_move_label_requires_an_integer_version_and_a_real_prompt(srv):
    """Bad version -> 422 (104-105); moving a label on a prompt that does not exist -> 404 (107)."""
    base = f"/o/acme/p/app"
    assert form(srv, srv.m, base + "/prompts/vp/labels", label="x", version="abc").status_code == 422
    assert form(srv, srv.m, base + "/prompts/ghost/labels", label="x", version="1").status_code == 404


def test_delete_label_existing_and_missing(srv):
    """Deleting a real label succeeds (113-117); deleting one that is absent -> 404 (116)."""
    from traceviewer import prompts
    base = f"/o/acme/p/app"
    prompts.create_version(srv.store, srv.pid, "dl", "text", "a", labels=["red"])
    assert form(srv, srv.m, base + "/prompts/dl/labels/red/delete").status_code == 303
    assert form(srv, srv.m, base + "/prompts/dl/labels/blue/delete").status_code == 404


def test_delete_prompt_admin_only_and_missing_is_404(srv):
    """An admin removes a prompt (122-126); a member is forbidden and a missing prompt -> 404."""
    from traceviewer import prompts
    base = f"/o/acme/p/app"
    prompts.create_version(srv.store, srv.pid, "dp", "text", "delete me")
    assert form(srv, srv.a, base + "/prompts/dp/delete").status_code == 303
    assert form(srv, srv.a, base + "/prompts/ghost/delete").status_code == 404
    assert form(srv, srv.m, base + "/prompts/dp/delete").status_code == 403  # member may not delete


def test_delete_label_viewer_forbidden(srv):
    """A viewer cannot delete a label even on an existing one (line 112)."""
    from traceviewer import prompts
    base = f"/o/acme/p/app"
    prompts.create_version(srv.store, srv.pid, "lv", "text", "a", labels=["red"])
    assert form(srv, srv.v, base + "/prompts/lv/labels/red/delete").status_code == 403


# -- evals ------------------------------------------------------------------------------------------------

def test_evals_page_survives_a_judge_config_error(srv, monkeypatch):
    """When judge_config raises (a key file that cannot be read) the page still renders (134-135)."""
    monkeypatch.setenv("OPENLOGFIRE_JUDGE_URL", "https://judge.example/chat/completions")
    monkeypatch.setenv("OPENLOGFIRE_JUDGE_KEY_FILE", "/no/such/key/file")
    assert srv.a.get(f"/o/acme/p/app/evals").status_code == 200


def test_create_eval_validates_sample_rate_and_builds_filter(srv):
    """Bad sample rate -> 422 (148-149); error_only is folded into the filter (151-152); a valid create -> 303 (145-155)."""
    base = f"/o/acme/p/app"
    bad = form(srv, srv.a, base + "/evals", name="e", judge_prompt="{{output}}", score_type="numeric", sample_rate="abc")
    assert bad.status_code == 422 and "sample rate" in bad.text
    ok = form(srv, srv.a, base + "/evals", name="good", judge_prompt="{{input}}", score_type="numeric", error_only="1")
    assert ok.status_code == 303


def test_toggle_delete_missing_eval_is_404(srv):
    """Toggling or deleting an eval that does not exist -> 404 (163, 172)."""
    base = f"/o/acme/p/app"
    assert form(srv, srv.a, base + "/evals/999999/toggle", enabled="1").status_code == 404
    assert form(srv, srv.a, base + "/evals/999999/delete").status_code == 404


def test_run_eval_missing_dataset_bad_and_good(srv, monkeypatch):
    """Run over a missing eval -> 404 (181-182); a non-integer dataset_id -> 422 (185-186); success submits a job (187-191)."""
    from traceviewer import evals
    base = f"/o/acme/p/app"
    ev = evals.create(srv.store, srv.pid, {"name": "runnable", "judge_prompt": "{{output}}", "score_type": "numeric"})

    assert form(srv, srv.a, base + "/evals/999999/run", dataset_id="1").status_code == 404
    assert form(srv, srv.a, base + f"/evals/{ev['id']}/run", dataset_id="nope").status_code == 422

    seen = {}

    class _Jobs:
        def list(self, pid, limit=50):
            return []

        def submit(self, kind, pid, params):
            seen["call"] = (kind, pid, params)
            return {"id": 7, "status": "queued"}

    monkeypatch.setattr("traceviewer.ui_ext.get_jobs_for", lambda app: _Jobs())
    r = form(srv, srv.a, base + f"/evals/{ev['id']}/run", dataset_id="1")
    assert r.status_code == 303 and seen["call"][0] == "run_eval"


def test_run_eval_reports_too_many_jobs(srv, monkeypatch):
    """A job backend that is full reports 429 (189-190)."""
    from traceviewer import evals
    ev = evals.create(srv.store, srv.pid, {"name": "full", "judge_prompt": "{{output}}", "score_type": "numeric"})
    base = f"/o/acme/p/app"

    class _Full:
        def list(self, pid, limit=50):
            return []

        def submit(self, kind, pid, params):
            raise BadJob("too many jobs running")

    monkeypatch.setattr("traceviewer.ui_ext.get_jobs_for", lambda app: _Full())
    assert form(srv, srv.a, base + f"/evals/{ev['id']}/run", dataset_id="1").status_code == 429


# -- alerts and webhooks ----------------------------------------------------------------------------------

def test_alert_threshold_must_be_a_number(srv):
    """A non-numeric threshold fails in _num before the rule is stored (211-212)."""
    base = f"/o/acme/p/app"
    r = form(srv, srv.a, base + "/alerts", name="x", metric="error_rate", threshold="abc")
    assert r.status_code == 422 and "must be a number" in r.text


def test_delete_rule_existing_and_missing(srv):
    """A created rule is deleted (231-235); a missing id -> 404 (233-234)."""
    from traceviewer import alerts
    base = f"/o/acme/p/app"
    form(srv, srv.a, base + "/alerts", name="spike", metric="error_rate", op=">", threshold="0.5", window_h="1", cooldown_h="1")
    rid = alerts.list_rules(srv.store, srv.pid)[0]["id"]
    assert form(srv, srv.a, base + f"/alerts/{rid}/delete").status_code == 303
    assert form(srv, srv.a, base + "/alerts/999999/delete").status_code == 404


def test_create_webhook_sets_a_cookie_and_delete_missing_is_404(srv):
    """Creating a webhook hands back a signed secret in a cookie (244-245); deleting a missing one -> 404 (253-254)."""
    base = f"/o/acme/p/app"
    r = form(srv, srv.a, base + "/webhooks", name="w", url="http://127.0.0.1:8000/hook")
    assert r.status_code == 303 and "olf_hook" in r.headers.get("set-cookie", "")
    assert form(srv, srv.a, base + "/webhooks/999999/delete").status_code == 404


def test_test_webhook_missing_is_404(srv):
    """Testing a webhook that does not exist -> 404 (263)."""
    base = f"/o/acme/p/app"
    assert form(srv, srv.a, base + "/webhooks/999999/test").status_code == 404


def test_evals_page_has_time_select_hidden_toggle_and_marks_paused_rows(srv):
    base = "/o/acme/p/app"
    form(srv, srv.a, base + "/evals", name="paused-one", judge_prompt="{{input}}", score_type="numeric")
    with srv.store.catalog() as c:
        ev = {"id": c.execute("SELECT id FROM evals").fetchone()["id"]}
    form(srv, srv.a, base + f"/evals/{ev['id']}/toggle", enabled="0")
    page = srv.a.get(base + "/evals").text
    assert 'data-age="#ev-rows"' in page and 'data-showpaused="#ev-rows"' in page and 'class="pausedrow"' in page and "data-ts=" in page


def test_integrations_catalog_setup_and_status(srv):
    from traceviewer import metrics
    base = "/o/acme/p/app"
    page = srv.v.get(f"{base}/integrations").text
    assert "PostgreSQL" in page and "Available</span>" in page and "pill ok" not in page and f"{base}/integrations/postgresql/setup" in page
    assert "/integrations" in srv.v.get(f"{base}/services").text
    setup = srv.v.get(f"{base}/integrations/postgresql/setup")
    assert setup.status_code == 200 and "receivers:" in setup.text and "pg_monitor" in setup.text and "otlphttp/openlogfire" in setup.text
    assert srv.v.get(f"{base}/integrations/nope/setup").status_code == 404
    assert ">Databases<" not in page and "Browse tables and rows" in srv.a.get(f"{base}/integrations/postgresql/setup").text
    assert "Browse tables and rows" not in setup.text  # the table viewer is admin-only
    metrics.store_points(srv.db, srv.pid, [("postgresql.backends", "1", "db", int(__import__("time").time() * 1e9), 3.0, 1, "{}")])
    assert "dot ok\">Receiving data" in srv.v.get(f"{base}/integrations").text



def test_metrics_are_stored_and_shown(srv):
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
    req = ExportMetricsServiceRequest()
    rm = req.resource_metrics.add()
    kv = rm.resource.attributes.add(); kv.key = "service.name"; kv.value.string_value = "shop"
    m = rm.scope_metrics.add().metrics.add(); m.name = "cpu.load"; m.unit = "1"
    for i, v in enumerate((0.1, 0.5, 0.9)):
        p = m.gauge.data_points.add(); p.as_double = v; p.time_unix_nano = int((__import__("time").time() - 60 + i) * 1e9)
    h = rm.scope_metrics[0].metrics.add(); h.name = "req.latency"
    hp = h.histogram.data_points.add(); hp.count = 4; hp.sum = 2.0; hp.time_unix_nano = int(__import__("time").time() * 1e9)
    from traceviewer import metrics
    rows = metrics.points(metrics.decode(req.SerializeToString(), False))
    assert len(rows) == 4 and rows[3][4] == 0.5 and rows[0][7] == "gauge" and rows[3][7] == "histogram"
    assert metrics.store_points(srv.db, srv.pid, rows) == 4
    page = srv.v.get("/o/acme/p/app/metrics").text  # Logfire's landing: recently active metrics with their type, then namespaces
    assert "Recently active" in page and "cpu.load" in page and "req.latency" in page and "histogram" in page and "Browse by namespace" in page
    table = srv.v.get("/o/acme/p/app/metrics", params={"ns": "cpu"}).text  # a namespace: its metrics as a table
    assert "cpu.load" in table and "req.latency" not in table and "<polyline" in table and "shop" in table
    assert "cpu.load" not in srv.v.get("/o/acme/p/app/metrics?q=zzz").text


def test_share_is_private_until_a_member_shares_and_stops_when_revoked(srv):
    from tenancy_helpers import span, tid
    srv.store.upsert_spans(srv.pid, [span(1), span(2, parent=1)])
    base, t = "/o/acme/p/app", tid(1)
    assert "Private" in srv.m.get(f"{base}/traces/{t}").text and "Stop sharing" not in srv.m.get(f"{base}/traces/{t}").text
    assert "Private" not in srv.v.get(f"{base}/traces/{t}").text  # viewers cannot share
    assert form(srv, srv.v, f"{base}/traces/{t}/share").status_code == 403
    from tenancy_helpers import sid
    frag = f"{base}/traces/{t}/spans/{sid(1)}/fragment"
    assert ">Private<" in srv.m.get(frag).text.replace("\n", "") or "Private" in srv.m.get(frag).text
    assert "Private" not in srv.v.get(frag).text and 'class="sharebtn"' not in srv.v.get(frag).text
    assert form(srv, srv.m, f"{base}/traces/{t}/share").status_code == 303
    assert "Shared" in srv.m.get(frag).text and "/share/" in srv.m.get(frag).text
    page = srv.m.get(f"{base}/traces/{t}").text
    link = page.split('class="sharelink" readonly value="')[1].split('"')[0] if 'class="sharelink" readonly' in page else page.split('value="')[-1]
    token = link.split("/share/")[1].split('"')[0]
    anon = srv.client()
    got = anon.get(f"/share/{token}")
    assert got.status_code == 200 and "span-1" in got.text and "span-2" in got.text and got.headers["x-robots-tag"].startswith("noindex")
    assert anon.get("/share/not-a-token").status_code == 404
    # the full trace view, as Logfire shares it: each span's details (bodies included), read-only, nothing outside the trace
    detail = anon.get(f"/share/{token}/spans/{sid(2)}")
    assert detail.status_code == 200 and "span-2" in detail.text and "svc-card" not in detail.text and "Was this good" not in detail.text
    assert 'class="sharebtn"' not in detail.text and "/traces/" not in detail.text  # no buttons, no links to other traces
    srv.store.upsert_spans(srv.pid, [span(9, trace=2)])
    assert anon.get(f"/share/{token}/spans/{sid(9)}").status_code == 404  # a span of another trace is not reachable through this link
    assert form(srv, srv.m, f"{base}/traces/{t}/unshare").status_code == 303
    assert anon.get(f"/share/{token}").status_code == 404 and anon.get(f"/share/{token}/spans/{sid(2)}").status_code == 404


def test_metrics_table_in_sql_and_install_creates_a_dashboard(srv):
    import time
    from traceviewer import metrics, sqlquery
    now = int(time.time() * 1e9)
    metrics.store_points(srv.db, srv.pid, [("postgresql.backends", "1", "db", now, 3.0, 1, "{}"), ("postgresql.backends", "1", "db", now, 5.0, 1, "{}"), ("redis.clients", "1", "kv", now, 9.0, 1, "{}")])
    r = sqlquery.run(srv.store, srv.pid, "SELECT metric_name, avg(scalar_value) AS a FROM metrics GROUP BY metric_name ORDER BY 1", "24h")
    assert r["rows"] == [["postgresql.backends", 4.0], ["redis.clients", 9.0]]
    base = "/o/acme/p/app"
    assert form(srv, srv.v, f"{base}/integrations/postgresql/install").status_code == 403
    go = form(srv, srv.m, f"{base}/integrations/postgresql/install")
    assert go.status_code == 303 and "/dashboards/" in go.headers["location"]
    assert form(srv, srv.m, f"{base}/integrations/postgresql/install").headers["location"] == go.headers["location"]  # installing twice reuses it
    assert "PostgreSQL health" in srv.m.get(base + "/dashboards").text
    assert form(srv, srv.m, f"{base}/integrations/nope/install").status_code == 404


def test_logs_are_stored_classified_filtered_and_escaped(srv, monkeypatch):
    import time
    monkeypatch.setenv("OPENLOGFIRE_DOCKER_SOCKET", "/nonexistent.sock")  # no Docker here: the page must still work
    tok = srv.acc.create_token(srv.pid, "write")[1]
    now = str(int(time.time() * 1e9))

    def send(resource, sev, text):
        body = {"resourceLogs": [{"resource": {"attributes": [{"key": k, "value": {"stringValue": v}} for k, v in resource.items()]},
                                   "scopeLogs": [{"logRecords": [{"timeUnixNano": now, "severityNumber": sev, "body": {"stringValue": text}}]}]}]}
        return srv.client().post("/v1/logs", json=body, headers={"authorization": f"Bearer {tok}"})

    assert send({"k8s.pod.name": "api-1", "service.name": "api"}, 17, "pod crashed <b>hard</b>").status_code == 200
    assert send({"container.name": "db"}, 9, "database ready").status_code == 200
    assert send({"host.name": "box1"}, 13, "disk almost full").status_code == 200
    base = "/o/acme/p/app/logs"
    page = srv.a.get(base).text
    assert "pod crashed" in page and "database ready" in page and "disk almost full" in page and "<b>hard</b>" not in page and "&lt;b&gt;hard&lt;/b&gt;" in page
    assert "pod crashed" in srv.a.get(base, params={"source": "kubernetes"}).text and "database ready" not in srv.a.get(base, params={"source": "kubernetes"}).text
    assert "database ready" in srv.a.get(base, params={"source": "docker"}).text
    only_warn = srv.a.get(base, params={"level": "warn"}).text
    assert "disk almost full" in only_warn and "pod crashed" not in only_warn
    assert "database ready" in srv.a.get(base, params={"q": "ready"}).text and "pod crashed" not in srv.a.get(base, params={"q": "ready"}).text
    assert "<tr" in srv.a.get(base, params={"frag": 1}).text and "<html" not in srv.a.get(base, params={"frag": 1}).text
    assert "No logs found" in srv.a.get(base, params={"q": "zzz"}).text
    assert srv.v.get(base).status_code == 200  # viewers read stored logs; Docker output is admin-only


def test_hosts_and_kubernetes_pages_come_from_resource_attributes_of_metrics(srv):
    import time
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
    from traceviewer import metrics
    base = "/o/acme/p/app"
    assert "No hosts in this range" in srv.v.get(f"{base}/hosts").text and "No Kubernetes data in this range" in srv.v.get(f"{base}/kubernetes").text
    req = ExportMetricsServiceRequest()
    now = int(time.time() * 1e9)

    def add(res, name, value, **attrs):
        rm = req.resource_metrics.add()
        for k, v in res.items():
            kv = rm.resource.attributes.add(); kv.key = k; kv.value.string_value = v
        m = rm.scope_metrics.add().metrics.add(); m.name = name
        p = m.gauge.data_points.add(); p.as_double = value; p.time_unix_nano = now
        for k, v in attrs.items():
            kv = p.attributes.add(); kv.key = k; kv.value.string_value = v

    add({"host.name": "box1"}, "system.cpu.utilization", 0.75, state="idle")
    add({"host.name": "box1"}, "system.memory.utilization", 0.5, state="used")
    add({"host.name": "box2"}, "system.cpu.simple_utilization", 0.1)
    add({"k8s.cluster.name": "prod", "k8s.node.name": "n1", "k8s.pod.name": "api-1", "k8s.namespace.name": "web"}, "k8s.pod.cpu.usage", 1.0)
    add({"k8s.cluster.name": "prod", "k8s.node.name": "n2", "k8s.pod.name": "api-2", "k8s.namespace.name": "web"}, "k8s.pod.cpu.usage", 1.0)
    metrics.store_points(srv.db, srv.pid, metrics.points(metrics.decode(req.SerializeToString(), False)))
    hosts = srv.v.get(f"{base}/hosts").text
    assert "<b>box1</b>" in hosts and "<b>box2</b>" in hosts and ">25%<" in hosts and ">50%<" in hosts and ">10%<" in hosts  # box1: 100-75 idle, 50 mem; box2: 10
    k = srv.v.get(f"{base}/kubernetes").text
    assert "<b>prod</b>" in k and "No Kubernetes data" not in k
    assert ">2<" in k and ">1<" in k  # 2 nodes and pods, 1 namespace
    assert "/hosts" in srv.v.get(f"{base}/services").text and "/kubernetes" in srv.v.get(f"{base}/services").text


def test_sql_assistant_extracts_one_select_and_is_member_only(srv, monkeypatch):
    from traceviewer import sqlai
    from traceviewer.gateway import Gateway
    assert sqlai.extract_sql("```sql\nSELECT 1;\n```") == "SELECT 1" and sqlai.extract_sql("with a as (select 1) select * from a") .startswith("with")
    for bad in ("DROP TABLE records", "", "I cannot do that"):
        with pytest.raises(sqlai.SqlAiError):
            sqlai.extract_sql(bad)
    assert "metrics(" in sqlai.messages("q")[0]["content"] and "records(" in sqlai.messages("q")[0]["content"]
    url = "/o/acme/p/app/api/sql/ai"
    # no model configured yet
    assert srv.m.post(url, json={"question": "slowest runs"}).status_code == 409
    monkeypatch.setattr(Gateway, "model_names", lambda self, pid: ["m1"])
    seen = {}

    def fake(gw, pid, model, msgs):
        seen["model"], seen["q"] = model, msgs[-1]["content"]
        return "Here you go:\n```sql\nSELECT span_name FROM records LIMIT 5\n```"
    monkeypatch.setattr(sqlai, "_complete", fake)
    ok = srv.m.post(url, json={"question": "show span names"})
    assert ok.status_code == 200 and ok.json() == {"sql": "SELECT span_name FROM records LIMIT 5", "model": "m1"} and seen == {"model": "m1", "q": "show span names"}
    assert srv.v.post(url, json={"question": "x"}).status_code == 403  # viewers cannot spend tokens
    assert srv.m.post(url, json={"question": ""}).status_code == 422
    monkeypatch.setattr(sqlai, "_complete", lambda *a: "sorry, no")
    assert srv.m.post(url, json={"question": "x"}).status_code == 422


def test_managed_variables_versions_rollout_and_api(srv):
    from traceviewer import variables
    base = "/o/acme/p/app"
    assert "any managed variables yet" in srv.v.get(f"{base}/variables").text
    assert form(srv, srv.v, f"{base}/variables", name="flag", kind="boolean", value="true").status_code == 403  # viewers read only
    assert form(srv, srv.m, f"{base}/variables", name="flag", kind="boolean", value="maybe").status_code == 422
    assert form(srv, srv.m, f"{base}/variables", name="bad name!", kind="string", value="x").status_code == 422
    r = form(srv, srv.m, f"{base}/variables", name="checkout.ratio", kind="number", value="0.2", description="share of new flow")
    assert r.status_code == 303 and r.headers["location"].endswith("/variables/checkout.ratio")
    assert form(srv, srv.m, f"{base}/variables", name="checkout.ratio", kind="number", value="1").status_code == 422  # duplicate
    assert form(srv, srv.m, f"{base}/variables/checkout.ratio/versions", value="0.5").status_code == 303
    api = lambda **p: srv.v.get(f"{base}/api/variables/checkout.ratio", params=p)
    assert api().json() == {"name": "checkout.ratio", "kind": "number", "value": 0.2, "version": 1}
    assert form(srv, srv.m, f"{base}/variables/checkout.ratio/rollout", version="2", pct="50").status_code == 303
    seen = {api(key=f"user{i}").json()["version"] for i in range(40)}
    assert seen == {1, 2} and api(key="user7").json() == api(key="user7").json()  # a key always lands on the same side
    assert api().json()["version"] == 1  # no key: the live version
    assert form(srv, srv.m, f"{base}/variables/checkout.ratio/rollout", version="9", pct="10").status_code == 422
    assert form(srv, srv.m, f"{base}/variables/checkout.ratio/live", version="2").status_code == 303
    assert api(key="anyone").json()["version"] == 2 and variables.get(srv.store, srv.pid, "checkout.ratio")["rollout_pct"] == 0
    page = srv.v.get(f"{base}/variables/checkout.ratio").text
    assert "v2" in page and "live</span>" in page and "share of new flow" in page
    assert srv.v.get(f"{base}/api/variables/nope").status_code == 404
    assert form(srv, srv.m, f"{base}/variables/checkout.ratio/delete").status_code == 403  # admins delete
    assert form(srv, srv.a, f"{base}/variables/checkout.ratio/delete").status_code == 303 and srv.v.get(f"{base}/api/variables/checkout.ratio").status_code == 404


def test_frontend_app_token_ingest_origins_and_tabs(srv):
    import json as _j
    from traceviewer import rum
    base = "/o/acme/p/app"
    assert "No frontend applications yet" in srv.v.get(f"{base}/frontend").text
    assert form(srv, srv.m, f"{base}/frontend/apps", name="shop").status_code == 403  # admins create apps
    assert form(srv, srv.a, f"{base}/frontend/apps", name="shop", origins="ftp://x").status_code == 422
    assert form(srv, srv.a, f"{base}/frontend/apps", name="shop", origins="https://shop.example.com").status_code == 303
    app = rum.list_apps(srv.store, srv.pid)[0]
    c = srv.client()
    url = f"/v1/browser?token={app['token']}"
    events = [{"kind": "page", "name": "Home", "value": 1200, "url": "https://shop.example.com/?q=secret", "session": "s1"},
              {"kind": "vital", "name": "LCP", "value": 1800, "url": "https://shop.example.com/", "session": "s1"},
              {"kind": "vital", "name": "LCP", "value": 5200, "url": "https://shop.example.com/cart", "session": "s2"},
              {"kind": "vital", "name": "BOGUS", "value": 1},
              {"kind": "error", "name": "TypeError: x is undefined", "url": "https://shop.example.com/cart", "session": "s2", "attrs": {"stack": "at f (a.js:1)"}},
              {"kind": "request", "name": "https://api.example.com/items", "value": 300, "url": "https://shop.example.com/", "session": "s1", "attrs": {"method": "GET", "status": "500"}},
              {"kind": "nope"}, "junk"]
    pre = c.options(url, headers={"origin": "https://shop.example.com", "access-control-request-method": "POST"})
    assert pre.status_code == 204 and pre.headers["access-control-allow-origin"] == "https://shop.example.com"
    assert c.post(url, content=_j.dumps(events), headers={"origin": "https://evil.example", "content-type": "text/plain"}).status_code == 403
    assert c.post("/v1/browser?token=olf_pub_wrong", content="[]", headers={"origin": "https://shop.example.com"}).status_code == 401
    assert c.post(url, content="{not json", headers={"origin": "https://shop.example.com"}).status_code == 400
    assert c.post(url, content=_j.dumps(events), headers={"origin": "https://shop.example.com", "content-type": "text/plain"}).status_code == 204
    over = srv.v.get(f"{base}/frontend").text
    assert "Page loads" in over and ">1<" in over and "web-shop" not in over and "secret" not in over
    vit = srv.v.get(f"{base}/frontend", params={"tab": "vitals"}).text
    assert "LCP p75" in vit and "5.20 s" in vit and "poor" in vit  # p75 of [1800, 5200] is 5200
    assert "TypeError: x is undefined" in srv.v.get(f"{base}/frontend", params={"tab": "errors"}).text
    req = srv.v.get(f"{base}/frontend", params={"tab": "requests"}).text
    assert "GET api.example.com/items" in req and "100%" in req
    assert app["token"] in srv.a.get(f"{base}/frontend").text and "olf-browser.js" in srv.a.get(f"{base}/frontend").text
    assert srv.v.get("/static/olf-browser.js").status_code == 200
    assert form(srv, srv.a, f"{base}/frontend/apps/{app['id']}/delete").status_code == 303
    assert c.post(url, content="[]", headers={"origin": "https://shop.example.com"}).status_code == 401  # token gone with the app


def test_fleet_lists_sdk_clients_collectors_and_issues(srv):
    import json as _j
    import time as _t
    from traceviewer import metrics
    from traceviewer.models import Span
    base = "/o/acme/p/app"
    assert "Connect your first Collector or application" in srv.v.get(f"{base}/fleet").text
    now = _t.time_ns()

    def sp(n, service, ver, err=False, host="box1"):
        res = {"service.name": service, "telemetry.sdk.name": "opentelemetry", "telemetry.sdk.language": "python", "telemetry.sdk.version": "1.30.0",
               "telemetry.distro.name": "logfire", "telemetry.distro.version": ver, "host.name": host}
        return Span(trace_id=n.to_bytes(16, "big"), span_id=n.to_bytes(8, "big"), name="op", kind=1, start_ns=now - n * 10**6, end_ns=now - n * 10**6 + 10**6,
                    status=0, service_name=service, attributes="{}", resource=_j.dumps(res), received_at=1, error=err)
    srv.store.upsert_spans(srv.pid, [sp(1, "api", "4.1.0"), sp(2, "api", "4.2.0", host="box2"), sp(3, "worker", "4.2.0", err=True), sp(4, "worker", "4.2.0")])
    metrics.store_points(srv.db, srv.pid, [("otelcol_receiver_accepted_spans", "", "otelcol-contrib", now, 120.0, 1, "{}"),
                                           ("otelcol_receiver_refused_spans", "", "otelcol-contrib", now, 3.0, 1, "{}")])
    sdks = srv.v.get(f"{base}/fleet", params={"tab": "sdks"}).text
    assert "logfire 4.1.0" in sdks and "logfire 4.2.0" in sdks and "mixed SDK versions" in sdks and "50% of spans are errors" in sdks and "box2" in sdks and ">live<" in sdks
    cols = srv.v.get(f"{base}/fleet", params={"tab": "collectors"}).text
    assert "otelcol-contrib" in cols and ">120<" in cols and ">3<" in cols
    over = srv.v.get(f"{base}/fleet").text
    assert "SDK clients" in over and "dropping or failing to send spans" in over and "mixed SDK versions" in over


def test_sandbox_is_locked_down_gated_twice_and_times_out(srv, monkeypatch):
    import subprocess
    from traceviewer import sandbox
    cmd = sandbox.docker_cmd("olf-sbx-x", "python:3.12-slim")
    for flag in ("--network", "none", "--read-only", "--cap-drop", "ALL", "no-new-privileges", "65534:65534", "--pids-limit", "--memory", "--rm"):
        assert flag in cmd
    assert cmd[-3:] == ["python", "-I", "-"]  # code arrives on stdin, never as an argument
    base = "/o/acme/p/app"
    url = f"{base}/api/sandbox/run"
    monkeypatch.delenv(sandbox.IMAGE_ENV, raising=False)
    assert "Sandboxes are off on this server" in srv.a.get(f"{base}/sandboxes").text
    assert srv.m.post(url, json={"code": "print(1)"}).status_code == 409  # not configured
    assert form(srv, srv.a, f"{base}/sandboxes/enable").status_code == 409
    monkeypatch.setenv(sandbox.IMAGE_ENV, "python:3.12-slim")
    assert srv.m.post(url, json={"code": "print(1)"}).status_code == 409  # configured, not enabled for the project
    assert form(srv, srv.m, f"{base}/sandboxes/enable").status_code == 403  # admins enable
    assert form(srv, srv.a, f"{base}/sandboxes/enable").status_code == 303
    calls = []

    def fake(args, **kw):
        calls.append(args)
        if args[:2] in (["docker", "kill"], ["docker", "rm"]):
            return subprocess.CompletedProcess(args, 0, b"", b"")
        if b"sleep" in kw["input"]:
            raise subprocess.TimeoutExpired(args, kw["timeout"], output=b"partial")
        return subprocess.CompletedProcess(args, 0, b"x" * (sandbox.MAX_OUTPUT + 10), b"")
    r = sandbox.run(srv.store, srv.pid, "print('x' * 99999)", "me", runner=fake)
    assert r["exit_code"] == 0 and r["stdout"].endswith("(output cut)") and not r["timed_out"]
    t = sandbox.run(srv.store, srv.pid, "import time; time.sleep(60)", "me", runner=fake)
    assert t["timed_out"] and t["exit_code"] is None and calls[-2][:2] == ["docker", "kill"] and calls[-1][:3] == ["docker", "rm", "-f"] and calls[-2][2] == calls[-3][calls[-3].index("--name") + 1]
    assert srv.v.post(url, json={"code": "print(1)"}).status_code == 403  # viewers cannot run code
    with pytest.raises(sandbox.SandboxError):
        sandbox.run(srv.store, srv.pid, "  ", runner=fake)
    page = srv.a.get(f"{base}/sandboxes").text
    assert "Recent runs" in page and "timed out" in page and "exit 0" in page
    assert form(srv, srv.a, f"{base}/sandboxes/enable", on="0").status_code == 303 and not sandbox.enabled(srv.store, srv.pid)


def test_profile_menu_shows_in_local_mode_and_when_logged_in(srv, tmp_path):
    from tenancy_helpers import Server
    page = srv.a.get("/o/acme/p/app/").text  # logged in: name, email, account links, theme and sign out
    assert 'id="profile"' in page and "admin@a.test" in page and "Profile and password" in page and "Sign out" in page
    assert 'data-set-theme="dark"' in page and 'data-set-theme="light"' in page and "/static/theme.js" in page
    assert srv.client().get("/static/theme.js").status_code == 200
    local = Server(tmp_path / "local", auth=False)  # local mode: no login, the profile menu is still there, without Sign out
    html = local.client().get("/o/local/p/default/").text
    assert 'id="profile"' in html and "No login on this server" in html and "Sign out" not in html and "Organization settings" in html


def test_frontend_security_csp_reports_and_session_replays(srv):
    """Frontend > Security collects CSP reports (legacy report-uri and Reporting API bodies) per app token, grouped by directive and
    blocked source with query strings dropped. Session replays: uploads land per session; the player's snapshot frame is served
    sandboxed with no scripts, and the list, events and frames are tenant-scoped."""
    import json as _j
    from traceviewer import rum
    base = "/o/acme/p/app"
    assert form(srv, srv.a, f"{base}/frontend/apps", name="shop", origins="https://shop.example.com").status_code == 303
    app = rum.list_apps(srv.store, srv.pid)[0]
    c = srv.client()
    sec = srv.v.get(f"{base}/frontend", params={"tab": "security"}).text
    assert "See every resource your policy blocks" in sec and "Waiting for CSP reports" in sec and f"/v1/csp?token={app['token']}" in sec
    assert "Content-Security-Policy-Report-Only" in srv.v.get(f"{base}/frontend", params={"tab": "security", "fw": "nginx"}).text
    legacy = {"csp-report": {"document-uri": "https://shop.example.com/cart?u=1", "effective-directive": "script-src-elem", "blocked-uri": "https://cdn.evil.example/x.js?key=SECRET",
                             "disposition": "report", "original-policy": "default-src 'self'"}}
    modern = [{"type": "csp-violation", "url": "https://shop.example.com/", "body": {"effectiveDirective": "img-src", "blockedURL": "https://pixel.example/p.gif",
                                                                                    "disposition": "enforce", "documentURL": "https://shop.example.com/"}}, {"type": "other"}]
    assert c.post(f"/v1/csp?token={app['token']}", content=_j.dumps(legacy), headers={"content-type": "application/csp-report"}).status_code == 204
    assert c.post(f"/v1/csp?token={app['token']}", content=_j.dumps(modern), headers={"content-type": "application/reports+json"}).status_code == 204
    assert c.post("/v1/csp?token=olf_pub_wrong", content="{}").status_code == 401
    assert c.post(f"/v1/csp?token={app['token']}", content="{bad", headers={"origin": "https://shop.example.com"}).status_code == 400
    sec = srv.v.get(f"{base}/frontend", params={"tab": "security"}).text
    assert "script-src-elem" in sec and "https://cdn.evil.example/x.js" in sec and "SECRET" not in sec and "Would block" in sec and "Blocked" in sec and "img-src" in sec
    assert "TypeError" not in srv.v.get(f"{base}/frontend", params={"tab": "errors"}).text  # CSP rows do not leak into other tabs
    # session replay upload, list and player
    url = f"/v1/replay?token={app['token']}"
    hdr = {"origin": "https://shop.example.com", "content-type": "text/plain"}
    body = {"session": "s9", "ua": "Mozilla/5.0 Test", "events": [
        {"t": 0, "k": "snap", "html": "<!doctype html><html><head></head><body><h1>Cart</h1><script>alert(1)</script></body></html>", "w": 1200, "h": 700, "dh": 1500, "url": "https://shop.example.com/cart"},
        {"t": 400, "k": "move", "x": 10, "y": 20}, {"t": 900, "k": "click", "x": 30, "y": 40}, {"t": 1500, "k": "error", "message": "boom"}, {"t": 5, "k": "bogus"}]}
    assert c.post(url, content=_j.dumps(body), headers={**hdr, "origin": "https://evil.example"}).status_code == 403
    assert c.post(url, content=_j.dumps({"events": []}), headers=hdr).status_code == 400
    assert c.post(url, content=_j.dumps(body), headers=hdr).status_code == 204
    lst = srv.v.get(f"{base}/frontend", params={"tab": "replays"}).text
    assert "s9" in lst and "https://shop.example.com/cart" in lst and "Showing 1 replay" in lst
    assert "s9" not in srv.v.get(f"{base}/frontend", params={"tab": "replays", "q": "nomatch"}).text
    page = srv.v.get(f"{base}/frontend/replays/s9")
    assert page.status_code == 200 and "rp-frame" in page.text and 'sandbox' in page.text
    ev = srv.v.get(f"{base}/frontend/replays/s9/events.json").json()["events"]
    assert [e["k"] for e in ev] == ["snap", "move", "click", "error"] and "html" not in ev[0]
    fr = srv.v.get(f"{base}/frontend/replays/s9/frame/0")
    csp = fr.headers["content-security-policy"]
    assert fr.status_code == 200 and "<h1>Cart</h1>" in fr.text and csp.startswith("frame-ancestors 'self'; sandbox;") and "script-src 'none'" in csp
    assert srv.v.get(f"{base}/frontend/replays/s9/frame/5").status_code == 404 and srv.v.get(f"{base}/frontend/replays/nope").status_code == 404
    assert "Session replays" in lst  # sidebar item
    # rrweb-style recording: a node tree, then changes; the shell page is same-origin but script-less
    tree = {"i": 1, "n": "html", "a": {}, "k": [{"i": 2, "n": "head", "a": {}, "k": []}, {"i": 3, "n": "body", "a": {}, "k": [{"i": 4, "n": "span", "a": {"id": "cart"}, "k": [{"i": 5, "x": "Cart: 0"}]}]}]}
    inc = {"session": "s10", "events": [{"t": 0, "k": "full", "tree": tree, "w": 1000, "h": 700, "dh": 900, "url": "https://shop.example.com/"},
                                         {"t": 300, "k": "m", "kids": [[4, [{"i": 6, "x": "Cart: 1"}]]], "at": [[3, "class", "busy"]], "dh": 900},
                                         {"t": 400, "k": "in", "i": 9, "v": "\u2022\u2022\u2022", "c": False}, {"t": 500, "k": "m", "kids": "not a list"}]}
    assert c.post(url, content=_j.dumps(inc), headers=hdr).status_code == 204
    ev = srv.v.get(f"{base}/frontend/replays/s10/events.json").json()["events"]
    assert [e["k"] for e in ev] == ["full", "m", "in", "m"] and "tree" not in ev[0] and ev[1]["kids"][0][1][0]["x"] == "Cart: 1" and "kids" not in ev[3]
    assert srv.v.get(f"{base}/frontend/replays/s10/full/0").json()["tree"]["k"][1]["k"][0]["a"]["id"] == "cart"
    sh = srv.v.get(f"{base}/frontend/replays/s10/shell")
    assert "sandbox allow-same-origin;" in sh.headers["content-security-policy"] and "script-src 'none'" in sh.headers["content-security-policy"]
    assert "Showing 2 replays" in srv.v.get(f"{base}/frontend", params={"tab": "replays"}).text


def test_fleet_policies_templates_publish_config_url_and_flows(srv):
    """Fleet Policies like Logfire: a Host template becomes a Collector pipeline; publishing serves its YAML at a tokenized URL
    on the OTLP port (each fetch counts as a managed Collector); Flows draws published policies; bad components are refused."""
    from traceviewer import fleet_policies as fp
    base = "/o/acme/p/app"
    assert "No policies yet" in srv.v.get(f"{base}/fleet", params={"tab": "policies"}).text
    assert "See where your telemetry flows" in srv.v.get(f"{base}/fleet", params={"tab": "flows"}).text
    assert srv.m.get(f"{base}/fleet/policies/new").status_code == 403  # admins manage policies
    ed = srv.a.get(f"{base}/fleet/policies/new", params={"kind": "host"}).text
    assert "Create a Collector policy" in ed and "hostmetrics" in ed and "2. Add receivers" in ed and "Kubernetes attributes" in ed
    fields = {"name": "web hosts", "kind": "host", "receivers.otlp.on": "1", "receivers.otlp.sig.traces": "1", "receivers.otlp.sig.logs": "1",
              "receivers.otlp.cfg": fp.BY_TYPE["receivers"]["otlp"]["config"], "receivers.hostmetrics.on": "1", "receivers.hostmetrics.sig.metrics": "1",
              "processors.batch.on": "1", "processors.batch.sig.traces": "1", "processors.batch.sig.metrics": "1", "processors.batch.sig.logs": "1",
              "exporters.otlphttp.on": "1", "exporters.otlphttp.sig.traces": "1", "exporters.otlphttp.sig.metrics": "1", "exporters.otlphttp.sig.logs": "1"}
    assert form(srv, srv.a, f"{base}/fleet/policies", **{**fields, "receivers.otlp.cfg": "\tbad: tab"}).status_code == 422
    assert form(srv, srv.a, f"{base}/fleet/policies", **{k: v for k, v in fields.items() if not k.startswith("exporters")}).status_code == 422
    r = form(srv, srv.a, f"{base}/fleet/policies", **fields)
    assert r.status_code == 303
    pid = int(r.headers["location"].split("/fleet/policies/")[1].split("?")[0])
    page = srv.v.get(f"{base}/fleet/policies/{pid}").text
    assert "Draft" in page and "resource/openlogfire" in page and "receivers: [otlp, hostmetrics]" not in page and "receivers: [hostmetrics]" in page
    p = fp.get(srv.store, srv.pid, pid)
    c = srv.client()
    assert c.get(f"/v1/fleet/config/{p['token']}").status_code == 404  # not published yet
    assert form(srv, srv.a, f"{base}/fleet/policies/{pid}/publish").status_code == 303
    y = c.get(f"/v1/fleet/config/{p['token']}", headers={"user-agent": "otelcol-contrib/0.120.0"})
    assert y.status_code == 200 and y.headers["content-type"].startswith("application/yaml")
    assert "openlogfire.policy" in y.text and 'value: "web hosts"' in y.text and "processors: [resource/openlogfire, batch]" in y.text and "${env:OPENLOGFIRE_TOKEN}" in y.text
    assert c.get("/v1/fleet/config/olf_fleet_wrong").status_code == 404
    pol = srv.v.get(f"{base}/fleet", params={"tab": "policies"}).text
    assert "web hosts" in pol and "Published" in pol and "<b>1</b>" in pol
    assert "web hosts" in srv.v.get(f"{base}/fleet", params={"tab": "flows"}).text and "Destinations" in srv.v.get(f"{base}/fleet", params={"tab": "flows"}).text
    assert f"/v1/fleet/config/{p['token']}" in srv.v.get(f"{base}/fleet/policies/{pid}").text
    assert form(srv, srv.a, f"{base}/fleet/policies/{pid}", **{**fields, "processors.memory_limiter.on": "1", "processors.memory_limiter.sig.traces": "1"}).status_code == 303
    assert "processors: [memory_limiter, resource/openlogfire, batch]" in c.get(f"/v1/fleet/config/{p['token']}").text
    assert form(srv, srv.a, f"{base}/fleet/policies/{pid}/delete").status_code == 303 and c.get(f"/v1/fleet/config/{p['token']}").status_code == 404


def test_fleet_policy_import_from_collector_yaml(srv):
    """Import: a pasted Collector config becomes a draft policy with each component's settings and the signals its pipelines
    use; a component outside the catalog is refused with the reason, keeping the pasted text."""
    from traceviewer import fleet_policies as fp
    base = "/o/acme/p/app"
    y = ("receivers:\n  otlp:\n    protocols:\n      http: {}\n  hostmetrics:\n    scrapers:\n      cpu: {}\nprocessors:\n  batch: {}\n"
         "exporters:\n  otlphttp:\n    endpoint: http://x:4318\nservice:\n  pipelines:\n    traces:\n      receivers: [otlp]\n      exporters: [otlphttp]\n"
         "    metrics:\n      receivers:\n        - hostmetrics\n      processors: [batch]\n      exporters: [otlphttp]\n")
    assert "Import an existing Collector config" in srv.a.get(f"{base}/fleet/policies/new").text
    assert form(srv, srv.m, f"{base}/fleet/policies/import", name="x", yaml=y).status_code == 403
    r = form(srv, srv.a, f"{base}/fleet/policies/import", name="imported", yaml=y)
    assert r.status_code == 303 and r.headers["location"].endswith("/edit") or "/edit?" in r.headers["location"]
    p = fp.list_all(srv.store, srv.pid)[0]
    comp = {x["type"]: x for sec in fp.CATALOG for x in p["components"][sec]}
    assert comp["otlp"]["signals"] == ["traces"] and comp["hostmetrics"]["signals"] == ["metrics"] and comp["batch"]["signals"] == ["metrics"]
    assert "endpoint: http://x:4318" in comp["otlphttp"]["config"] and "http: {}" in comp["otlp"]["config"]
    bad = form(srv, srv.a, f"{base}/fleet/policies/import", name="bad", yaml="receivers:\n  madeup: {}\nexporters:\n  otlphttp: {}\n")
    assert bad.status_code == 422 and "not in the catalog" in bad.text and "madeup" in bad.text


def test_fleet_settings_remove_after_and_keys(srv):
    """Fleet Settings like Logfire: the disconnected-host limit (default 90 days) narrows the inventory; Fleet keys lists policy
    config links (connection keys) and write tokens, filtered by type, status and client."""
    from traceviewer import fleet, fleet_policies as fp
    base = "/o/acme/p/app"
    page = srv.v.get(f"{base}/fleet", params={"tab": "settings"}).text
    assert "Default (90 days)" in page and "Fleet keys" in page and "Write token" in page and fleet.remove_after(srv.store, srv.pid) == "90d"
    assert form(srv, srv.m, f"{base}/fleet/settings", remove_after="1h").status_code == 403
    assert form(srv, srv.a, f"{base}/fleet/settings", remove_after="2y").status_code == 400
    assert form(srv, srv.a, f"{base}/fleet/settings", remove_after="6h").status_code == 303 and fleet.remove_after(srv.store, srv.pid) == "6h"
    fp.create(srv.store, srv.pid, "pods", "kubernetes")
    with srv.store.catalog() as c:
        c.execute("INSERT INTO tokens (project_id, kind, name, token_prefix, token_hash, created_at) VALUES (?, 'write', 'ci', 'olf_w_ab', 'h-ci', 1)", (srv.pid,))
    ks = fleet.keys(srv.store, srv.pid)
    assert any(k["type"] == "Write token" and k["client"] == "Application" for k in ks)
    assert any(k["name"] == "Policy: pods" and k["client"] == "Kubernetes" and not k["active"] for k in ks)  # a draft is not live yet
    only = srv.v.get(f"{base}/fleet", params={"tab": "settings", "ktype": "Connection key", "kstatus": "all"}).text
    assert "Write token</td>" not in only


def test_live_agent_command_writes_a_checked_condition(srv, monkeypatch):
    """The Live view's agent command: a Gateway model turns plain English into a records condition, which is test-run before it
    is returned (a broken one is a 422 with the reason, not an empty Live view). The page has the command box, timeline arrows,
    filter history and Scroll to newest."""
    from traceviewer import sqlai
    from traceviewer.gateway import Gateway
    url = "/o/acme/p/app/api/live/command"
    assert srv.m.post(url, json={"command": "only failures"}).status_code == 409  # no model yet
    monkeypatch.setattr(Gateway, "model_names", lambda self, pid: ["m1"])
    monkeypatch.setattr(sqlai, "_complete", lambda *a, **k: "```sql\nWHERE is_exception = 1;\n```")
    ok = srv.m.post(url, json={"command": "only failures"})
    assert ok.status_code == 200 and ok.json() == {"sql": "is_exception = 1", "model": "m1"}
    monkeypatch.setattr(sqlai, "_complete", lambda *a, **k: "no_such_column = 3")
    bad = srv.m.post(url, json={"command": "x"})
    assert bad.status_code == 422 and "does not run" in bad.json()["detail"]
    monkeypatch.setattr(sqlai, "_complete", lambda *a, **k: "1=1; DELETE FROM records")
    assert srv.m.post(url, json={"command": "x"}).status_code == 422
    assert srv.v.post(url, json={"command": "x"}).status_code == 403  # viewers cannot spend tokens
    page = srv.m.get("/o/acme/p/app/").text
    for part in ('id="fp-ai"', 'Write a filter', 'data-tab="saved"', "Shift timeline back", "Shift timeline forward", "View history", "Scroll to newest"):
        assert part in page


def test_environment_picker_filters_every_page(srv):
    """The sidebar Environment picker (cookie olf_env) is on every page and filters the span-based views; pages that read
    hourly rollups switch to the spans so the filter applies; token (API/MCP) calls ignore it."""
    import json as _j
    import time as _t
    from traceviewer.models import Span
    now = _t.time_ns()

    def sp(n, service, env):
        res = {"service.name": service, "deployment.environment.name": env}
        return Span(trace_id=n.to_bytes(16, "big"), span_id=n.to_bytes(8, "big"), name="GET /", kind=2, start_ns=now - n * 10**9, end_ns=now - n * 10**9 + 10**6,
                    status=0, service_name=service, attributes="{}", resource=_j.dumps(res), received_at=1, error=False)
    srv.store.upsert_spans(srv.pid, [sp(1, "api-prod", "production"), sp(2, "api-staging", "staging")])
    base = "/o/acme/p/app"
    page = srv.v.get(f"{base}/services", params={"window": "7d"}).text
    assert 'id="f-env"' in page and ">production<" in page and ">staging<" in page and "api-prod" in page and "api-staging" in page
    srv.v.cookies.set("olf_env", "production")
    prod = srv.v.get(f"{base}/services", params={"window": "7d"}).text
    assert "api-prod" in prod and "api-staging" not in prod and '<option selected>production</option>' in prod
    assert 'id="f-env"' in srv.v.get(f"{base}/integrations").text
    srv.v.cookies.delete("olf_env")
    assert "api-staging" in srv.v.get(f"{base}/services", params={"window": "7d"}).text
    # logs and metrics follow the picker too (their resource attributes are kept as resource.* keys)
    from traceviewer import logs as logs_mod, metrics as metrics_mod, sqlquery
    with srv.store.catalog() as c:
        for env, body in (("production", "prod-line"), ("staging", "staging-line")):
            c.execute("INSERT INTO log_records (project_id, ts_ns, level, source, service, body, attrs) VALUES (?, ?, 'info', 'otlp', 'api', ?, ?)",
                      (srv.pid, now, body, _j.dumps({"resource.deployment.environment.name": env})))
            c.execute("INSERT INTO metric_points (project_id, name, unit, service, ts_ns, value, count, attrs) VALUES (?, ?, '', 'api', ?, 1, 1, ?)",
                      (srv.pid, f"req.{env}", now, _j.dumps({"resource.deployment.environment.name": env})))
    tok = sqlquery.ENV.set("production")
    try:
        bodies = [r["body"] for r in logs_mod.query(srv.store, srv.pid, "all", "", "", now - 10**9)]
        names = {r["name"] for r in metrics_mod.summary(srv.store, srv.pid, now - 10**9)}
    finally:
        sqlquery.ENV.reset(tok)
    assert "prod-line" in bodies and "staging-line" not in bodies and names == {"req.production"}
    assert "req.staging" in {r["name"] for r in metrics_mod.summary(srv.store, srv.pid, now - 10**9)}


def test_logs_are_queryable_in_sql_and_logs_page_links_there(srv):
    """Logfire's Logs page has "Open in SQL Workbench": log records are a ``logs`` table in the SQL sandbox."""
    import time as _t
    from traceviewer import sqlquery
    now = _t.time_ns()
    with srv.store.catalog() as c:
        c.execute("INSERT INTO log_records (project_id, ts_ns, level, source, service, body, attrs) VALUES (?, ?, 'error', 'otlp', 'api', 'disk full', '{}')", (srv.pid, now))
    r = sqlquery.run(srv.store, srv.pid, "SELECT level, service_name, body FROM logs ORDER BY ts_ns DESC", "1h", 10, internal=True)
    assert r["rows"] == [["error", "api", "disk full"]] and "logs" in (sqlquery.__doc__ or "")
    page = srv.v.get("/o/acme/p/app/logs").text
    assert "Open in SQL Workbench" in page and "Open in Live view" in page and "FROM%20logs" in page


def test_search_or_jump_to_finds_project_things(srv):
    """Ctrl+K searches the project, not only page names: services, agents, trace ids, dashboards, settings and setup guides."""
    import json as _j
    import time as _t
    from traceviewer import dashboards
    from traceviewer.models import Span
    now = _t.time_ns()
    srv.store.upsert_spans(srv.pid, [Span(trace_id=bytes.fromhex("ab" * 16), span_id=(1).to_bytes(8, "big"), name="invoke_agent travel", kind=1, start_ns=now, end_ns=now + 10**6,
                                          status=0, service_name="checkout-api", attributes=_j.dumps({"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "travel"}),
                                          resource="{}", received_at=1, error=False, semantic_kind="agent")])
    dashboards.create(srv.store, srv.pid, "Checkout health", [])
    base = "/o/acme/p/app"
    get = lambda q: {(i["group"], i["label"]) for i in srv.v.get(f"{base}/api/search", params={"q": q}).json()["items"]}
    assert ("Services", "checkout-api") in get("checkout") and ("Dashboards", "Checkout health") in get("checkout")
    assert ("Agents", "travel") in get("trav")
    assert ("Traces", "ab" * 16) in get("abababab")
    assert ("Project settings", "Custom panels") in get("panel") and any(g == "Setup guides" for g, _ in get("python"))
    assert srv.v.get(f"{base}/api/search", params={"q": "x"}).json()["items"] == []
    assert 'id="cmdk-prev"' in srv.v.get(f"{base}/").text


def test_integrations_show_brand_logos(srv):
    page = srv.v.get("/o/acme/p/app/integrations").text
    assert '<img src="/static/logos/redis.svg"' in page and '<img src="/static/logos/postgresql.svg"' in page
    assert 'class="intico" style="--h:' in page  # no logo shipped (e.g. Memcached): the initial badge
    r = srv.client().get("/static/logos/redis.svg")
    assert r.status_code == 200 and "svg" in r.headers["content-type"] and "<script" not in r.text


def test_redis_setup_turns_on_maxmemory_for_the_memory_alert():
    """Found with a real Redis + OpenTelemetry Collector: redis.maxmemory is off by default in the receiver, so the memory alert
    could never fire unless the setup config switches it on."""
    from traceviewer.integrations_catalog import BY_KEY, alert_rules, collector_config
    cfg = collector_config(BY_KEY["redis"], "http://127.0.0.1:4318")
    assert "redis.maxmemory:" in cfg and "enabled: true" in cfg
    assert any("redis.maxmemory" in r["sql"] for r in alert_rules(BY_KEY["redis"]))


def test_logfire_range_links_work(tmp_path):
    """Logfire links use ?last=30d; ours open the same range."""
    from fastapi.testclient import TestClient
    from traceviewer.app import create_app
    from traceviewer.config import Config
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    r = c.get("/o/local/p/default/services?last=30d&q=x", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"].endswith("services?q=x&window=30d")
    assert 'value="30d" selected' in c.get(r.headers["location"]).text


def test_live_timeline_counts_every_record_in_fixed_buckets(srv):
    """Live's timeline counts records on the server (not just the traces on screen), on buckets aligned to w so it can slide."""
    import time as _t
    from traceviewer.models import Span
    now_ms = _t.time_ns() // 10**6
    w = 60_000
    t0 = (now_ms // w - 2) * w + 1000  # inside a bucket two minutes ago
    spans = [Span(trace_id=bytes([i + 1]) * 16, span_id=(i + 1).to_bytes(8, "big"), name="op", kind=1, start_ns=(t0 + i) * 10**6, end_ns=(t0 + i + 1) * 10**6,
                  status=2 if i == 0 else 0, service_name="api", attributes="{}", resource="{}", received_at=1, error=i == 0) for i in range(3)]
    srv.store.upsert_spans(srv.pid, spans)
    r = srv.v.get("/o/acme/p/app/api/timeline", params={"lo": now_ms - 600_000, "hi": now_ms, "w": w}).json()
    assert r["w"] == w and [t0 // w, 3] == r["b"][0][:2]
    assert srv.v.get("/o/acme/p/app/api/timeline", params={"lo": now_ms - 600_000, "hi": now_ms, "w": w, "sql": "service_name = 'nope'"}).json()["b"] == []
    assert srv.v.get("/o/acme/p/app/api/timeline", params={"lo": 0, "hi": now_ms, "w": 1000}).status_code == 400  # too many buckets


def test_metrics_explorer_charts_groups_and_filters(srv):
    """Pick a metric: it is charted with the chosen aggregate, one line per value of the group attribute, after filters."""
    import json as _j
    import time as _t
    from traceviewer import metrics
    now = _t.time_ns()
    pts = [("http.server.duration", "ms", "api", now - i * 10**9, float(v), 1, _j.dumps({"http.route": {"stringValue": route}}))
           for i, (route, v) in enumerate([("/a", 10), ("/a", 30), ("/b", 100), ("/b", 300), ("/b", 500)])]
    metrics.store_points(srv.db, srv.pid, pts)
    e = metrics.explore(srv.store, srv.pid, "http.server.duration", now - 3600 * 10**9, now + 10**9, "max", "http.route", buckets=1)
    assert {k: [v for _, v in s] for k, s in e["series"].items()} == {"/b": [500.0], "/a": [30.0]}
    assert "http.route" in e["attr_keys"] and "service.name" in e["attr_keys"] and e["unit"] == "ms"
    e = metrics.explore(srv.store, srv.pid, "http.server.duration", now - 3600 * 10**9, now + 10**9, "avg", "", [("http.route", "/a")], buckets=1)
    assert [v for _, v in e["series"]["http.server.duration"]] == [20.0]
    page = srv.v.get("/o/acme/p/app/metrics", params={"metric": "http.server.duration", "group": "http.route", "agg": "sum", "f": "http.route=/b"}).text
    assert 'class="tcard mexp"' in page and "http.route = /b" in page and "<svg" in page
    assert 'metric=http.server.duration"' in srv.v.get("/o/acme/p/app/metrics").text  # cards open the metric
    page = srv.v.get("/o/acme/p/app/metrics", params={"metric": "http.server.duration"}).text  # Logfire's breakdowns
    assert "Overall" in page and 'data-key="http.route"' in page and "2 values" in page and "Not available for breakdown" in page and 'data-key="service.name"' not in page


def test_logfire_sdk_reads_managed_variables(srv):
    """logfire.var(...) polls GET /v1/variables/ with an API key: the live version is the production label, a rollout adds a
    candidate label with its share; ETag/304 like Logfire; no key or a bad one gets 401 in server mode."""
    from traceviewer import variables
    variables.create(srv.store, srv.pid, "greeting", "string", "Hello")
    variables.add_version(srv.store, srv.pid, "greeting", "Hi")
    variables.set_rollout(srv.store, srv.pid, "greeting", 2, 25)
    _, read = srv.acc.create_token(srv.pid, "read")
    c = srv.client()
    assert c.get("/v1/variables/").status_code == 401 and c.get("/v1/variables/", headers={"Authorization": "bearer olf_r_nope"}).status_code == 401
    r = c.get("/v1/variables/", headers={"Authorization": f"bearer {read}"})
    g = r.json()["variables"]["greeting"]
    assert g["labels"] == {"production": {"version": 1, "serialized_value": '"Hello"'}, "candidate": {"version": 2, "serialized_value": '"Hi"'}}
    assert g["rollout"] == {"labels": {"production": 0.75, "candidate": 0.25}} and g["overrides"] == [] and g["latest_version"]["version"] == 2
    assert c.get("/v1/variables/", headers={"Authorization": f"bearer {read}", "If-None-Match": r.headers["etag"]}).status_code == 304
    variables.set_rollout(srv.store, srv.pid, "greeting", 2, 0)
    assert c.get("/v1/variables/", headers={"Authorization": f"bearer {read}"}).json()["variables"]["greeting"]["rollout"] == {"labels": {"production": 1.0}}


def test_tab_icons_are_served_without_login(srv):
    c = srv.client()  # signed out, server mode
    r = c.get("/favicon.ico")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and r.content[:8] == b"\x89PNG\r\n\x1a\n"
    for path in ("/static/favicon.svg", "/static/favicon-32.png", "/static/favicon-180.png"):
        assert c.get(path).status_code == 200
    page = srv.a.get("/o/acme/p/app/").text
    assert 'rel="icon" type="image/svg+xml"' in page and 'sizes="32x32"' in page and 'rel="apple-touch-icon"' in page


def test_opamp_registers_collectors_and_pushes_their_policy(srv):
    """A Collector under the OpAMP Supervisor reports itself; its assigned Fleet policy is pushed until it reports it applied,
    pushed again when the policy changes, and not resent after it failed. Needs a write token in server mode."""
    from traceviewer import fleet_policies as fp, opamp
    A, S = opamp._classes()
    _, write = srv.acc.create_token(srv.pid, "write")
    c = srv.client()
    H = {"Authorization": f"Bearer {write}", "Content-Type": "application/x-protobuf"}

    def send(**kw):
        m = A(instance_uid=b"\x01" * 16, **kw)
        r = c.post("/v1/opamp", content=m.SerializeToString(), headers=H)
        assert r.status_code == 200, r.text
        return S.FromString(r.content)

    assert c.post("/v1/opamp", content=b"", headers={"Content-Type": "application/x-protobuf"}).status_code == 401
    desc = A().agent_description
    kv = desc.identifying_attributes.add(); kv.key = "service.name"; kv.value.string_value = "otelcol-contrib"
    first = A(instance_uid=b"\x01" * 16, capabilities=0x7)
    first.agent_description.CopyFrom(desc)
    first.health.healthy = True
    r = S.FromString(c.post("/v1/opamp", content=first.SerializeToString(), headers=H).content)
    assert r.capabilities & opamp.OFFERS_REMOTE_CONFIG and not r.HasField("remote_config")  # nothing assigned yet
    agent = opamp.agents(srv.store, srv.pid)[0]
    assert agent["name"] == "otelcol-contrib" and agent["healthy"] == 1 and agent["online"]

    pol = fp.create(srv.store, srv.pid, "hosts", "host", components=fp.template_components("host"))
    assert opamp.assign(srv.store, srv.pid, agent["id"], pol["id"])
    r = send()
    body = r.remote_config.config.config_map[""].body.decode()
    assert "openlogfire Fleet policy: hosts" in body and r.remote_config.config_hash == opamp.config_hash(body)
    m = A(instance_uid=b"\x01" * 16)
    m.remote_config_status.last_remote_config_hash = r.remote_config.config_hash
    m.remote_config_status.status = 1  # APPLIED
    assert not S.FromString(c.post("/v1/opamp", content=m.SerializeToString(), headers=H).content).HasField("remote_config")
    assert opamp.agents(srv.store, srv.pid)[0]["in_sync"]
    assert not send().HasField("remote_config")  # still in sync: nothing to send

    comp = fp.template_components("host")
    comp["receivers"] = [x for x in comp["receivers"] if x["type"] != "filelog"]
    fp.update(srv.store, srv.pid, pol["id"], comp)
    r2 = send()
    assert r2.HasField("remote_config") and r2.remote_config.config_hash != r.remote_config.config_hash
    m.remote_config_status.last_remote_config_hash = r2.remote_config.config_hash
    m.remote_config_status.status = 3  # FAILED
    m.remote_config_status.error_message = "bad receiver"
    assert not S.FromString(c.post("/v1/opamp", content=m.SerializeToString(), headers=H).content).HasField("remote_config")
    assert not send().HasField("remote_config")  # a failed config is not resent every poll
    a = opamp.agents(srv.store, srv.pid)[0]
    assert a["status"] == "failed" and a["remote_error"] == "bad receiver"
    page = srv.a.get("/o/acme/p/app/fleet", params={"tab": "collectors"}).text
    assert "Managed with OpAMP" in page and "otelcol-contrib" in page and "bad receiver" in page
    assert form(srv, srv.v, f"/o/acme/p/app/fleet/opamp/{a['id']}/policy", policy="").status_code == 403
    assert form(srv, srv.a, f"/o/acme/p/app/fleet/opamp/{a['id']}/policy", policy="").status_code == 303
    assert opamp.agents(srv.store, srv.pid)[0]["policy_id"] is None


def test_live_badges_and_diamonds_follow_logfire_levels(srv):
    """Row diamonds take the span's level (logfire.level_num, else error/4xx/info); a parent's badge takes the highest level below it."""
    from traceviewer.models import Span
    def sp(t, n, level=None, parent=None, **kw):
        attrs = '{"logfire.level_num": %d}' % level if level is not None else kw.pop("attributes", "{}")
        return Span(trace_id=t.to_bytes(16, "big"), span_id=n.to_bytes(8, "big"), parent_span_id=parent.to_bytes(8, "big") if parent else None,
                    name=f"s{t}-{n}", kind=1, start_ns=10**9 + n, end_ns=2 * 10**9 + n, status=0, service_name="svc", attributes=attrs, resource="{}", received_at=1, **kw)
    srv.store.upsert_spans(srv.pid, [sp(1, 1), sp(1, 2, 5, 1), sp(2, 1), sp(2, 2, 10, 1), sp(3, 1), sp(3, 2, 21, 1), sp(4, 1),
                                     sp(4, 2, None, 1, attributes='{"http.status_code": 404}')])
    page = srv.v.get("/o/acme/p/app/", params={"all": 1}).text
    def box(name):  # the badge on the row of the trace's root span
        row = page.split(f">{name}<")[0].rsplit('class="row', 1)[1]
        return row.split('class="box')[1].split('"')[0].strip()
    assert box("s1-1") == "" and box("s2-1") == "notice" and box("s3-1") == "err fatal" and box("s4-1") == "warn"
    assert 'class="k k-other debug"' in page and 'class="k k-other notice"' in page


def test_times_are_shown_in_the_viewers_time_zone(srv):
    """As Logfire: the browser's zone (cookie olf_tz from theme.js), UTC by default or when picked; storage stays UTC."""
    import calendar
    from traceviewer.models import Span
    ns = calendar.timegm((2026, 12, 12, 23, 30, 0)) * 10**9  # 23:30 UTC = 05:00 the next day in India
    srv.store.upsert_spans(srv.pid, [Span(trace_id=b"\x07" * 16, span_id=b"\x07" * 8, name="tz-span", start_ns=ns, end_ns=ns + 10**9, service_name="svc",
                                          attributes="{}", resource="{}", received_at=1)])
    base = "/o/acme/p/app"
    utc = srv.v.get(f"{base}/", params={"all": 1, "window": "all"}).text
    srv.v.cookies.set("olf_tz", "Asia/Kolkata")
    ist = srv.v.get(f"{base}/", params={"all": 1, "window": "all"}).text
    assert "23:30:00" in utc and "December 12th, 2026" in utc
    assert "05:00:00" in ist and "December 13th, 2026" in ist and "23:30:00" not in ist
    srv.v.cookies.set("olf_tz", "Not/AZone")  # anything unknown falls back to UTC
    assert "23:30:00" in srv.v.get(f"{base}/", params={"all": 1, "window": "all"}).text
    srv.v.cookies.delete("olf_tz")


def test_legacy_zone_names_browsers_send_still_work():
    from traceviewer import timefmt
    assert timefmt.valid("Asia/Calcutta") == "Asia/Calcutta" and timefmt.strf(0, "%H:%M") == "00:00"
    tok = timefmt.TZ.set("Asia/Calcutta")
    try:
        assert timefmt.strf(0, "%H:%M") == "05:30"  # what Chrome reports in India
    finally:
        timefmt.TZ.reset(tok)
    assert timefmt.valid("../../etc/passwd") == "UTC" and timefmt.valid("") == "UTC"


def test_playground_says_why_it_cannot_send(srv):
    page = srv.a.get("/o/acme/p/app/playground").text  # no Gateway model yet
    assert 'class="pgnote"' in page and "add one on the Gateway page" in page and 'id="send" type="button" disabled' in page
    assert "Viewers can read the Playground" in srv.v.get("/o/acme/p/app/playground").text
    js = srv.client().get("/static/playground.js").text
    assert 'if ($("send").disabled) return;' in js  # Ctrl+Enter cannot get around the disabled button


def test_ingest_queue_is_bounded_by_spans_too(tmp_path, monkeypatch):
    """A burst cannot park more than INGEST_MAX_QUEUED_SPANS spans in memory: the sender gets queue.Full (HTTP 429)."""
    import queue as _q
    from traceviewer import ingest
    from traceviewer.models import Span
    monkeypatch.setattr(ingest, "MAX_QUEUED_SPANS", 10)
    lane = ingest._Lane(1000)  # no writer thread: nothing drains
    mk = lambda n: [Span(trace_id=b"\x01" * 16, span_id=i.to_bytes(8, "big"), name="s", start_ns=1, end_ns=2) for i in range(n)]
    lane.put(mk(6))
    with pytest.raises(_q.Full):
        lane.put(mk(6))
    lane.put(mk(4))
    assert lane.spans == 10
    big = ingest._Lane(1000)
    big.put(mk(50))  # one oversized batch on an empty queue is still accepted (it is a single request)
    assert big.spans == 50


def test_logfire_sdk_gets_live_variable_updates(srv, monkeypatch):
    """/v1/variable-updates/ streams an "updated" event as soon as a variable changes (the SDK then refetches at once)."""
    import threading
    from traceviewer import app as app_mod, variables
    monkeypatch.setattr(app_mod, "SSE_CHECK_S", 0.05)
    monkeypatch.setattr(app_mod, "SSE_MAX_S", 1.0)  # the stream ends by itself (some test clients never report the disconnect)
    variables.create(srv.store, srv.pid, "flag", "boolean", False)
    _, read = srv.acc.create_token(srv.pid, "read")
    c = srv.client()
    assert c.get("/v1/variable-updates/").status_code == 401
    threading.Timer(0.3, lambda: variables.add_version(srv.store, srv.pid, "flag", True)).start()  # changes while the stream is open
    r = c.get("/v1/variable-updates/", headers={"Authorization": f"bearer {read}"})  # read to the end (the stream stops after SSE_MAX_S)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    assert r.text.startswith(": connected") and 'data: {"event": "updated"}' in r.text


def test_variable_override_rules(srv):
    """Override rules serve a version to callers whose attributes match (first match wins), over the HTTP API, on the
    page and in the Logfire SDK's VariablesConfig (as RolloutOverride with a label for that version)."""
    from traceviewer import variables
    variables.create(srv.store, srv.pid, "limit", "number", 10)
    variables.add_version(srv.store, srv.pid, "limit", 100)
    variables.add_version(srv.store, srv.pid, "limit", 1000)
    rules = [{"conditions": [{"attribute": "plan", "op": "equals", "value": "enterprise"}], "version": 3},
             {"conditions": [{"attribute": "country", "op": "in", "value": "IN, US"}, {"attribute": "beta", "op": "present"}], "version": 2}]
    assert variables.set_overrides(srv.store, srv.pid, "limit", rules)
    res = lambda **a: variables.resolve(srv.store, srv.pid, "limit", "u1", a)["value"]
    assert res(plan="enterprise") == 1000 and res(country="IN", beta="1") == 100 and res(country="IN") == 10 and res() == 10
    for bad in ([{"conditions": [], "version": 2}], [{"conditions": [{"attribute": "a", "op": "nope", "value": 1}], "version": 2}],
                [{"conditions": [{"attribute": "a", "op": "equals", "value": 1}], "version": 9}],
                [{"conditions": [{"attribute": "a", "op": "matches", "value": "("}], "version": 2}]):
        with pytest.raises(variables.VariableError):
            variables.set_overrides(srv.store, srv.pid, "limit", bad)
    _, read = srv.acc.create_token(srv.pid, "read")
    c = srv.client()
    api = c.get("/o/acme/p/app/api/variables/limit", params={"key": "u1", "attr.plan": "enterprise"}, headers={"Authorization": f"Bearer {read}"}).json()
    assert api["value"] == 1000 and api["version"] == 3
    g = c.get("/v1/variables/", headers={"Authorization": f"bearer {read}"}).json()["variables"]["limit"]
    assert g["labels"]["v3"] == {"version": 3, "serialized_value": "1000"}
    assert g["overrides"][0] == {"conditions": [{"kind": "value-equals", "attribute": "plan", "value": "enterprise"}], "rollout": {"labels": {"v3": 1.0}}}
    assert g["overrides"][1]["conditions"] == [{"kind": "value-is-in", "attribute": "country", "values": ["IN", "US"]}, {"kind": "key-is-present", "attribute": "beta"}]
    page = srv.m.get("/o/acme/p/app/variables/limit").text
    assert "Overrides" in page and "<code>plan</code> equals <code>enterprise</code>" in page
    assert form(srv, srv.m, "/o/acme/p/app/variables/limit/overrides", action="remove", index="0").status_code == 303
    assert len(variables.get(srv.store, srv.pid, "limit")["overrides"] and __import__("json").loads(variables.get(srv.store, srv.pid, "limit")["overrides"])) == 1


def test_opamp_over_websocket_pushes_a_changed_policy(srv, monkeypatch):
    """The WebSocket transport: framed messages both ways; with the agent connected and quiet, an assigned policy is pushed."""
    from starlette.websockets import WebSocketDisconnect
    from traceviewer import app as app_mod, fleet_policies as fp, opamp
    monkeypatch.setattr(app_mod, "OPAMP_PUSH_S", 0.05)
    A, S = opamp._classes()
    _, write = srv.acc.create_token(srv.pid, "write")
    c = srv.client()
    with pytest.raises(WebSocketDisconnect):  # no token: refused
        with c.websocket_connect("/v1/opamp") as ws:
            ws.receive_bytes()
    with pytest.raises(WebSocketDisconnect):  # a web page from another site: refused even with a token
        with c.websocket_connect("/v1/opamp", headers={"Authorization": f"Bearer {write}", "Origin": "https://evil.example"}) as ws:
            ws.receive_bytes()
    with c.websocket_connect("/v1/opamp", headers={"Authorization": f"Bearer {write}"}) as ws:
        hello = A(instance_uid=b"\x05" * 16, capabilities=0x7)
        kv = hello.agent_description.identifying_attributes.add(); kv.key = "service.name"; kv.value.string_value = "ws-collector"
        ws.send_bytes(opamp.ws_frame(hello.SerializeToString()))
        first = S.FromString(opamp.ws_unframe(ws.receive_bytes()))
        assert first.instance_uid == b"\x05" * 16 and not first.HasField("remote_config")
        agent = next(a for a in opamp.agents(srv.store, srv.pid) if a["name"] == "ws-collector")
        pol = fp.create(srv.store, srv.pid, "ws-policy", "host", components=fp.template_components("host"))
        opamp.assign(srv.store, srv.pid, agent["id"], pol["id"])
        pushed = S.FromString(opamp.ws_unframe(ws.receive_bytes()))  # sent without the agent asking
        assert "openlogfire Fleet policy: ws-policy" in pushed.remote_config.config.config_map[""].body.decode()


def test_override_patterns_that_backtrack_are_refused(srv):
    from traceviewer import variables
    variables.create(srv.store, srv.pid, "p", "string", "a")
    for bad in ("(a+)+", "(\\w*)*x", "(ab+)*", "(a+){2,}"):
        with pytest.raises(variables.VariableError):
            variables.set_overrides(srv.store, srv.pid, "p", [{"conditions": [{"attribute": "e", "op": "matches", "value": bad}], "version": 1}])
    assert variables.set_overrides(srv.store, srv.pid, "p", [{"conditions": [{"attribute": "e", "op": "matches", "value": "[a-z]+@corp\\.com"}], "version": 1}])


def test_otlp_logs_show_in_live_as_log_records(srv):
    """As in Logfire: each log record is a record of kind 'log' (Live, traces, SQL); one logged inside a span is its child."""
    import time
    _, tok = srv.acc.create_token(srv.pid, "write")
    now = time.time_ns()
    tid, sid = "ab" * 16, "cd" * 8
    span = {"resourceSpans": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "shop"}}]}, "scopeSpans": [{"spans": [
        {"traceId": tid, "spanId": sid, "name": "POST /checkout", "kind": 2, "startTimeUnixNano": str(now - 10**9), "endTimeUnixNano": str(now)}]}]}]}
    logs = {"resourceLogs": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "shop"}}]}, "scopeLogs": [{"logRecords": [
        {"timeUnixNano": str(now - 5 * 10**8), "severityNumber": 13, "body": {"stringValue": "retrying charge"}, "traceId": tid, "spanId": sid},
        {"timeUnixNano": str(now), "severityText": "ERROR", "body": {"stringValue": "payment timed out"}}]}]}]}
    h = {"authorization": f"Bearer {tok}"}
    assert srv.client().post("/v1/traces", json=span, headers=h).status_code == 200
    assert srv.client().post("/v1/logs", json=logs, headers=h).status_code == 200
    srv.app.state.ingest.flush()
    trace = srv.store.get_trace(srv.pid, bytes.fromhex(tid))
    child = next(s for s in trace if s.name == "retrying charge")
    assert child.parent_span_id == bytes.fromhex(sid) and child.semantic_kind == "log" and child.start_ns == child.end_ns
    r = srv.a.get(f"/o/acme/p/app/traces/{tid}/spans/{child.span_id.hex()}/fragment").text
    assert "<i>kind</i> log" in r and "Log recorded" in r and "<i>level</i> Warning" in r and 'class="banner"' not in r
    from traceviewer import sqlquery
    rows = sqlquery.run(srv.store, srv.pid, "SELECT kind, is_exception FROM records WHERE span_name = 'payment timed out'", "1h", 10, internal=True)["rows"]
    assert [list(r) for r in rows] == [["log", 0]]  # the error-level log is not an exception, as in Logfire
    from traceviewer.agentrun import service_stats
    assert service_stats(srv.store.service_spans(srv.pid, "shop", agent_only=False), agent_only=False)["requests"] == 1  # logs are not requests


def test_errors_reach_people_as_pages_and_scripts_as_json(srv, monkeypatch):
    """A failing plain form (no model for Optimize) or link shows a page with the message, never raw JSON; fetch() and
    API clients keep the JSON error."""
    monkeypatch.delenv("OPENLOGFIRE_SQL_AI_MODEL", raising=False)
    page_hdr = {"accept": "text/html,application/xhtml+xml"}
    tok = csrf_of(srv.m.get("/account").text)
    r = srv.m.post("/o/acme/p/app/agents/support/optimize", data={"csrf": tok}, headers={**page_hdr, "referer": f"{srv.m.base_url}/o/acme/p/app/agents/support"})
    assert r.status_code == 409 and r.headers["content-type"].startswith("text/html")
    assert "Add a model on the Gateway page first" in r.text and 'href="/o/acme/p/app/gateway"' in r.text and '{"detail"' not in r.text
    assert f'href="{srv.m.base_url}/o/acme/p/app/agents/support"' in r.text  # Go back returns to the page the form was on
    r = srv.m.post("/o/acme/p/app/agents/support/optimize", data={"csrf": tok}, headers={"accept": "*/*"})  # fetch()'s default
    assert r.status_code == 409 and r.json()["detail"].startswith("add a model")
    r = srv.m.post("/o/acme/p/app/api/sql/ai", json={"question": "x"}, headers=page_hdr)  # API paths always answer JSON
    assert r.headers["content-type"].startswith("application/json")
    r = srv.m.get("/o/acme/p/app/no-such-page", headers=page_hdr)
    assert r.status_code == 404 and "Not found" in r.text and "<html" in r.text
    assert srv.m.get("/o/acme/p/app/no-such-page").headers["content-type"].startswith("application/json")
    r = srv.m.get("/o/acme/p/app/metrics", params={"window": "1h", "metric": "x" * 10}, headers={**page_hdr, "referer": "https://evil.example/"})
    assert r.status_code == 200  # a normal page is untouched
    bad = srv.m.get("/o/acme/p/app/traces/zz/spans/zz", headers={**page_hdr, "referer": "https://evil.example/x"})
    assert bad.status_code in (404, 422) and "evil.example" not in bad.text  # Go back never points at another site


def test_a_form_sent_after_the_session_expired_goes_to_sign_in(srv):
    anon = srv.client()
    r = anon.post("/o/acme/p/app/agents/support/optimize", data={"csrf": "x"},
                  headers={"accept": "text/html", "referer": f"{anon.base_url}/o/acme/p/app/agents/support"})
    assert r.status_code == 303 and r.headers["location"] == "/login?next=%2Fo%2Facme%2Fp%2Fapp%2Fagents%2Fsupport"
    assert anon.post("/o/acme/p/app/api/sql/ai", json={}).status_code == 401  # scripts still get 401 JSON
