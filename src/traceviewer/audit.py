"""Audit log: who changed what, and when, for the sensitive actions of an organization.

One middleware watches state-changing requests and, when one succeeds, records a row: the signed-in user's email (or ``token``), an action name
such as ``member.role`` or ``gateway.credential.rotate``, a target made only of ids and slugs from the URL, the client address, and the time. It
never stores request or response bodies, so keys, passwords and tokens cannot end up here.

shortcut: the client address is the socket peer, which behind a reverse proxy is the proxy (X-Forwarded-For is not trusted). Rows older than a year
are pruned. Actions are matched by URL, so a new sensitive route must be added to ``RULES``.
"""

from __future__ import annotations

import re
import time

from fastapi import FastAPI, Request

from .store import Store

KEEP_S = 365 * 86400
_ORG = r"^/o/(?P<org>[^/]+)"
_PROJ = _ORG + r"/p/(?P<proj>[^/]+)"
# (method, pattern, action); named groups org / proj / id / slug become the target
RULES: list[tuple[str, re.Pattern, str]] = [(m, re.compile(p), a) for m, p, a in (
    ("POST", _ORG + r"/settings/projects$", "project.create"),
    ("POST", _ORG + r"/settings/projects/(?P<slug>[^/]+)/delete$", "project.delete"),
    ("POST", _ORG + r"/settings/tokens$", "token.create"),
    ("POST", _ORG + r"/settings/tokens/(?P<id>\d+)/revoke$", "token.revoke"),
    ("POST", _ORG + r"/settings/members$", "member.add"),
    ("POST", _ORG + r"/settings/members/(?P<id>\d+)/role$", "member.role"),
    ("POST", _ORG + r"/settings/members/(?P<id>\d+)/remove$", "member.remove"),
    ("POST", _ORG + r"/settings/organization$", "org.rename"),
    ("POST", _ORG + r"/settings/organization/sso$", "org.sso"),
    ("POST", _ORG + r"/settings/organization/delete$", "org.delete"),
    ("POST", _PROJ + r"/(?:api/)?gateway/credentials$", "gateway.credential.add"),
    ("POST", _PROJ + r"/(?:api/)?gateway/credentials/(?P<id>\d+)/(?:rotate|key)$", "gateway.credential.rotate"),
    ("POST", _PROJ + r"/gateway/credentials/(?P<id>\d+)/delete$", "gateway.credential.remove"),
    ("DELETE", _PROJ + r"/api/gateway/credentials/(?P<id>\d+)$", "gateway.credential.remove"),
    ("POST", _PROJ + r"/(?:api/)?gateway/models$", "gateway.model.add"),
    ("POST", _PROJ + r"/gateway/models/(?P<id>\d+)/delete$", "gateway.model.remove"),
    ("DELETE", _PROJ + r"/api/gateway/models/(?P<id>\d+)$", "gateway.model.remove"),
    ("POST", _PROJ + r"/(?:api/)?gateway/limits$", "gateway.limits"),
    ("POST", _PROJ + r"/(?:api/)?gateway/settings$", "gateway.health_interval"),
    ("POST", _PROJ + r"/(?:api/)?alerts$", "alert.create"),
    ("POST", _PROJ + r"/alerts/(?P<id>\d+)/delete$", "alert.delete"),
    ("DELETE", _PROJ + r"/api/alerts/(?P<id>\d+)$", "alert.delete"),
    ("POST", _PROJ + r"/(?:api/)?webhooks$", "channel.add"),
    ("POST", _PROJ + r"/webhooks/(?P<id>\d+)/delete$", "channel.remove"),
    ("DELETE", _PROJ + r"/api/webhooks/(?P<id>\d+)$", "channel.remove"),
    ("POST", _PROJ + r"/datasets/(?P<id>\d+)/delete$", "dataset.delete"),
    ("DELETE", _PROJ + r"/api/datasets/(?P<id>\d+)$", "dataset.delete"),
    ("DELETE", _PROJ + r"/api/dashboards/(?P<id>\d+)$", "dashboard.delete"),
    ("POST", _PROJ + r"/experiments/(?P<id>\d+)/delete$", "experiment.delete"),
    ("POST", r"^/account/password$", "auth.password"),
    ("POST", r"^/logout$", "auth.logout"),
)]


def classify(method: str, path: str) -> tuple[str, dict] | None:
    for m, rx, action in RULES:
        if m == method and (g := rx.match(path)):
            return action, g.groupdict()
    return None


def record(store: Store, org_id: int, project_id: int | None, actor: str | None, action: str, target: str, ip: str | None, now: float | None = None) -> None:
    now = int(now if now is not None else time.time())
    with store.catalog() as c:
        c.execute("INSERT INTO audit_log (org_id, project_id, actor, action, target, ip, ts) VALUES (?, ?, ?, ?, ?, ?, ?)", (org_id, project_id, actor, action, target[:200], ip, now))
        if now % 50 == 0:  # prune now and then, not on every write
            c.execute("DELETE FROM audit_log WHERE ts < ?", (now - KEEP_S,))


def recent(store: Store, org_id: int, limit: int = 200, action: str = "") -> list[dict]:
    q, args = "SELECT id, project_id, actor, action, target, ip, ts FROM audit_log WHERE org_id = ?", [org_id]
    if action:
        q += " AND action LIKE ?"
        args.append(action.replace("%", "").replace("_", "\\_") + "%")
        q = q.replace("action LIKE ?", "action LIKE ? ESCAPE '\\'")
    with store.catalog() as c:
        return [dict(r) for r in c.execute(q + " ORDER BY id DESC LIMIT ?", (*args, max(1, min(int(limit), 1000))))]


def install(app: FastAPI) -> None:
    from .api import get_store_for
    from .auth import current_user, get_auth

    @app.middleware("http")
    async def _audit(request: Request, call_next):
        resp = await call_next(request)
        if request.method not in ("POST", "DELETE"):
            return resp
        try:
            path, status = request.url.path, resp.status_code
            hit = classify(request.method, path)
            if hit is None or not 200 <= status < 400:
                return resp
            action, g = hit
            a = get_auth(request)
            org = a.accounts.org_by_slug(g["org"]) if g.get("org") else None
            proj = a.accounts.project(org["id"], g["proj"]) if org and g.get("proj") else None
            try:
                user = current_user(request)
            except Exception:
                user = None
            target = g.get("slug") or g.get("proj") or (("#" + g["id"]) if g.get("id") else "") or g.get("org") or ""
            record(get_store_for(request.app), org["id"] if org else 0, proj["id"] if proj else None, user["email"] if user else "token", action, target, request.client.host if request.client else None)
        except Exception:  # the audit trail must never break a request
            import logging

            logging.getLogger(__name__).exception("audit: recording failed")
        return resp
