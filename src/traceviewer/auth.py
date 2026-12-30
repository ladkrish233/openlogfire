"""Authentication, authorization scope resolution, CSRF and login rate limiting.

Two modes (``Config.auth``):
  * LOCAL (default): no login. One implicit organization ``local``; the caller is treated as its owner.
  * SERVER (OPENLOGFIRE_AUTH=1): UI + read API need a session or a read token; ingest needs a write token.

Every route resolves a ``Scope`` (a project) or ``OrgCtx`` (an organization) through the functions
here, and every store query then takes that scope's ``project_id``. Anything the caller may not see
answers 404, so ids of other tenants cannot be probed.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlencode

from fastapi import HTTPException, Request

from .config import Config
from .store import DEFAULT_ORG_ID
from .tenancy import Accounts, role_at_least, token_kind

SESSION_COOKIE = "olf_session"
NONCE_COOKIE = "olf_nonce"
LOCAL_ORG = "local"


class AuthRequired(Exception):
    """No valid credentials: the UI answers with a redirect to /login, the API with 401."""


class Redirect(Exception):
    def __init__(self, url: str, status: int = 307):
        self.url, self.status = url, status


def resolve_secret(config: Config) -> bytes:
    """OPENLOGFIRE_SECRET_KEY, else (server mode) a key generated once into <data dir>/secret.key (0600)."""
    if config.secret_key:
        return config.secret_key.encode()
    if not config.auth:
        return secrets.token_bytes(32)  # local mode: per-process, only signs CSRF tokens
    path = Path(config.db_path).resolve().parent / "secret.key"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return path.read_bytes().strip()
    with os.fdopen(fd, "wb") as f:
        key = secrets.token_hex(32).encode()
        f.write(key)
    return key


class LoginLimiter:
    """In-memory failed-login counters: per (email, ip) 5 failures / 15 min, per ip ``ip_max``, and ``global_max``
    overall, so spraying many emails from one address (or many addresses) is slowed too. Memory is bounded.

    shortcut: per process and lost on restart; behind a reverse proxy every client shares the proxy
    ip unless the proxy is trusted for X-Forwarded-For (not done). Move to the database to harden.
    """

    CAP = 10_000

    def __init__(self, max_fail: int = 5, window_s: float = 900.0, ip_max: int = 20, global_max: int = 200):
        self.max_fail, self.window, self.ip_max, self.global_max = max_fail, window_s, ip_max, global_max
        self._f: dict[tuple[str, str], list[float]] = {}
        self._ip: dict[str, list[float]] = {}
        self._g: list[float] = []
        self._lock = threading.Lock()

    def _recent(self, d: dict, key) -> list[float]:
        cut = time.monotonic() - self.window
        v = [t for t in d.get(key, []) if t > cut]
        if v:
            d[key] = v
        else:
            d.pop(key, None)
        return v

    def blocked(self, key) -> bool:
        with self._lock:
            cut = time.monotonic() - self.window
            self._g = [t for t in self._g if t > cut]
            return (len(self._recent(self._f, key)) >= self.max_fail or len(self._recent(self._ip, key[1])) >= self.ip_max
                    or len(self._g) >= self.global_max)

    def fail(self, key) -> None:
        with self._lock:
            now = time.monotonic()
            for d in (self._f, self._ip):
                if len(d) > self.CAP:  # bound memory under a spray of distinct emails / addresses
                    d.clear()
            self._f.setdefault(key, []).append(now)
            self._ip.setdefault(key[1], []).append(now)
            self._g.append(now)
            del self._g[:-self.global_max - 1]

    def ok(self, key) -> None:
        with self._lock:
            self._f.pop(key, None)


class Auth:
    """Per-app auth state. The database (Accounts) opens lazily: creating the app touches no file."""

    def __init__(self, config: Config, db_path: str):
        self.config, self.db_path = config, db_path
        self.local = not config.auth
        self.limiter = LoginLimiter()
        self._lock = threading.Lock()
        self._accounts: Accounts | None = None
        self._secret: bytes | None = None

    @property
    def accounts(self) -> Accounts:
        with self._lock:
            if self._accounts is None:
                self._accounts = Accounts(self.db_path)
            return self._accounts

    @property
    def secret(self) -> bytes:
        with self._lock:
            if self._secret is None:
                self._secret = resolve_secret(self.config)
            return self._secret

    def close(self) -> None:
        if self._accounts:
            self._accounts.close()

    # -- ingest ------------------------------------------------------------------------------
    def ingest_project(self, headers) -> int | None:
        """Project id this OTLP request may write to, or None (reject with 401). Blocking: threadpool it."""
        if self.local:  # no auth: the optional header picks (and auto-creates) the project
            return self.accounts.local_project_id(headers.get("x-openlogfire-project"))
        token = bearer(headers)
        row = self.accounts.lookup_token(token, "write") if token else None
        return row["project_id"] if row else None

    def reader_project(self, headers) -> int | None:
        """Project a token-authenticated reader (the Logfire SDK polling managed variables) may read: a write or read token."""
        if self.local:
            return self.accounts.local_project_id(headers.get("x-openlogfire-project"))
        token = bearer(headers)
        row = (self.accounts.lookup_token(token, "write") or self.accounts.lookup_token(token, "read")) if token else None
        return row["project_id"] if row else None

    # -- CSRF --------------------------------------------------------------------------------
    def csrf_token(self, request: Request) -> str:
        binding = request.cookies.get(SESSION_COOKIE) or request.cookies.get(NONCE_COOKIE) or getattr(request.state, "nonce", "")
        return hmac.new(self.secret, b"csrf|" + binding.encode(), hashlib.sha256).hexdigest()

    def check_csrf(self, request: Request, supplied: str) -> bool:
        return bool(supplied) and hmac.compare_digest(self.csrf_token(request), supplied)

    def require_api_csrf(self, request: Request) -> None:
        """JSON writes authenticated by the session cookie must carry X-CSRF-Token (token-authenticated calls need none)."""
        if not self.check_csrf(request, request.headers.get("x-csrf-token", "")):
            raise HTTPException(403, "invalid or missing CSRF token: send the X-CSRF-Token header")


def bearer(headers) -> str | None:
    """`Bearer <token>`, or a bare openlogfire token: the Logfire SDK sends its token without the scheme."""
    h = headers.get("authorization", "").strip()
    if h[:7].lower() == "bearer ":
        return h[7:].strip()
    return h if token_kind(h) else None


def get_auth(request: Request) -> Auth:
    return request.app.state.auth


@dataclass
class Scope:
    """What a request may touch: one project. ``role`` is None for read-token access."""

    project_id: int
    project_slug: str
    project_name: str
    org_id: int
    org_slug: str
    org_name: str
    role: str | None
    user: object | None = None
    token: str | None = None

    @property
    def base(self) -> str:
        return f"/o/{self.org_slug}/p/{self.project_slug}"

    @property
    def tq(self) -> str:
        """Query string that keeps read-token access alive across the links on a page."""
        return f"?token={self.token}" if self.token else ""


@dataclass
class OrgCtx:
    org_id: int
    org_slug: str
    org_name: str
    role: str
    user: object | None = None


def current_user(request: Request):
    """The signed-in user (server mode) or None. Cached per request."""
    st = request.state
    if not hasattr(st, "user"):
        a = get_auth(request)
        sid = request.cookies.get(SESSION_COOKIE)
        st.user = None if a.local or not sid else a.accounts.session_user(sid)
    return st.user


def _gate(request: Request, user) -> None:
    """A user on a temporary password sees only the account page until they change it."""
    if user["must_change_password"]:
        if "/api" in request.url.path or request.method != "GET":
            raise HTTPException(403, "password change required: sign in and set a new password")
        raise Redirect("/account?change=1")


def request_token(request: Request) -> str | None:
    return request.query_params.get("token") or bearer(request.headers)


def home_url(a: Auth, user) -> str:
    """Where a signed-in user (or anyone, in local mode) lands: first project, else the org's settings."""
    if a.local:
        return f"/o/{LOCAL_ORG}/p/default/"
    for o in a.accounts.orgs_for_user(user["id"]):
        ps = a.accounts.projects(o["id"])
        return f"/o/{o['slug']}/p/{ps[0]['slug']}/" if ps else f"/o/{o['slug']}/settings/projects"
    return "/account"


