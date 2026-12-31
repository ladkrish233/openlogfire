"""Classify raw OTLP spans: semantic kind, promoted fields, tokens/cost, content split,
and trace-level session resolution (see GLOSSARY.md, spec #14)."""

from __future__ import annotations

import json
import re
from typing import Any

from .frameworks import adapt
from .models import Span

_OPS = {
    "invoke_agent": "agent", "create_agent": "agent",
    "chat": "llm", "text_completion": "llm", "generate_content": "llm",
    "execute_tool": "tool", "embeddings": "embedding", "retrieval": "retriever",
}
_VENDOR_KINDS = {
    "agent": "agent", "chain": "other", "llm": "llm", "tool": "tool",
    "retriever": "retriever", "embedding": "embedding", "workflow": "other",
}
_VENDOR_KEYS = ("langsmith.span.kind", "openinference.span.kind", "traceloop.span.kind")
_NAME_RULES = [
    (re.compile(r"\b(invoke_agent|agent)\b", re.I), "agent"),
    (re.compile(r"\b(execute_tool|tool)\b", re.I), "tool"),
    (re.compile(r"\b(retriev\w*|vector[_ ]search)\b", re.I), "retriever"),
    (re.compile(r"\bembed\w*", re.I), "embedding"),
    (re.compile(r"\b(chat|completion|llm|generate\w*)\b", re.I), "llm"),
]

# Heavy payload attribute -> content field. Moved out of `attributes`.
_CONTENT_KEYS = {
    "gen_ai.input.messages": "input", "gen_ai.system_instructions": "system",
    "gen_ai.output.messages": "output", "pydantic_ai.all_messages": "all_messages", "final_result": "output",
    "gen_ai.tool.call.arguments": "tool_arguments", "tool_arguments": "tool_arguments",
    "gen_ai.tool.call.result": "tool_result", "tool_response": "tool_result",
}

# USD per 1M tokens (in, out); matched by exact model name (dated snapshots reduce to the base name). shortcut: tiny static table,
# move to config when more models matter.
PRICES = {
    "gpt-4o-mini": (0.15, 0.60), "gpt-4o": (2.50, 10.00),
    "gpt-4.1-mini": (0.40, 1.60), "gpt-4.1-nano": (0.10, 0.40), "gpt-4.1": (2.00, 8.00),
}
# A dated snapshot suffix (gpt-4o-2024-08-06) still prices as its base model; any other
# suffix (gpt-4.1-mini under gpt-4.1) is a different model and must not match the shorter key.
_SNAPSHOT = re.compile(r"-\d{4}-\d{2}-\d{2}$")


_HTTP_NAME = re.compile(r"(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b|/")
_HTTP_KEYS = ("http.method", "http.request.method", "http.route", "url.path")


def _kind(attrs: dict[str, Any], name: str) -> str:
    if attrs.get("logfire.span_type") == "log":  # Logfire SDK logs and OTLP log records: kind 'log' in SQL, as in Logfire
        return "log"
    op = attrs.get("gen_ai.operation.name")
    if isinstance(op, str) and op in _OPS:  # non-hashable attrs (lists/dicts) must not raise
        return _OPS[op]
    for k in _VENDOR_KEYS:
        v = attrs.get(k)
        if isinstance(v, str) and v.lower() in _VENDOR_KINDS:
            return _VENDOR_KINDS[v.lower()]
    if _HTTP_NAME.match(name) or any(k in attrs for k in _HTTP_KEYS):  # a route like "POST /chat" is not an LLM call
        return "other"
    return next((k for rx, k in _NAME_RULES if rx.search(name)), "other")


def _cost(model: str | None, tin: int | None, tout: int | None) -> float | None:
    if not model or tin is None and tout is None:
        return None
    price = PRICES.get(_SNAPSHOT.sub("", model))
    if price is None:
        return None
    return ((tin or 0) * price[0] + (tout or 0) * price[1]) / 1e6


