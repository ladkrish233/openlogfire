"""Dashboards-lite: one page of numbers and inline-SVG charts per project, read from the rollup tables only
(``Store.metrics`` / ``tool_metrics`` / ``score_summary``): no span row is scanned, so the page is as fast on 5M spans as on 5."""

from __future__ import annotations

import time
from datetime import datetime, timezone

from . import rollup

RANGES = {"24h": (86_400, 3_600, "24 hours"), "7d": (7 * 86_400, 86_400, "7 days"), "30d": (30 * 86_400, 86_400, "30 days")}
W, H = 600, 120  # chart viewBox
TOP = 10
OPEN_BUCKET_MS = 2 * rollup.LATENCY_EDGES_MS[-1]  # a latency above the last edge is drawn at twice that edge


def _line(vals: list[float | None], peak: float) -> dict:
    """Polyline segments (gaps where a bucket is empty) plus lone points, in viewBox coordinates."""
    n, segs, cur = len(vals), [], []
    for i, v in enumerate(vals):
        if v is None:
            segs.append(cur)
            cur = []
        else:
            cur.append((round((i + 0.5) * W / n, 1), round(H - H * v / peak, 1)))
    segs.append(cur)
    return {"segs": [" ".join(f"{x},{y}" for x, y in s) for s in segs if len(s) > 1], "dots": [s[0] for s in segs if len(s) == 1]}


def build(store, project_id: int, rng: str = "24h", now: float | None = None) -> dict:
    if rng not in RANGES:
        raise ValueError(f"range must be one of {', '.join(RANGES)}")
    span, step, label = RANGES[rng]
    hi = (int(now if now is not None else time.time()) // step + 1) * step
    lo = hi - span
    ts = list(range(lo, hi, step))
    n = len(ts)
    series = {p["t"]: p for p in store.metrics(project_id, lo, hi, (), step)}
    traces = [series.get(t, {}).get("traces", 0) for t in ts]
    errors = [series.get(t, {}).get("errors", 0) for t in ts]
    peak, bw = max(traces + [1]), W / n
    bars = [{"t": t, "n": c, "errors": e, "x": round(i * bw + 1, 1), "w": round(max(bw - 2, 1), 1), "h": round(H * c / peak, 1),
             "eh": round(H * e / peak, 1)} for i, (t, c, e) in enumerate(zip(ts, traces, errors))]
    total_hist = [0] * rollup.N_BUCKETS
    for p in series.values():
        total_hist = [a + b for a, b in zip(total_hist, p["latency_hist"])]

    def lat(key: str) -> list[float | None]:
        out = []
        for t in ts:
            p = series.get(t)
            out.append(None if not p or not p["traces"] else (p[key] if p[key] is not None else OPEN_BUCKET_MS))
        return out

    p50, p95 = lat("latency_p50_ms"), lat("latency_p95_ms")
    lpeak = max([v for v in p50 + p95 if v is not None] + [1])

    per_model: dict[str, dict] = {}
    for p in store.metrics(project_id, lo, hi, ("model",), step):
        m = p["group"]["model"]
        if m:
            d = per_model.setdefault(m, {"model": m, "tokens_in": 0, "tokens_out": 0, "cost": 0.0, "by_t": {}})
            d["tokens_in"] += p["tokens_in"]
            d["tokens_out"] += p["tokens_out"]
            d["cost"] += p["cost"]
            d["by_t"][p["t"]] = p["tokens_in"] + p["tokens_out"]
    models = sorted(per_model.values(), key=lambda d: -(d["tokens_in"] + d["tokens_out"]))[:5]
    mpeak = max([v for d in models for v in d["by_t"].values()] + [1])
    for i, d in enumerate(models):
        d["color"] = i
        d["line"] = _line([d["by_t"].get(t) for t in ts], mpeak)
        del d["by_t"]

    users: dict[str, dict] = {}
    for p in store.metrics(project_id, lo, hi, ("user",), step):
        u = p["group"]["user"]
        if u:
            d = users.setdefault(u, {"user_id": u, "spans": 0, "errors": 0})
            d["spans"] += p["spans"]
            d["errors"] += p["errors"]
    done = sum(series[t]["traces"] for t in series)
    tin, tout = sum(p["tokens_in"] for p in series.values()), sum(p["tokens_out"] for p in series.values())
    from . import timefmt
    fmt = lambda s: timefmt.strf(s, "%b %d %H:%M" if step == 3600 else "%b %d")  # noqa: E731
    return {
        "range": rng, "label": label, "ranges": [(k, v[2]) for k, v in RANGES.items()], "W": W, "H": H,
        "tiles": {"traces": done, "errors": sum(errors), "tokens": tin + tout, "cost": sum(p["cost"] for p in series.values()),
                  "p50_ms": rollup._quantile(total_hist, 0.5), "p95_ms": rollup._quantile(total_hist, 0.95)},
        "bars": bars, "peak": peak, "lat": {"p50": _line(p50, lpeak), "p95": _line(p95, lpeak), "peak": lpeak},
        "mpeak": mpeak, "models": models, "tools": store.tool_metrics(project_id, lo, hi, TOP),
        "users": sorted(users.values(), key=lambda d: (-d["spans"], d["user_id"]))[:TOP],
        "scores": store.score_summary(project_id, lo, hi), "x": [fmt(lo), fmt((lo + hi) // 2), fmt(hi - step)],
    }
