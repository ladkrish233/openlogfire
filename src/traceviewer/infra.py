"""Infrastructure watching: Docker findings and resource use, raising the same webhook alerts as the trace alerts."""

from __future__ import annotations

import time
from urllib.parse import urlsplit

from . import alerts, dockerwatch, netguard
from .store import Store

MAX_PROBES = 50
FAILS_BEFORE_ALERT = 2
REALERT_S = 3600


class InfraError(ValueError):
    status = 422


def _int(v, lo, hi, what, default):
    try:
        n = int(v if v not in (None, "") else default)
    except (TypeError, ValueError):
        raise InfraError(f"{what} must be a whole number") from None
    if not lo <= n <= hi:
        raise InfraError(f"{what} must be between {lo} and {hi}")
    return n


def _fire(store: Store, project_id: int, key: str, event: str, text: str, extra: dict, now: float, cooldown: int = REALERT_S) -> bool:
    """Queue one webhook delivery per hook, at most once per ``cooldown`` for the same key."""
    with store.catalog() as c:
        r = c.execute("SELECT fired_at FROM infra_alerts WHERE key = ? AND project_id = ?", (key, project_id)).fetchone()
        if r and now - r[0] < cooldown:
            return False
        c.execute("INSERT INTO infra_alerts (key, project_id, fired_at) VALUES (?, ?, ?) ON CONFLICT (key, project_id) DO UPDATE SET fired_at = excluded.fired_at",
                  (key, project_id, int(now)))
    org, proj = alerts._where(store, project_id)
    alerts._enqueue(store, project_id, None, event, {"event": event, "text": f"[openlogfire] {text}", "fired_at": int(now), "project": {"org": org, "slug": proj}, **extra}, int(now))
    return True


def alert_project(store: Store) -> int | None:
    """Docker is host-wide, so its alerts go to the one project named by OPENLOGFIRE_DOCKER_ALERT_PROJECT=<org>/<project>."""
    import os
    v = os.environ.get("OPENLOGFIRE_DOCKER_ALERT_PROJECT", "")
    org, _, slug = v.partition("/")
    if not slug:
        return None
    with store.catalog() as c:
        r = c.execute("SELECT p.id FROM projects p JOIN organizations o ON o.id = p.org_id WHERE o.slug = ? AND p.slug = ?", (org, slug)).fetchone()
    return r[0] if r else None


def sweep_docker(store: Store, now: float | None = None, containers: list[dict] | None = None, stats: dict | None = None) -> int:
    """Scheduler hook: alert once a day per high/critical finding. Does nothing without a Docker socket or an alert project."""
    now = now if now is not None else time.time()
    pid = alert_project(store)
    if pid is None:
        return 0
    try:
        containers = containers if containers is not None else dockerwatch.inspect_all()
        found = dockerwatch.findings(containers)
    except dockerwatch.DockerError:
        return 0
    n = _resource_alerts(store, pid, now, containers, stats)
    for f in found:
        if f["severity"] in ("critical", "high"):
            n += _fire(store, pid, f"docker:{f['container']}:{f['rule']}", "docker.finding",
                       f"Docker {f['severity'].upper()}: {f['container']} {f['message']}", {"finding": f}, now, 86400)
    return n


HOT_PCT, STATS_EVERY_S = 90.0, 300


def _resource_alerts(store: Store, pid: int, now: float, containers: list[dict], stats: dict | None) -> int:
    """Alert (once an hour per container) when a running container uses >= 90% of its memory limit or of its CPU. Sampling is slow, so at most every 5 minutes."""
    with store.catalog() as c:
        r = c.execute("SELECT fired_at FROM infra_alerts WHERE key = 'docker:stats-run' AND project_id = ?", (pid,)).fetchone()
        if r and now - r[0] < STATS_EVERY_S and stats is None:
            return 0
        c.execute("INSERT INTO infra_alerts (key, project_id, fired_at) VALUES ('docker:stats-run', ?, ?) ON CONFLICT (key, project_id) DO UPDATE SET fired_at = excluded.fired_at", (pid, int(now)))
    try:
        usage = stats if stats is not None else dockerwatch.stats_all([c["Id"] for c in containers if (c.get("State") or {}).get("Running")])
    except dockerwatch.DockerError:
        return 0
    n = 0
    for c in containers:
        u = usage.get((c.get("Id") or "")[:12])
        name = (c.get("Name") or "").lstrip("/")
        if u and (u["mem_pct"] >= HOT_PCT or u["cpu"] >= HOT_PCT):
            what = f"memory {u['mem_pct']:.0f}% of its limit" if u["mem_pct"] >= HOT_PCT else f"CPU {u['cpu']:.0f}%"
            n += _fire(store, pid, f"docker:{name}:resources", "docker.resources", f"Docker HIGH: {name} is using {what}", {"container": name, "usage": u}, now, REALERT_S)
    return n
