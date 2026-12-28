"""Fleet: who is sending data. SDK clients come from span resources (telemetry.sdk.*, telemetry.distro.*, host.name);
Collectors from their own otelcol_* metrics. Read-only: remote configuration (OpAMP policies) is not offered."""

from __future__ import annotations

import time

from . import sqlquery
from .store import Store

SDK_SQL = """SELECT service_name AS service,
  json_extract(resource, '$."telemetry.sdk.name"') AS sdk, json_extract(resource, '$."telemetry.sdk.version"') AS sdk_version,
  json_extract(resource, '$."telemetry.sdk.language"') AS language, json_extract(resource, '$."telemetry.distro.name"') AS distro,
  json_extract(resource, '$."telemetry.distro.version"') AS distro_version, json_extract(resource, '$."host.name"') AS host,
  json_extract(resource, '$."service.version"') AS service_version,
  count(*) AS spans, sum(is_exception) AS errors, max(start_ns) AS last_ns, min(start_ns) AS first_ns
FROM records GROUP BY service, sdk, sdk_version, language, distro, distro_version, host ORDER BY last_ns DESC"""
COLLECTOR_METRICS = ("otelcol_receiver_accepted_spans", "otelcol_receiver_refused_spans", "otelcol_exporter_sent_spans",
                     "otelcol_exporter_send_failed_spans")


REMOVE_AFTER = {"1h": "1 hour", "6h": "6 hours", "24h": "1 day", "7d": "7 days", "30d": "30 days", "90d": "90 days"}


def remove_after(store: Store, project_id: int) -> str:
    """Settings > Disconnected hosts: hosts and clients silent longer than this leave the inventory (Logfire's default is 90 days)."""
    with store.catalog() as c:
        r = c.execute("SELECT remove_after FROM fleet_settings WHERE project_id = ?", (project_id,)).fetchone()
    return r[0] if r and r[0] in REMOVE_AFTER else "90d"


def set_remove_after(store: Store, project_id: int, value: str) -> None:
    if value not in REMOVE_AFTER:
        raise ValueError("unknown limit")
    with store.catalog() as c:
        c.execute("INSERT INTO fleet_settings (project_id, remove_after) VALUES (?, ?) ON CONFLICT (project_id) DO UPDATE SET remove_after = excluded.remove_after",
                  (project_id, value))
        # managed Collectors that stopped fetching their policy past the limit are forgotten too
        c.execute("DELETE FROM fleet_policy_fetches WHERE last_at < ? AND policy_id IN (SELECT id FROM fleet_policies WHERE project_id = ?)",
                  (int(time.time()) - sqlquery.WINDOWS[value], project_id))


def keys(store: Store, project_id: int) -> list[dict]:
    """Fleet keys: each Collector policy's config link (a connection key for every Collector that loads it) and the project's
    write tokens (applications send telemetry with them)."""
    with store.catalog() as c:
        pol = c.execute("SELECT name, kind, token, published_at, created_at, (SELECT max(last_at) FROM fleet_policy_fetches f WHERE f.policy_id = p.id) AS last_used "
                        "FROM fleet_policies p WHERE project_id = ?", (project_id,)).fetchall()
        tok = c.execute("SELECT name, token_prefix, created_at, last_used_at, revoked_at FROM tokens WHERE project_id = ? AND kind = 'write'", (project_id,)).fetchall()
    out = [{"type": "Connection key", "client": "Kubernetes" if r["kind"] == "kubernetes" else "Host", "name": f"Policy: {r['name']}",
            "prefix": r["token"][:8], "created_at": r["created_at"], "last_used": r["last_used"], "active": bool(r["published_at"])} for r in pol]
    out += [{"type": "Write token", "client": "Application", "name": r["name"], "prefix": r["token_prefix"], "created_at": r["created_at"],
             "last_used": r["last_used_at"], "active": not r["revoked_at"]} for r in tok]
    return sorted(out, key=lambda k: -k["created_at"])


def health(last_ns, now: float) -> str:
    age = now - (last_ns or 0) / 1e9
    return "live" if age < 900 else "idle" if age < 86400 else "silent"


def clients(store: Store, project_id: int, window: str = "7d", now: float | None = None) -> list[dict]:
    now = now if now is not None else time.time()
    r = sqlquery.run(store, project_id, SDK_SQL, window, sqlquery.MAX_ROWS, internal=True)
    rows = [dict(zip(r["columns"], x)) for x in r["rows"]]
    versions: dict[str, set] = {}
    for c in rows:
        versions.setdefault(c["service"], set()).add(c["distro_version"] or c["sdk_version"])
    for c in rows:
        c["health"] = health(c["last_ns"], now)
        issues = []
        if len(versions[c["service"]] - {None}) > 1:
            issues.append("mixed SDK versions")
        if c["spans"] and (c["errors"] or 0) / c["spans"] > 0.05:
            issues.append(f"{100 * (c['errors'] or 0) / c['spans']:.0f}% of spans are errors")
        if not c["sdk"]:
            issues.append("no telemetry.sdk resource attributes")
        c["issues"] = issues
    return rows


def collectors(store: Store, project_id: int, since_ns: int, now: float | None = None) -> list[dict]:
    now = now if now is not None else time.time()
    with store.catalog() as c:
        rows = c.execute("SELECT service, name, value, ts_ns FROM metric_points WHERE project_id = ? AND ts_ns >= ? AND name LIKE 'otelcol%' ORDER BY ts_ns",
                         (project_id, since_ns)).fetchall()
    by: dict[str, dict] = {}
    for service, name, value, ts in rows:
        col = by.setdefault(service or "(unnamed collector)", {"collector": service or "(unnamed collector)", "last_ns": 0, **{m: None for m in COLLECTOR_METRICS}})
        col["last_ns"] = max(col["last_ns"], ts)
        if name in COLLECTOR_METRICS:
            col[name] = value  # counters: the newest point is the running total
    for col in by.values():
        col["health"] = health(col["last_ns"], now)
        bad = (col["otelcol_receiver_refused_spans"] or 0) + (col["otelcol_exporter_send_failed_spans"] or 0)
        col["issues"] = ["dropping or failing to send spans"] if bad else []
    return sorted(by.values(), key=lambda c: c["collector"])


def volume(store: Store, project_id: int, now: float | None = None) -> dict:
    """Spans, log records and metric points received in the last 24 hours."""
    now = now if now is not None else time.time()
    since = int((now - 86400) * 1e9)
    spans = sqlquery.run(store, project_id, "SELECT count(*) FROM records", "24h", 1, internal=True)["rows"][0][0]
    with store.catalog() as c:
        logs = c.execute("SELECT count(*) FROM log_records WHERE project_id = ? AND ts_ns >= ?", (project_id, since)).fetchone()[0]
        points = c.execute("SELECT count(*) FROM metric_points WHERE project_id = ? AND ts_ns >= ?", (project_id, since)).fetchone()[0]
    return {"spans": spans or 0, "logs": logs, "points": points}
