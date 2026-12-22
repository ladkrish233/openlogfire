"""Agent-run view logic: all_messages -> cards, service stats, usage."""

import json

from traceviewer.agentrun import conversation, is_agent_span, is_noise, pair_tool_call, service_stats, usage
from traceviewer.models import Span

MSGS = [
    {"role": "user", "parts": [{"type": "text", "content": "find refund policy"}]},
    {"role": "assistant", "finish_reason": "tool_call", "parts": [
        {"type": "thinking", "content": ""},
        {"type": "tool_call", "id": "c1", "name": "search_knowledge", "arguments": '{"query": "refund"}'}]},
    {"role": "user", "parts": [{"type": "tool_call_response", "id": "c1", "name": "search_knowledge",
                                 "result": "30 days"}]},
    {"role": "assistant", "finish_reason": "stop", "parts": [{"type": "text", "content": "30 days."}]},
]


def test_cards_in_order_with_tool_result_paired():
    cards = conversation(json.dumps(MSGS), system='[{"type":"text","content":"be kind"}]', final="30 days.")
    assert [c["kind"] for c in cards] == ["system", "user", "thinking", "tool", "assistant"]
    assert cards[0]["text"] == "be kind"
    assert cards[2]["text"] == ""
    assert cards[3]["name"] == "search_knowledge" and cards[3]["args"] == {"query": "refund"}
    assert cards[3]["result"] == "30 days"
    assert cards[4]["text"] == "30 days."


def test_final_result_appended_when_missing_and_bad_input_is_empty():
    cards = conversation(MSGS[:1], final="done")
    assert [c["kind"] for c in cards] == ["user", "assistant"]
    assert conversation("not json") == [] and conversation(None) == []


def _s(n, name, dur, err=False, svc="a", **kw):
    return Span(trace_id=b"t", span_id=bytes([n]), name=name, start_ns=0, end_ns=dur, error=err, service_name=svc,
                **{"semantic_kind": "agent", **kw})


def test_service_stats_counts_errors_percentiles_and_operations():
    spans = [_s(i, "op", d * 1_000_000) for i, d in enumerate(range(1, 101))] + [_s(200, "bad", 5, err=True)]
    st = service_stats(spans)
    assert st["requests"] == 101 and st["errors"] == 1
    assert round(st["error_rate"], 4) == round(1 / 101, 4)
    assert st["p50_ns"] == 50_000_000 and st["p95_ns"] == 95_000_000
    ops = {o["name"]: o for o in st["ops"]}
    assert ops["op"]["count"] == 100 and ops["bad"]["error_pct"] == 100
    assert ops["bad"]["latest_error"] == bytes([200]).hex() and ops["op"]["example"]


def test_service_stats_counts_agent_operations_only():
    spans = [_s(1, "invoke_agent A", 10, operation_name="invoke_agent"), _s(2, "chat m", 20, semantic_kind="llm"),
             _s(3, "execute_tool t", 30, err=True, semantic_kind="tool"),
             _s(4, "PUT", 99, semantic_kind="other"), _s(5, "MCP send tools/list", 99, semantic_kind="other"),
             _s(6, "tools/list", 99, semantic_kind="tool")]
    st = service_stats(spans)
    assert st["requests"] == 3 and st["errors"] == 1 and st["p95_ns"] == 30
    assert sorted(o["name"] for o in st["ops"]) == ["chat m", "execute_tool t", "invoke_agent A"]


def _x(name, **kw):
    return Span(trace_id=b"t", span_id=b"\x01", name=name, start_ns=0, end_ns=kw.pop("end", 5), **kw)


def test_is_agent_span_by_operation_or_kind():
    assert is_agent_span(_x("x", operation_name="execute_tool"))
    assert is_agent_span(_x("x", semantic_kind="retriever"))
    assert not is_agent_span(_x("PUT", semantic_kind="other"))
    assert not is_agent_span(_x("x"))


import pytest  # noqa: E402


