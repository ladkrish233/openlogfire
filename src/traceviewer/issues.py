"""Issues (Error tracking > Enable Issues): exceptions grouped by a fingerprint of type, normalized message and service,
with a state (open, resolved, ignored). A scheduler sweep folds new exceptions in, reopens resolved issues that happen
again (a regression) and notifies the project's alert channels about new and regressed issues."""

from __future__ import annotations

import hashlib
import json
import re
import time

from . import alerts, sqlquery
from .store import Store

STATES = ("open", "resolved", "ignored")
SWEEP_LIMIT = 1000
BACKFILL = "7d"
_NOISE = [(re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "<uuid>"),
          (re.compile(r"\b0x[0-9a-f]+\b|\b[0-9a-f]{12,}\b", re.I), "<hex>"),
          (re.compile(r"'[^']*'|\"[^\"]*\""), "<str>"),
          (re.compile(r"\d+(\.\d+)?"), "<n>")]
EXC_SQL = """SELECT start_ns, trace_id, service_name AS service,
  coalesce(json_extract(attributes, '$."exception.type"'), json_extract(attributes, '$."error.type"'), 'Error') AS etype,
  substr(coalesce(json_extract(attributes, '$."exception.message"'), json_extract(attributes, '$."error.message"'), span_name), 1, 500) AS message,
  substr(coalesce(json_extract(attributes, '$."exception.stacktrace"'), ''), 1, 8000) AS stack
FROM records WHERE is_exception = 1 AND start_ns > {after} ORDER BY start_ns LIMIT {limit}"""


def normalize(message: str) -> str:
    m = (message or "").strip()
    for rx, rep in _NOISE:
        m = rx.sub(rep, m)
    return m[:300]


def fingerprint(etype: str, message: str, service: str) -> str:
    return hashlib.sha1(f"{etype}\0{normalize(message)}\0{service}".encode()).hexdigest()[:16]


def settings(store: Store, project_id: int) -> dict:
    with store.catalog() as c:
        r = c.execute("SELECT * FROM issue_settings WHERE project_id = ?", (project_id,)).fetchone()
    return dict(r) if r else {"project_id": project_id, "enabled_at": None, "last_sweep_ns": 0}


def enable(store: Store, project_id: int, on: bool = True, now: float | None = None) -> None:
    """Turn Issues on (backfilling the last 7 days without notifications) or off (issues are kept)."""
    now = now or time.time()
    with store.catalog() as c:
        c.execute("INSERT INTO issue_settings (project_id, enabled_at) VALUES (?, ?) ON CONFLICT (project_id) DO UPDATE SET enabled_at = excluded.enabled_at",
                  (project_id, int(now) if on else None))
    if on:
        sweep_project(store, project_id, now, notify=False, window=BACKFILL)


def sweep(store: Store, now: float | None = None) -> int:
    with store.catalog() as c:
        pids = [r[0] for r in c.execute("SELECT project_id FROM issue_settings WHERE enabled_at IS NOT NULL")]
    return sum(sweep_project(store, p, now) for p in pids)


