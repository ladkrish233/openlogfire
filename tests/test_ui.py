"""UI pages at the HTTP seam against a temp store (ticket #20)."""

import json

import pytest
from fastapi.testclient import TestClient

from traceviewer.app import create_app
from traceviewer.config import Config
from traceviewer.models import Span
from traceviewer.store import Store


def tid(n):
    return n.to_bytes(16, "big")


def sid(n):
    return n.to_bytes(8, "big")


def span(t, s, parent=None, **kw):
    d = dict(name=f"span{s}", start_ns=t * 1000 + s, end_ns=t * 1000 + s + 10,
             service_name="svc-a", error=False)
    d.update(kw)
    return Span(trace_id=tid(t), span_id=sid(s), parent_span_id=sid(parent) if parent else None, **d)


CONTENT = json.dumps({
    "messages": [{"role": "system", "content": "be nice"}, {"role": "user", "content": "hello <b>"},
                 {"role": "assistant", "content": "hi there"}],
    "tool_calls": [{"name": "search", "args": {"q": "x"}, "result": "found it"}],
})
ATTRS = json.dumps({"exception.type": "ValueError", "exception.message": "boom",
                    "exception.stacktrace": "Traceback: line 1", "custom.key": "rawval"})


@pytest.fixture
def client(tmp_path):
    store = Store(tmp_path / "t.db")
    store.upsert_spans(1, [
        span(1, 1, name="root1", semantic_kind="agent"),
        span(1, 2, parent=1, name="llm call", model="gpt-x", tokens_in=11, tokens_out=22,
             cost=0.5, content=CONTENT, semantic_kind="llm"),
        span(1, 3, parent=1, name="tool", error=True, attributes=ATTRS),
        span(1, 4, parent=2, name="nested"),
        span(2, 5, name="root2", service_name="svc-b", semantic_kind="agent", resource=json.dumps({"deployment.environment.name": "staging"})),
        span(3, 6, name="root3", service_name="svc-c", resource=json.dumps({"deployment.environment": "prod"})),
        span(4, 7, name="root4", service_name="svc-d", resource="not json"),
    ])
    yield TestClient(create_app(Config(db_path=str(tmp_path / "t.db")), store=store))
    store.close()


def test_live_page_has_toolbar_histogram_and_collapsed_roots(client):
    html = client.get("/?all=0").text
    for h in ('id="q"', 'id="range"', 'id="filter"', 'id="hist-svg"', 'id="collapse"', 'id="live"', 'id="nodata"'):
        assert h in html
    assert "root1" in html and "root2" in html and '<option>svc-b</option>' in html
    assert html.count('data-parent=') == 3  # children are server-rendered but start hidden
    assert html.count('class="row hidden"') == 3 and html.count('class="row"') == 2
    assert 'data-errors="1"' in html and 'data-svcs="svc-a"' in html
    assert 'data-theme="dark"' in client.get("/?theme=dark").text and "data-theme" not in html


def test_span_page_llm_first(client):
    html = client.get(f"/traces/{tid(1).hex()}/spans/{sid(2).hex()}").text
    for s in ("system", "be nice", "assistant", "hi there", "search", "found it",
              "gpt-x", "11", "22", "0.5"):
        assert s in html
    assert "hello &lt;b&gt;" in html  # escaped
    assert "Pretty" in html and "Tool calls" in html and 'class="jt"' in html


def test_span_page_exception_and_raw_attrs(client):
    html = client.get(f"/traces/{tid(1).hex()}/spans/{sid(3).hex()}").text
    assert "ValueError" in html and "boom" in html and "Traceback: line 1" in html
    assert "custom.key" in html and "rawval" in html
    assert client.get(f"/traces/{tid(1).hex()}/spans/{sid(9).hex()}").status_code == 404


def test_static_served(client):
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/app.css").status_code == 200


def test_span_fragment_has_no_page_chrome(client):
    r = client.get(f"/traces/{tid(1).hex()}/spans/{sid(2).hex()}/fragment")
    assert r.status_code == 200
    assert "gpt-x" in r.text and "hi there" in r.text and "<html" not in r.text
    assert client.get(f"/traces/{tid(1).hex()}/spans/{sid(9).hex()}/fragment").status_code == 404


