"""openlogfire client: endpoint/service resolution, configure() safety, instrument_* wiring, session()."""

import http.server
import re
import threading
import time

import pytest

pytest.importorskip("opentelemetry.sdk")
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import openlogfire
from openlogfire import _core


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENLOGFIRE_LOCAL_VIEWER", "0")
    monkeypatch.delenv("OPENLOGFIRE_INGEST_PORT", raising=False)
    for k in ("OPENLOGFIRE_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_SERVICE_NAME"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(_core, "_provider", None)
    monkeypatch.setattr(_core, "_send_content", True)
    monkeypatch.setattr(_core, "_setup_metrics", lambda *a: None)  # the meter provider is process-global (tested in a subprocess)
    monkeypatch.chdir(tmp_path)  # no .logfire/ credentials from the working directory


@pytest.fixture
def mem(monkeypatch):
    """Recording provider standing in for what configure() builds (same session processor)."""
    exp = InMemorySpanExporter()
    prov = TracerProvider()
    prov.add_span_processor(_core._session_processor())
    prov.add_span_processor(SimpleSpanProcessor(exp))
    monkeypatch.setattr(_core, "_provider", prov)
    return exp


def test_endpoint_precedence(monkeypatch):
    assert _core.resolve_endpoint() == "http://127.0.0.1:4318/v1/traces"
    # localhost means IPv4 here: Windows tries ::1 first and takes ~2 s to fall back, past the export timeout
    assert _core.resolve_endpoint("http://localhost:4318") == "http://127.0.0.1:4318/v1/traces"
    assert _core.resolve_endpoint("https://logs.example.com") == "https://logs.example.com/v1/traces"
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://otel:1/")
    assert _core.resolve_endpoint() == "http://otel:1/v1/traces"
    monkeypatch.setenv("OPENLOGFIRE_ENDPOINT", "http://ol:2")
    assert _core.resolve_endpoint() == "http://ol:2/v1/traces"
    assert _core.resolve_endpoint("http://arg:3/v1/traces") == "http://arg:3/v1/traces"


def test_service_name(monkeypatch):
    monkeypatch.setattr("sys.argv", ["/x/my_app.py"])
    assert _core.resolve_service_name() == "my_app"
    monkeypatch.setenv("OTEL_SERVICE_NAME", "envname")
    assert _core.resolve_service_name() == "envname"
    assert _core.resolve_service_name("arg") == "arg"
    monkeypatch.delenv("OTEL_SERVICE_NAME")
    monkeypatch.setattr("sys.argv", ["-c"])
    assert _core.resolve_service_name() == "python"


class _Sink(http.server.BaseHTTPRequestHandler):
    paths: list = []

    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length", 0)))
        _Sink.paths.append(self.path)
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


def test_configure_exports_to_v1_traces_and_is_idempotent(monkeypatch):
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Sink)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr("opentelemetry.trace.set_tracer_provider", lambda p: None)  # keep global untouched
    openlogfire.configure(endpoint=f"http://127.0.0.1:{srv.server_port}", service_name="t")
    first = _core._provider
    openlogfire.configure(endpoint="http://elsewhere:1")
    assert _core._provider is first
    first.get_tracer("t").start_span("s").end()
    first.force_flush()
    srv.shutdown()
    assert _Sink.paths == ["/v1/traces"]
    assert first.resource.attributes["service.name"] == "t"


def test_unreachable_endpoint_never_raises_or_hangs(monkeypatch):
    monkeypatch.setattr("opentelemetry.trace.set_tracer_provider", lambda p: None)
    openlogfire.configure(endpoint="http://127.0.0.1:1")  # nothing listens
    t0 = time.monotonic()
    _core._provider.get_tracer("t").start_span("s").end()
    _core._provider.force_flush()
    assert time.monotonic() - t0 < 10


def test_session_sets_ids_on_spans_inside_only(mem):
    tr = _core._provider.get_tracer("t")
    with openlogfire.session("abc"):
        with tr.start_as_current_span("in"):
            pass
    with tr.start_as_current_span("out"):
        pass
    by = {s.name: dict(s.attributes) for s in mem.get_finished_spans()}
    assert by["in"] == {"gen_ai.conversation.id": "abc", "session.id": "abc"}
    assert by["out"] == {}


def test_user_sets_user_id_on_spans_inside_only(mem):
    tr = _core._provider.get_tracer("t")
    with openlogfire.user("alice"), openlogfire.session("s1"):
        with tr.start_as_current_span("in"):
            pass
    with tr.start_as_current_span("out"):
        pass
    by = {s.name: dict(s.attributes) for s in mem.get_finished_spans()}
    assert by["in"] == {"user.id": "alice", "gen_ai.conversation.id": "s1", "session.id": "s1"}
    assert by["out"] == {}


def _run_pydantic_agent():
    from pydantic_ai import Agent
    from pydantic_ai.models.test import TestModel

    agent = Agent(TestModel())

    @agent.tool_plain
    def add(a: int, b: int) -> int:
        return a + b

    agent.run_sync("secret prompt")


@pytest.mark.parametrize("send_content,expected", [(True, True), (False, False)])
def test_instrument_pydantic_ai_uses_configured_provider_and_content(mem, send_content, expected):
    pytest.importorskip("pydantic_ai")
    from pydantic_ai import Agent

    _core._send_content = send_content
    before = Agent._instrument_default
    try:
        openlogfire.instrument_pydantic_ai()
        _run_pydantic_agent()
    finally:
        Agent.instrument_all(before)
    spans = mem.get_finished_spans()
    assert any(s.name.startswith("invoke_agent") or s.name == "agent run" for s in spans)
    assert ("secret prompt" in str([dict(s.attributes) for s in spans])) is expected
    assert any("add" in s.name for s in spans)  # tool span


def test_instrument_langchain_wires_openinference(mem):
    pytest.importorskip("openinference.instrumentation.langchain")
    pytest.importorskip("langchain_core")
    from openinference.instrumentation.langchain import LangChainInstrumentor
    from langchain_core.runnables import RunnableLambda

    openlogfire.instrument_langchain()
    try:
        RunnableLambda(lambda x: x).invoke("hi")
    finally:
        LangChainInstrumentor().uninstrument()
    assert mem.get_finished_spans()


def test_missing_extra_gives_clear_import_error(monkeypatch):
    import sys
    for mod in ("pydantic_ai", "openinference.instrumentation.langchain", "openinference.instrumentation.openai"):
        monkeypatch.setitem(sys.modules, mod, None)  # makes import raise ImportError
    for fn, hint in ((openlogfire.instrument_pydantic_ai, "pip install pydantic-ai"),
                     (openlogfire.instrument_langchain, 'pip install "openlogfire[langchain]"'),
                     (openlogfire.instrument_openai, 'pip install "openlogfire[openai]"')):
        with pytest.raises(ImportError, match=re.escape(hint)):
            fn()
