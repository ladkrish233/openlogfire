"""OTLP metrics: stored as flat points in the catalog, kept for RETENTION_DAYS. Gauges and sums store their value; histograms store
their mean (sum/count) and count. Enough for the Metrics page (latest value and a trend per metric)."""

from __future__ import annotations

import json
import sqlite3
import time

from google.protobuf import json_format
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest

RETENTION_DAYS = 7
MAX_POINTS_PER_REQUEST = 20000


def decode(body: bytes, is_json: bool) -> ExportMetricsServiceRequest:
    req = ExportMetricsServiceRequest()
    if is_json:
        json_format.Parse(body, req, ignore_unknown_fields=True)
    else:
        req.ParseFromString(body)
    return req


def _attrs(kvs) -> dict:
    return {kv.key: json_format.MessageToDict(kv.value) for kv in kvs}


def _num(p) -> float:
    return float(p.as_double if p.WhichOneof("value") == "as_double" else p.as_int)


def points(req) -> list[tuple]:
    """(name, unit, service, ts_ns, value, count, attrs_json) for every data point."""
    out: list[tuple] = []
    for rm in req.resource_metrics:
        service = next((kv.value.string_value for kv in rm.resource.attributes if kv.key == "service.name"), "")
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                kind = m.WhichOneof("data")
                if kind in ("gauge", "sum"):
                    for p in getattr(m, kind).data_points:
                        out.append((m.name, m.unit, service, p.time_unix_nano, _num(p), 1, json.dumps(_attrs(p.attributes))))
                elif kind in ("histogram", "exponential_histogram"):
                    for p in getattr(m, kind).data_points:
                        if p.count:
                            out.append((m.name, m.unit, service, p.time_unix_nano, p.sum / p.count, int(p.count), json.dumps(_attrs(p.attributes))))
                if len(out) >= MAX_POINTS_PER_REQUEST:
                    return out
    return out


def store_points(db_path: str, project_id: int, rows: list[tuple], now: float | None = None) -> int:
    now = now if now is not None else time.time()
    c = sqlite3.connect(db_path, timeout=10)
    try:
        c.executemany("INSERT INTO metric_points (project_id, name, unit, service, ts_ns, value, count, attrs) VALUES (?,?,?,?,?,?,?,?)",
                      [(project_id, *r) for r in rows])
        c.execute("DELETE FROM metric_points WHERE project_id = ? AND ts_ns < ?", (project_id, int((now - RETENTION_DAYS * 86400) * 1e9)))
        c.commit()
    finally:
        c.close()
    return len(rows)


def summary(store, project_id: int, since_ns: int) -> list[dict]:
    """One row per (metric, service): latest value, number of points, min/max."""
    with store.catalog() as c:
        rows = c.execute(
            """SELECT name, unit, service, count(*), min(value), max(value), max(ts_ns),
               (SELECT value FROM metric_points m2 WHERE m2.project_id = m.project_id AND m2.name = m.name AND m2.service = m.service
                ORDER BY ts_ns DESC LIMIT 1)
               FROM metric_points m WHERE project_id = ? AND ts_ns >= ? GROUP BY name, service ORDER BY name, service""", (project_id, since_ns)).fetchall()
    return [dict(zip(("name", "unit", "service", "n", "lo", "hi", "last_ns", "latest"), r)) for r in rows]


def series(store, project_id: int, name: str, since_ns: int, buckets: int = 60) -> list[float]:
    """Average value per time bucket for one metric (all services), oldest first; empty buckets are skipped."""
    with store.catalog() as c:
        pts = c.execute("SELECT ts_ns, value FROM metric_points WHERE project_id = ? AND name = ? AND ts_ns >= ? ORDER BY ts_ns", (project_id, name, since_ns)).fetchall()
    if not pts:
        return []
    lo, hi = pts[0][0], pts[-1][0]
    width = max((hi - lo) // buckets + 1, 1)
    acc: dict[int, list[float]] = {}
    for ts, v in pts:
        acc.setdefault((ts - lo) // width, []).append(v)
    return [sum(v) / len(v) for _, v in sorted(acc.items())]
