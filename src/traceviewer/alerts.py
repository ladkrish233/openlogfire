"""Alert rules and webhooks. A rule compares one metric over a trailing window, read from the hourly rollups (never span
rows), so the window is hour-aligned: a window of N hours covers the current hour plus the N previous hours' buckets that
start at or after ``now - window`` rounded down to the hour. A firing rule is delivered to every enabled webhook of its
project: JSON body that is also Slack-compatible (a top-level ``text``), signed with HMAC-SHA256 over ``<timestamp>.<body>``
in ``X-OpenLogfire-Signature``. A failed delivery is retried with backoff by the scheduler (one attempt per due tick) and
every attempt is recorded in ``webhook_deliveries``. Targets go through ``netguard`` (SSRF).

The signing secret must be known to the sender, so it is stored in the catalog as plain text (same trust as the database
file itself) and is returned only when the webhook is created.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import secrets
import time

from . import mailer, netguard, rollup, sqlquery
from .store import Store

METRICS = {"error_rate": "share of spans that failed (0-1)", "p95_latency_ms": "p95 of root-span latency in ms (histogram bucket edge)",
           "cost": "summed cost", "trace_count": "number of traces"}
OPS = (">", "<")
MIN_WINDOW_S, MAX_WINDOW_S, MAX_COOLDOWN_S = 3600, 7 * 86400, 30 * 86400
MAX_ATTEMPTS = 4
BACKOFF_S = (30, 120, 480)  # wait before attempt 2, 3, 4
RETRY_STATUS = (408, 425, 429)
MAX_WEBHOOKS = 20
PAGERDUTY_URL = "https://events.pagerduty.com/v2/enqueue"
KINDS = {"webhook": "Webhook (signed JSON)", "slack": "Slack", "teams": "Microsoft Teams", "pagerduty": "PagerDuty (Events API v2)", "email": "Email (SMTP, e.g. Outlook)", "admins": "Email the organization admins"}
_OPEN_BUCKET_MS = rollup.LATENCY_EDGES_MS[-1] + 1  # p95 landed in the open last bucket: above every edge


class AlertError(ValueError):
    status = 422


def _int(v, lo, hi, what):
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise AlertError(f"{what} must be an integer from {lo} to {hi}")
    return v


# -- webhooks ---------------------------------------------------------------------------------------------
def create_webhook(store: Store, project_id: int, name, url, kind: str = "webhook") -> dict:
    """A notification channel. ``url`` is the URL (webhook, slack, teams), a list of addresses (email) or unused (admins)."""
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
        raise AlertError("name must be 1-100 characters")
    if kind not in KINDS:
        raise AlertError(f"type must be one of: {', '.join(KINDS)}")
    url = url.strip() if isinstance(url, str) else ""
    if kind in ("email", "admins") and not mailer.configured():
        raise AlertError("email is not configured on this server: set OPENLOGFIRE_SMTP_HOST (see docs/alerts.md)")
    if kind == "email":
        try:
            url = ", ".join(mailer.parse_addresses(url))
        except mailer.MailError as e:
            raise AlertError(str(e)) from None
    elif kind == "admins":
        url = ""
    elif kind == "pagerduty":  # the "url" holds the service's integration (routing) key
        if not re.fullmatch(r"[A-Za-z0-9]{20,64}", url):
            raise AlertError("give the PagerDuty integration key (Events API v2) of the service")
    else:
        if not url or len(url) > 2000:
            raise AlertError("url is required")
        netguard.check_url(url)
    secret = "whsec_" + secrets.token_urlsafe(24)
    with store.catalog() as c:
        if c.execute("SELECT COUNT(*) FROM webhooks WHERE project_id = ?", (project_id,)).fetchone()[0] >= MAX_WEBHOOKS:
            raise AlertError(f"at most {MAX_WEBHOOKS} notification channels per project")
        hid = c.execute("INSERT INTO webhooks (project_id, name, url, secret, kind, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (project_id, name.strip(), url, secret, kind, int(time.time()))).lastrowid
    return {**_hook(store, project_id, hid), "secret": secret if kind == "webhook" else None}


def _hook(store: Store, project_id: int, hook_id: int) -> dict | None:
    with store.catalog() as c:
        r = c.execute("SELECT id, name, url, kind, enabled, created_at FROM webhooks WHERE id = ? AND project_id = ?", (hook_id, project_id)).fetchone()
    return dict(r) if r else None


def list_webhooks(store: Store, project_id: int) -> list[dict]:
    with store.catalog() as c:
        return [dict(r) for r in c.execute("SELECT id, name, url, kind, enabled, created_at FROM webhooks WHERE project_id = ? ORDER BY id", (project_id,))]


def delete_webhook(store: Store, project_id: int, hook_id: int) -> bool:
    with store.catalog() as c:
        return c.execute("DELETE FROM webhooks WHERE id = ? AND project_id = ?", (hook_id, project_id)).rowcount > 0


# -- rules ------------------------------------------------------------------------------------------------
def _create_sql_rule(store: Store, project_id: int, b: dict) -> dict:
    """A rule that fires when its SELECT returns at least one row. The query is run once now, so a mistake is reported here."""
    name, sql = b.get("name"), b.get("sql")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
        raise AlertError("name must be 1-100 characters")
    if not isinstance(sql, str) or not sql.strip():
        raise AlertError("sql is required")
    window = b.get("sql_window", "1h")
    if window not in sqlquery.WINDOWS or window == "all":
        raise AlertError("sql_window must be one of " + ", ".join(w for w in sqlquery.WINDOWS if w != "all"))
    try:
        minutes = float(b.get("interval_min", 5))
    except (TypeError, ValueError):
        raise AlertError("interval_min must be a number") from None
    interval = _int(int(minutes * 60), 60, 86400, "interval_min (1 to 1440 minutes)")
    cooldown = _int(b.get("cooldown_s", 3600), 0, MAX_COOLDOWN_S, "cooldown_s")
    try:
        sqlquery.run(store, project_id, sql, window, 1, internal=True)
    except sqlquery.QueryError as e:
        raise AlertError(f"the query does not run: {e}") from None
    with store.catalog() as c:
        rid = c.execute("INSERT INTO alert_rules (project_id, name, metric, op, threshold, window_s, cooldown_s, created_at, sql, sql_window, interval_s) "
                        "VALUES (?, ?, 'sql', '>', 0, 3600, ?, ?, ?, ?, ?)", (project_id, name.strip(), cooldown, int(time.time()), sql.strip(), window, interval)).lastrowid
    return _rule(store, project_id, rid)


def create_rule(store: Store, project_id: int, b: dict) -> dict:
    if b.get("sql") not in (None, ""):
        return _create_sql_rule(store, project_id, b)
    name, metric, op, thr = b.get("name"), b.get("metric"), b.get("op", ">"), b.get("threshold")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
        raise AlertError("name must be 1-100 characters")
    if metric not in METRICS:
        raise AlertError(f"metric must be one of {', '.join(METRICS)}")
    if op not in OPS:
        raise AlertError("op must be > or <")
    if isinstance(thr, bool) or not isinstance(thr, (int, float)) or not math.isfinite(thr):
        raise AlertError("threshold must be a finite number")
    window = _int(b.get("window_s", 3600), MIN_WINDOW_S, MAX_WINDOW_S, "window_s (the rollups are hourly)")
    cooldown = _int(b.get("cooldown_s", 3600), 0, MAX_COOLDOWN_S, "cooldown_s")
    with store.catalog() as c:
        rid = c.execute("INSERT INTO alert_rules (project_id, name, metric, op, threshold, window_s, cooldown_s, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (project_id, name.strip(), metric, op, float(thr), window, cooldown, int(time.time()))).lastrowid
    return _rule(store, project_id, rid)


def set_rule_enabled(store: Store, project_id: int, rule_id: int, enabled: bool) -> bool:
    with store.catalog() as c:
        return c.execute("UPDATE alert_rules SET enabled = ? WHERE id = ? AND project_id = ?", (int(enabled), rule_id, project_id)).rowcount > 0


def _rule(store: Store, project_id: int, rule_id: int) -> dict | None:
    with store.catalog() as c:
        r = c.execute("SELECT * FROM alert_rules WHERE id = ? AND project_id = ?", (rule_id, project_id)).fetchone()
    return dict(r) if r else None


def list_rules(store: Store, project_id: int) -> list[dict]:
    with store.catalog() as c:
        return [dict(r) for r in c.execute("SELECT * FROM alert_rules WHERE project_id = ? ORDER BY id", (project_id,))]


def delete_rule(store: Store, project_id: int, rule_id: int) -> bool:
    with store.catalog() as c:
        return c.execute("DELETE FROM alert_rules WHERE id = ? AND project_id = ?", (rule_id, project_id)).rowcount > 0


# -- evaluation -------------------------------------------------------------------------------------------
def metric_value(store: Store, project_id: int, metric: str, window_s: int, now: float) -> float | None:
    """The metric over the trailing window from the rollups; None when there is nothing to compute it from."""
    lo = int(now - window_s) // 3600 * 3600
    rows = store.metrics(project_id, lo, int(now) + 1, (), 3600)
    spans, traces, errors = sum(r["spans"] for r in rows), sum(r["traces"] for r in rows), sum(r["errors"] for r in rows)
    if metric == "trace_count":
        return float(traces)
    if metric == "cost":
        return float(sum(r["cost"] for r in rows))
    if metric == "error_rate":
        return errors / spans if spans else None
    hist = [sum(r["latency_hist"][i] for r in rows) for i in range(rollup.N_BUCKETS)]
    if not sum(hist):
        return None
    q = rollup._quantile(hist, 0.95)
    return float(_OPEN_BUCKET_MS if q is None else q)


def _where(store: Store, project_id: int) -> tuple[str, str]:
    with store.catalog() as c:
        r = c.execute("SELECT o.slug, p.slug FROM projects p JOIN organizations o ON o.id = p.org_id WHERE p.id = ?", (project_id,)).fetchone()
    return (r[0], r[1]) if r else ("?", "?")


def _enqueue(store: Store, project_id: int, rule_id: int | None, event: str, payload: dict, now: int, hook_id: int | None = None) -> list[int]:
    ids = []
    with store.catalog() as c:
        hooks = [r[0] for r in c.execute("SELECT id FROM webhooks WHERE project_id = ? AND enabled = 1" + (" AND id = ?" if hook_id else ""),
                                          (project_id, hook_id) if hook_id else (project_id,))]
        for h in hooks:
            ids.append(c.execute("INSERT INTO webhook_deliveries (project_id, webhook_id, rule_id, event, payload, status, next_attempt_at, created_at) "
                                 "VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)", (project_id, h, rule_id, event, json.dumps(payload), now, now)).lastrowid)
    return ids


def evaluate(store: Store, now: float | None = None) -> list[int]:
    """Check every enabled rule; a rule that holds and is out of cooldown fires: queue a delivery per webhook. Returns fired rule ids."""
    now = now if now is not None else time.time()
    with store.catalog() as c:
        rules = [dict(r) for r in c.execute("SELECT * FROM alert_rules WHERE enabled = 1")]
    fired = []
    for r in rules:
        if r["metric"] == "sql":
            if _run_sql_rule(store, r, now):
                fired.append(r["id"])
            continue
        v = metric_value(store, r["project_id"], r["metric"], r["window_s"], now)
        if v is None or not (v > r["threshold"] if r["op"] == ">" else v < r["threshold"]):
            continue
        if r["last_fired_at"] is not None and now - r["last_fired_at"] < r["cooldown_s"]:
            continue
        with store.catalog() as c:
            c.execute("UPDATE alert_rules SET last_fired_at = ?, last_value = ? WHERE id = ?", (int(now), v, r["id"]))
        org, proj = _where(store, r["project_id"])
        text = (f"[openlogfire] Alert '{r['name']}' fired in {org}/{proj}: {r['metric']} = {v:.4g} "
                f"(rule: {r['op']} {r['threshold']:g} over {r['window_s'] // 3600}h)")
        _enqueue(store, r["project_id"], r["id"], "alert.fired", {
            "event": "alert.fired", "text": text, "fired_at": int(now), "value": v,
            "rule": {k: r[k] for k in ("id", "name", "metric", "op", "threshold", "window_s")}, "project": {"org": org, "slug": proj}}, int(now))
        fired.append(r["id"])
    return fired


def _run_sql_rule(store: Store, r: dict, now: float) -> bool:
    """Run a SQL rule if it is due; fire (queue the notifications) when it returns rows and the cooldown has passed."""
    if r["last_run_at"] is not None and now - r["last_run_at"] < r["interval_s"]:
        return False
    try:
        res = sqlquery.run(store, r["project_id"], r["sql"], r["sql_window"], 20, internal=True)
        err = None
    except sqlquery.QueryError as e:
        res, err = None, str(e)[:300]
    n = len(res["rows"]) if res else 0
    with store.catalog() as c:
        c.execute("UPDATE alert_rules SET last_run_at = ?, last_error = ? WHERE id = ?", (int(now), err, r["id"]))
    if not n or (r["last_fired_at"] is not None and now - r["last_fired_at"] < r["cooldown_s"]):
        return False
    with store.catalog() as c:
        c.execute("UPDATE alert_rules SET last_fired_at = ?, last_value = ? WHERE id = ?", (int(now), float(n), r["id"]))
    org, proj = _where(store, r["project_id"])
    preview = [dict(zip(res["columns"], row)) for row in res["rows"][:5]]
    text = f"[openlogfire] Alert '{r['name']}' fired in {org}/{proj}: the query returned {n}{'+' if res['truncated'] else ''} row{'' if n == 1 else 's'}"
    _enqueue(store, r["project_id"], r["id"], "alert.fired", {"event": "alert.fired", "text": text, "fired_at": int(now), "value": n, "rows": preview,
             "rule": {"id": r["id"], "name": r["name"], "metric": "sql", "sql": r["sql"], "window": r["sql_window"]}, "project": {"org": org, "slug": proj}}, int(now))
    return True


# -- delivery ---------------------------------------------------------------------------------------------
def sign(secret: str, ts: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()


def admin_emails(store: Store, project_id: int) -> list[str]:
    """Active owners and admins of the project's organization."""
    with store.catalog() as c:
        return [r[0] for r in c.execute(
            "SELECT u.email FROM memberships m JOIN users u ON u.id = m.user_id JOIN projects p ON p.org_id = m.org_id "
            "WHERE p.id = ? AND m.role IN ('owner', 'admin') AND u.is_active = 1 ORDER BY u.email", (project_id,))]


