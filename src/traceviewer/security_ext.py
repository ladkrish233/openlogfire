"""Organization Security & access beyond API keys and SSO, as in Logfire (where these are Enterprise features; here they are free):

- Key policy: a maximum lifetime for new read and write tokens.
- MCP access: switch the MCP server off for the whole organization.
- Trust policies: CI jobs and cloud workloads trade a short-lived OIDC token (GitHub Actions, GitLab, cloud identities) for
  a short-lived project token, so no long-lived key is stored in CI.
- OAuth apps: applications that ask a user for access to one project (authorization code + PKCE). MCP clients such as
  Claude Code register themselves (RFC 7591) and sign in through the browser instead of pasting a token.
"""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import hmac
import json
import re
import secrets
import time
import urllib.request
from urllib.parse import urlsplit

from . import sso
from .tenancy import Accounts, sha256

KEY_DAYS = (0, 7, 30, 90, 180, 365)  # 0 = no limit
SCOPES = {"project:read": "Read traces, logs and metrics (SQL, API and MCP)", "project:write_otlp": "Send telemetry (OTLP)"}
OAUTH_TOKEN_DAYS = 30
CODE_TTL_S = 300
MAX_TTL_MIN = 24 * 60
_NAME = re.compile(r"^[\w .\-]{1,80}$")


class SecurityError(ValueError):
    pass


# -- org settings -------------------------------------------------------------------------------------------

def settings(acc: Accounts, org_id: int) -> dict:
    r = acc._one("SELECT max_key_days, mcp_enabled FROM org_security WHERE org_id = ?", (org_id,))
    return {"max_key_days": r[0] if r else 0, "mcp_enabled": bool(r[1]) if r else True}


def save_settings(acc: Accounts, org_id: int, **kw) -> None:
    cur = {**settings(acc, org_id), **kw}
    if cur["max_key_days"] not in KEY_DAYS:
        raise SecurityError("unknown key lifetime")
    acc._exec("INSERT INTO org_security (org_id, max_key_days, mcp_enabled) VALUES (?, ?, ?) ON CONFLICT (org_id) DO UPDATE SET "
              "max_key_days = excluded.max_key_days, mcp_enabled = excluded.mcp_enabled", (org_id, cur["max_key_days"], int(bool(cur["mcp_enabled"]))))


# -- trust policies -----------------------------------------------------------------------------------------

def list_trust(acc: Accounts, org_id: int) -> list[dict]:
    return [dict(r) for r in acc._all("SELECT t.*, p.slug AS project_slug, p.name AS project_name FROM trust_policies t JOIN projects p ON p.id = t.project_id "
                                      "WHERE t.org_id = ? ORDER BY t.id DESC", (org_id,))]