def _project_scope(a: Auth, org, role, user, slug: str, token=None) -> Scope:
    p = a.accounts.project(org["id"], slug)
    if p is None:
        raise HTTPException(404, "not found")
    return Scope(p["id"], p["slug"], p["name"], org["id"], org["slug"], org["name"], role, user, token)


def _resolve_scope(request: Request) -> Scope:
    """Authorize a read of one project: path (/o/<org>/p/<project>) or query (?org=&project=) plus
    a session, or a read token (which pins the project). Everything else is 401/404."""
    a = get_auth(request)
    pp, q = request.path_params, request.query_params
    org_slug, proj = pp.get("org") or q.get("org"), pp.get("project") or q.get("project")
    if a.local:
        if org_slug not in (None, LOCAL_ORG):
            raise HTTPException(404, "not found")
        org = a.accounts.org_by_id(DEFAULT_ORG_ID)
        return _project_scope(a, org, "owner", None, proj or "default")
    token = request_token(request)
    if token:
        if token_kind(token) != "read":
            raise HTTPException(401, "invalid token")
        row = a.accounts.lookup_token(token, "read")
        if row is None:
            raise HTTPException(401, "invalid token")
        p, org = a.accounts.project_by_id(row["project_id"]), a.accounts.org_by_id(row["org_id"])
        if (org_slug and org_slug != org["slug"]) or (proj and proj != p["slug"]):
            raise HTTPException(404, "not found")
        return Scope(p["id"], p["slug"], p["name"], org["id"], org["slug"], org["name"], None, None, token)
    user = current_user(request)
    if user is None:
        raise AuthRequired
    _gate(request, user)
    if not org_slug or not proj:
        raise HTTPException(404, "project required: pass org and project")
    org = a.accounts.org_by_slug(org_slug)
    role = a.accounts.role_of(user["id"], org["id"]) if org else None
    if role is None:  # unknown org and not-a-member look identical
        raise HTTPException(404, "not found")
    return _project_scope(a, org, role, user, proj)