def test_trace_page_has_side_panel(client):
    html = client.get(f"/traces/{tid(1).hex()}").text
    assert 'id="panel"' in html and 'id="handle"' in html and 'role="separator"' in html
    assert f'data-fragment="/o/local/p/default/traces/{tid(1).hex()}/spans/{sid(2).hex()}/fragment"' in html


TRAJ = json.dumps({"system": "sys prompt", "input": "what is x?", "output": "x is 1"})
TOOLC = json.dumps({"tool_arguments": json.dumps({"q": "find"}), "tool_result": "ok"})


@pytest.fixture
def traj_client(tmp_path):
    store = Store(tmp_path / "t.db")
    store.upsert_spans(1, [
        span(7, 1, name="agent run", semantic_kind="agent"),
        span(7, 2, parent=1, name="chat", semantic_kind="llm", model="m1", tokens_in=5,
             tokens_out=6, content=TRAJ),
        span(7, 3, parent=1, name="search tool", semantic_kind="tool", content=TOOLC, error=True),
        span(7, 4, parent=1, name="chat 2", semantic_kind="llm", tokens_in=7, tokens_out=8),
        span(7, 5, name="other agent", semantic_kind="agent"),
    ])
    yield TestClient(create_app(Config(db_path=str(tmp_path / "t.db")), store=store))
    store.close()


def test_trace_page_is_one_plain_span_tree(traj_client):
    html = traj_client.get(f"/traces/{tid(7).hex()}").text
    assert html.count('class="row"') == 5 and html.count('class="bar"') == 5  # trace page starts expanded
    assert "Turn 1" not in html and "turn-head" not in html
    for kind in ("agent", "llm", "tool"):
        assert f'class="k k-{kind}' in html
    assert '<span class="sub">m1</span>' in html  # model muted after the name
    assert "what is x?" not in html  # message content stays behind the side panel
    assert html.count('data-error="true"') == 1 and 'class="box err" data-n="3"' in html  # red +N: a child errored
    assert html.count('class="pill llm"') == 2 and "&sum; &#8599;12 &#8601;14" in html  # parent sums descendants
    assert f'data-fragment="/o/local/p/default/traces/{tid(7).hex()}/spans/{sid(3).hex()}/fragment"' in html
    assert f'data-parent="{sid(1).hex()}"' in html and 'aria-expanded="true"' in html


def test_span_detail_header_pills_tabs_and_facts(client):
    html = client.get(f"/traces/{tid(1).hex()}/spans/{sid(2).hex()}/fragment").text
    for s in ("class=\"mlabel\">message</span><h1>llm call</h1>", "service_name", "trace_id", "span_id", "otel_scope_name", "Span took", "Latency p95", "Operations",
              "Details", "Raw Data", "Pretty", "JSON", 'class="facts"', "Attributes"):
        assert s in html
    assert "Exception Traceback" not in html  # as in Logfire, that tab is there only when the span has an exception
    assert "Exception Traceback" in client.get(f"/traces/{tid(1).hex()}/spans/{sid(3).hex()}/fragment").text
    assert 'class="card system"' in html and 'class="card user"' in html and 'class="card assistant"' in html
    assert "<details class=\"tool\"" in html and 'class="banner"' not in html
    assert 'data-act="close"' in html
    err = client.get(f"/traces/{tid(1).hex()}/spans/{sid(3).hex()}/fragment").text
    assert 'class="banner">exception' in err and "ValueError" in err and "Traceback: line 1" in err
    assert "4 items" in err  # attributes tree
    assert 'data-act="close"' not in client.get(f"/traces/{tid(1).hex()}/spans/{sid(3).hex()}").text


@pytest.fixture
def session_client(tmp_path):
    store = Store(tmp_path / "s.db")
    store.upsert_spans(1, [
        span(1, 1, name="agent run", semantic_kind="agent", session_id="conv-1"),
        span(1, 2, parent=1, name="chat a", semantic_kind="llm", session_id="conv-1"),
        span(2, 3, name="agent run", semantic_kind="agent", session_id="conv-1"),
        span(2, 4, parent=3, name="chat b", semantic_kind="llm", session_id="conv-1"),
        span(3, 5, name="other", session_id="conv-2"),
    ])
    cfg = Config(db_path=str(tmp_path / "s.db"), embed_origins=("http://app.dev.localhost",))
    yield TestClient(create_app(cfg, store=store))
    store.close()


