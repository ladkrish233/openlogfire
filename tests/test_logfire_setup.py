"""Logfire's way in, end to end: `openlogfire init` (browser sign-in, pick or create the project, Logfire's credentials
file), the Logfire SDK's bare token and /v1/info, openlogfire's span/info/logging/metric API, exceptions recorded as span
events, and the provider of OpenInference model calls."""

import json
import logging
import os
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("opentelemetry.sdk")
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import openlogfire
from openlogfire import _core, _instrument, _setup

sys.path.insert(0, str(Path(__file__).parent))
from tenancy_helpers import Server, csrf_of, otlp, tid
from traceviewer import ingest, rollup, tenancy


@pytest.fixture(autouse=True)
def fast_scrypt(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)


@pytest.fixture
def mem(monkeypatch):
    exp = InMemorySpanExporter()
    prov = TracerProvider()
    prov.add_span_processor(SimpleSpanProcessor(exp))
    monkeypatch.setattr(_core, "_provider", prov)
    return exp


def _via(client, base="http://localhost"):  # the suite's TestClient talks to http://localhost (conftest)
    """The CLI's HTTP calls, sent to the in-process app instead of a socket."""
    def request(url, data=None, headers=None, timeout=10):
        r = client.request("POST" if data is not None else "GET", url.split(base, 1)[1], content=data, headers=headers or {})
        try:
            body = r.json()
        except ValueError:
            body = {}
        return r.status_code, body if isinstance(body, dict) else {}
    return request


def test_init_signs_in_in_the_browser_creates_the_project_and_saves_logfires_credentials(tmp_path, monkeypatch):
    srv = Server(tmp_path)
    srv.user("boss@a.test", "acme")
    browser = srv.login("boss@a.test")
    monkeypatch.setattr(_setup, "_request", _via(srv.client()))
    seen = {}

    def open_browser(link):  # the user's browser: consent page, "New project", Approve, then back to the CLI's loopback port
        path = link.split("http://localhost", 1)[1]
        page = browser.get(path)
        seen["page"], seen["csp"] = page.text, page.headers["content-security-policy"]
        q = {k: v[0] for k, v in parse_qs(urlsplit(link).query).items()}
        org = srv.acc.org_by_slug("acme")["id"]
        back = browser.post("/oauth/authorize", data={"csrf": csrf_of(page.text), **q, "decision": "approve", "project": f"new:{org}", "new_name": "cli app"})
        assert back.status_code == 303, back.text
        threading.Thread(target=lambda: urllib.request.urlopen(back.headers["location"], timeout=5).read(), daemon=True).start()

    creds = _setup.init("http://localhost", tmp_path / "app" / ".logfire", open_browser)
    assert "New project in acme" in seen["page"]
    assert "form-action 'self' http://127.0.0.1:" in seen["csp"]  # the browser may follow the redirect back to the CLI
    saved = tmp_path / "app" / ".logfire" / "logfire_credentials.json"
    assert json.loads(saved.read_text()) == creds and (saved.parent / ".gitignore").read_text() == "*\n"
    if os.name != "nt":
        assert saved.stat().st_mode & 0o777 == 0o600
    assert creds["project_name"] == "cli app" and creds["project_url"].endswith("/o/acme/p/cli-app/") and creds["logfire_api_url"] == "http://localhost"
    row = srv.acc.lookup_token(creds["token"], "write")
    assert row and srv.acc.project_by_id(row["project_id"])["slug"] == "cli-app"
    assert srv.acc._one("SELECT expires_at FROM tokens WHERE id = ?", (row["id"],))[0] is None  # like Logfire's write tokens

    # the Logfire SDK sends that token bare (no "Bearer"); it checks it on /v1/info and its spans land in the project
    c = srv.client()
    info = c.get("/v1/info", headers={"Authorization": creds["token"]})
    assert info.status_code == 200 and info.json()["project_name"] == "cli app"
    assert c.get("/v1/info", headers={"Authorization": "olf_w_not-a-real-token"}).status_code == 401
    assert srv.ingest(None, otlp(name="from the sdk"), {"authorization": creds["token"]}).status_code == 200
    assert [x.name for x in srv.store.get_trace(row["project_id"], bytes.fromhex(tid(1)))] == ["from the sdk"]


