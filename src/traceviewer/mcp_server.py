"""A Model Context Protocol server over Streamable HTTP (JSON responses): coding agents (Claude Code, Cursor, Codex...) query
this project's traces, logs and metrics. Auth is the project's read token as a Bearer header, so every tool is read-only and
pinned to one project. Methods: initialize, notifications/*, ping, tools/list, tools/call."""

from __future__ import annotations

import json
import time

from . import sqlquery
from .store import Store

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "openlogfire", "version": "1"}
MAX_TEXT = 60_000

TOOLS = [
    {"name": "query", "description": "Run a read-only SQLite SELECT over this project's telemetry and return the rows as JSON. Tables: records (one row per span), "
                                     "traces (one row per trace), metrics (metric data points). Call `schema` first to see the columns.",
     "inputSchema": {"type": "object", "properties": {"sql": {"type": "string", "description": "One SELECT statement"},
                                                      "window": {"type": "string", "enum": list(sqlquery.WINDOWS), "default": "24h", "description": "How far back to look"}},
                     "required": ["sql"]}},
    {"name": "schema", "description": "The tables and columns `query` can read, with notes on JSON columns and time fields.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "find_exceptions", "description": "Recent exceptions grouped by type, message and service, newest first, with a trace id to open.",
     "inputSchema": {"type": "object", "properties": {"window": {"type": "string", "enum": list(sqlquery.WINDOWS), "default": "24h"},
                                                      "service": {"type": "string", "description": "Only this service (optional)"}}}},
    {"name": "get_trace", "description": "Every span of one trace (name, service, timing, status, attributes), in start order.",
     "inputSchema": {"type": "object", "properties": {"trace_id": {"type": "string", "description": "32 hex characters"}}, "required": ["trace_id"]}},
    {"name": "list_agents", "description": "GenAI agents seen in the window with runs, failures, tokens and cost.",
     "inputSchema": {"type": "object", "properties": {"window": {"type": "string", "enum": list(sqlquery.WINDOWS), "default": "7d"}}}},
    {"name": "trace_link", "description": "A link to open a trace in the openlogfire UI (give it to the user).",
     "inputSchema": {"type": "object", "properties": {"trace_id": {"type": "string"}}, "required": ["trace_id"]}},
]


class McpError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _rows(store: Store, project_id: int, sql: str, window: str, limit: int = 200) -> dict:
    r = sqlquery.run(store, project_id, sql, window if window in sqlquery.WINDOWS else "24h", limit)
    return {"columns": r["columns"], "rows": [dict(zip(r["columns"], row)) for row in r["rows"]], "truncated": r.get("truncated", False)}


def _text(obj) -> dict:
    s = obj if isinstance(obj, str) else json.dumps(obj, default=str, ensure_ascii=False)
    if len(s) > MAX_TEXT:
        s = s[:MAX_TEXT] + "\n... (cut; narrow the query or add LIMIT)"
    return {"content": [{"type": "text", "text": s}]}