def test_session_embed_shows_every_turn_of_the_conversation_without_a_top_bar(session_client):
    r = session_client.get("/sessions/conv-1/embed")
    assert r.status_code == 200
    html = r.text
    assert "chat a" in html and "chat b" in html and "other" not in html
    assert html.count('class="grp"') == 2  # one block per trace
    assert 'class="top"' not in html
    assert f"/traces/{tid(1).hex()}/spans/{sid(2).hex()}/fragment" in html
    assert f"/traces/{tid(2).hex()}/spans/{sid(4).hex()}/fragment" in html


def test_session_embed_may_be_framed_only_by_the_configured_origins(session_client):
    r = session_client.get("/sessions/conv-1/embed")
    assert r.headers["content-security-policy"] .startswith("frame-ancestors http://app.dev.localhost;")
    assert "x-frame-options" not in r.headers


def test_session_embed_theme_param_pins_the_theme(session_client):
    assert 'data-theme="dark"' in session_client.get("/sessions/conv-1/embed?theme=dark").text
    assert "data-theme" not in session_client.get("/sessions/conv-1/embed?theme=x").text


def test_session_embed_of_a_conversation_without_traces_waits_for_them(session_client):
    r = session_client.get("/sessions/nope/embed")
    assert r.status_code == 200 and "No trace yet" in r.text


def test_noise_spans_are_absent_and_kept_children_promoted_unless_show_all(tmp_path):
    store = Store(tmp_path / "n.db")
    store.upsert_spans(1, [
        span(1, 1, name="invoke_agent", semantic_kind="agent", session_id="c"),
        span(1, 2, parent=1, name="MCP send tools/list", session_id="c"),
        span(1, 3, parent=2, name="chat x", semantic_kind="llm", session_id="c"),
        span(1, 4, parent=1, name="GET", session_id="c"),
        span(2, 5, name="PUT", session_id="d"),
        span(3, 6, name="GET /health", session_id="e")])
    c = TestClient(create_app(Config(db_path=str(tmp_path / "n.db")), store=store))
    html = c.get("/sessions/c/embed").text
    assert "MCP send" not in html and ">GET<" not in html and "data-noise" not in html
    assert 'class="box" data-n="1"' in html and f'data-parent="{sid(1).hex()}"' in html  # chat promoted under the agent
    assert 'id="f-all"' in html and "Show all spans" in html
    full = c.get("/sessions/c/embed?all=1").text
    assert "MCP send tools/list" in full and ">GET<" in full and full.count('data-noise="true"') == 2
    assert "PUT" not in c.get("/?all=0").text and "GET /health" not in c.get("/?all=0").text  # standalone non-agent traces vanish
    assert "PUT" in c.get("/?all=1").text
    assert "PUT" in c.get(f"/traces/{tid(2).hex()}").text  # a direct link still renders (no agent span: nothing hidden)
    store.close()


def test_tool_rows_read_as_the_tool_name_with_a_tool_pill(tmp_path):
    store = Store(tmp_path / "tl.db")
    store.upsert_spans(1, [
        span(1, 1, name="invoke_agent Test", semantic_kind="agent", operation_name="invoke_agent"),
        span(1, 2, parent=1, name="execute_tool list_reminders", semantic_kind="tool", operation_name="execute_tool")])
    c = TestClient(create_app(Config(db_path=str(tmp_path / "tl.db")), store=store))
    html = c.get("/").text
    assert ">list_reminders</a>" in html and "execute_tool list_reminders<" not in html and 'class="pill tool"' in html
    assert f'data-auto="{sid(1).hex()}"' in c.get(f"/traces/{tid(1).hex()}").text  # one agent run: auto-select it
    store.close()


