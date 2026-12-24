"""Frontend (browser) monitoring. An application gets a public, browser-safe token that can only send browser events
(it cannot read anything or send traces). The browser script (static/olf-browser.js) reports page loads, Core Web Vitals,
JavaScript errors and fetch requests; they are kept for RETENTION_DAYS and summarised on the Frontend page."""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from urllib.parse import urlsplit

from .store import Store

RETENTION_DAYS = 7
MAX_EVENTS = 200
KINDS = ("page", "vital", "error", "request")
VITALS = {  # good / poor thresholds from web.dev (value units: ms, CLS unitless)
    "LCP": (2500, 4000), "INP": (200, 500), "CLS": (0.1, 0.25), "FCP": (1800, 3000), "TTFB": (800, 1800)}


class RumError(ValueError):
    status = 422


def _origins(raw) -> str:
    out = []
    for o in str(raw or "").replace(",", " ").split():
        p = urlsplit(o)
        if p.scheme not in ("http", "https") or not p.netloc:
            raise RumError(f"'{o}' is not an origin like https://app.example.com")
        out.append(f"{p.scheme}://{p.netloc}".lower())
    return " ".join(out)


def create_app(store: Store, project_id: int, name, origins="") -> dict:
    name = str(name or "").strip()
    if not name or len(name) > 100:
        raise RumError("a name of 1-100 characters is required")
    allowed = _origins(origins)
    with store.catalog() as c:
        if c.execute("SELECT 1 FROM frontend_apps WHERE project_id = ? AND name = ?", (project_id, name)).fetchone():
            raise RumError("an application with that name already exists")
        aid = c.execute("INSERT INTO frontend_apps (project_id, name, token, origins, created_at) VALUES (?, ?, ?, ?, ?)",
                        (project_id, name, "olf_pub_" + secrets.token_urlsafe(18), allowed, int(time.time()))).lastrowid
    return app_by_id(store, project_id, aid)


def app_by_id(store: Store, project_id: int, app_id: int) -> dict | None:
    with store.catalog() as c:
        r = c.execute("SELECT * FROM frontend_apps WHERE id = ? AND project_id = ?", (app_id, project_id)).fetchone()
    return dict(r) if r else None


def list_apps(store: Store, project_id: int) -> list[dict]:
    with store.catalog() as c:
        return [dict(r) for r in c.execute("SELECT * FROM frontend_apps WHERE project_id = ? ORDER BY name", (project_id,))]


def delete_app(store: Store, project_id: int, app_id: int) -> bool:
    with store.catalog() as c:
        c.execute("DELETE FROM rum_events WHERE app_id = ? AND project_id = ?", (app_id, project_id))
        return c.execute("DELETE FROM frontend_apps WHERE id = ? AND project_id = ?", (app_id, project_id)).rowcount > 0


def app_for_token(db_path: str, token: str) -> dict | None:
    if not token or not token.startswith("olf_pub_"):
        return None
    c = sqlite3.connect(db_path, timeout=10)
    c.row_factory = sqlite3.Row
    try:
        r = c.execute("SELECT * FROM frontend_apps WHERE token = ?", (token,)).fetchone()
    finally:
        c.close()
    return dict(r) if r else None


def origin_allowed(app: dict, origin: str | None) -> bool:
    allowed = app["origins"].split()
    return not allowed or (origin or "").lower() in allowed


def _s(v, n: int = 500) -> str:
    return str(v)[:n] if v is not None else ""


def _f(v):
    try:
        f = float(v)
        return f if f == f and abs(f) < 1e12 else None
    except (TypeError, ValueError):
        return None