def test_init_against_a_local_viewer_needs_no_sign_in(tmp_path, monkeypatch):
    srv = Server(tmp_path, auth=False)  # local mode answers only to localhost
    monkeypatch.setattr(_setup, "_request", _via(srv.client()))
    creds = _setup.init("http://localhost", tmp_path / ".logfire", lambda link: pytest.fail("no browser in local mode"))
    assert creds["token"] == _setup.LOCAL_TOKEN and creds["project_name"] == "default" and creds["logfire_api_url"] == "http://localhost"


def test_init_refuses_to_write_the_token_through_a_symlink(tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / ".logfire").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(_setup.SetupError, match="symlink"):
        _setup.write_creds(tmp_path / ".logfire", {"token": "t"})


def test_configure_uses_the_saved_project(tmp_path, monkeypatch):
    for k in ("OPENLOGFIRE_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT", "OPENLOGFIRE_TOKEN", "OPENLOGFIRE_UI_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.chdir(tmp_path)
    _setup.write_creds(Path(".logfire"), {"token": "olf_w_abc", "project_name": "p", "project_url": "https://logs.example/o/a/p/p/",
                                          "logfire_api_url": "https://logs.example"})
    got = {}
    monkeypatch.setattr(_core, "_provider", None)
    monkeypatch.setattr(_core, "_setup_metrics", lambda *a: None)
    monkeypatch.setattr("opentelemetry.trace.set_tracer_provider", lambda p: None)
    monkeypatch.setattr(_core, "_exporter", lambda target, headers=None: got.update(target=target, headers=headers) or InMemorySpanExporter())
    _core.configure(quiet=True)
    assert got == {"target": "https://logs.example/v1/traces", "headers": {"Authorization": "Bearer olf_w_abc"}}


def test_span_logs_and_exceptions_look_like_the_logfire_sdks(mem):
    with openlogfire.span("charge {user}", user="u1", amount=3.5, tags=["a"]):
        openlogfire.info("hello {name}!", name="world")
        openlogfire.warn("missing {field}")  # a field not given: the template stays as written
        try:
            1 / 0
        except ZeroDivisionError:
            openlogfire.exception("payment failed")
    spans = {s.name: s for s in mem.get_finished_spans()}
    parent = spans["charge u1"]
    assert parent.attributes["logfire.span_type"] == "span" and parent.attributes["logfire.msg_template"] == "charge {user}"
    assert parent.attributes["tags"] == '["a"]' and parent.attributes["amount"] == 3.5
    hello, missing, failed = spans["hello world!"], spans["missing {field}"], spans["payment failed"]
    assert [s.attributes["logfire.level_num"] for s in (hello, missing, failed)] == [9, 13, 17]
    assert all(s.attributes["logfire.span_type"] == "log" and s.parent.span_id == parent.context.span_id and s.end_time == s.start_time
               for s in (hello, missing, failed))
    assert failed.events[0].name == "exception" and failed.events[0].attributes["exception.type"] == "ZeroDivisionError"
    from opentelemetry.trace import StatusCode
    assert failed.status.status_code == StatusCode.ERROR and hello.status.status_code != StatusCode.ERROR  # counted in Error tracking


def test_logging_handler_sends_records_with_their_level(mem):
    log = logging.getLogger("shop.test")
    log.addHandler(openlogfire.LoggingHandler())
    log.setLevel(logging.INFO)
    try:
        log.warning("user %s not found in {braces}", 9)
        try:
            raise KeyError("k")
        except KeyError:
            log.exception("lookup failed")
    finally:
        log.handlers.clear()
    spans = {s.name: s for s in mem.get_finished_spans()}
    warn = spans["user 9 not found in {braces}"]
    assert warn.attributes["logfire.level_num"] == 13 and warn.attributes["logger.name"] == "shop.test"
    assert spans["lookup failed"].attributes["logfire.level_num"] == 17 and spans["lookup failed"].events[0].attributes["exception.type"] == "KeyError"
    assert spans["lookup failed"].status.status_code.name == "ERROR" and warn.status.status_code.name != "ERROR"


def test_exception_events_reach_the_trace_view():
    """OTel SDKs record a raised exception as a span event; ingest keeps its type, message and traceback on the span."""
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
    req = ExportTraceServiceRequest()
    sp = req.resource_spans.add().scope_spans.add().spans.add(trace_id=b"\1" * 16, span_id=b"\2" * 8, name="GET /boom")
    ev = sp.events.add(name="exception")
    for k, v in (("exception.type", "ZeroDivisionError"), ("exception.message", "division by zero"), ("exception.stacktrace", "Traceback ...")):
        ev.attributes.add(key=k).value.string_value = v
    spans, _ = ingest.to_spans(req, 0)
    attrs = json.loads(spans[0].attributes)
    assert attrs["exception.type"] == "ZeroDivisionError" and attrs["exception.stacktrace"] == "Traceback ..."


def test_logfire_sdk_pending_spans_are_not_stored_twice():
    """The Logfire SDK sends a "pending_span" copy when a span starts; only the real span is kept."""
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
    req = ExportTraceServiceRequest()
    ss = req.resource_spans.add().scope_spans.add()
    real = ss.spans.add(trace_id=b"\1" * 16, span_id=b"\2" * 8, name="handle {q}")
    real.attributes.add(key="logfire.span_type").value.string_value = "span"
    pending = ss.spans.add(trace_id=b"\1" * 16, span_id=b"\3" * 8, parent_span_id=b"\2" * 8, name="handle {q}")
    pending.attributes.add(key="logfire.span_type").value.string_value = "pending_span"
    spans, rejected = ingest.to_spans(req, 0)
    assert [s.span_id for s in spans] == [b"\2" * 8] and rejected == 0


def test_openinference_model_calls_name_their_provider(tmp_path):
    from types import SimpleNamespace
    s = SimpleNamespace(semantic_kind="llm", model="gpt-4o-mini", attributes='{"llm.system": "openai"}', start_ns=10**18, end_ns=10**18 + 10**6,
                        received_at=0, error=False, tokens_in=1, tokens_out=1, cost=0.0)
    assert rollup.model_contribution(s)[0][2] == "openai"
    srv = Server(tmp_path, auth=False)
    payload = otlp(name="ChatCompletion")
    span = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    import time
    now = time.time_ns()
    span.update(startTimeUnixNano=str(now - 10**7), endTimeUnixNano=str(now), attributes=[
        {"key": k, "value": {"stringValue": v}} for k, v in (("openinference.span.kind", "LLM"), ("llm.system", "openai"), ("llm.model_name", "gpt-4o-mini"))])
    assert srv.ingest(None, payload).status_code == 200
    for window in ("1h", "24h"):  # the raw query and the hourly summaries
        page = srv.client().get("/o/local/p/default/llms", params={"window": window}).text
        assert "OpenAI" in page and "Unknown" not in page, window


def test_fastapi_requests_leave_out_the_asgi_send_and_receive_spans():
    class Inst:
        @staticmethod
        def instrument_app(app, tracer_provider=None, exclude_spans=None):
            pass
    assert _instrument._quiet_asgi(Inst.instrument_app, {}) == {"exclude_spans": ["send", "receive"]}
    assert _instrument._quiet_asgi(Inst.instrument_app, {"exclude_spans": []}) == {"exclude_spans": []}  # the app's choice wins
    assert _instrument._quiet_asgi(lambda app, tracer_provider=None: None, {}) == {}  # older instrumentors: unchanged


def test_configure_also_sends_metrics(tmp_path):
    """In a fresh process (the meter provider is global): configure() exports metric_counter() points to /v1/metrics."""
    import http.server
    got: list[str] = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length", 0)))
            got.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    httpd = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    code = ("import openlogfire\nopenlogfire.configure(quiet=True)\nopenlogfire.metric_counter('orders').add(2)\n"
            "with openlogfire.span('s'):\n    openlogfire.info('i')\n")
    env = {**os.environ, "OPENLOGFIRE_ENDPOINT": f"http://127.0.0.1:{httpd.server_address[1]}", "OPENLOGFIRE_LOCAL_VIEWER": "0",
           "PYTHONPATH": os.pathsep.join([str(Path(openlogfire.__file__).parents[1]), os.environ.get("PYTHONPATH", "")])}
    subprocess.run([sys.executable, "-c", code], env=env, cwd=tmp_path, timeout=60, check=True)
    httpd.shutdown()
    assert "/v1/metrics" in got and "/v1/traces" in got
