"""Logs page data: OTLP log records kept in the catalog for RETENTION_DAYS, plus (for admins) the live output of Docker containers.
Source is worked out from the resource: k8s.* -> Kubernetes, container.* -> Docker, anything else -> Hosts."""

from __future__ import annotations

import json
import re
import sqlite3
import time

from google.protobuf import json_format
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest

RETENTION_DAYS = 7
MAX_RECORDS_PER_REQUEST = 5000
SOURCES = ("kubernetes", "docker", "hosts")
LEVELS = ("debug", "info", "warn", "error")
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
        json_format.Parse(body, req, ignore_unknown_fields=True)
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


def store_records(db_path: str, project_id: int, rows: list[tuple], now: float | None = None) -> int:
    now = now if now is not None else time.time()
    c = sqlite3.connect(db_path, timeout=10)
    try:
        c.executemany("INSERT INTO log_records (project_id, ts_ns, level, source, service, body, attrs) VALUES (?,?,?,?,?,?,?)", [(project_id, *r) for r in rows])
        c.execute("DELETE FROM log_records WHERE project_id = ? AND ts_ns < ?", (project_id, int((now - RETENTION_DAYS * 86400) * 1e9)))
        c.commit()
    finally:
        c.close()
    return len(rows)


def query(store, project_id: int, source: str, level: str, q: str, since_ns: int, limit: int = 500, extra: list[dict] | None = None) -> list[dict]:
    """Newest first. ``extra`` rows (live Docker output) are merged in before filtering."""
    sql, args = "SELECT ts_ns, level, source, service, body FROM log_records WHERE project_id = ? AND ts_ns >= ?", [project_id, since_ns]
    if source in SOURCES:
        sql += " AND source = ?"; args.append(source)
    if level in LEVELS:
        sql += " AND level = ?"; args.append(level)
    if q:
        sql += " AND body LIKE ? ESCAPE '\\'"; args.append("%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
    sql += " ORDER BY ts_ns DESC LIMIT ?"; args.append(limit)
    with store.catalog() as c:
        rows = [dict(zip(("ts_ns", "level", "source", "service", "body"), r)) for r in c.execute(sql, args)]
    for e in extra or []:
        if e["ts_ns"] >= since_ns and (source not in SOURCES or e["source"] == source) and (level not in LEVELS or e["level"] == level) and (not q or q.lower() in e["body"].lower()):
            rows.append(e)
    rows.sort(key=lambda r: -r["ts_ns"])
    return rows[:limit]
