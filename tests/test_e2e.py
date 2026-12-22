"""End-to-end seam: OTLP over HTTP in, read surface + CLI cleanup out, one temp SQLite (ticket #23)."""

import gzip
import json
import time

import pytest
from fastapi.testclient import TestClient
from google.protobuf import json_format
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from traceviewer.__main__ import main
from traceviewer.app import create_app
from traceviewer.config import Config

T1 = bytes.fromhex("5cc41da21fd255360832f93080e22261")
T2 = bytes.fromhex("11" * 16)
T3 = bytes.fromhex("22" * 16)
ROOT, CHAT1, TOOL, CHAT2 = (bytes([n]) * 8 for n in (1, 2, 3, 4))
BAD, LATE_KID, LATE_ROOT = (bytes([n]) * 8 for n in (9, 10, 11))

SYSTEM = "You are a helpful assistant."
USER_Q = "what's the weather in Paris?"
CHAT1_IN = [{"role": "system", "parts": [{"type": "text", "content": SYSTEM}]},
            {"role": "user", "parts": [{"type": "text", "content": USER_Q}]}]
CHAT1_OUT = [{"role": "assistant", "parts": [
    {"type": "tool_call", "id": "c1", "name": "get_weather", "arguments": {"city": "Paris"}}]}]
CHAT2_OUT = [{"role": "assistant", "parts": [{"type": "text", "content": "Sunny in Paris."}]}]


def _span(req_scope, trace, span, parent, name, start, status=0, **attrs):
    s = req_scope.spans.add(trace_id=trace, span_id=span, name=name, kind=1,
                            start_time_unix_nano=start, end_time_unix_nano=start + 1000)
    if parent:
        s.parent_span_id = parent
    s.status.code = status
    for k, v in attrs.items():
        kv = s.attributes.add(key=k)
        if isinstance(v, int):
            kv.value.int_value = v
        else:
            kv.value.string_value = v if isinstance(v, str) else json.dumps(v)


def _req(build) -> ExportTraceServiceRequest:
    req = ExportTraceServiceRequest()
    rs = req.resource_spans.add()
    rs.resource.attributes.add(key="service.name").value.string_value = "demo"
    build(rs.scope_spans.add())
    return req


def _json_body(req) -> bytes:
    d = json_format.MessageToDict(req)  # OTLP/JSON wants hex ids, protobuf-JSON gives base64
    for sp in (s for rs in d["resourceSpans"] for ss in rs["scopeSpans"] for s in ss["spans"]):
        for k in ("traceId", "spanId", "parentSpanId"):
            if k in sp:
                import base64
                sp[k] = base64.b64decode(sp[k]).hex()
    return json.dumps(d).encode()


def agent_trace(sc):
    _span(sc, T1, ROOT, None, "invoke_agent demo", 1000, **{
        "gen_ai.operation.name": "invoke_agent", "session.id": "sess-root",
        "gen_ai.aggregated_usage.input_tokens": 999})
    _span(sc, T1, CHAT1, ROOT, "chat gpt-4o-mini", 2000, **{
        "gen_ai.operation.name": "chat", "gen_ai.conversation.id": "conv-1",
        "gen_ai.request.model": "gpt-4o-mini", "gen_ai.usage.input_tokens": 62,
        "gen_ai.usage.output_tokens": 5, "gen_ai.system_instructions": SYSTEM,
        "gen_ai.input.messages": CHAT1_IN, "gen_ai.output.messages": CHAT1_OUT})
    _span(sc, T1, TOOL, CHAT1, "execute_tool get_weather", 3000, **{
        "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "get_weather",
        "gen_ai.tool.call.arguments": {"city": "Paris"}, "gen_ai.tool.call.result": "22C sunny"})
    _span(sc, T1, CHAT2, TOOL, "chat gpt-4o-mini", 4000, **{
        "gen_ai.operation.name": "chat", "gen_ai.request.model": "gpt-4o-mini",
        "gen_ai.usage.input_tokens": 80, "gen_ai.usage.output_tokens": 7,
        "gen_ai.output.messages": CHAT2_OUT})


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = tmp_path / "e2e.db"
    monkeypatch.setenv("DB_PATH", str(db))
    app = create_app(Config(db_path=str(db)))
    with TestClient(app) as client:
        def post(req, kind="protobuf", gz=False):
            body = _json_body(req) if kind == "json" else req.SerializeToString()
            headers = {"content-type": "application/json" if kind == "json" else "application/x-protobuf"}
            if gz:
                body, headers["content-encoding"] = gzip.compress(body), "gzip"
            r = client.post("/v1/traces", content=body, headers=headers)
            assert r.status_code == 200, r.text
            app.state.ingest.flush()
        client.post_otlp = post
        yield client


