"""Agent pages like Logfire's: runs with their first question and final answer, the agent's info (system prompt, tools,
models), metrics over time, a custom icon per agent, and the optimizer (a gateway model reviews recent runs and suggests a
prompt change; nothing here changes the running agent)."""

from __future__ import annotations

import json
import re
import time
import zlib

from . import sqlquery
from .agentrun import conversation
from .store import Store

PALETTE = (210, 160, 30, 280, 0, 120, 330, 190)  # hues the icon picker offers
MAX_RUNS_SHOWN = 50
OPT_RUNS = 20


class AgentError(ValueError):
    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


def _lit(name: str) -> str:
    return name.replace("'", "''")


def name_match(name: str) -> str:
    return f"coalesce(json_extract(attributes, '$.\"gen_ai.agent.name\"'), replace(span_name, 'invoke_agent ', '')) = '{_lit(name)}'"


def runs_sql(name: str) -> str:
    """One row per run (trace) of this agent, newest first, with the agent span and the model it called."""
    return f"""SELECT t.trace_id AS trace_id, a.span_id AS span_id, t.start_ns AS start_ns, t.duration_ms AS duration_ms, t.cost AS cost,
  t.tokens_in AS tokens_in, t.tokens_out AS tokens_out, t.error_count AS errors, t.session_id AS session_id,
  (SELECT r.model FROM records r WHERE r.trace_id = t.trace_id AND r.kind = 'llm' AND r.model IS NOT NULL LIMIT 1) AS model
FROM (SELECT trace_id, min(span_id) AS span_id FROM records WHERE kind = 'agent' AND {name_match(name)} GROUP BY trace_id) a
JOIN traces t ON t.trace_id = a.trace_id ORDER BY t.start_ns DESC"""


def _rows(store: Store, project_id: int, sql: str, window: str) -> list[dict]:
    r = sqlquery.run(store, project_id, sql, window, sqlquery.MAX_ROWS, internal=True)
    return [dict(zip(r["columns"], x)) for x in r["rows"]]


def runs(store: Store, project_id: int, name: str, window: str) -> list[dict]:
    return _rows(store, project_id, runs_sql(name), window)


def _content(store: Store, project_id: int, trace_hex: str, span_hex: str) -> tuple[dict, dict]:
    """(content JSON, attributes) of the agent span."""
    raw = store.get_span_content(project_id, bytes.fromhex(trace_hex), bytes.fromhex(span_hex))
    try:
        cj = json.loads(raw) if raw else {}
    except ValueError:
        cj = {}
    spans = store.get_trace(project_id, bytes.fromhex(trace_hex))
    span = next((s for s in spans if s.span_id.hex() == span_hex), None)
    try:
        attrs = json.loads(span.attributes) if span and span.attributes else {}
    except ValueError:
        attrs = {}
    return (cj if isinstance(cj, dict) else {}), (attrs if isinstance(attrs, dict) else {})


def _messages(cj: dict, attrs: dict):
    msgs = cj.get("all_messages", attrs.get("pydantic_ai.all_messages"))
    if isinstance(msgs, str):
        try:
            msgs = json.loads(msgs)
        except ValueError:
            msgs = None
    return msgs


def run_summary(store: Store, project_id: int, run: dict) -> dict:
    """The run's first user message and last assistant reply (what Logfire's Runs table shows)."""
    cj, attrs = _content(store, project_id, run["trace_id"], run["span_id"])
    cards = conversation(_messages(cj, attrs), None, cj.get("output", attrs.get("final_result")))
    first = next((c["text"] for c in cards if c["kind"] == "user"), "")
    last = next((c["text"] for c in reversed(cards) if c["kind"] == "assistant"), "")
    return {"question": (first or "").strip()[:300], "answer": (last or "").strip()[:300]}


def info(store: Store, project_id: int, name: str, window: str, latest: dict | None) -> dict:
    """System prompt (from the newest run), the models and tools the agent used, and its framework."""
    system = ""
    if latest:
        cj, attrs = _content(store, project_id, latest["trace_id"], latest["span_id"])
        system = cj.get("system", attrs.get("gen_ai.system_instructions")) or ""
        if not isinstance(system, str):
            system = json.dumps(system, ensure_ascii=False, indent=2)
    traces = f"SELECT trace_id FROM records WHERE kind = 'agent' AND {name_match(name)}"
    tools = _rows(store, project_id, f"""SELECT coalesce(json_extract(attributes, '$."gen_ai.tool.name"'), replace(span_name, 'execute_tool ', '')) AS tool,
  count(*) AS calls, sum(is_exception) AS errors, round(avg(duration_ms), 1) AS avg_ms FROM records WHERE kind = 'tool' AND trace_id IN ({traces})
  GROUP BY tool ORDER BY calls DESC""", window)
    models = _rows(store, project_id, f"""SELECT model, coalesce(json_extract(attributes, '$."gen_ai.provider.name"'), json_extract(attributes, '$."gen_ai.system"'),
  json_extract(attributes, '$."llm.provider"'), json_extract(attributes, '$."llm.system"'), 'unknown') AS provider, count(*) AS calls,
  sum(tokens_in) AS tokens_in, sum(tokens_out) AS tokens_out, sum(cost) AS cost FROM records WHERE kind = 'llm' AND trace_id IN ({traces})
  GROUP BY model, provider ORDER BY calls DESC""", window)
    meta = _rows(store, project_id, f"SELECT scope_name, service_name FROM records WHERE kind = 'agent' AND {name_match(name)} LIMIT 1", window)
    return {"system": system, "tools": tools, "models": models, "scope": meta[0]["scope_name"] if meta else "", "service": meta[0]["service_name"] if meta else ""}


