"""Alerts and webhooks: rules from rollups, cooldown, signed delivery, retry/backoff, delivery log, SSRF, roles, tenant isolation.
Receivers are local fake HTTP servers; nothing talks to a real Slack or webhook service."""

import hashlib
import hmac
import http.server
import json
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from tenancy_helpers import Server, csrf_of
from traceviewer import alerts, tenancy
from traceviewer.models import Span
from traceviewer.scheduler import Scheduler
from traceviewer.store import Store

NOW = time.time()


@pytest.fixture(autouse=True)
def fast_scrypt(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)


def span(i, error=False, ms=20):
    t = int(NOW * 1e9) - 5_000_000_000
    return Span(trace_id=i.to_bytes(16, "big"), span_id=i.to_bytes(8, "big"), name="root", start_ns=t, end_ns=t + ms * 1_000_000,
                service_name="svc", error=error, cost=0.5, attributes="{}")


class Receiver(http.server.BaseHTTPRequestHandler):
    got: list = []
    codes: list = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["content-length"]))
        type(self).got.append(({k.lower(): v for k, v in self.headers.items()}, body))
        code = type(self).codes.pop(0) if type(self).codes else 200
        self.send_response(code)
        self.end_headers()

    def log_message(self, *a):
        pass


@pytest.fixture
def hook_url():
    Receiver.got, Receiver.codes = [], []
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_address[1]}/hook"
    s.shutdown()


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "t.db") as st:
        yield st


def rule(**kw):
    return {"name": "r", "metric": "error_rate", "threshold": 0.2, "window_s": 86400, "cooldown_s": 3600, **kw}


def test_metrics_from_rollups_and_threshold(store):
    store.upsert_spans(1, [span(1, error=True), span(2), span(3), span(4, ms=900)])
    v = lambda m: alerts.metric_value(store, 1, m, 3600, NOW)  # noqa: E731
    assert v("error_rate") == 0.25 and v("trace_count") == 4 and v("cost") == 2.0 and v("p95_latency_ms") == 1000.0
    assert alerts.metric_value(store, 2, "error_rate", 3600, NOW) is None  # other project: no data
    assert alerts.metric_value(store, 2, "trace_count", 3600, NOW) == 0.0


def test_rule_validation(store):
    for bad in ({"metric": "nope"}, {"threshold": "x"}, {"window_s": 60}, {"cooldown_s": -1}, {"op": "="}, {"name": ""}, {"threshold": float("inf")}):
        with pytest.raises(alerts.AlertError):
            alerts.create_rule(store, 1, rule(**bad))
    assert alerts.create_rule(store, 1, rule())["metric"] == "error_rate"


