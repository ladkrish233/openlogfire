"""Session replays (Frontend > Session replays): the browser script, with data-replay on, records a page like rrweb: a "full"
snapshot as a node tree, then "m" events with every change (children, attributes, text) and "in" events for typed values
(inputs masked, scripts removed), plus pointer, click, scroll, resize and navigation events. The player rebuilds the page in
a script-less sandboxed frame and applies the changes in time. Older recordings ("snap": whole-page HTML) still play.
Kept RETENTION_DAYS like the other browser events."""

from __future__ import annotations

import json
import sqlite3
import time

from .store import Store

RETENTION_DAYS = 7
KINDS = ("snap", "full", "m", "in", "move", "click", "scroll", "resize", "nav", "error")
MAX_CHANGE = 600_000
MAX_SNAPSHOT = 2_000_000
MAX_SESSION_BYTES = 30_000_000
MAX_BODY = 4_000_000


class ReplayError(ValueError):
    pass


def clean(body) -> tuple[str, str, list[tuple]]:
    """(session, user_agent, [(t_ms, kind, data_json)]) from one upload; unknown or oversized events are dropped."""
    if not isinstance(body, dict) or not isinstance(body.get("events"), list):
        raise ReplayError("body must be {session, events: [...]}")
    session = str(body.get("session") or "")[:64]
    if not session:
        raise ReplayError("session is required")
    out = []
    for e in body["events"][:2000]:
        if not isinstance(e, dict) or e.get("k") not in KINDS:
            continue
        try:
            t = max(0, int(e.get("t", 0)))
        except (TypeError, ValueError):
            continue
        k = e["k"]
        if k == "snap":
            html = e.get("html")
            if not isinstance(html, str) or len(html) > MAX_SNAPSHOT:
                continue
            data = {"html": html, "w": _int(e.get("w")), "h": _int(e.get("h")), "dh": _int(e.get("dh")), "url": str(e.get("url") or "")[:1000]}
        elif k == "full":
            tree = e.get("tree")
            if not isinstance(tree, dict) or len(json.dumps(tree)) > MAX_SNAPSHOT:
                continue
            data = {"tree": tree, "w": _int(e.get("w")), "h": _int(e.get("h")), "dh": _int(e.get("dh")), "url": str(e.get("url") or "")[:1000]}
        elif k == "m":
            data = {x: e[x] for x in ("kids", "at", "tx") if isinstance(e.get(x), list)}
            data["dh"] = _int(e.get("dh"))
            if len(json.dumps(data)) > MAX_CHANGE:
                continue
        elif k == "in":
            data = {"i": _int(e.get("i")), "v": str(e.get("v") or "")[:200], "c": bool(e.get("c"))}
        elif k in ("move", "click", "scroll"):
            data = {"x": _int(e.get("x")), "y": _int(e.get("y"))}
            if k == "scroll" and e.get("dh") is not None:
                data["dh"] = _int(e.get("dh"))
        elif k == "resize":
            data = {"w": _int(e.get("w")), "h": _int(e.get("h"))}
        elif k == "nav":
            data = {"url": str(e.get("url") or "")[:1000]}
        else:
            data = {"message": str(e.get("message") or "")[:300]}
        out.append((t, k, json.dumps(data)))
    return session, str(body.get("ua") or "")[:300], out


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def store(db_path: str, app: dict, session: str, ua: str, rows: list[tuple], now: float | None = None) -> int:
    """Append events to the session (created on first upload). A session over MAX_SESSION_BYTES stops recording."""
    now = now if now is not None else time.time()
    ts, pid = int(now * 1e9), app["project_id"]
    size = sum(len(r[2]) for r in rows)
    c = sqlite3.connect(db_path, timeout=10)
    try:
        have = c.execute("SELECT bytes FROM replay_sessions WHERE project_id = ? AND session = ?", (pid, session)).fetchone()
        if have and have[0] + size > MAX_SESSION_BYTES:
            return 0
        first_snap = next((json.loads(r[2]) for r in rows if r[1] in ("snap", "full")), None)
        if have is None:
            c.execute("INSERT INTO replay_sessions (project_id, app_id, session, started_ns, last_ns, url, user_agent, width, height) VALUES (?,?,?,?,?,?,?,?,?)",
                      (pid, app["id"], session, ts, ts, (first_snap or {}).get("url", ""), ua, (first_snap or {}).get("w"), (first_snap or {}).get("h")))
        elif first_snap and not c.execute("SELECT url FROM replay_sessions WHERE project_id = ? AND session = ?", (pid, session)).fetchone()[0]:
            c.execute("UPDATE replay_sessions SET url = ?, width = ?, height = ? WHERE project_id = ? AND session = ?",
                      (first_snap.get("url", ""), first_snap.get("w"), first_snap.get("h"), pid, session))
        c.executemany("INSERT INTO replay_events (project_id, session, t_ms, kind, data) VALUES (?,?,?,?,?)", [(pid, session, *r) for r in rows])
        c.execute("UPDATE replay_sessions SET last_ns = ?, n_events = n_events + ?, n_clicks = n_clicks + ?, n_errors = n_errors + ?, bytes = bytes + ? "
                  "WHERE project_id = ? AND session = ?",
                  (ts, len(rows), sum(1 for r in rows if r[1] == "click"), sum(1 for r in rows if r[1] == "error"), size, pid, session))
        cutoff = int((now - RETENTION_DAYS * 86400) * 1e9)
        old = [r[0] for r in c.execute("SELECT session FROM replay_sessions WHERE project_id = ? AND last_ns < ?", (pid, cutoff))]
        for s in old:
            c.execute("DELETE FROM replay_events WHERE project_id = ? AND session = ?", (pid, s))
            c.execute("DELETE FROM replay_sessions WHERE project_id = ? AND session = ?", (pid, s))
        c.commit()
    finally:
        c.close()
    return len(rows)