def _tokens(v: Any) -> int | None:
    """Token counts arrive as ints, numeric strings, or junk; junk becomes None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str) and v.strip().lstrip("-").isdigit():
        return int(v)
    return None


def _is_audio(k: str) -> bool:
    return "audio" in k.lower()


def _strip_audio(v: Any) -> Any:
    if isinstance(v, dict):
        if "audio" in str(v.get("type", "")).lower():
            return None
        return {k: _strip_audio(x) for k, x in v.items() if not _is_audio(k)}
    if isinstance(v, list):
        return [x for x in (_strip_audio(i) for i in v) if x is not None]
    return v


def _content_value(v: Any) -> Any:
    if isinstance(v, str) and v[:1] in "[{":
        try:
            return json.dumps(_strip_audio(json.loads(v)))
        except ValueError:
            pass
    return v


def normalize_span(span: Span, raw: Any) -> Span:
    """Per-span half of normalization. Session needs the whole trace: see resolve_sessions."""
    attrs: dict[str, Any] = json.loads(span.attributes or "{}")
    for k in [k for k in attrs if _is_audio(k)]:
        del attrs[k]
    content: dict[str, Any] = {}
    for k, field in _CONTENT_KEYS.items():
        if k in attrs:
            content[field] = _content_value(attrs.pop(k))
    fw, span.semantic_kind = adapt(attrs, _kind(attrs, span.name or ""))  # LangChain routes: payloads -> content
    content.update(fw)
    op = attrs.get("gen_ai.operation.name")
    span.operation_name = op if isinstance(op, str) else None
    model = attrs.get("gen_ai.response.model") or attrs.get("gen_ai.request.model") or attrs.get("llm.model_name")
    span.model = model if isinstance(model, str) else None
    # Leaf usage only; gen_ai.aggregated_usage.* stays in attributes, never promoted.
    span.tokens_in = _tokens(attrs.get("gen_ai.usage.input_tokens", attrs.get("gen_ai.usage.prompt_tokens", attrs.get("llm.token_count.prompt"))))
    span.tokens_out = _tokens(attrs.get("gen_ai.usage.output_tokens", attrs.get("gen_ai.usage.completion_tokens", attrs.get("llm.token_count.completion"))))
    span.cost = _cost(span.model, span.tokens_in, span.tokens_out)
    span.attributes = json.dumps(attrs)
    span.content = json.dumps(content) if content else None
    return span


_SESSION_KEYS = ("gen_ai.conversation.id", "session.id", "langfuse.session.id", "traceloop.association.properties.session_id",
                 "langsmith.metadata.session_id", "langsmith.metadata.thread_id")


def resolve_sessions(spans: list[Span]) -> list[Span]:
    """Set session_id on every span of each trace: root-most gen_ai.conversation.id,
    else root-most session.id, else None. Returns the spans whose value changed."""
    by_trace: dict[bytes, list[Span]] = {}
    for s in spans:
        by_trace.setdefault(s.trace_id, []).append(s)
    changed = []
    for group in by_trace.values():
        ids = {s.span_id: s for s in group}

        def depth(s: Span) -> int:
            d, seen = 0, set()
            while s.parent_span_id in ids and s.span_id not in seen:
                seen.add(s.span_id)
                s = ids[s.parent_span_id]
                d += 1
            return d

        # only spans whose text names a session key can supply one: skips parsing every span of a long trace
        order = sorted((s for s in group if s.attributes and any(k in s.attributes for k in _SESSION_KEYS)), key=lambda s: (depth(s), s.start_ns or 0))
        attrs = {s.span_id: json.loads(s.attributes) for s in order}
        sid = None
        for key in _SESSION_KEYS:
            sid = next((attrs[s.span_id][key] for s in order if attrs[s.span_id].get(key)), None)
            if sid:
                break
        for s in group:
            if s.session_id != sid:
                s.session_id = sid
                changed.append(s)
    return changed