def _email_body(p: dict) -> str:
    lines = [p.get("text", "")]
    for r in p.get("results") or []:
        lines.append(f"- {r.get('target')}: {'ok' if r.get('ok') else 'FAILED'}" + (f" ({r.get('error')})" if r.get("error") else ""))
    lines.append("\n-- openlogfire")
    return "\n".join(lines)


def _deliver(store: Store, d: dict, h, now: int) -> tuple[int | None, str | None, bool]:
    """One attempt by channel kind: (http status, error, retry?)."""
    p = json.loads(d["payload"])
    text = str(p.get("text", ""))
    kind = h["kind"]
    try:
        if kind in ("email", "admins"):
            to = mailer.parse_addresses(h["url"]) if kind == "email" else admin_emails(store, d["project_id"])
            if not to:
                return None, "the organization has no active admin with an email address", False
            mailer.send(to, text.split("\n")[0][:120] or "openlogfire notification", _email_body(p))
            return None, None, False
        body, ts = d["payload"].encode(), str(now)
        headers = {"Content-Type": "application/json", "User-Agent": "openlogfire-webhook", "X-OpenLogfire-Event": d["event"], "X-OpenLogfire-Delivery": str(d["id"])}
        target = h["url"]
        if kind == "slack":
            body = json.dumps({"text": text}).encode()
        elif kind == "pagerduty":  # one incident per rule (or event), so repeats update it instead of paging again
            body = json.dumps({"routing_key": h["url"], "event_action": "trigger", "dedup_key": f"openlogfire-{d['project_id']}-{d.get('rule_id') or d['event']}",
                               "payload": {"summary": (text.split("\n")[0] or "openlogfire alert")[:1024], "source": "openlogfire", "severity": "error",
                                           "custom_details": {"text": text[:4000], "event": d["event"]}}}).encode()
            target = PAGERDUTY_URL
        elif kind == "teams":  # an Adaptive Card message, the format Teams Workflows webhooks take; "text" serves older connectors
            card = {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.4",
                    "body": [{"type": "TextBlock", "text": text, "wrap": True}]}
            body = json.dumps({"type": "message", "text": text, "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "content": card}]}).encode()
        else:
            headers.update({"X-OpenLogfire-Timestamp": ts, "X-OpenLogfire-Signature": sign(h["secret"], ts, body)})
        status, _ = netguard.request(target, body, headers, timeout=10)
        if not 200 <= status < 300:
            return status, f"HTTP {status}", status >= 500 or status in RETRY_STATUS
        return status, None, False
    except mailer.MailError as e:
        return None, str(e), "not configured" not in str(e) and "must be" not in str(e)
    except netguard.Blocked as e:
        return None, str(e), False
    except OSError as e:
        return None, f"network error: {str(e)[:200]}", True


def _attempt(store: Store, d: dict, now: int, single: bool = False) -> None:
    """One attempt for delivery row ``d``; records the outcome (and the retry time) on the row."""
    with store.catalog() as c:
        h = c.execute("SELECT url, secret, kind FROM webhooks WHERE id = ?", (d["webhook_id"],)).fetchone()
    status, err, retry = None, None, False
    if h is None:
        err = "channel was deleted"
    else:
        status, err, retry = _deliver(store, d, h, now)
    attempts = d["attempts"] + 1
    ok = err is None
    state = "ok" if ok else "pending" if retry and not single and attempts < MAX_ATTEMPTS else "failed"
    nxt = now + BACKOFF_S[min(attempts - 1, len(BACKOFF_S) - 1)] if state == "pending" else now
    with store.catalog() as c:
        c.execute("UPDATE webhook_deliveries SET status = ?, attempts = ?, next_attempt_at = ?, http_status = ?, error = ?, delivered_at = ? WHERE id = ?",
                  (state, attempts, nxt, status, err, now if ok else None, d["id"]))


def process_deliveries(store: Store, now: float | None = None, limit: int = 50) -> int:
    """Attempt every pending delivery that is due. Returns how many attempts were made."""
    now = int(now if now is not None else time.time())
    with store.catalog() as c:
        due = [dict(r) for r in c.execute("SELECT * FROM webhook_deliveries WHERE status = 'pending' AND next_attempt_at <= ? ORDER BY id LIMIT ?", (now, limit))]
    for d in due:
        _attempt(store, d, now)
    return len(due)


def send_test(store: Store, project_id: int, hook_id: int, org_slug: str, project_slug: str, now: float | None = None) -> dict | None:
    """The 'test webhook' button: one immediate, single attempt (no retries) logged like any delivery."""
    now = int(now if now is not None else time.time())
    if _hook(store, project_id, hook_id) is None:
        return None
    payload = {"event": "webhook.test", "text": f"[openlogfire] Test delivery from {org_slug}/{project_slug}", "fired_at": now,
               "project": {"org": org_slug, "slug": project_slug}}
    with store.catalog() as c:
        did = c.execute("INSERT INTO webhook_deliveries (project_id, webhook_id, event, payload, status, next_attempt_at, created_at) "
                        "VALUES (?, ?, 'webhook.test', ?, 'pending', ?, ?)", (project_id, hook_id, json.dumps(payload), now, now)).lastrowid
        d = dict(c.execute("SELECT * FROM webhook_deliveries WHERE id = ?", (did,)).fetchone())
    _attempt(store, d, now, single=True)
    return next(x for x in deliveries(store, project_id, 5) if x["id"] == did)


def deliveries(store: Store, project_id: int, limit: int = 50) -> list[dict]:
    with store.catalog() as c:
        return [dict(r) for r in c.execute(
            "SELECT d.id, d.webhook_id, w.name AS webhook, d.rule_id, d.event, d.status, d.attempts, d.http_status, d.error, d.created_at, d.delivered_at, d.next_attempt_at "
            "FROM webhook_deliveries d LEFT JOIN webhooks w ON w.id = d.webhook_id WHERE d.project_id = ? ORDER BY d.id DESC LIMIT ?", (project_id, limit))]
