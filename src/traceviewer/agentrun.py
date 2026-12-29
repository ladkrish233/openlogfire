"""Pure view logic for the agent-run panel: conversation cards, service stats, usage, raw record."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any


def _loads(v: Any) -> Any:
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return None
    return v


def _text(v: Any) -> str:
    """Instruction/message payload (str, or a list of {type:text, content}) -> plain text."""
    v = _loads(v) if isinstance(v, str) and v[:1] in "[{" else v
    if isinstance(v, list):
        return "\n".join(p.get("content", "") if isinstance(p, dict) and isinstance(p.get("content"), str)
                         else json.dumps(p) for p in v)
    return v if isinstance(v, str) else "" if v is None else json.dumps(v)


def _val(v: Any) -> Any:
    """Tool args/results arrive as JSON text; parse when possible, else keep the string."""
    p = _loads(v) if isinstance(v, str) and v[:1] in "[{" else None
    return v if p is None else p


def conversation(all_messages: Any, system: Any = None, final: Any = None) -> list[dict]:
    """pydantic_ai.all_messages (+ system instructions, final_result) -> ordered cards:
    system, user, thinking, tool (call paired with its response by id), assistant."""
    msgs = _loads(all_messages)
    msgs = [m for m in msgs if isinstance(m, dict)] if isinstance(msgs, list) else []
    results = {p.get("id"): p for m in msgs for p in m.get("parts") or []
               if isinstance(p, dict) and p.get("type") == "tool_call_response"}
    cards: list[dict] = []
    if system:
        cards.append({"kind": "system", "text": _text(system)})
    used: set = set()
    for m in msgs:
        for p in m.get("parts") or []:
            if not isinstance(p, dict):
                continue
            t = p.get("type")
            if t == "text":
                cards.append({"kind": "assistant" if m.get("role") == "assistant" else "user",
                              "text": _text(p.get("content"))})
            elif t == "thinking":
                cards.append({"kind": "thinking", "text": _text(p.get("content"))})
            elif t == "tool_call":
                r = results.get(p.get("id"))
                used.add(p.get("id"))
                cards.append({"kind": "tool", "id": p.get("id"), "name": p.get("name") or "tool", "args": _val(p.get("arguments")),
                              "result": _val(r.get("result")) if r else None, "has_result": r is not None})
            elif t == "tool_call_response" and p.get("id") not in used and not any(
                    q.get("id") == p.get("id") for x in msgs for q in x.get("parts") or []
                    if isinstance(q, dict) and q.get("type") == "tool_call"):
                cards.append({"kind": "tool", "name": p.get("name") or "tool", "args": None,
                              "result": _val(p.get("result")), "has_result": True})
    final_text = _text(final) if final else ""
    if final_text and not (cards and cards[-1]["kind"] == "assistant" and final_text in cards[-1]["text"]):
        cards.append({"kind": "assistant", "text": final_text})
    return cards


AGENT_OPS = ("invoke_agent", "chat", "execute_tool", "embeddings", "text_completion", "generate_content", "create_agent")
AGENT_KINDS = ("agent", "llm", "tool", "retriever", "embedding")


def is_agent_span(s) -> bool:
    """The one agent-relevance rule: agent/llm/tool/retriever/embedding work, not HTTP or protocol plumbing."""
    return s.operation_name in AGENT_OPS or s.semantic_kind in AGENT_KINDS


_PROTOCOL = re.compile(r"^(MCP |initialize\b|notifications/|tools/|resources/|prompts/|server/|completion/|"
                       r"logging/|sampling/|roots/|ping$)")
_HTTP = re.compile(r"^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b")
_PLUMBING = re.compile(r"\bhttp (send|receive)$|^FastAPI\b")  # ASGI send/receive and FastAPI argument spans
_FRAMEWORK_SCOPE = re.compile(r"fastapi|starlette|asgi", re.I)


def is_noise(s, leaf: bool) -> bool:
    """The one noise rule: JSON-RPC/MCP protocol, plain HTTP spans, bare zero-duration leaves. Never errors,
    never spans carrying gen_ai attributes or agent work."""
    if s.error:
        return False
    name = s.name or ""
    if _PROTOCOL.search(name):  # FastMCP server spans carry gen_ai.tool.name but only mirror the real tool span
        return s.operation_name not in AGENT_OPS
    if "gen_ai." in (s.attributes or ""):
        return False
    if is_agent_span(s):
        return False
    if _HTTP.search(name) or _PLUMBING.search(name) or leaf and s.scope_name and "httpx" in s.scope_name:
        return True
    if s.scope_name and _FRAMEWORK_SCOPE.search(s.scope_name) or '"fastapi.' in (s.attributes or ""):
        return True
    return leaf and (s.end_ns is None or s.start_ns is None or s.end_ns == s.start_ns) and not s.attributes


def agent_name(spans) -> str | None:
    """Name of the agent run in a trace (gen_ai.agent.name, else the span name without `invoke_agent `), or None."""
    s = next((s for s in spans if s.operation_name == "invoke_agent"), None) or next((s for s in spans if s.semantic_kind == "agent"), None)
    if s is None:
        return None
    a = _loads(s.attributes) if s.attributes else None
    n = a.get("gen_ai.agent.name") if isinstance(a, dict) else None
    return n if isinstance(n, str) and n else (s.name or "").removeprefix("invoke_agent ").strip() or "agent run"


def pair_tool_call(messages: Any, call_id: str | None = None, name: str | None = None, nth: int = 0) -> dict | None:
    """Find a tool call in a pydantic_ai/gen_ai message list by id (else the nth call of that name) and
    return its parsed arguments and paired result."""
    msgs = _loads(messages)
    parts = [p for m in msgs if isinstance(m, dict) for p in m.get("parts") or [] if isinstance(p, dict)] \
        if isinstance(msgs, list) else []
    calls = [p for p in parts if p.get("type") == "tool_call" and (p.get("id") == call_id if call_id else p.get("name") == name)]
    if nth >= len(calls):
        return None
    c = calls[nth]
    r = next((p for p in parts if p.get("type") == "tool_call_response" and c.get("id") and p.get("id") == c["id"]), None)
    return {"args": _val(c.get("arguments")), "result": _val(r.get("result")) if r else None}


def _pct(sorted_vals: list[int], q: float) -> int:
    return sorted_vals[min(len(sorted_vals) - 1, int(len(sorted_vals) * q))] if sorted_vals else 0


def service_stats(spans: list, agent_only: bool = True) -> dict:
    """Requests, error rate, p50/p95 latency and a per-operation table. Agent services count agent work
    (invoke_agent/chat/execute_tool); any other service (as Logfire's card does) counts its top-level spans as requests and
    lists every operation except ASGI send/receive plumbing."""
    def dur(s):
        return (s.end_ns - s.start_ns) if s.end_ns is not None and s.start_ns is not None else 0
    if agent_only:
        spans = [s for s in spans if is_agent_span(s) and not is_noise(s, False)]
    else:
        spans = [s for s in spans if not _PLUMBING.search(s.name or "") and s.semantic_kind != "log"]  # logs are not requests (Logfire's card agrees)
        roots = [s for s in spans if not s.parent_span_id]
    by: dict[str, list] = {}
    for s in spans:
        by.setdefault(s.name or "(unnamed)", []).append(s)
    ops = []
    for name, ss in by.items():
        errs = [s for s in ss if s.error]
        ops.append({"name": name, "count": len(ss), "error_pct": round(100 * len(errs) / len(ss)),
                    "p95_ns": _pct(sorted(map(dur, ss)), 0.95),
                    "example": ss[0].span_id.hex(), "example_trace": ss[0].trace_id.hex(),
                    "latest_error": max(errs, key=lambda s: s.start_ns or 0).span_id.hex() if errs else None,
                    "latest_error_trace": max(errs, key=lambda s: s.start_ns or 0).trace_id.hex() if errs else None})
    ops.sort(key=lambda o: -o["count"])
    counted = spans if agent_only else roots
    d = sorted(map(dur, counted))
    n = len(counted)
    e = sum(bool(s.error) for s in counted)
    return {"requests": n, "errors": e, "error_rate": e / n if n else 0.0,
            "p50_ns": _pct(d, 0.5), "p95_ns": _pct(d, 0.95), "ops": ops, "trend": _trend(counted, dur)}


def _poly(vals: list[float], w: int = 100, h: int = 22) -> str:
    """SVG polyline points for a small trend line; empty when there is nothing to draw."""
    if len(vals) < 2:
        return ""
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    return " ".join(f"{i * w / (len(vals) - 1):.1f},{h - 2 - (v - lo) / span * (h - 4):.1f}" for i, v in enumerate(vals))


def _trend(spans: list, dur, buckets: int = 24) -> dict:
    """Per-time-bucket requests, error rate, p50 and p95 as polylines (for the Service card)."""
    starts = [s.start_ns for s in spans if s.start_ns is not None]
    if len(starts) < 2:
        return {}
    lo, hi = min(starts), max(starts)
    width = max((hi - lo) // buckets + 1, 1)
    groups: dict[int, list] = {}
    for s in spans:
        if s.start_ns is not None:
            groups.setdefault((s.start_ns - lo) // width, []).append(s)
    keys = sorted(groups)
    return {"requests": _poly([len(groups[k]) for k in keys]),
            "error_rate": _poly([sum(bool(s.error) for s in groups[k]) / len(groups[k]) for k in keys]),
            "p50": _poly([_pct(sorted(map(dur, groups[k])), 0.5) or 0 for k in keys]),
            "p95": _poly([_pct(sorted(map(dur, groups[k])), 0.95) or 0 for k in keys])}


def _n(v: Any) -> int | None:
    try:
        return int(float(v)) if not isinstance(v, bool) and v is not None else None
    except (TypeError, ValueError):
        return None


def _cost(s) -> float | None:
    if s.cost is not None:
        return s.cost
    a = _loads(s.attributes) if s.attributes else None
    v = a.get("operation.cost") if isinstance(a, dict) else None
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def usage(span, attrs: dict, llm_spans: list) -> dict:
    """Token/cost summary. Agent spans use gen_ai.aggregated_usage.*, others the leaf gen_ai.usage.*;
    cost and the per-model table come from the llm spans passed in (descendants, or the span itself)."""
    pre = "gen_ai.aggregated_usage." if span.semantic_kind == "agent" and any(
        k.startswith("gen_ai.aggregated_usage.") for k in attrs) else "gen_ai.usage."
    g = lambda *ks: next((_n(attrs[pre + k]) for k in ks if _n(attrs.get(pre + k)) is not None), None)  # noqa: E731
    models: dict[str, dict] = {}
    cost = None
    for s in llm_spans:
        c = _cost(s)
        if c is not None:
            cost = (cost or 0) + c
        m = models.setdefault(s.model or "unknown", {"model": s.model or "unknown", "calls": 0, "input": 0, "output": 0, "cost": None})
        m["calls"] += 1
        m["input"] += s.tokens_in or 0
        m["output"] += s.tokens_out or 0
        if c is not None:
            m["cost"] = (m["cost"] or 0) + c
    # An agent span with no own usage (LangChain routes) sums its llm descendants.
    own = span.semantic_kind != "agent"
    tin = span.tokens_in if own or span.tokens_in is not None else sum(m["input"] for m in models.values()) or None
    tout = span.tokens_out if own or span.tokens_out is not None else sum(m["output"] for m in models.values()) or None
    return {"input": g("input_tokens", "prompt_tokens") if g("input_tokens", "prompt_tokens") is not None else tin,
            "output": g("output_tokens", "completion_tokens") if g("output_tokens", "completion_tokens") is not None else tout,
            "cache_read": g("cache_read.input_tokens", "details.cache_read_tokens"),
            "cache_write": g("cache_creation.input_tokens", "details.cache_write_tokens"),
            "thinking": g("details.reasoning_tokens"), "cost": cost, "models": list(models.values())}


def _iso(ns: int | None) -> str | None:
    return None if ns is None else datetime.fromtimestamp(ns / 1e9, timezone.utc).isoformat().replace("+00:00", "Z")


def flat_record(span, attrs: dict, resource: Any) -> dict:
    """Logfire-style flattened record for the Raw Data tab."""
    dur = (span.end_ns - span.start_ns) / 1e9 if span.end_ns is not None and span.start_ns is not None else None
    r = {
        "created_at": _iso(span.received_at * 1_000_000 if span.received_at else None),  # received_at is ms
        "start_timestamp": _iso(span.start_ns), "end_timestamp": _iso(span.end_ns),
        "trace_id": span.trace_id.hex(), "span_id": span.span_id.hex(), "kind": "span",
        "level": "error" if span.error else "info",
        "parent_span_id": span.parent_span_id.hex() if span.parent_span_id else None,
        "span_name": span.name, "message": attrs.get("logfire.msg") or span.name,
        "is_exception": bool(span.error), "exception_type": attrs.get("exception.type"),
        "otel_scope_name": span.scope_name, "service_name": span.service_name,
        "gen_ai_operation_name": span.operation_name, "gen_ai_request_model": attrs.get("gen_ai.request.model") or span.model,
        "gen_ai_usage_input_tokens": span.tokens_in, "gen_ai_usage_output_tokens": span.tokens_out,
        "operation_cost": span.cost if span.cost is not None else attrs.get("operation.cost"),
        "duration": dur, "otel_status_code": {1: "OK", 2: "ERROR"}.get(span.status or 0, "UNSET"),
        "attributes": attrs,
    }
    if isinstance(resource, dict):
        r["otel_resource_attributes"] = resource
    return {k: v for k, v in r.items() if v is not None}