def clean(events) -> list[tuple]:
    """Validated rows (kind, name, value, url, session, attrs_json) from the browser's batch; junk is dropped, not fatal."""
    if not isinstance(events, list):
        raise RumError("events must be a list")
    out = []
    for e in events[:MAX_EVENTS]:
        if not isinstance(e, dict) or e.get("kind") not in KINDS:
            continue
        kind, name = e["kind"], _s(e.get("name"), 300)
        if kind == "vital" and name not in VITALS:
            continue
        attrs = {k: (_s(v, 4000) if k == "stack" else _s(v)) for k, v in (e.get("attrs") or {}).items() if isinstance(k, str)} if isinstance(e.get("attrs"), dict) else {}
        out.append((kind, name, _f(e.get("value")), _s(e.get("url"), 1000), _s(e.get("session"), 64), json.dumps(dict(list(attrs.items())[:20]))))
    return out


def store_events(db_path: str, app: dict, rows: list[tuple], now: float | None = None) -> int:
    now = now if now is not None else time.time()
    ts = int(now * 1e9)
    c = sqlite3.connect(db_path, timeout=10)
    try:
        c.executemany("INSERT INTO rum_events (project_id, app_id, ts_ns, kind, name, value, url, session, attrs) VALUES (?,?,?,?,?,?,?,?,?)",
                      [(app["project_id"], app["id"], ts, *r) for r in rows])
        c.execute("DELETE FROM rum_events WHERE project_id = ? AND ts_ns < ?", (app["project_id"], int((now - RETENTION_DAYS * 86400) * 1e9)))
        c.commit()
    finally:
        c.close()
    return len(rows)


def _p75(vals: list[float]):
    if not vals:
        return None
    v = sorted(vals)
    return v[min(int(len(v) * 0.75), len(v) - 1)]


def rating(name: str, value) -> str:
    if value is None:
        return ""
    good, poor = VITALS[name]
    return "good" if value <= good else "poor" if value > poor else "needs improvement"


def summary(store: Store, project_id: int, app_id: int | None, since_ns: int) -> dict:
    """Everything the Frontend page shows, from one scan of the window."""
    sql, args = "SELECT kind, name, value, url, session, attrs FROM rum_events WHERE project_id = ? AND ts_ns >= ?", [project_id, since_ns]
    if app_id:
        sql += " AND app_id = ?"
        args.append(app_id)
    with store.catalog() as c:
        rows = c.execute(sql, args).fetchall()
    pages, sessions, vitals, by_page, reqs, errs = 0, set(), {k: [] for k in VITALS}, {}, {}, {}
    for kind, name, value, url, session, attrs in rows:
        sessions.add(session)
        path = urlsplit(url).path or "/"
        if kind == "page":
            pages += 1
            by_page.setdefault(path, {"path": path, "loads": 0, "load": []})
            by_page[path]["loads"] += 1
            if value is not None:
                by_page[path]["load"].append(value)
        elif kind == "vital" and value is not None:
            vitals[name].append(value)
            by_page.setdefault(path, {"path": path, "loads": 0, "load": []}).setdefault(name, []).append(value)
        elif kind == "request":
            a = json.loads(attrs or "{}")
            p = urlsplit(name)
            key = f"{a.get('method', 'GET')} {p.netloc}{p.path}"
            r = reqs.setdefault(key, {"key": key, "n": 0, "fail": 0, "ms": []})
            r["n"] += 1
            r["fail"] += 1 if (_f(a.get("status")) or 0) >= 400 or a.get("status") in ("0", "") else 0
            if value is not None:
                r["ms"].append(value)
        elif kind == "error":
            e = errs.setdefault(name, {"message": name, "n": 0, "pages": set(), "stack": json.loads(attrs or "{}").get("stack", "")})
            e["n"] += 1
            e["pages"].add(path)
    vit = [{"name": k, "p75": _p75(v), "n": len(v), "rating": rating(k, _p75(v))} for k, v in vitals.items()]
    page_rows = sorted(({"path": p["path"], "loads": p["loads"], "load_p75": _p75(p["load"]),
                         **{k: _p75(p.get(k, [])) for k in VITALS}} for p in by_page.values()), key=lambda r: -r["loads"])
    req_rows = sorted(({"key": r["key"], "n": r["n"], "fail_pct": 100 * r["fail"] / r["n"], "p75": _p75(r["ms"])} for r in reqs.values()), key=lambda r: -r["n"])
    err_rows = sorted(({**e, "pages": len(e["pages"])} for e in errs.values()), key=lambda e: -e["n"])
    return {"pages": pages, "sessions": len(sessions - {""}), "errors": sum(e["n"] for e in err_rows), "vitals": vit,
            "page_rows": page_rows[:100], "req_rows": req_rows[:100], "err_rows": err_rows[:100]}


