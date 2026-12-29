"""Logs page data: OTLP log records kept in the catalog for RETENTION_DAYS, plus (for admins) the live output of Docker containers.
Source is worked out from the resource: k8s.* -> Kubernetes, container.* -> Docker, anything else -> Hosts."""

from __future__ import annotations

import json
import re
import sqlite3
import time

from google.protobuf import json_format
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

RETENTION_DAYS = 7
MAX_RECORDS_PER_REQUEST = 5000
SOURCES = ("kubernetes", "docker", "hosts")
LEVELS = ("debug", "info", "warn", "error")
_NUM = {"debug": 5, "info": 9, "warn": 13, "error": 17}  # OTel severity numbers
_ERR = re.compile(r"\b(error|err|fatal|critical|panic|exception|traceback)\b", re.I)
_WARN = re.compile(r"\b(warn|warning)\b", re.I)
_DEBUG = re.compile(r"\b(debug|trace)\b", re.I)


def level_of_text(text: str) -> str:
    return "error" if _ERR.search(text[:300]) else "warn" if _WARN.search(text[:300]) else "debug" if _DEBUG.search(text[:300]) else "info"


def level_of_number(n: int, text: str = "") -> str:
    if n >= 17:
        return "error"
    if n >= 13:
        return "warn"
    if n >= 9:
        return "info"
    if n >= 1:
        return "debug"
    return level_of_text(text) if text else "info"


def decode(body: bytes, is_json: bool) -> ExportLogsServiceRequest:
    req = ExportLogsServiceRequest()
    if is_json:
        from .ingest import _hex_ids_to_b64
        doc = json.loads(body)
        _hex_ids_to_b64(doc)  # OTLP/JSON ids are hex: a log's traceId must land in the same trace as its spans
        json_format.ParseDict(doc, req, ignore_unknown_fields=True)
    else:
        req.ParseFromString(body)
    return req


def _body(v) -> str:
    which = v.WhichOneof("value")
    if which == "string_value":
        return v.string_value
    return json.dumps(json_format.MessageToDict(v), ensure_ascii=False) if which else ""


def records(req) -> list[tuple]:
    """(ts_ns, level, source, service, body, attrs_json) per log record."""
    out: list[tuple] = []
    for rl in req.resource_logs:
        res = {kv.key: json_format.MessageToDict(kv.value) for kv in rl.resource.attributes}
        flat = {k: next(iter(v.values()), "") for k, v in res.items()}
        service = str(flat.get("service.name", "") or "")
        source = "kubernetes" if any(k.startswith("k8s.") for k in flat) else "docker" if any(k.startswith("container.") for k in flat) else "hosts"
        for sl in rl.scope_logs:
            for r in sl.log_records:
                text = _body(r.body)
                ts = r.time_unix_nano or r.observed_time_unix_nano or int(time.time() * 1e9)
                level = level_of_number(r.severity_number, text) if r.severity_number else (r.severity_text.lower() if r.severity_text.lower() in LEVELS else level_of_text(text))
                attrs = {kv.key: next(iter(json_format.MessageToDict(kv.value).values()), "") for kv in r.attributes}
                out.append((ts, level, source, service or str(flat.get("host.name", "")), text[:20000], json.dumps({**{f"resource.{k}": v for k, v in flat.items()}, **attrs})))
                if len(out) >= MAX_RECORDS_PER_REQUEST:
                    return out
    return out


def as_spans(req) -> ExportTraceServiceRequest:
    """Each log record as a zero-length span marked as a log (as the Logfire SDK sends its own logs), so logs show in Live,
    in traces and in SQL like Logfire's records. A record logged inside a span becomes that span's child; one with no
    trace gets a trace of its own."""
    import os
    out = ExportTraceServiceRequest()
    n = 0
    for rl in req.resource_logs:
        rs = out.resource_spans.add()
        rs.resource.CopyFrom(rl.resource)
        for sl in rl.scope_logs:
            ss = rs.scope_spans.add()
            ss.scope.CopyFrom(sl.scope)
            for r in sl.log_records:
                if n >= MAX_RECORDS_PER_REQUEST:
                    return out
                n += 1
                text = _body(r.body)
                ts = r.time_unix_nano or r.observed_time_unix_nano or time.time_ns()
                sp = ss.spans.add(trace_id=r.trace_id if len(r.trace_id) == 16 and any(r.trace_id) else os.urandom(16), span_id=os.urandom(8),
                                  name=(text or r.event_name or "log")[:500], start_time_unix_nano=ts, end_time_unix_nano=ts)
                if len(r.span_id) == 8 and any(r.span_id):
                    sp.parent_span_id = r.span_id
                sp.attributes.extend(r.attributes)
                st = r.severity_text.lower()
                level = r.severity_number or _NUM[st if st in LEVELS else level_of_text(text)]  # same rule as records()
                for k, v in (("logfire.span_type", "log"), ("logfire.msg", text[:20000])):
                    a = sp.attributes.add(key=k)
                    a.value.string_value = v
                a = sp.attributes.add(key="logfire.level_num")
                a.value.int_value = level  # an error-level log is coloured as an error but is not an exception (as in Logfire)
    return out