def test_tool_panel_shows_name_args_result_error_and_pairs_from_the_conversation(tmp_path):
    msgs = json.dumps([
        {"role": "assistant", "parts": [{"type": "tool_call", "id": "c9", "name": "list_checkins", "arguments": '{"user": "k"}'}]},
        {"role": "user", "parts": [{"type": "tool_call_response", "id": "c9", "name": "list_checkins", "result": '{"items": [1, 2]}'}]}])
    store = Store(tmp_path / "tp.db")
    store.upsert_spans(1, [
        span(1, 1, name="invoke_agent Test", semantic_kind="agent", operation_name="invoke_agent",
             content=json.dumps({"all_messages": msgs})),
        span(1, 2, parent=1, name="execute_tool list_checkins", semantic_kind="tool", operation_name="execute_tool", error=True,
             attributes=json.dumps({"gen_ai.tool.call.id": "c9", "gen_ai.tool.name": "list_checkins",
                                    "exception.type": "KeyError", "exception.stacktrace": "Traceback: kaboom"})),
        span(1, 3, parent=1, name="execute_tool own", semantic_kind="tool", operation_name="execute_tool",
             content=json.dumps({"tool_arguments": '{"a": 1}', "tool_result": "plain text"}))])
    c = TestClient(create_app(Config(db_path=str(tmp_path / "tp.db")), store=store))
    html = c.get(f"/traces/{tid(1).hex()}/spans/{sid(2).hex()}/fragment").text
    assert "list_checkins" in html and "Arguments" in html and "&#34;user&#34;" in html and "items" in html
    assert "KeyError" in html and "Traceback: kaboom" in html and 'class="tabs"' not in html
    own = c.get(f"/traces/{tid(1).hex()}/spans/{sid(3).hex()}/fragment").text
    assert "plain text" in own and "&#34;a&#34;" in own
    chat = c.get(f"/traces/{tid(1).hex()}/spans/{sid(1).hex()}/fragment").text
    assert 'class="tcard err"' in chat  # the failed tool span marks its card
    store.close()


AGENT_ATTRS = json.dumps({"gen_ai.operation.name": "invoke_agent", "logfire.msg": "agent run",
                          "gen_ai.aggregated_usage.input_tokens": 120, "gen_ai.aggregated_usage.output_tokens": 9})
AGENT_CONTENT = json.dumps({
    "all_messages": json.dumps([
        {"role": "user", "parts": [{"type": "text", "content": "refund policy?"}]},
        {"role": "assistant", "parts": [{"type": "thinking", "content": ""},
         {"type": "tool_call", "id": "c1", "name": "search_knowledge", "arguments": '{"query": "refund"}'}]},
        {"role": "user", "parts": [{"type": "tool_call_response", "id": "c1", "name": "search_knowledge", "result": "30 days"}]},
        {"role": "assistant", "parts": [{"type": "text", "content": "Thirty days."}]}]),
    "system": '[{"type":"text","content":"be kind"}]', "output": "Thirty days."})


@pytest.fixture
def agent_client(tmp_path):
    store = Store(tmp_path / "a.db")
    store.upsert_spans(1, [
        span(9, 1, name="invoke_agent agent", semantic_kind="agent", operation_name="invoke_agent",
             attributes=AGENT_ATTRS, content=AGENT_CONTENT, service_name="demo-agent", scope_name="pydantic-ai"),
        span(9, 2, parent=1, name="chat m", semantic_kind="llm", model="m1", tokens_in=100, tokens_out=9, cost=0.01,
             service_name="demo-agent"),
        span(9, 3, parent=1, name="boom", error=True, service_name="demo-agent")])
    yield TestClient(create_app(Config(db_path=str(tmp_path / "a.db")), store=store))
    store.close()


def test_agent_span_tabs_cards_metrics_raw_and_service_card(agent_client):
    base = f"/traces/{tid(9).hex()}/spans/{sid(1).hex()}"
    html = agent_client.get(base + "/fragment").text
    for t in ("Agent Run", "Metrics", "Raw Data", "Details"):
        assert t in html
    assert "Exception Traceback" not in html
    assert html.index("System") < html.index("refund policy?") < html.index("Thinking") < html.index("search_knowledge") < html.index("30 days") < html.index("Thirty days.")
    assert "Input tokens" in html and "$0.010000" in html and "Search keys and values" in html
    assert "Operations" in html and "chat m" in html and "boom" not in html.split("Operations")[1].split("</table>")[0]
    assert "4 items" in html and 'data-view="py"' in html
    # invariant: pages without the fragment never carry span content
    assert "refund policy?" not in agent_client.get("/").text
    assert "refund policy?" not in agent_client.get(f"/traces/{tid(9).hex()}").text