def create_trust(acc: Accounts, org_id: int, project_id: int, name: str, issuer: str, audience: str, subject: str, kind: str, ttl_min: int) -> dict:
    name, issuer, audience, subject = (str(x or "").strip() for x in (name, issuer, audience, subject))
    if not _NAME.match(name):
        raise SecurityError("a name of 1-80 letters, digits, spaces, dots or dashes is required")
    p = urlsplit(issuer)
    if p.scheme != "https" or not p.hostname or p.query or p.fragment:
        raise SecurityError("the issuer must be an https URL, e.g. https://token.actions.githubusercontent.com")
    if not audience or len(audience) > 200:
        raise SecurityError("an audience is required")
    if not subject or len(subject) > 300:
        raise SecurityError("a subject pattern is required, e.g. repo:my-org/my-repo:ref:refs/heads/main")
    if kind not in ("read", "write"):
        raise SecurityError("access must be read or write")
    if not 5 <= int(ttl_min) <= MAX_TTL_MIN:
        raise SecurityError("token lifetime must be 5 minutes to 24 hours")
    tid = acc._exec("INSERT INTO trust_policies (org_id, project_id, name, issuer, audience, subject, kind, ttl_min, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (org_id, project_id, name, issuer.rstrip("/"), audience, subject, kind, int(ttl_min), int(time.time()))).lastrowid
    return dict(acc._one("SELECT * FROM trust_policies WHERE id = ?", (tid,)))


def delete_trust(acc: Accounts, org_id: int, policy_id: int) -> bool:
    return acc._exec("DELETE FROM trust_policies WHERE id = ? AND org_id = ?", (policy_id, org_id)).rowcount > 0


_JWKS: dict[str, tuple[float, list]] = {}


def _get_json(url: str) -> dict:
    sso._secure_url(url, "OIDC URL")
    req = urllib.request.Request(url, headers={"accept": "application/json", "user-agent": "openlogfire"})
    with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310 - https only, issuer chosen by an org admin
        body = r.read(1_000_001)
    if len(body) > 1_000_000:
        raise SecurityError("OIDC document too large")
    return json.loads(body)


def _keys(issuer: str, fetch) -> list:
    hit = _JWKS.get(issuer)
    if hit and hit[0] > time.time():
        return hit[1]
    disc = fetch(issuer + "/.well-known/openid-configuration")
    keys = fetch(disc["jwks_uri"]).get("keys", [])
    _JWKS[issuer] = (time.time() + 600, keys)
    return keys


def exchange(acc: Accounts, jwt: str, fetch=None, now: float | None = None) -> dict:
    """A workload's OIDC token -> a short-lived project token, when a trust policy matches its issuer, audience and subject."""
    now = now if now is not None else time.time()
    try:
        header, claims, signing_input, sig = sso._claims_of(str(jwt or ""))
    except sso.SSOError as e:
        raise SecurityError(str(e)) from None
    iss = str(claims.get("iss") or "").rstrip("/")
    pols = acc._all("SELECT * FROM trust_policies WHERE issuer = ?", (iss,)) if iss else []
    if not pols:
        raise SecurityError("no trust policy accepts tokens from this issuer")
    if header.get("alg") != "RS256":
        raise SecurityError("the token must be signed with RS256")
    try:
        jwk = sso._pick_key(_keys(iss, fetch or _get_json), header.get("kid"))
    except (OSError, ValueError, KeyError, sso.SSOError) as e:
        raise SecurityError(f"could not read the issuer's signing keys: {e}") from None
    if jwk is None or not sso.verify_rs256(signing_input, sig, jwk):
        raise SecurityError("the token signature is not valid")
    exp, nbf = claims.get("exp"), claims.get("nbf")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool) or exp < now - sso.LEEWAY_S:
        raise SecurityError("the token has expired")
    if isinstance(nbf, (int, float)) and nbf > now + sso.LEEWAY_S:
        raise SecurityError("the token is not valid yet")
    aud = claims.get("aud")
    auds, sub = (aud if isinstance(aud, list) else [aud]), str(claims.get("sub") or "")
    pol = next((p for p in pols if p["audience"] in auds and fnmatch.fnmatchcase(sub, p["subject"])), None)
    if pol is None:
        raise SecurityError("no trust policy matches this token's audience and subject")
    ttl = pol["ttl_min"] * 60
    _, token = acc.create_token(pol["project_id"], pol["kind"], f"trust: {pol['name']}", int(now) + ttl)
    acc._exec("UPDATE trust_policies SET last_used_at = ? WHERE id = ?", (int(now), pol["id"]))
    return {"access_token": token, "token_type": "Bearer", "expires_in": ttl, "scope": "project:read" if pol["kind"] == "read" else "project:write_otlp"}


# -- OAuth apps ---------------------------------------------------------------------------------------------

def _check_redirects(uris) -> list[str]:
    out = []
    for u in uris:
        u = str(u).strip()
        if not u:
            continue
        p = urlsplit(u)
        local = p.scheme == "http" and p.hostname in ("localhost", "127.0.0.1", "::1")
        if not (p.scheme == "https" or local) or not p.hostname or p.fragment or len(u) > 500:
            raise SecurityError(f"redirect URI must be https (or http on localhost) without a fragment: {u[:80]}")
        out.append(u)
    if not out or len(out) > 10:
        raise SecurityError("give 1-10 redirect URIs")
    return out


def create_app(acc: Accounts, org_id: int, name: str, redirect_uris, scopes, public: bool = False) -> tuple[dict, str | None]:
    """org_id 0 = a client that registered itself (MCP): any user may sign in with it and pick one of their projects."""
    name = str(name or "").strip()[:80]
    if not name:
        raise SecurityError("a name is required")
    scopes = [s for s in scopes if s in SCOPES] or list(SCOPES)
    secret = None if public else "olf_cs_" + secrets.token_urlsafe(32)
    cid = "olf_app_" + secrets.token_hex(12)
    aid = acc._exec("INSERT INTO oauth_apps (org_id, name, client_id, secret_hash, redirect_uris, scopes, created_at) VALUES (?,?,?,?,?,?,?)",
                    (org_id, name, cid, sha256(secret) if secret else None, json.dumps(_check_redirects(redirect_uris)), " ".join(scopes), int(time.time()))).lastrowid
    return get_app(acc, aid), secret


def _app(r) -> dict:
    d = dict(r)
    d["redirect_uris"], d["scopes"], d["public"] = json.loads(d["redirect_uris"]), d["scopes"].split(), not d["secret_hash"]
    return d


def get_app(acc: Accounts, app_id: int) -> dict | None:
    r = acc._one("SELECT * FROM oauth_apps WHERE id = ?", (app_id,))
    return _app(r) if r else None