def call_tool(store: Store, project_id: int, name: str, args: dict, ui_base: str) -> dict:
    args = args if isinstance(args, dict) else {}
    try:
        if name == "query":
            return _text(_rows(store, project_id, str(args.get("sql") or ""), str(args.get("window") or "24h")))
        if name == "schema":
            return _text(sqlquery.__doc__ or "")
        if name == "find_exceptions":
            svc = str(args.get("service") or "").replace("'", "''")
            where = f" AND service_name = '{svc}'" if svc else ""
            return _text(_rows(store, project_id, "SELECT coalesce(json_extract(attributes, '$.\"exception.type\"'), 'Error') AS type, "
                                                  "substr(coalesce(json_extract(attributes, '$.\"exception.message\"'), span_name), 1, 300) AS message, service_name, "
                                                  f"count(*) AS n, max(start_timestamp) AS last_seen, max(trace_id) AS trace_id FROM records WHERE is_exception = 1{where} "
                                                  "GROUP BY type, message, service_name ORDER BY last_seen DESC LIMIT 50", str(args.get("window") or "24h")))
        if name == "get_trace":
            tid = str(args.get("trace_id") or "").lower()
            if len(tid) != 32 or any(ch not in "0123456789abcdef" for ch in tid):
                raise McpError(-32602, "trace_id must be 32 hex characters")
            return _text(_rows(store, project_id, "SELECT span_id, parent_span_id, span_name, service_name, start_timestamp, duration_ms, is_exception, model, "
                                                  f"tokens_in, tokens_out, cost, attributes FROM records WHERE trace_id = '{tid}' ORDER BY start_ns", "all", 500))
        if name == "list_agents":
            return _text(_rows(store, project_id, "SELECT coalesce(json_extract(attributes, '$.\"gen_ai.agent.name\"'), replace(span_name, 'invoke_agent ', '')) AS agent, "
                                                  "count(DISTINCT trace_id) AS runs, sum(is_exception) AS failed, max(start_timestamp) AS last_run "
                                                  "FROM records WHERE kind = 'agent' GROUP BY agent ORDER BY runs DESC", str(args.get("window") or "7d")))
        if name == "trace_link":
            tid = str(args.get("trace_id") or "").lower()
            if len(tid) != 32 or any(ch not in "0123456789abcdef" for ch in tid):
                raise McpError(-32602, "trace_id must be 32 hex characters")
            return _text(f"{ui_base}/traces/{tid}")
    except sqlquery.QueryError as e:
        return {"content": [{"type": "text", "text": f"query error: {e}"}], "isError": True}
    raise McpError(-32602, f"unknown tool: {name}")


def handle(store: Store, project_id: int, msg, ui_base: str, on_session=None):
    """One JSON-RPC message (or a batch) -> the response object(s); None for notifications."""
    if isinstance(msg, list):
        out = [r for r in (handle(store, project_id, m, ui_base, on_session) for m in msg[:50]) if r is not None]
        return out or None
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return {"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None, "error": {"code": -32600, "message": "invalid request"}}
    mid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
    if "id" not in msg:  # notification (notifications/initialized, cancelled...): no answer
        return None
    try:
        if method == "initialize":
            want = params.get("protocolVersion")
            if on_session:
                on_session("initialize", params.get("clientInfo") or {})
            return {"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": want if want in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                                                            "capabilities": {"tools": {"listChanged": False}}, "serverInfo": SERVER_INFO,
                                                            "instructions": "Telemetry (traces, spans, logs, metrics) of one openlogfire project. Start with `schema`, then `query`."}}
        if method == "ping":
            return {"jsonrpc": "2.0", "id": mid, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
        if method == "tools/call":
            if on_session:
                on_session("call", {"tool": params.get("name")})
            return {"jsonrpc": "2.0", "id": mid, "result": call_tool(store, project_id, str(params.get("name") or ""), params.get("arguments") or {}, ui_base)}
        raise McpError(-32601, f"method not found: {method}")
    except McpError as e:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": e.code, "message": str(e)}}


def record_session(store: Store, project_id: int, session: str, kind: str, info: dict) -> None:
    """Dev Sessions: which MCP clients connected, when, and how many tool calls they made."""
    now = int(time.time())
    with store.catalog() as c:
        if kind == "initialize":
            c.execute("INSERT INTO mcp_sessions (project_id, session, client, client_version, started_at, last_at, calls) VALUES (?,?,?,?,?,?,0) "
                      "ON CONFLICT (project_id, session) DO UPDATE SET last_at = excluded.last_at",
                      (project_id, session, str(info.get("name") or "unknown")[:100], str(info.get("version") or "")[:50], now, now))
        else:
            c.execute("UPDATE mcp_sessions SET calls = calls + 1, last_at = ?, last_tool = ? WHERE project_id = ? AND session = ?",
                      (now, str(info.get("tool") or "")[:60], project_id, session))


def sessions(store: Store, project_id: int) -> list[dict]:
    with store.catalog() as c:
        return [dict(r) for r in c.execute("SELECT * FROM mcp_sessions WHERE project_id = ? ORDER BY last_at DESC LIMIT 100", (project_id,))]
