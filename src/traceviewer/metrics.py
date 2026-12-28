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


RESOURCE_KEYS = ("deployment.environment.name", "deployment.environment", "host.name", "k8s.cluster.name", "k8s.node.name", "k8s.namespace.name", "k8s.pod.name", "k8s.deployment.name")


def points(req) -> list[tuple]:
    """(name, unit, service, ts_ns, value, count, attrs_json) for every data point. Host and Kubernetes names from the resource ride along as ``resource.*`` attributes."""
    out: list[tuple] = []
    for rm in req.resource_metrics:
        service = next((kv.value.string_value for kv in rm.resource.attributes if kv.key == "service.name"), "")
        res = {f"resource.{kv.key}": kv.value.string_value for kv in rm.resource.attributes if kv.key in RESOURCE_KEYS and kv.value.string_value}
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                kind = m.WhichOneof("data")
                if kind in ("gauge", "sum"):
                    for p in getattr(m, kind).data_points:
                        out.append((m.name, m.unit, service, p.time_unix_nano, _num(p), 1, json.dumps({**_attrs(p.attributes), **res})))
                elif kind in ("histogram", "exponential_histogram"):
                    for p in getattr(m, kind).data_points:
                        if p.count:
                            out.append((m.name, m.unit, service, p.time_unix_nano, p.sum / p.count, int(p.count), json.dumps({**_attrs(p.attributes), **res})))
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
    """One row per (metric, service): latest value, number of points, min/max (in the picked environment, if any)."""
    from .sqlquery import env_attrs_clause
    ec, ea = env_attrs_clause("m.attrs")
    ec2, _ = env_attrs_clause("m2.attrs")
    with store.catalog() as c:
        rows = c.execute(
            f"""SELECT name, unit, service, count(*), min(value), max(value), max(ts_ns),
               (SELECT value FROM metric_points m2 WHERE m2.project_id = m.project_id AND m2.name = m.name AND m2.service = m.service{ec2}
                ORDER BY ts_ns DESC LIMIT 1)
               FROM metric_points m WHERE project_id = ? AND ts_ns >= ?{ec} GROUP BY name, service ORDER BY name, service""", (*ea, project_id, since_ns, *ea)).fetchall()
    return [dict(zip(("name", "unit", "service", "n", "lo", "hi", "last_ns", "latest"), r)) for r in rows]


def series(store, project_id: int, name: str, since_ns: int, buckets: int = 60) -> list[float]:
    """Average value per time bucket for one metric (all services), oldest first; empty buckets are skipped."""
    with store.catalog() as c:
        from .sqlquery import env_attrs_clause
        ec, ea = env_attrs_clause()
        pts = c.execute(f"SELECT ts_ns, value FROM metric_points WHERE project_id = ? AND name = ? AND ts_ns >= ?{ec} ORDER BY ts_ns", (project_id, name, since_ns, *ea)).fetchall()
    if not pts:
        return []
    lo, hi = pts[0][0], pts[-1][0]
    width = max((hi - lo) // buckets + 1, 1)
    acc: dict[int, list[float]] = {}
    for ts, v in pts:
        acc.setdefault((ts - lo) // width, []).append(v)
    return [sum(v) / len(v) for _, v in sorted(acc.items())]


def _plain(v):
    """OTLP attribute values come as {"stringValue": ...}; unwrap one level."""
    return next(iter(v.values()), "") if isinstance(v, dict) else v


def _scan(store, project_id: int, since_ns: int, where: str, args: tuple = ()) -> list[tuple]:
    with store.catalog() as c:
        from .sqlquery import env_attrs_clause
        ec, ea = env_attrs_clause()
        return c.execute(f"SELECT name, value, ts_ns, attrs FROM metric_points WHERE project_id = ? AND ts_ns >= ? AND {where}{ec} ORDER BY ts_ns", (project_id, since_ns, *args, *ea)).fetchall()


def _avg_last(vals: list[float], n: int = 5):
    tail = vals[-n:]
    return sum(tail) / len(tail) if tail else None


def hosts(store, project_id: int, since_ns: int) -> list[dict]:
    """One row per host.name: last seen, metric count, CPU and memory as 0-100 percentages when the usual system metrics are present
    (system.cpu.simple_utilization, or 1 - idle of system.cpu.utilization; system.memory.utilization with state used)."""
    by: dict[str, dict] = {}
    for name, value, ts, attrs in _scan(store, project_id, since_ns, "attrs LIKE '%resource.host.name%'"):
        a = json.loads(attrs)
        r = by.setdefault(str(_plain(a.get("resource.host.name", ""))), {"last_ns": 0, "points": 0, "simple": [], "idle": [], "mem": []})
        r["last_ns"] = max(r["last_ns"], ts)
        r["points"] += 1
        state = str(_plain(a.get("state", "")))
        if name == "system.cpu.simple_utilization":
            r["simple"].append(value)
        elif name == "system.cpu.utilization" and state == "idle":
            r["idle"].append(value)
        elif name == "system.memory.utilization" and state in ("", "used"):
            r["mem"].append(value)
    out = []
    for host, r in sorted(by.items()):
        simple, idle, mem = _avg_last(r["simple"]), _avg_last(r["idle"]), _avg_last(r["mem"])
        cpu = simple * 100 if simple is not None else (100 - idle * 100 if idle is not None else None)
        out.append({"host": host, "last_ns": r["last_ns"], "points": r["points"], "cpu": cpu, "mem": mem * 100 if mem is not None else None})
    return out


def k8s(store, project_id: int, since_ns: int) -> list[dict]:
    """One row per cluster: nodes, namespaces and pods seen, last seen."""
    rows = _scan(store, project_id, since_ns, "attrs LIKE '%resource.k8s.%'")
    by: dict[str, dict] = {}
    for _name, _v, ts, attrs in rows:
        a = {k: str(_plain(v)) for k, v in json.loads(attrs).items() if k.startswith("resource.k8s.")}
        c = by.setdefault(a.get("resource.k8s.cluster.name", "(no cluster name)"), {"cluster": "", "nodes": set(), "namespaces": set(), "pods": set(), "last_ns": 0})
        c["cluster"] = a.get("resource.k8s.cluster.name", "(no cluster name)")
        for key, field in (("resource.k8s.node.name", "nodes"), ("resource.k8s.namespace.name", "namespaces"), ("resource.k8s.pod.name", "pods")):
            if key in a:
                c[field].add(a[key])
        c["last_ns"] = max(c["last_ns"], ts)
    return sorted(({"cluster": c["cluster"], "nodes": len(c["nodes"]), "namespaces": len(c["namespaces"]), "pods": len(c["pods"]), "last_ns": c["last_ns"]} for c in by.values()), key=lambda r: r["cluster"])