def app_by_client(acc: Accounts, client_id: str) -> dict | None:
    r = acc._one("SELECT * FROM oauth_apps WHERE client_id = ?", (str(client_id or "")[:64],))
    return _app(r) if r else None


def list_apps(acc: Accounts, org_id: int) -> list[dict]:
    return [_app(r) for r in acc._all("SELECT * FROM oauth_apps WHERE org_id = ? ORDER BY id DESC", (org_id,))]


def delete_app(acc: Accounts, org_id: int, app_id: int) -> bool:
    ok = acc._exec("DELETE FROM oauth_apps WHERE id = ? AND org_id = ?", (app_id, org_id)).rowcount > 0
    if ok:
        acc._exec("DELETE FROM oauth_codes WHERE app_id = ?", (app_id,))
    return ok


def check_authorize(acc: Accounts, q: dict) -> tuple[dict, list[str]]:
    """Validate an /oauth/authorize request: the app, an exact redirect URI, response_type=code, PKCE (S256) for public apps."""
    app = app_by_client(acc, q.get("client_id", ""))
    if app is None:
        raise SecurityError("unknown client_id")
    if q.get("redirect_uri") not in app["redirect_uris"]:
        raise SecurityError("redirect_uri is not registered for this app")
    if q.get("response_type") != "code":
        raise SecurityError("response_type must be code")
    if q.get("code_challenge") and q.get("code_challenge_method", "plain") != "S256":
        raise SecurityError("code_challenge_method must be S256")
    if app["public"] and not q.get("code_challenge"):
        raise SecurityError("this app must use PKCE (code_challenge)")
    asked = (q.get("scope") or "").split()
    scopes = [s for s in asked if s in app["scopes"]] if asked else app["scopes"]
    if not scopes:
        scopes = [s for s in app["scopes"] if s == "project:read"] or app["scopes"]
    return app, scopes


def issue_code(acc: Accounts, app: dict, user_id: int, project_id: int, scopes: list[str], redirect_uri: str, challenge: str) -> str:
    code = secrets.token_urlsafe(32)
    acc._exec("DELETE FROM oauth_codes WHERE expires_at < ?", (int(time.time()),))
    acc._exec("INSERT INTO oauth_codes (code_hash, app_id, user_id, project_id, scope, redirect_uri, challenge, expires_at) VALUES (?,?,?,?,?,?,?,?)",
              (sha256(code), app["id"], user_id, project_id, " ".join(scopes), redirect_uri, challenge or "", int(time.time()) + CODE_TTL_S))
    return code


def redeem(acc: Accounts, form: dict) -> dict:
    """POST /oauth/token (authorization_code): single-use code, same redirect URI, the app's secret or the PKCE verifier."""
    if form.get("grant_type") != "authorization_code":
        raise SecurityError("unsupported_grant_type")
    app = app_by_client(acc, form.get("client_id", ""))
    if app is None:
        raise SecurityError("invalid_client")
    if not app["public"] and not hmac.compare_digest(app["secret_hash"], sha256(form.get("client_secret", ""))):
        raise SecurityError("invalid_client")
    h = sha256(form.get("code", ""))
    row = acc._one("SELECT * FROM oauth_codes WHERE code_hash = ? AND app_id = ?", (h, app["id"]))
    acc._exec("DELETE FROM oauth_codes WHERE code_hash = ?", (h,))  # single use, even when the checks below fail
    if row is None or row["expires_at"] < time.time() or row["redirect_uri"] != form.get("redirect_uri"):
        raise SecurityError("invalid_grant")
    if row["challenge"]:
        want = base64.urlsafe_b64encode(hashlib.sha256(form.get("code_verifier", "").encode()).digest()).rstrip(b"=").decode()
        if not hmac.compare_digest(want, row["challenge"]):
            raise SecurityError("invalid_grant")
    elif app["public"]:
        raise SecurityError("invalid_grant")
    scopes = row["scope"].split()
    kind = "read" if "project:read" in scopes else "write"
    # a write token is what an app sends telemetry with (`openlogfire init` saves it for the SDK), so like Logfire's it does not
    # expire unless the organization's key policy says so; read access (MCP clients) lasts OAUTH_TOKEN_DAYS
    _, token = acc.create_token(row["project_id"], kind, f"oauth: {app['name']}", None if kind == "write" else int(time.time()) + OAUTH_TOKEN_DAYS * 86400)
    tok = acc._one("SELECT expires_at FROM tokens WHERE token_hash = ?", (sha256(token),))
    return {"access_token": token, "token_type": "Bearer", **({"expires_in": max(0, int(tok[0] - time.time()))} if tok[0] else {}), "scope": " ".join(scopes)}