# -- Content Security Policy reports (Frontend > Security) ----------------------------------------------
def csp_rows(raw: bytes) -> list[tuple]:
    """Rows (kind, name, value, url, session, attrs_json) from a CSP report body: the legacy report-uri form
    ``{"csp-report": {...}}`` or the Reporting API's list of ``{"type": "csp-violation", "body": {...}}``."""
    data = json.loads(raw or b"null")
    items = data if isinstance(data, list) else [data]
    out = []
    for it in items[:MAX_EVENTS]:
        if not isinstance(it, dict):
            continue
        if "csp-report" in it and isinstance(it["csp-report"], dict):
            r = it["csp-report"]
            directive = r.get("effective-directive") or r.get("violated-directive") or ""
            blocked, doc, disp, policy = r.get("blocked-uri"), r.get("document-uri"), r.get("disposition"), r.get("original-policy")
            sample = r.get("script-sample")
        elif it.get("type") == "csp-violation" and isinstance(it.get("body"), dict):
            r = it["body"]
            directive = r.get("effectiveDirective") or r.get("violatedDirective") or ""
            blocked, doc, disp, policy = r.get("blockedURL"), r.get("documentURL") or it.get("url"), r.get("disposition"), r.get("originalPolicy")
            sample = r.get("sample")
        else:
            continue
        directive = _s(str(directive).split(" ")[0], 100)
        if not directive:
            continue
        blocked = _s(blocked or "inline", 500)
        if blocked.startswith(("http://", "https://", "ws://", "wss://")):  # keep scheme + host + path; queries can carry tokens
            blocked = blocked.split("?")[0].split("#")[0]
        out.append(("csp", directive, None, _s(str(doc or "").split("?")[0].split("#")[0], 1000), "",
                    json.dumps({"blocked": blocked, "disposition": "report" if disp == "report" else "enforce", "policy": _s(policy, 2000), "sample": _s(sample, 200)})))
    return out


def csp_summary(store: Store, project_id: int, app_id: int | None, since_ns: int) -> dict:
    """Reports grouped by directive and blocked source, newest first, with the pages they came from."""
    sql, args = "SELECT ts_ns, name, url, attrs FROM rum_events WHERE project_id = ? AND kind = 'csp' AND ts_ns >= ?", [project_id, since_ns]
    if app_id:
        sql += " AND app_id = ?"
        args.append(app_id)
    groups: dict[tuple, dict] = {}
    policies: dict[str, int] = {}
    with store.catalog() as c:
        for ts, directive, url, attrs in c.execute(sql, args):
            a = json.loads(attrs or "{}")
            g = groups.setdefault((directive, a.get("blocked", ""), a.get("disposition", "")), {"directive": directive, "blocked": a.get("blocked", ""),
                                                                                              "disposition": a.get("disposition", ""), "n": 0, "pages": set(), "last_ns": 0, "sample": ""})
            g["n"] += 1
            g["pages"].add(urlsplit(url).path or "/")
            g["last_ns"] = max(g["last_ns"], ts)
            g["sample"] = g["sample"] or a.get("sample", "")
            if a.get("policy"):
                policies[a["policy"]] = policies.get(a["policy"], 0) + 1
    rows = sorted(({**g, "pages": sorted(g["pages"])[:5], "n_pages": len(g["pages"])} for g in groups.values()), key=lambda g: (-g["n"], g["directive"]))
    return {"rows": rows, "total": sum(g["n"] for g in rows), "policies": sorted(policies, key=lambda p: -policies[p])[:3]}