@pytest.mark.parametrize("name,kw,leaf,noise", [
    ("MCP send server/discover", {}, True, True),
    ("MCP send tools/call get_messages", {}, False, True),
    ("tools/list", {"semantic_kind": "tool"}, True, True),
    ("notifications/initialized", {}, True, True),
    ("initialize", {}, True, True),
    ("POST", {}, True, True),
    ("GET", {}, False, True),  # a plain HTTP span goes even with children: they are promoted
    ("HEAD", {}, True, True),
    ("POST", {"semantic_kind": "llm"}, True, False),
    ("invoke_agent Test", {"semantic_kind": "agent"}, False, False),
    ("execute_tool x", {"operation_name": "execute_tool"}, True, False),
    ("MCP send tools/list", {"error": True}, True, False),
    ("GET", {"error": True}, True, False),
    ("tools/call get_messages", {"attributes": '{"gen_ai.tool.name":"x"}'}, False, True),
    ("tools/call x", {"operation_name": "execute_tool"}, True, False),
    ("plumbing", {"attributes": '{"gen_ai.tool.name":"x"}'}, True, False),
    ("plumbing", {"end": 0}, True, True),
    ("plumbing", {"end": 0, "attributes": '{"a":1}'}, True, False),
    ("compact_messages", {}, True, False),
])
def test_is_noise(name, kw, leaf, noise):
    assert is_noise(_x(name, **kw), leaf) is noise


def test_pair_tool_call_by_id_then_by_name_and_occurrence():
    assert pair_tool_call(MSGS, "c1") == {"args": {"query": "refund"}, "result": "30 days"}
    assert pair_tool_call(MSGS, None, "search_knowledge") == {"args": {"query": "refund"}, "result": "30 days"}
    assert pair_tool_call(MSGS, "zzz") is None and pair_tool_call(MSGS, None, "search_knowledge", 1) is None
    assert pair_tool_call("garbage", "c1") is None


def test_usage_prefers_aggregated_on_agent_and_sums_cost_per_model():
    agent = Span(trace_id=b"t", span_id=b"a", semantic_kind="agent", tokens_in=1)
    kids = [Span(trace_id=b"t", span_id=b"c", semantic_kind="llm", model="m1", tokens_in=10, tokens_out=2, cost=0.5),
            Span(trace_id=b"t", span_id=b"d", semantic_kind="llm", model="m1", tokens_in=5, tokens_out=1,
                 attributes='{"operation.cost": 0.25}')]
    u = usage(agent, {"gen_ai.aggregated_usage.input_tokens": "32", "gen_ai.aggregated_usage.output_tokens": 7,
                      "gen_ai.aggregated_usage.cache_read.input_tokens": 20,
                      "gen_ai.aggregated_usage.details.reasoning_tokens": 3}, kids)
    assert (u["input"], u["output"], u["cache_read"], u["thinking"]) == (32, 7, 20, 3)
    assert u["cost"] == 0.75
    assert u["models"] == [{"model": "m1", "calls": 2, "input": 15, "output": 3, "cost": 0.75}]


def test_final_result_not_repeated_when_the_last_assistant_text_already_has_it():
    cards = conversation(json.dumps(MSGS), final="30 days")  # MSGS ends with "30 days."
    assert [c["kind"] for c in cards].count("assistant") == 1


def test_service_stats_trend_has_a_line_per_stat_when_spans_spread_over_time():
    spans = [Span(trace_id=b"t", span_id=bytes([i]), name="op", start_ns=i * 1_000_000_000, end_ns=i * 1_000_000_000 + (i + 1) * 1_000_000,
                  error=i % 5 == 0, service_name="svc", semantic_kind="agent") for i in range(1, 60)]
    t = service_stats(spans)["trend"]
    assert set(t) == {"requests", "error_rate", "p50", "p95"} and all(len(p.split()) >= 2 for p in t.values())
    assert service_stats(spans[:1])["trend"] == {}  # one span: nothing to draw