def list_sessions(store_: Store, project_id: int, app_id: int | None, since_ns: int, q: str = "") -> list[dict]:
    sql = ("SELECT r.*, a.name AS app_name, (SELECT max(t_ms) FROM replay_events e WHERE e.project_id = r.project_id AND e.session = r.session) AS dur_ms "
           "FROM replay_sessions r LEFT JOIN frontend_apps a ON a.id = r.app_id WHERE r.project_id = ? AND r.last_ns >= ?")
    args: list = [project_id, since_ns]
    if app_id:
        sql += " AND r.app_id = ?"
        args.append(app_id)
    if q:
        sql += " AND (r.url LIKE ? OR r.session LIKE ? OR r.user_agent LIKE ?)"
        args += [f"%{q}%"] * 3
    with store_.catalog() as c:
        return [dict(r) for r in c.execute(sql + " ORDER BY r.started_ns DESC LIMIT 200", args)]


def get_session(store_: Store, project_id: int, session: str) -> dict | None:
    with store_.catalog() as c:
        r = c.execute("SELECT r.*, a.name AS app_name FROM replay_sessions r LEFT JOIN frontend_apps a ON a.id = r.app_id WHERE r.project_id = ? AND r.session = ?",
                      (project_id, session)).fetchone()
    return dict(r) if r else None


def timeline(store_: Store, project_id: int, session: str) -> list[dict]:
    """Every event in time order; snapshots carry an index (their HTML or tree is fetched one at a time by the player)."""
    out, n = [], {"snap": 0, "full": 0}
    with store_.catalog() as c:
        for t, k, data in c.execute("SELECT t_ms, kind, data FROM replay_events WHERE project_id = ? AND session = ? ORDER BY t_ms, rowid", (project_id, session)):
            d = json.loads(data)
            if k in ("snap", "full"):
                out.append({"t": t, "k": k, "i": n[k], "w": d.get("w"), "h": d.get("h"), "dh": d.get("dh"), "url": d.get("url")})
                n[k] += 1
            else:
                out.append({"t": t, "k": k, **d})
    return out


def full_tree(store_: Store, project_id: int, session: str, index: int) -> dict | None:
    with store_.catalog() as c:
        r = c.execute("SELECT data FROM replay_events WHERE project_id = ? AND session = ? AND kind = 'full' ORDER BY t_ms, rowid LIMIT 1 OFFSET ?",
                      (project_id, session, max(0, index))).fetchone()
    return json.loads(r[0])["tree"] if r else None


def snapshot(store_: Store, project_id: int, session: str, index: int) -> str | None:
    with store_.catalog() as c:
        r = c.execute("SELECT data FROM replay_events WHERE project_id = ? AND session = ? AND kind = 'snap' ORDER BY t_ms, rowid LIMIT 1 OFFSET ?",
                      (project_id, session, max(0, index))).fetchone()
    return json.loads(r[0])["html"] if r else None
