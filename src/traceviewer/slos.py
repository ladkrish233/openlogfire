"""Service level objectives over requests (root spans): availability (no exception anywhere in the request) or latency
(duration at or under a threshold). Each SLO reports its SLI, error budget left and the 1-hour burn rate; the scheduler alerts
(through the project's notification channels) on a fast burn or when the budget is spent. Logfire sells this; here it is free."""

from __future__ import annotations

import time

from . import infra, rollup, sqlquery
from .store import Store

KINDS = ("availability", "latency")
WINDOWS = (7, 30)
FAST_BURN = 14.4  # spending a 30-day budget in ~2 days (the usual fast-burn page)
ALERT_COOLDOWN_S = 6 * 3600


class SloError(ValueError):
    status = 422


def create(store: Store, project_id: int, d: dict) -> dict:
    name = str(d.get("name") or "").strip()
    kind = d.get("kind")
    if not name or len(name) > 100:
        raise SloError("a name of 1-100 characters is required")
    if kind not in KINDS:
        raise SloError("kind must be availability or latency")
    try:
        target = float(d.get("target"))
        window = int(d.get("window_days", 30))
        threshold = float(d.get("threshold_ms")) if kind == "latency" else None
    except (TypeError, ValueError):
        raise SloError("target, window and threshold must be numbers") from None
    if not 50 <= target < 100:
        raise SloError("target must be at least 50 and below 100 (percent)")
    if window not in WINDOWS:
        raise SloError("window must be 7 or 30 days")
    if kind == "latency" and not (threshold and threshold > 0):
        raise SloError("a latency SLO needs a threshold in milliseconds")
    service = str(d.get("service") or "").strip()[:200]
    with store.catalog() as c:
        if c.execute("SELECT 1 FROM slos WHERE project_id = ? AND name = ?", (project_id, name)).fetchone():
            raise SloError("an SLO with that name already exists")
        sid = c.execute("INSERT INTO slos (project_id, name, kind, service, target, threshold_ms, window_days, created_at) VALUES (?,?,?,?,?,?,?,?)",
                        (project_id, name, kind, service, target, threshold, window, int(time.time()))).lastrowid
    return get(store, project_id, sid)


def get(store: Store, project_id: int, slo_id: int) -> dict | None:
    with store.catalog() as c:
        r = c.execute("SELECT * FROM slos WHERE id = ? AND project_id = ?", (slo_id, project_id)).fetchone()
    return dict(r) if r else None


def list_all(store: Store, project_id: int) -> list[dict]:
    with store.catalog() as c:
        return [dict(r) for r in c.execute("SELECT * FROM slos WHERE project_id = ? ORDER BY name", (project_id,))]


def delete(store: Store, project_id: int, slo_id: int) -> bool:
    with store.catalog() as c:
        return c.execute("DELETE FROM slos WHERE id = ? AND project_id = ?", (slo_id, project_id)).rowcount > 0


def _counts(store: Store, project_id: int, slo: dict, window: str) -> tuple[int, int]:
    bad = ("coalesce((SELECT max(c.is_exception) FROM records c WHERE c.trace_id = records.trace_id), 0) = 1" if slo["kind"] == "availability"
           else f"duration_ms > {float(slo['threshold_ms'])}")
    where = "(parent_span_id IS NULL OR parent_span_id = '')"
    if slo["service"]:
        where += " AND service_name = '" + slo["service"].replace("'", "''") + "'"
    r = sqlquery.run(store, project_id, f"SELECT count(*), coalesce(sum(CASE WHEN {bad} THEN 1 ELSE 0 END), 0) FROM records WHERE {where}", window, 1, internal=True)
    total, nbad = r["rows"][0] if r["rows"] else (0, 0)
    return int(total or 0), int(nbad or 0)


def _latency_bad(hist: list[int], threshold_ms: float) -> int:
    """Root spans over the threshold, read from the latency histogram: every bucket whose upper edge is above the
    threshold counts in full. Exact when the threshold sits on an edge, conservative (over-counts) otherwise —
    the rollup only keeps bucket totals, not individual durations."""
    edges = rollup.LATENCY_EDGES_MS
    return sum(c for i, c in enumerate(hist) if (edges[i] if i < len(edges) else float("inf")) > threshold_ms)


def _window_counts(store: Store, project_id: int, slo: dict, lo_s: int, hi_s: int) -> tuple[int, int]:
    """(total, bad) over [lo_s, hi_s) from the hourly rollups — the SLO window is always 7 or 30 days, so it never
    scans span rows. Availability: bad = error traces. Latency: bad = root spans in buckets above the threshold."""
    traces, errors, hist = store.slo_counts(project_id, lo_s, hi_s, slo["service"] or None)
    if slo["kind"] == "availability":
        return traces, errors
    return traces, _latency_bad(hist, float(slo["threshold_ms"]))


def status(store: Store, project_id: int, slo: dict) -> dict:
    """SLI (percent good), error budget left (percent, can go negative), 1-hour burn rate, and a one-word state."""
    hi_s = int(time.time())
    total, bad = _window_counts(store, project_id, slo, hi_s - slo["window_days"] * 86400, hi_s)
    t1, b1 = _counts(store, project_id, slo, "1h")  # the burn rate stays on the exact raw path
    budget = 1 - slo["target"] / 100
    sli = 100 * (1 - bad / total) if total else None
    left = 100 * (1 - (bad / total) / budget) if total else 100.0
    burn = (b1 / t1) / budget if t1 else 0.0
    state = "no data" if not total else "breached" if left < 0 else "burning" if burn >= FAST_BURN else "at risk" if left < 25 else "healthy"
    return {**slo, "total": total, "bad": bad, "sli": sli, "budget_left": left, "burn_1h": burn, "state": state}


def sweep(store: Store, now: float | None = None) -> int:
    """Alert on fast burn or a spent budget, at most once per ALERT_COOLDOWN_S per SLO and condition."""
    now = now if now is not None else time.time()
    with store.catalog() as c:
        slos = [dict(r) for r in c.execute("SELECT * FROM slos")]
    fired = 0
    for slo in slos:
        try:
            s = status(store, slo["project_id"], slo)
        except sqlquery.QueryError:
            continue
        what = "slo.budget_spent" if s["state"] == "breached" else "slo.fast_burn" if s["state"] == "burning" else None
        if what and infra._fire(store, slo["project_id"], f"slo:{slo['id']}:{what}", what,
                                f"SLO '{slo['name']}' is {s['state']}: {s['sli']:.2f}% good against a {slo['target']}% target, burn rate {s['burn_1h']:.1f}x",
                                {"slo": slo["name"], "sli": s["sli"], "budget_left": s["budget_left"], "burn_1h": s["burn_1h"]}, now, ALERT_COOLDOWN_S):
            fired += 1
    return fired
