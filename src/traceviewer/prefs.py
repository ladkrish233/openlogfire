"""Per-user UI preferences (favorites, What's new read state, log columns, Playground settings, theme), so they follow the
user across browsers as in Logfire. The page carries them in <head>; theme.js mirrors them into localStorage and sends
changes back. Local mode has one user."""

from __future__ import annotations

import json
import time

from fastapi import APIRouter, HTTPException, Request

from .auth import current_user, get_auth

KEYS = ("olf.favs", "olf.news.read", "olf.news.hide", "olf.logcols", "olf.pg.settings", "olf.pgstyle", "olf.theme", "olf.side", "olf.live.saved")
MAX_VALUE = 20_000
router = APIRouter()


def user_key(request: Request) -> str | None:
    a = get_auth(request)
    if a.local:
        return "local"
    u = current_user(request)
    return f"u:{u['id']}" if u else None


def load(acc, key: str) -> dict:
    return {r[0]: r[1] for r in acc._all("SELECT key, value FROM user_prefs WHERE user_key = ?", (key,))}


@router.put("/api/prefs/{key}")
async def put_pref(request: Request, key: str):
    """Body: the value as text (what localStorage holds). An empty body deletes it."""
    a, uk = get_auth(request), user_key(request)
    if uk is None:
        raise HTTPException(401, "sign in first")
    if key not in KEYS:
        raise HTTPException(404, "unknown preference")
    a.require_api_csrf(request)
    body = (await request.body())[:MAX_VALUE + 1]
    if len(body) > MAX_VALUE:
        raise HTTPException(413, "preference too large")
    if body:
        a.accounts._exec("INSERT INTO user_prefs (user_key, key, value, updated_at) VALUES (?, ?, ?, ?) ON CONFLICT (user_key, key) DO UPDATE SET "
                         "value = excluded.value, updated_at = excluded.updated_at", (uk, key, body.decode("utf-8", "replace"), int(time.time())))
    else:
        a.accounts._exec("DELETE FROM user_prefs WHERE user_key = ? AND key = ?", (uk, key))
    return {"ok": True}


def page_json(request: Request) -> str:
    """The user's preferences for the page head ("" when there is no user, e.g. a read-token embed)."""
    try:
        uk = user_key(request)
        # "<" escaped so a stored value can never close the <script> tag it is embedded in
        return json.dumps(load(get_auth(request).accounts, uk)).replace("<", "\\u003c") if uk else ""
    except Exception:  # preferences must never break a page
        return ""