def series(runs_: list[dict], bucket_s: int) -> dict:
    """Per-bucket runs, cost, cost per run, average duration and errors, oldest first: [(t_seconds, value)]."""
    b: dict[int, list] = {}
    for r in runs_:
        k = int((r["start_ns"] or 0) / 1e9) // bucket_s * bucket_s
        x = b.setdefault(k, [0, 0.0, 0.0, 0])
        x[0] += 1
        x[1] += r["cost"] or 0
        x[2] += r["duration_ms"] or 0
        x[3] += 1 if r["errors"] else 0
    keys = sorted(b)
    return {"runs": [(k, b[k][0]) for k in keys], "cost": [(k, b[k][1]) for k in keys],
            "cost_per_run": [(k, b[k][1] / b[k][0]) for k in keys], "latency": [(k, b[k][2] / b[k][0] / 1000) for k in keys],
            "errors": [(k, b[k][3]) for k in keys]}


# -- icons ----------------------------------------------------------------------------------------------
def default_icon(name: str) -> dict:
    parts = [p for p in name.replace("-", " ").replace("_", " ").split() if p]
    initials = ("".join(p[0] for p in parts[:2]) or name[:2] or "A").upper()
    return {"icon": initials, "hue": zlib.crc32((name or "?").encode()) % 360, "custom": False}


def icons(store: Store, project_id: int) -> dict[str, dict]:
    with store.catalog() as c:
        return {r[0]: {"icon": r[1], "hue": r[2], "custom": True} for r in c.execute("SELECT agent, icon, color FROM agent_icons WHERE project_id = ?", (project_id,))}


def icon_for(store: Store, project_id: int, name: str) -> dict:
    return icons(store, project_id).get(name) or default_icon(name)


def set_icon(store: Store, project_id: int, name: str, icon: str, hue) -> None:
    icon = (icon or "").strip()
    if not name or len(name) > 300:
        raise AgentError("unknown agent")
    try:
        hue = int(hue)
    except (TypeError, ValueError):
        raise AgentError("pick a color") from None
    with store.catalog() as c:
        if not icon:  # empty = back to the default initials and color
            c.execute("DELETE FROM agent_icons WHERE project_id = ? AND agent = ?", (project_id, name))
            return
        if len(icon) > 4:
            raise AgentError("an icon is one emoji or up to two letters")
        c.execute("INSERT INTO agent_icons (project_id, agent, icon, color) VALUES (?, ?, ?, ?) ON CONFLICT (project_id, agent) DO UPDATE SET icon = excluded.icon, color = excluded.color",
                  (project_id, name, icon, hue % 360))


# -- optimizer ------------------------------------------------------------------------------------------
def optimizations(store: Store, project_id: int, name: str) -> list[dict]:
    with store.catalog() as c:
        return [dict(r) for r in c.execute("SELECT * FROM agent_optimizations WHERE project_id = ? AND agent = ? ORDER BY id DESC LIMIT 20", (project_id, name))]


def optimize(store: Store, project_id: int, name: str, complete, model: str, author: str | None = None) -> dict:
    """Review the newest OPT_RUNS runs with ``complete(model, messages) -> text`` and store the findings and the suggested
    system prompt. ``complete`` is the gateway call (injected so tests do not need a model)."""
    recent = runs(store, project_id, name, "30d")[:OPT_RUNS]
    if not recent:
        raise AgentError("this agent has no runs in the last 30 days", 404)
    lines = []
    for r in recent:
        s = run_summary(store, project_id, r)
        lines.append(f"- {'FAILED' if r['errors'] else 'ok'} | {round((r['duration_ms'] or 0) / 1000, 1)}s | user: {s['question'][:200]!r} | agent: {s['answer'][:200]!r}")
    system = info(store, project_id, name, "30d", recent[0])["system"]
    prompt = [{"role": "system", "content": "You review an AI agent's recent runs. Answer in two parts separated by a line '---'. Part 1: up to five concrete "
                                            "problems you see (failures, wrong or unhelpful answers, slow runs), one per line starting with '- '. Part 2: a "
                                            "revised system prompt that would fix them. Be specific; do not invent facts that are not in the runs."},
              {"role": "user", "content": f"Agent: {name}\n\nCurrent system prompt:\n{system or '(none recorded)'}\n\nRecent runs (newest first):\n" + "\n".join(lines)}]
    text = complete(model, prompt) or ""
    findings, _, suggestion = text.partition("---")
    # models like to title part 2 ("**Revised system prompt**"); the suggestion is meant to be copied as-is
    suggestion = re.sub(r"^\s*(#+\s*|\*\*)?(revised|suggested|new|improved)?\s*system prompt\s*:?\s*(\*\*)?\s*\n", "", suggestion.strip(), flags=re.I)
    findings = re.sub(r"^\s*(#+\s*|\*\*)?(part 1|findings|problems)[^\n]*\n", "", findings.strip(), flags=re.I)
    row = {"agent": name, "model": model, "runs": len(recent), "findings": findings.strip()[:8000], "suggestion": suggestion.strip()[:12000], "author": author,
           "created_at": int(time.time())}
    with store.catalog() as c:
        row["id"] = c.execute("INSERT INTO agent_optimizations (project_id, agent, model, runs, findings, suggestion, author, created_at) VALUES (?,?,?,?,?,?,?,?)",
                              (project_id, name, model, row["runs"], row["findings"], row["suggestion"], author, row["created_at"])).lastrowid
    return row