def store_records(db_path: str, project_id: int, rows: list[tuple], now: float | None = None) -> int:
    now = now if now is not None else time.time()
    c = sqlite3.connect(db_path, timeout=10)
    try:
        c.executemany("INSERT INTO log_records (project_id, ts_ns, level, source, service, body, attrs) VALUES (?,?,?,?,?,?,?)", [(project_id, *r) for r in rows])
        c.execute("DELETE FROM log_records WHERE project_id = ? AND ts_ns < ?", (project_id, int((now - RETENTION_DAYS * 86400) * 1e9)))
        c.commit()
    finally:
        c.close()
    from . import chstore
    chstore.mirror(project_id, rows, "logs")  # no-op unless CLICKHOUSE_URL is set
    return len(rows)


def _where(project_id: int, source: str, level: str, q: str, since_ns: int, until_ns: int | None) -> tuple[str, list]:
    sql, args = "project_id = ? AND ts_ns >= ?", [project_id, since_ns]
    if until_ns is not None:
        sql += " AND ts_ns < ?"; args.append(until_ns)
    if source in SOURCES:
        sql += " AND source = ?"; args.append(source)
    if level in LEVELS:
        sql += " AND level = ?"; args.append(level)
    if q:
        sql += " AND body LIKE ? ESCAPE '\\'"; args.append("%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
    from .sqlquery import env_attrs_clause
    ec, ea = env_attrs_clause()  # the sidebar's Environment picker
    return sql + ec, args + ea


def query(store, project_id: int, source: str, level: str, q: str, since_ns: int, limit: int = 500, extra: list[dict] | None = None,
          until_ns: int | None = None) -> list[dict]:
    """Newest first. ``extra`` rows (live Docker output) are merged in before filtering. Each row carries its attributes."""
    where, args = _where(project_id, source, level, q, since_ns, until_ns)
    with store.catalog() as c:
        rows = []
        for r in c.execute(f"SELECT ts_ns, level, source, service, body, attrs FROM log_records WHERE {where} ORDER BY ts_ns DESC LIMIT ?", [*args, limit]):
            try:
                attrs = json.loads(r[5]) if r[5] else {}
            except ValueError:
                attrs = {}
            rows.append({"ts_ns": r[0], "level": r[1], "source": r[2], "service": r[3], "body": r[4], "attrs": attrs if isinstance(attrs, dict) else {}})
    for e in extra or []:
        if e["ts_ns"] >= since_ns and (until_ns is None or e["ts_ns"] < until_ns) and (source not in SOURCES or e["source"] == source) \
                and (level not in LEVELS or e["level"] == level) and (not q or q.lower() in e["body"].lower()):
            rows.append({"attrs": {}, **e})
    rows.sort(key=lambda r: -r["ts_ns"])
    return rows[:limit]


def histogram(store, project_id: int, source: str, level: str, q: str, since_ns: int, until_ns: int, buckets: int = 60) -> list[dict]:
    """Counts per time bucket (oldest first), split into errors, warnings and the rest, for the timeline strip."""
    step = max(1, (until_ns - since_ns) // buckets)
    out = [{"t": since_ns + i * step, "error": 0, "warn": 0, "other": 0} for i in range(buckets)]
    where, args = _where(project_id, source, level, q, since_ns, until_ns)
    with store.catalog() as c:
        for b, lvl, n in c.execute(f"SELECT (ts_ns - ?) / ? AS b, level, count(*) FROM log_records WHERE {where} GROUP BY b, level", [since_ns, step, *args]):
            if 0 <= b < buckets:
                out[b]["error" if lvl == "error" else "warn" if lvl == "warn" else "other"] += n
    return out


def summarize_prompt(rows: list[dict]) -> list[dict]:
    lines = [f"{time.strftime('%H:%M:%S', time.gmtime(r['ts_ns'] / 1e9))} {r['level'].upper():5} {r.get('service') or r['source']}: {r['body'][:300]}" for r in rows]
    return [{"role": "system", "content": "You summarize application and infrastructure logs for an on-call engineer. In at most 8 short bullet points: what is "
                                          "happening, the errors and warnings that matter (with counts and the services involved), and what to look at first. "
                                          "Only state what the logs show."},
            {"role": "user", "content": "Logs, newest first:\n" + "\n".join(lines)}]