def test_view_shows_a_repeated_system_prompt_once():
    from traceviewer.ui import _view

    sys_parts = [{"role": "system", "parts": [{"type": "text", "content": "Be brief."}]}]
    user = [{"role": "user", "parts": [{"type": "text", "content": "hi"}]}]
    msgs = _view({"system": "Be brief.", "input": sys_parts + user}, None, {})["messages"]
    assert [m["role"] for m in msgs] == ["system", "user"]
    other = _view({"system": "Be brief.", "input": [{"role": "system", "parts": [{"type": "text", "content": "Other."}]}]}, None, {})["messages"]
    assert [m["content"] for m in other] == ["Be brief.", "Other."]  # a different system message is kept


def test_view_lifts_tool_calls_and_results_out_of_the_text():
    from traceviewer.ui import _view

    call = {"role": "assistant", "parts": [{"type": "text", "content": "checking"},
                                           {"type": "tool_call", "tool": {"id": "c1", "name": "get_weather", "arguments": {"city": "Paris"}}}]}
    res = {"role": "tool", "parts": [{"type": "tool_call_response", "id": "c1", "result": "18C"}]}
    msgs = _view({"input": [call, res]}, None, {})["messages"]
    assert msgs[0]["content"] == "checking" and msgs[0]["calls"] == [{"name": "get_weather", "args": {"city": "Paris"}}]
    assert msgs[1]["content"] == "" and msgs[1]["results"] == [{"result": "18C"}] and "calls" not in msgs[1]
    flat = _view({"output": [{"role": "assistant", "parts": ["plain", 7]}]}, None, {})["messages"][0]  # non-dict parts must not crash
    assert "plain" in flat["content"] and "calls" not in flat


def test_view_lifts_reasoning_into_a_thinking_block():
    from traceviewer.ui import _view

    a = {"role": "assistant", "parts": [{"type": "thinking", "content": "step one"}, {"type": "reasoning", "text": "step two"}, {"type": "text", "content": "answer"}]}
    b = {"role": "assistant", "content": "ok", "reasoning_content": "deepseek style"}
    c = {"role": "assistant", "parts": [{"type": "thinking", "content": ""}, {"type": "text", "content": "plain"}]}
    msgs = _view({"output": [a, b, c]}, None, {})["messages"]
    assert msgs[0]["thinking"] == "step one\n\nstep two" and msgs[0]["content"] == "answer"
    assert msgs[1]["thinking"] == "deepseek style" and "thinking" not in msgs[2]


def test_span_panel_renders_the_thinking_block_escaped(tmp_path):
    store = Store(tmp_path / "t.db")
    content = json.dumps({"messages": [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a", "reasoning_content": "<i>hmm</i>"}]})
    store.upsert_spans(1, [span(1, 1, name="chat", semantic_kind="llm", model="m", content=content)])
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db")), store=store))
    html = c.get(f"/traces/{tid(1).hex()}/spans/{sid(1).hex()}").text
    assert '<details class="cvthink"><summary>Thinking</summary>' in html and "&lt;i&gt;hmm&lt;/i&gt;" in html and "<i>hmm</i>" not in html
    store.close()


def test_live_groups_carry_their_environment(client):
    html = client.get("/?all=1").text
    assert 'data-envs="staging"' in html and 'data-envs="prod"' in html and 'data-envs=""' in html


def test_live_offers_load_more_when_a_full_page_was_returned(tmp_path):
    store = Store(tmp_path / "t.db")
    store.upsert_spans(1, [span(t, t, name=f"root{t}", semantic_kind="agent") for t in range(1, 71)])
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db")), store=store))
    first = c.get("/").text
    assert first.count('class="grp"') == 60 and 'data-more="120"' in first and "Load 60 more" in first
    more = c.get("/?n=120").text
    assert more.count('class="grp"') == 70 and "data-more" not in more  # all 70 fit: nothing left to load
    assert c.get("/?n=999999").status_code == 200 and c.get("/?n=-5").text.count('class="grp"') == 60  # clamped
    store.close()


def test_4xx_responses_paint_the_row_and_its_parent_badge_orange(tmp_path):
    store = Store(tmp_path / "w.db")
    store.upsert_spans(1, [span(1, 1), span(1, 2, parent=1, attributes='{"http.response.status_code": 404}'),
                           span(2, 3, attributes='{"http.response.status_code": 200}'), span(2, 4, parent=3)])
    c = TestClient(create_app(Config(db_path=str(tmp_path / "w.db")), store=store))
    html = c.get("/?all=1").text
    assert html.count('class="box warn"') == 1 and ' warn"' in html and 'class="box err"' not in html
    store.close()