@pytest.mark.parametrize("kind,gz", [("protobuf", False), ("json", False), ("protobuf", True), ("json", True)])
def test_ingested_trace_is_tree_classified_tokened_and_rendered(env, kind, gz):
    env.post_otlp(_req(agent_trace), kind, gz)
    tid = T1.hex()

    detail = env.get(f"/api/traces/{tid}").json()
    summary = detail["summary"]
    assert summary["span_count"] == 4 and summary["root_name"] == "invoke_agent demo"
    assert summary["session_id"] == "conv-1"  # conversation.id beats session.id, wherever it sits
    assert (summary["tokens_in"], summary["tokens_out"]) == (142, 12)  # leaf usage, not aggregated 999

    root = detail["roots"][0]
    chat1 = root["children"][0]
    tool = chat1["children"][0]
    chat2 = tool["children"][0]
    assert [n["semantic_kind"] for n in (root, chat1, tool, chat2)] == ["agent", "llm", "tool", "llm"]
    assert chat1["model"] == "gpt-4o-mini" and chat1["cost"] > 0

    # listings and tree never carry content
    for body in (env.get("/api/traces").text, env.get(f"/api/traces/{tid}").text,
                 env.get("/").text, env.get(f"/traces/{tid}").text):
        assert SYSTEM not in body and "22C sunny" not in body

    # content on demand
    content = json.loads(env.get(f"/api/traces/{tid}/spans/{CHAT1.hex()}/content").json()["content"])
    assert set(content) == {"system", "input", "output"}

    # span page renders ordered messages
    html = env.get(f"/traces/{tid}/spans/{CHAT1.hex()}").text
    order = [html.index(SYSTEM), html.index("weather in Paris")]
    order.append(html.index("get_weather", order[1]))  # the service card also names the tool span
    assert order == sorted(order)
    assert "Pretty" in html
    assert "Sunny in Paris." in env.get(f"/traces/{tid}/spans/{CHAT2.hex()}").text

    # and the tool call with args and result
    html = env.get(f"/traces/{tid}/spans/{TOOL.hex()}").text
    assert "Arguments" in html and "Result" in html and "Paris" in html and "22C sunny" in html and "get_weather" in html


def test_duplicate_and_late_spans_and_session_precedence(env):
    env.post_otlp(_req(agent_trace))
    env.post_otlp(_req(agent_trace), "json", True)  # duplicate delivery is idempotent
    assert env.get(f"/api/traces/{T1.hex()}").json()["summary"]["span_count"] == 4

    # child arrives before its root; the root's session.id then wins trace-wide
    env.post_otlp(_req(lambda sc: _span(sc, T3, LATE_KID, LATE_ROOT, "kid", 6000, **{"session.id": "s-kid"})))
    assert env.get(f"/api/traces/{T3.hex()}").json()["summary"]["session_id"] == "s-kid"
    env.post_otlp(_req(lambda sc: _span(sc, T3, LATE_ROOT, None, "late root", 5000, **{"session.id": "s-root"})))
    d = env.get(f"/api/traces/{T3.hex()}").json()
    assert d["summary"]["session_id"] == "s-root" and d["summary"]["span_count"] == 2
    assert d["roots"][0]["children"][0]["name"] == "kid"
    assert [s["session_id"] for s in env.get("/api/sessions").json() if s["session_id"] == "s-root"] == ["s-root"]
    assert env.get("/api/sessions/s-root").json()["session"]["trace_count"] == 1


def test_error_span_is_flagged_and_filterable(env):
    env.post_otlp(_req(agent_trace))
    env.post_otlp(_req(lambda sc: _span(sc, T2, BAD, None, "boom", 7000, status=2, **{
        "exception.type": "ValueError", "exception.message": "kaput"})))
    summary = env.get(f"/api/traces/{T2.hex()}").json()["summary"]
    assert summary["error_count"] == 1
    page = env.get("/?all=1").text  # a non-agent trace shows only with all=1; errors-only is a client-side filter over per-trace error counts
    assert "boom" in page and 'data-errors="1"' in page and 'data-errors="0"' in page
    assert "kaput" in env.get(f"/traces/{T2.hex()}/spans/{BAD.hex()}").text


def test_cli_cleanup_applies_retention_to_same_db(env, monkeypatch):
    env.post_otlp(_req(agent_trace))  # T1 happened in 1970: retention follows when a trace happened, not when it arrived
    env.post_otlp(_req(lambda sc: _span(sc, T2, BAD, None, "fresh", time.time_ns())))
    monkeypatch.setenv("RETENTION_DAYS", "1")
    assert main(["cleanup"]) == 0
    assert env.get(f"/api/traces/{T1.hex()}").status_code == 404
    assert env.get(f"/api/traces/{T2.hex()}").status_code == 200  # fresh spans survive
    time.sleep(0.01)
    monkeypatch.setenv("RETENTION_DAYS", "0")
    assert main(["cleanup"]) == 0
    assert env.get(f"/api/traces/{T2.hex()}").status_code == 404
    assert env.get("/api/traces?count=1").json()["total"] == 0


def test_llm_panel_shows_time_since_run_start_and_tool_cards(env):
    env.post_otlp(_req(agent_trace))
    tid = T1.hex()
    page = env.get(f"/traces/{tid}/spans/{CHAT2.hex()}/fragment").text
    assert "Time since the run started" in page  # the reply's meta carries the offset from the trace's first span
    first = env.get(f"/traces/{tid}/spans/{CHAT1.hex()}/fragment").text
    assert "tool call" in first and "get_weather" in first and '"type": "tool_call"' not in first  # card, not raw JSON
