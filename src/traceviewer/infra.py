"""Infrastructure watching: API health probes (an HTTP GET on a schedule) and Docker findings, both raising the same webhook alerts as
the trace alerts. Probes go through netguard, so private addresses are blocked unless the operator allows them (OPENLOGFIRE_ALLOW_HOSTS)."""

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


def create_probe(store: Store, project_id: int, b: dict) -> dict:
    name, url = str(b.get("name") or "").strip(), str(b.get("url") or "").strip()
    if not name or len(name) > 100:
        raise InfraError("a name of 1-100 characters is required")
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname or len(url) > 2000 or u.username or u.password:
        raise InfraError("url must be http(s)://host/path without credentials")
    expect = _int(b.get("expect_status"), 100, 599, "expected status", 200)
    interval = _int(b.get("interval_s"), 30, 86400, "interval (seconds)", 60)
    with store.catalog() as c:
        if c.execute("SELECT COUNT(*) FROM probes WHERE project_id = ?", (project_id,)).fetchone()[0] >= MAX_PROBES:
            raise InfraError(f"a project is limited to {MAX_PROBES} probes")
        if c.execute("SELECT 1 FROM probes WHERE project_id = ? AND name = ?", (project_id, name)).fetchone():
            raise InfraError("a probe with this name already exists")
        pid = c.execute("INSERT INTO probes (project_id, name, url, expect_status, interval_s, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (project_id, name, url, expect, interval, int(time.time()))).lastrowid
    return get_probe(store, project_id, pid)


def get_probe(store: Store, project_id: int, probe_id: int) -> dict | None:
    with store.catalog() as c:
        r = c.execute("SELECT * FROM probes WHERE id = ? AND project_id = ?", (probe_id, project_id)).fetchone()
    return dict(r) if r else None


def list_probes(store: Store, project_id: int) -> list[dict]:
    with store.catalog() as c:
        return [dict(r) for r in c.execute("SELECT * FROM probes WHERE project_id = ? ORDER BY name", (project_id,))]


def delete_probe(store: Store, project_id: int, probe_id: int) -> bool:
    with store.catalog() as c:
        return c.execute("DELETE FROM probes WHERE id = ? AND project_id = ?", (probe_id, project_id)).rowcount > 0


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


def run_probe(store: Store, probe: dict, now: float | None = None) -> dict:
    """One check; updates the stored result and fires 'probe.down' after two failures in a row, 'probe.recovered' afterwards."""
    now = now if now is not None else time.time()
    t0, status, err = time.monotonic(), None, None
    try:
        status, _ = netguard.request(probe["url"], timeout=10, max_bytes=4096)
        ok = status == probe["expect_status"]
        err = None if ok else f"expected HTTP {probe['expect_status']}, got {status}"
    except netguard.Blocked:
        ok, err = False, "this address is blocked (set OPENLOGFIRE_ALLOW_HOSTS to allow it)"
    except OSError:
        ok, err = False, "could not connect"
    ms = round((time.monotonic() - t0) * 1000, 1)
    fails = 0 if ok else probe["fails"] + 1
    with store.catalog() as c:
        c.execute("UPDATE probes SET last_run_at = ?, last_ok = ?, last_ms = ?, last_status = ?, last_error = ?, fails = ? WHERE id = ?",
                  (int(now), int(ok), ms, status, err, fails, probe["id"]))
    key = f"probe:{probe['id']}"
    if not ok and fails >= FAILS_BEFORE_ALERT:
        _fire(store, probe["project_id"], key, "probe.down", f"API probe '{probe['name']}' is DOWN: {err}", {"probe": {"id": probe["id"], "name": probe["name"], "url": probe["url"]}}, now)
    elif ok and probe["fails"] >= FAILS_BEFORE_ALERT:
        with store.catalog() as c:
            c.execute("DELETE FROM infra_alerts WHERE key = ? AND project_id = ?", (key, probe["project_id"]))
        _fire(store, probe["project_id"], key + ":up", "probe.recovered", f"API probe '{probe['name']}' is back up", {"probe": {"id": probe["id"], "name": probe["name"]}}, now, 0)
    return {"ok": ok, "status": status, "ms": ms, "error": err}


def sweep_probes(store: Store, now: float | None = None) -> int:
    """Scheduler hook: run each enabled probe that is due. Returns how many ran."""
    now = now if now is not None else time.time()
    with store.catalog() as c:
        due = [dict(r) for r in c.execute("SELECT * FROM probes WHERE enabled = 1 AND (last_run_at IS NULL OR last_run_at + interval_s <= ?)", (int(now),))]
    for p in due:
        run_probe(store, p, now)
    return len(due)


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