def resolve_scope(request: Request) -> Scope:
    request.state.scope = scope = _resolve_scope(request)
    return scope


def writer_scope(request: Request) -> Scope:
    """resolve_scope for API writes (member or above). Also accepts the project's own write token, which an
    instrumented app already holds: it may write to that project only (a path naming another project is a 404)."""
    a, token = get_auth(request), bearer(request.headers)
    if a.local or not token or token_kind(token) != "write":
        scope = resolve_scope(request)
    else:
        row = a.accounts.lookup_token(token, "write")
        if row is None:
            raise HTTPException(401, "invalid token")
        p, org = a.accounts.project_by_id(row["project_id"]), a.accounts.org_by_id(row["org_id"])
        pp = request.path_params
        if (pp.get("org") and pp["org"] != org["slug"]) or (pp.get("project") and pp["project"] != p["slug"]):
            raise HTTPException(404, "not found")
        request.state.scope = scope = Scope(p["id"], p["slug"], p["name"], org["id"], org["slug"], org["name"], "member", None, None)
    need(scope, "member")
    if scope.user is not None:  # session cookie: a browser sends it on cross-site requests, a token it does not
        a.require_api_csrf(request)
    return scope


def ui_scope(request: Request) -> Scope:
    """resolve_scope for pages: bare legacy URLs (/, /traces/...) redirect into a project first."""
    a = get_auth(request)
    if "org" not in request.path_params and not (request_token(request) and not a.local):
        user = current_user(request)
        if a.local:
            q = {k: v for k, v in request.query_params.multi_items() if k not in ("project", "org")}
            slug = request.query_params.get("project") or "default"
            path = request.url.path.rstrip("/") if request.url.path != "/" else ""
            raise Redirect(f"/o/{LOCAL_ORG}/p/{slug}{path or '/'}" + (f"?{urlencode(q)}" if q else ""))
        if user is None:
            raise AuthRequired
        raise Redirect(home_url(a, user))
    return resolve_scope(request)


def _resolve_org(request: Request) -> OrgCtx:
    """Authorize an organization-level page (settings): a signed-in member, never a token."""
    a = get_auth(request)
    slug = request.path_params["org"]
    if a.local:
        if slug != LOCAL_ORG:
            raise HTTPException(404, "not found")
        o = a.accounts.org_by_id(DEFAULT_ORG_ID)
        return OrgCtx(o["id"], o["slug"], o["name"], "owner", None)
    user = current_user(request)
    if user is None:
        raise AuthRequired
    _gate(request, user)
    o = a.accounts.org_by_slug(slug)
    role = a.accounts.role_of(user["id"], o["id"]) if o else None
    if role is None:
        raise HTTPException(404, "not found")
    return OrgCtx(o["id"], o["slug"], o["name"], role, user)


def resolve_org(request: Request) -> OrgCtx:
    request.state.org = org = _resolve_org(request)
    return org


def need(ctx, role: str) -> None:
    """403 unless the caller's role is at least ``role``. Read-token scopes (role None) never pass."""
    if not role_at_least(ctx.role, role):
        raise HTTPException(403, "you do not have permission to do that")


async def read_form(request: Request, limit: int = 65536) -> dict[str, str]:
    """Parse a urlencoded POST body and verify its CSRF token (field `csrf` or header X-CSRF-Token)."""
    body = await request.body()
    if len(body) > limit:
        raise HTTPException(413, "request too large")
    data = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True).items()}
    if not get_auth(request).check_csrf(request, data.get("csrf") or request.headers.get("x-csrf-token", "")):
        raise HTTPException(403, "invalid or missing CSRF token; reload the page and try again")
    return data
