"""SQL assistant for the workbench: a plain-English question becomes one SELECT, written by a model from this project's gateway.
The answer only fills the editor. Running it goes through the same read-only sandbox as any query, so a wrong or hostile answer cannot write."""

from __future__ import annotations

import json
import os
import re

from . import sqlquery
from .gateway import Gateway, GatewayError

MAX_QUESTION = 1000


class SqlAiError(ValueError):
    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


def _schema() -> str:
    return (f"records(one row per span): {', '.join(sqlquery.RECORDS_COLUMNS)}, attributes (JSON text), resource (JSON text)\n"
            f"traces(one row per trace): {', '.join(sqlquery.TRACES_COLUMNS)}\n"
            "metrics(one row per metric data point): metric_name, unit, service_name, recorded_ns, recorded_timestamp, scalar_value, point_count, attributes")


def messages(question: str) -> list[dict]:
    return [{"role": "system", "content": (
        "You write one SQLite SELECT query for an observability tool and answer with the SQL only, no explanation and no markdown.\n"
        "Tables:\n" + _schema() + "\n"
        "Rules: read only; times are nanoseconds since the epoch in *_ns columns, durations are milliseconds (duration_ms); read JSON with "
        "json_extract(attributes, '$.\"key.with.dots\"'); kind is one of llm, agent, tool, other; add a LIMIT of at most 200 unless the user asks for an aggregate.")},
        {"role": "user", "content": question}]


def extract_sql(text: str) -> str:
    m = re.search(r"```(?:sql)?\s*(.*?)```", text, re.S | re.I)
    sql = (m.group(1) if m else text).strip().rstrip(";").strip()
    if not sql or sql.split(None, 1)[0].lower() not in ("select", "with"):
        raise SqlAiError("the model did not return a SELECT query; try rephrasing the question")
    if len(sql) > sqlquery.MAX_SQL:
        raise SqlAiError("the generated query is too long")
    return sql


REASONING_ROOM = 4000  # reasoning models (o-series, Qwen, DeepSeek R1) spend max_tokens on thinking before the answer


def _complete(gw: Gateway, project_id: int, model: str, msgs: list[dict], max_tokens: int = 600) -> str:
    raw = json.dumps({"model": model, "messages": msgs, "temperature": 0, "max_tokens": max_tokens + REASONING_ROOM}).encode()
    try:
        r = gw.handle(project_id, "chat/completions", raw, {"user": "sql-assistant"})
        data = json.loads(r.body or b"{}")
        if r.status >= 400:
            raise SqlAiError((data.get("error") or {}).get("message", f"the model answered HTTP {r.status}") if isinstance(data, dict) else "the model call failed", 502)
        choice = data["choices"][0]
        text = choice["message"].get("content") or ""
    except GatewayError as e:
        raise SqlAiError(str(e), 502) from None
    except (KeyError, IndexError, TypeError, AttributeError, json.JSONDecodeError):
        raise SqlAiError("the model returned an unexpected answer", 502) from None
    if not text.strip():
        why = "it ran out of tokens while thinking" if choice.get("finish_reason") == "length" else "it returned an empty answer"
        raise SqlAiError(f"{model} wrote no answer: {why}. Try again or pick another model.", 502)
    return text


def default_model(gw: Gateway, project_id: int) -> str:
    """The model the built-in assistants (SQL, agent optimizer, log summary) use: OPENLOGFIRE_SQL_AI_MODEL or the first Gateway model."""
    try:
        names = gw.model_names(project_id)
    except GatewayError as e:
        raise SqlAiError(str(e), 409) from None
    model = os.environ.get("OPENLOGFIRE_SQL_AI_MODEL", "").strip() or (names[0] if names else "")
    if not model:
        raise SqlAiError("add a model on the Gateway page first (or set OPENLOGFIRE_SQL_AI_MODEL)", 409)
    return model


def generate(gw: Gateway, project_id: int, question: str) -> dict:
    question = (question or "").strip()
    if not question:
        raise SqlAiError("ask a question first")
    if len(question) > MAX_QUESTION:
        raise SqlAiError(f"a question is limited to {MAX_QUESTION} characters")
    model = default_model(gw, project_id)
    return {"sql": extract_sql(_complete(gw, project_id, model, messages(question))), "model": model}


def condition(gw: Gateway, project_id: int, command: str) -> dict:
    """Live view agent command: a plain-English filter ("errors from checkout in the last runs") becomes one SQL condition
    over the records table, the same thing a user can type in the Live search box."""
    command = (command or "").strip()
    if not command:
        raise SqlAiError("type what you want to see first")
    if len(command) > MAX_QUESTION:
        raise SqlAiError(f"a command is limited to {MAX_QUESTION} characters")
    model = default_model(gw, project_id)
    msgs = [{"role": "system", "content": (
        "You turn a request into ONE SQLite boolean condition for the WHERE clause of a query over this table, and answer with the condition only "
        "(no WHERE keyword, no SELECT, no explanation, no markdown):\n"
        f"records(one row per span): {', '.join(sqlquery.RECORDS_COLUMNS)}, attributes (JSON text), resource (JSON text)\n"
        "Read JSON with json_extract(attributes, '$.\"key.with.dots\"'). kind is one of llm, agent, tool, other. is_exception is 0 or 1. "
        "duration_ms is milliseconds. Time ranges are chosen elsewhere: do not filter on time.")},
        {"role": "user", "content": command}]
    text = _complete(gw, project_id, model, msgs, max_tokens=300)
    m = re.search(r"```(?:sql)?\s*(.*?)```", text, re.S | re.I)
    cond = (m.group(1) if m else text).strip().rstrip(";").strip()
    cond = re.sub(r"^\s*where\s+", "", cond, flags=re.I)
    if not cond or ";" in cond or re.match(r"\s*(select|with)\b", cond, re.I) or len(cond) > 2000:
        raise SqlAiError("the model did not return a filter condition; try rephrasing")
    return {"sql": cond, "model": model}
