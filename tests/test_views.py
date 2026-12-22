"""Phase 2 / 1: Agent runs vs All traces, framework plumbing noise, one row per agent run."""

import pytest
from fastapi.testclient import TestClient

from traceviewer.agentrun import agent_name, is_noise
from traceviewer.app import create_app
from traceviewer.config import Config
from traceviewer.models import Span
from traceviewer.store import Store

FAST = "opentelemetry.instrumentation.fastapi"


def _x(name, **kw):
    return Span(trace_id=b"t", span_id=b"\x01", name=name, start_ns=0, end_ns=kw.pop("end", 5), **kw)


@pytest.mark.parametrize("name,kw,leaf,noise", [
    ("POST /chat http send", {}, True, True),
    ("/chat http receive", {}, False, True),
    ("FastAPI arguments", {}, True, True),
    ("anything", {"scope_name": FAST}, False, True),
    ("anything", {"scope_name": "opentelemetry.instrumentation.asgi"}, True, True),
    ("anything", {"attributes": '{"fastapi.route.name":"chat"}'}, False, True),
    ("anything", {"scope_name": FAST, "error": True}, False, False),
    ("invoke_agent bot", {"scope_name": FAST, "operation_name": "invoke_agent"}, False, False),
    ("my fastapi helper", {"scope_name": "myapp"}, False, False),
])
def test_framework_plumbing_is_noise(name, kw, leaf, noise):
    assert is_noise(_x(name, **kw), leaf) is noise


def test_agent_name():
    assert agent_name([_x("POST /x"), _x("invoke_agent bot", operation_name="invoke_agent")]) == "bot"
    assert agent_name([_x("run", semantic_kind="agent", attributes='{"gen_ai.agent.name":"planner"}')]) == "planner"
    assert agent_name([_x("POST /x")]) is None


def _sp(n, parent=None, **kw):
    d = dict(name=f"s{n}", start_ns=1000 + n, end_ns=1100 + n, service_name="svc", error=False)
    d.update(kw)
    return Span(trace_id=(1).to_bytes(16, "big"), span_id=n.to_bytes(8, "big"),
                parent_span_id=parent.to_bytes(8, "big") if parent else None, **d)


@pytest.fixture
def client(tmp_path):
    store = Store(tmp_path / "t.db")
    store.upsert_spans(1, [
        _sp(1, name="POST /chat", scope_name=FAST),
        _sp(2, 1, name="invoke_agent bot", operation_name="invoke_agent", semantic_kind="agent"),
        _sp(3, 1, name="execute_tool lookup", operation_name="execute_tool", semantic_kind="tool"),
        _sp(4, 1, name="POST /chat http send", scope_name="opentelemetry.instrumentation.asgi"),
    ])
    store.upsert_spans(1, [  # plain web trace: only visible under "All traces"
        Span(trace_id=(2).to_bytes(16, "big"), span_id=(9).to_bytes(8, "big"), name="GET /health", start_ns=5000, end_ns=5001,
             service_name="web", error=False)])
    yield TestClient(create_app(Config(db_path=str(tmp_path / "t.db")), store=store))
    store.close()


def test_agent_runs_view_groups_hoisted_rows_under_the_agent_run(client):
    assert 'data-all="1" aria-pressed="true"' in client.get("/").text  # Live shows every trace by default, like Logfire
    html = client.get("/?all=0").text
    assert 'id="mode"' in html and "Agent runs" in html and "All traces" in html
    assert 'data-all="0" aria-pressed="true"' in html
    assert "POST /chat" not in html and "GET /health" not in html  # plumbing and non-agent traces hidden
    assert html.count('class="row"') == 1 and html.count('class="row hidden"') == 2  # one run row, two children under it
    assert 'class="spanlink synth"' in html and ">bot<" in html


def test_all_traces_shows_everything(client):
    html = client.get("/?all=1").text
    assert 'data-all="1" aria-pressed="true"' in html
    assert "POST /chat" in html and "GET /health" in html and 'class="spanlink synth"' not in html


def test_web_route_root_is_hidden_and_the_row_is_named_after_the_agent():
    """POST /chat > invoke_agent > (chat, tool): the list shows the agent, never the HTTP route."""
    from traceviewer.ui import _rows
    spans = [_sp(1, name="POST /chat", semantic_kind="other", attributes='{"http.method":"POST"}'),
             _sp(2, parent=1, name="invoke_agent support-agent", operation_name="invoke_agent", semantic_kind="agent"),
             _sp(3, parent=2, name="chat gpt-4o", operation_name="chat", semantic_kind="llm"),
             _sp(4, parent=2, name="execute_tool find_invoice", operation_name="execute_tool", semantic_kind="tool")]
    rows, _ = _rows(spans)
    assert [r["label"] for r in rows if r["depth"] == 0] == ["invoke_agent support-agent"]
    assert "POST /chat" not in [r["label"] for r in rows]


@pytest.mark.parametrize("name,attrs", [
    ("POST /chat", {"http.method": "POST"}),
    ("GET /agents/run", {"http.request.method": "GET"}),
    ("/v1/completions", {"http.route": "/v1/completions"}),
])
def test_http_spans_are_never_classified_by_name(name, attrs):
    import json
    from traceviewer.normalizer import normalize_span
    s = Span(trace_id=b"t" * 16, span_id=b"\x01" * 8, name=name, attributes=json.dumps(attrs))
    assert normalize_span(s, None).semantic_kind == "other"


def test_money_shows_enough_digits():
    from traceviewer.ui import _usd
    assert [_usd(v) for v in (None, 0, 5.4e-6, 0.00009, 0.05, 1.5, 12)] == ["$0", "$0", "$0.000005", "$0.000090", "$0.0500", "$1.50", "$12.00"]