def test_fire_deliver_signed_and_cooldown(store, hook_url):
    store.upsert_spans(1, [span(1, error=True), span(2)])
    h = alerts.create_webhook(store, 1, "slack", hook_url)
    assert h["secret"].startswith("whsec_") and "secret" not in alerts.list_webhooks(store, 1)[0]
    alerts.create_rule(store, 1, rule())
    assert alerts.evaluate(store, NOW) == [1]
    assert alerts.evaluate(store, NOW + 60) == []  # cooldown
    assert alerts.process_deliveries(store, NOW) == 1
    headers, body = Receiver.got[0]
    payload = json.loads(body)
    assert payload["event"] == "alert.fired" and "error_rate = 0.5" in payload["text"] and payload["rule"]["name"] == "r"
    ts = headers["x-openlogfire-timestamp"]
    want = "sha256=" + hmac.new(h["secret"].encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    assert headers["x-openlogfire-signature"] == want
    assert alerts.deliveries(store, 1)[0]["status"] == "ok"
    assert alerts.evaluate(store, NOW + 3601) == [1]  # cooldown over, still above threshold


def test_below_threshold_and_no_data_do_not_fire(store):
    alerts.create_rule(store, 1, rule())
    assert alerts.evaluate(store, NOW) == []  # no data
    store.upsert_spans(1, [span(1), span(2)])
    assert alerts.evaluate(store, NOW) == []
    alerts.create_rule(store, 1, rule(name="quiet", metric="trace_count", op="<", threshold=1, window_s=3600))
    assert alerts.evaluate(store, NOW + 10 * 3600) == [2]  # no traffic in the window


def test_retry_with_backoff_then_success_and_give_up(store, hook_url):
    store.upsert_spans(1, [span(1, error=True)])
    alerts.create_webhook(store, 1, "w", hook_url)
    alerts.create_rule(store, 1, rule())
    Receiver.codes = [500, 503]
    alerts.evaluate(store, NOW)
    alerts.process_deliveries(store, NOW)
    d = alerts.deliveries(store, 1)[0]
    assert (d["status"], d["attempts"], d["http_status"]) == ("pending", 1, 500) and d["next_attempt_at"] == int(NOW) + alerts.BACKOFF_S[0]
    assert alerts.process_deliveries(store, NOW + 1) == 0  # not due yet
    alerts.process_deliveries(store, NOW + alerts.BACKOFF_S[0])
    assert alerts.deliveries(store, 1)[0]["attempts"] == 2
    alerts.process_deliveries(store, NOW + 10_000)
    assert alerts.deliveries(store, 1)[0]["status"] == "ok" and len(Receiver.got) == 3
    # a permanent client error is not retried; all-5xx gives up after MAX_ATTEMPTS
    Receiver.codes = [400]
    alerts.evaluate(store, NOW + 4000)
    alerts.process_deliveries(store, NOW + 4000)
    assert alerts.deliveries(store, 1)[0]["status"] == "failed"
    Receiver.codes = [500] * 10
    alerts.evaluate(store, NOW + 9000)
    for i in range(6):
        alerts.process_deliveries(store, NOW + 9000 + i * 1000)
    d = alerts.deliveries(store, 1)[0]
    assert (d["status"], d["attempts"]) == ("failed", alerts.MAX_ATTEMPTS)


def test_ssrf_on_create_and_on_send(store, monkeypatch, hook_url):
    for u in ("http://169.254.169.254/latest", "http://[fe80::1]/x", "ftp://x.example/", "file:///etc/passwd"):
        with pytest.raises(Exception) as e:
            alerts.create_webhook(store, 1, "bad", u)
        assert "blocked" in str(e.value).lower() or "http" in str(e.value).lower()
    # a hook created while allowed, then the policy tightens: the send is refused and recorded, not retried
    alerts.create_webhook(store, 1, "w", hook_url)
    store.upsert_spans(1, [span(1, error=True)])
    alerts.create_rule(store, 1, rule())
    monkeypatch.setenv("OPENLOGFIRE_OUTBOUND_BLOCK_PRIVATE", "1")
    alerts.evaluate(store, NOW)
    alerts.process_deliveries(store, NOW)
    d = alerts.deliveries(store, 1)[0]
    assert d["status"] == "failed" and "private" in d["error"] and Receiver.got == []


def test_scheduler_tick_runs_everything_and_survives_errors(store, hook_url, monkeypatch):
    store.upsert_spans(1, [span(1, error=True)])
    alerts.create_webhook(store, 1, "w", hook_url)
    alerts.create_rule(store, 1, rule())
    monkeypatch.setattr(alerts, "evaluate", lambda *a: 1 / 0)  # one broken step must not stop the rest
    Scheduler(store, lambda: None).tick(NOW)
    monkeypatch.undo()
    Scheduler(store, lambda: None).tick(NOW)
    assert len(Receiver.got) == 1


# -- HTTP: API, UI, roles, isolation -----------------------------------------------------------------------

@pytest.fixture
def srv(tmp_path):
    s = Server(tmp_path)
    s.user("a@x.io", "acme")
    s.user("b@x.io", "beta")
    s.user("m@x.io", "acme", "member")
    s.project("acme", "app")
    s.project("beta", "app")
    return s


def J(c, method, url, body=None):
    return c.request(method, url, content=json.dumps(body) if body is not None else None, headers={"content-type": "application/json"})


def test_api_roles_and_idor(srv, hook_url):
    a, b, m = srv.login("a@x.io"), srv.login("b@x.io"), srv.login("m@x.io")
    base = "/o/acme/p/app/api"
    r = J(a, "POST", base + "/webhooks", {"name": "w", "url": hook_url})
    assert r.status_code == 201 and r.json()["secret"]
    hid = r.json()["id"]
    assert J(a, "POST", base + "/alerts", rule()).status_code == 201
    assert J(m, "POST", base + "/alerts", rule()).status_code == 403  # member cannot manage alerts
    assert J(m, "POST", base + "/webhooks", {"name": "w", "url": hook_url}).status_code == 403
    assert m.get(base + "/webhooks").status_code == 200 and "secret" not in m.get(base + "/webhooks").text
    assert J(a, "POST", base + "/webhooks", {"name": "x", "url": "http://169.254.169.254/"}).status_code == 422
    for method, url, body in [("GET", base + "/webhooks", None), ("GET", base + "/alerts", None), ("POST", base + f"/webhooks/{hid}/test", None),
                              ("DELETE", base + f"/webhooks/{hid}", None), ("DELETE", base + "/alerts/1", None), ("GET", base + "/webhook-deliveries", None)]:
        assert J(b, method, url, body).status_code == 404, (method, url)
    # beta cannot reach acme's webhook through its own project path: ids are scoped by project
    assert J(b, "POST", f"/o/beta/p/app/api/webhooks/{hid}/test").status_code == 404
    assert J(b, "DELETE", f"/o/beta/p/app/api/alerts/1").status_code == 404
    assert Receiver.got == []
    t = J(a, "POST", base + f"/webhooks/{hid}/test").json()
    assert t["status"] == "ok" and t["event"] == "webhook.test" and len(Receiver.got) == 1
    assert a.get(base + "/webhook-deliveries").json()[0]["event"] == "webhook.test"
    assert J(a, "DELETE", base + f"/webhooks/{hid}").status_code == 204


def test_ui_pages_secret_once_test_button_and_csrf(srv, hook_url):
    a = srv.login("a@x.io")
    base = "/o/acme/p/app"
    page = a.get(base + "/alerts")
    assert page.status_code == 200 and "No notification channel yet" in page.text and "/settings/delivery" in page.text
    tok = csrf_of(page.text)
    r = a.post(base + "/webhooks", data={"csrf": tok, "name": "slack", "url": hook_url})
    assert r.status_code == 303
    assert r.headers["location"].endswith("/settings/delivery")  # channels live in Project settings > Delivery, as in Logfire
    page = a.get(base + "/settings/delivery")
    assert "whsec_" in page.text and "Send test" in page.text and hook_url in page.text
    assert "whsec_" not in a.get(base + "/settings/delivery").text  # shown once
    page = a.get(base + "/alerts").text
    assert "Notification channels" not in page and "Alerts are sent to slack." in page  # the page says where alerts go
    pid = srv.acc.project(srv.acc.org_by_slug("acme")["id"], "app")["id"]
    hid = alerts.list_webhooks(srv.store, pid)[0]["id"]
    assert a.post(base + f"/webhooks/{hid}/test", data={"csrf": "bad"}).status_code == 403
    assert a.post(base + f"/webhooks/{hid}/test", data={"csrf": tok}).status_code == 303
    assert "webhook.test" in a.get(base + "/settings/delivery").text and len(Receiver.got) == 1
    r = a.post(base + "/alerts", data={"csrf": tok, "name": "spike", "metric": "error_rate", "op": ">", "threshold": "0.1", "window_h": "2", "cooldown_h": "1"})
    assert r.status_code == 303 and "spike" in a.get(base + "/alerts").text
    m = srv.login("m@x.io")
    assert m.post(base + "/alerts", data={"csrf": csrf_of(m.get(base + "/alerts").text), "name": "x", "metric": "cost", "threshold": "1"}).status_code == 403
    assert srv.login("b@x.io").get(base + "/alerts").status_code == 404


# -- SQL alerts --------------------------------------------------------------------------------------------------------
def _spans(store, pid, names):
    import time as _t
    from traceviewer.models import Span
    now = _t.time_ns()
    store.upsert_spans(pid, [Span(trace_id=(i + 1).to_bytes(16, "big"), span_id=(i + 1).to_bytes(8, "big"), name=n, kind=1, start_ns=now - 10**6, end_ns=now, status=0,
                                  service_name="svc", attributes="{}", resource="{}", received_at=1, semantic_kind="other", error=False) for i, n in enumerate(names)])


def sql_rule(**kw):
    return {"name": "boom", "sql": "SELECT span_name FROM records WHERE span_name = 'boom'", "sql_window": "1h", "interval_min": 5, "cooldown_s": 3600, **kw}


def test_sql_rule_validation(store):
    r = alerts.create_rule(store, 1, sql_rule())
    assert r["metric"] == "sql" and r["interval_s"] == 300 and r["sql_window"] == "1h"
    for bad, msg in ((sql_rule(sql="DROP TABLE s0.spans"), "does not run"), (sql_rule(sql="SELECT nope FROM records"), "does not run"), (sql_rule(sql_window="all"), "sql_window"),
                     (sql_rule(sql_window="1y"), "sql_window"), (sql_rule(interval_min=0), "interval_min"), (sql_rule(interval_min="x"), "interval_min"),
                     (sql_rule(interval_min=5000), "interval_min"), (sql_rule(name=""), "name"), (sql_rule(cooldown_s=-1), "cooldown_s")):
        with pytest.raises(alerts.AlertError, match=msg):
            alerts.create_rule(store, 1, bad)


def test_sql_rule_fires_on_rows_respects_interval_and_cooldown(store, hook_url):
    alerts.create_webhook(store, 1, "h", hook_url)
    rule = alerts.create_rule(store, 1, sql_rule(cooldown_s=1800))
    t0 = time.time()
    assert alerts.evaluate(store, t0) == []  # nothing matches yet
    _spans(store, 1, ["ok", "boom", "boom"])
    assert alerts.evaluate(store, t0 + 60) == []  # not due: it ran a minute ago and the interval is five
    assert alerts.evaluate(store, t0 + 301) == [rule["id"]]
    alerts.process_deliveries(store, t0 + 302)
    body = json.loads(Receiver.got[-1][1])
    assert body["event"] == "alert.fired" and "returned 2 rows" in body["text"] and body["rows"] == [{"span_name": "boom"}, {"span_name": "boom"}] and body["rule"]["metric"] == "sql"
    assert alerts.evaluate(store, t0 + 700) == []  # matches again but the cooldown (30 min) has not passed
    assert alerts.evaluate(store, t0 + 301 + 1801) == [rule["id"]]
    assert alerts.list_rules(store, 1)[0]["last_value"] == 2.0


def test_sql_rule_that_stops_running_records_the_error_and_does_not_fire(store, monkeypatch):
    rule = alerts.create_rule(store, 1, sql_rule())
    from traceviewer import sqlquery

    def broken(*a, **k):
        raise sqlquery.QueryError("no such table: records")

    monkeypatch.setattr(sqlquery, "run", broken)
    assert alerts.evaluate(store, time.time() + 400) == []
    assert "no such table" in alerts.list_rules(store, 1)[0]["last_error"] and rule["id"]


def test_sql_rules_api_form_and_isolation(srv, hook_url):
    a, b, m = srv.login("a@x.io"), srv.login("b@x.io"), srv.login("m@x.io")
    base = "/o/acme/p/app"
    assert J(m, "POST", base + "/api/alerts", sql_rule()).status_code == 403
    r = J(a, "POST", base + "/api/alerts", sql_rule())
    assert r.status_code == 201 and r.json()["metric"] == "sql"
    assert J(a, "POST", base + "/api/alerts", sql_rule(sql="DROP TABLE x")).status_code == 422
    rid = r.json()["id"]
    assert b.delete(f"/o/beta/p/app/api/alerts/{rid}").status_code == 404
    page = a.get(base + "/alerts")
    assert "New SQL alert" in page.text and "SQL: returns rows" in page.text and "/sql?q=" in page.text and "every 5 min" in page.text
    tok = csrf_of(page.text)
    form = {"csrf": tok, "type": "sql", "name": "from form", "sql": "SELECT span_name FROM records", "sql_window": "6h", "interval_min": "10", "cooldown_h": "2"}
    assert a.post(base + "/alerts", data=form).status_code == 303
    assert a.post(base + "/alerts", data={**form, "sql": "DELETE FROM s0.spans"}).status_code == 422
    assert a.post(base + "/alerts", data={**form, "csrf": "bad"}).status_code == 403
    assert "from form" in a.get(base + "/alerts").text and "every 10 min, 6h" in a.get(base + "/alerts").text


def test_pagerduty_channel_triggers_one_incident_per_rule(store, monkeypatch):
    """PagerDuty (Logfire's Connections): the channel holds the integration key; deliveries go to the Events API v2 with a
    dedup key per rule, so a rule that keeps firing updates one incident."""
    from traceviewer import netguard
    with pytest.raises(alerts.AlertError, match="integration key"):
        alerts.create_webhook(store, 1, "pd", "https://not-a-key", "pagerduty")
    sent = []
    monkeypatch.setattr(netguard, "request", lambda url, body, headers, timeout=10: (sent.append((url, json.loads(body))), (202, b""))[1])
    store.upsert_spans(1, [span(1, error=True), span(2)])
    alerts.create_webhook(store, 1, "pd", "R0UTINGKEY0123456789abcdef012345", "pagerduty")
    alerts.create_rule(store, 1, rule())
    assert alerts.evaluate(store, NOW) == [1] and alerts.process_deliveries(store, NOW) == 1
    url, body = sent[0]
    assert url == alerts.PAGERDUTY_URL and body["routing_key"] == "R0UTINGKEY0123456789abcdef012345" and body["event_action"] == "trigger"
    assert body["dedup_key"] == "openlogfire-1-1" and "error_rate" in body["payload"]["summary"] and body["payload"]["severity"] == "error"