def sweep_project(store: Store, project_id: int, now: float | None = None, notify: bool = True, window: str = "24h") -> int:
    """Fold exceptions newer than the last sweep into issues. Returns how many exceptions were read."""
    now = now or time.time()
    after = settings(store, project_id)["last_sweep_ns"]
    if after < (now - 20 * 3600) * 1e9:  # a long pause (or the first sweep): look back further than a day
        window = BACKFILL
    try:
        r = sqlquery.run(store, project_id, EXC_SQL.format(after=int(after), limit=SWEEP_LIMIT), window, SWEEP_LIMIT, internal=True)
    except sqlquery.QueryError:
        return 0
    rows = [dict(zip(r["columns"], x)) for x in r["rows"]]
    if not rows:
        return 0
    events: list[tuple[str, dict]] = []
    with store.catalog() as c:
        for e in rows:
            fp = fingerprint(e["etype"], e["message"], e["service"] or "")
            day = time.strftime("%Y-%m-%d", time.gmtime(e["start_ns"] / 1e9))
            cur = c.execute("SELECT * FROM issues WHERE project_id = ? AND fingerprint = ?", (project_id, fp)).fetchone()
            if cur is None:
                c.execute("INSERT INTO issues (project_id, fingerprint, etype, message, service, first_ns, last_ns, count, stack, traces, daily) VALUES (?,?,?,?,?,?,?,1,?,?,?)",
                          (project_id, fp, e["etype"], e["message"], e["service"] or "", e["start_ns"], e["start_ns"], e["stack"] or "", json.dumps([e["trace_id"]]), json.dumps({day: 1})))
                events.append(("issue.new", {**e, "fingerprint": fp}))
                continue
            traces = [t for t in json.loads(cur["traces"]) if t != e["trace_id"]][-9:] + [e["trace_id"]]
            daily = json.loads(cur["daily"])
            daily[day] = daily.get(day, 0) + 1
            daily = dict(sorted(daily.items())[-30:])
            state, regressed = cur["state"], cur["regressed"]
            if state == "resolved":
                state, regressed = "open", 1
                events.append(("issue.regressed", {**e, "fingerprint": fp}))
            c.execute("UPDATE issues SET last_ns = max(last_ns, ?), count = count + 1, stack = CASE WHEN ? != '' THEN ? ELSE stack END, traces = ?, daily = ?, state = ?, regressed = ? WHERE id = ?",
                      (e["start_ns"], e["stack"] or "", e["stack"] or "", json.dumps(traces), json.dumps(daily), state, regressed, cur["id"]))
        c.execute("UPDATE issue_settings SET last_sweep_ns = ? WHERE project_id = ?", (max(x["start_ns"] for x in rows), project_id))
    if notify and events:
        org, proj = alerts._where(store, project_id)
        for kind, e in events[:20]:  # a storm of new issues sends at most 20 notifications per sweep
            word = "New issue" if kind == "issue.new" else "Regression"
            text = f"[openlogfire] {word} in {org}/{proj}: {e['etype']}: {e['message'][:200]} ({e['service'] or 'unknown service'})"
            alerts._enqueue(store, project_id, None, kind, {"event": kind, "text": text, "issue": {"fingerprint": e["fingerprint"], "type": e["etype"], "message": e["message"],
                                                                                              "service": e["service"], "trace_id": e["trace_id"]},
                                                            "project": {"org": org, "slug": proj}}, int(now))
    return len(rows)


def list_issues(store: Store, project_id: int, state: str = "open", q: str = "") -> list[dict]:
    sql, args = "SELECT * FROM issues WHERE project_id = ? AND state = ?", [project_id, state if state in STATES else "open"]
    if q:
        sql += " AND (etype LIKE ? OR message LIKE ? OR service LIKE ?)"
        args += [f"%{q}%"] * 3
    with store.catalog() as c:
        rows = [dict(r) for r in c.execute(sql + " ORDER BY last_ns DESC LIMIT 500", args)]
    for r in rows:
        r["daily"] = json.loads(r["daily"])
        r["traces"] = json.loads(r["traces"])
    return rows


def counts(store: Store, project_id: int) -> dict:
    with store.catalog() as c:
        got = dict(c.execute("SELECT state, count(*) FROM issues WHERE project_id = ? GROUP BY state", (project_id,)).fetchall())
    return {s: got.get(s, 0) for s in STATES}


def get(store: Store, project_id: int, issue_id: int) -> dict | None:
    with store.catalog() as c:
        r = c.execute("SELECT * FROM issues WHERE id = ? AND project_id = ?", (issue_id, project_id)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["daily"], d["traces"] = json.loads(d["daily"]), json.loads(d["traces"])
    return d


def set_state(store: Store, project_id: int, issue_id: int, state: str, who: str) -> bool:
    if state not in STATES:
        raise ValueError("unknown state")
    with store.catalog() as c:
        return c.execute("UPDATE issues SET state = ?, regressed = CASE WHEN ? = 'open' THEN regressed ELSE 0 END, state_changed_at = ?, state_changed_by = ? WHERE id = ? AND project_id = ?",
                         (state, state, int(time.time()), who, issue_id, project_id)).rowcount > 0
