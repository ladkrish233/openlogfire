"""Browser-facing guards: Host allow-list (local mode, DNS rebinding), Origin check on state-changing requests,
security response headers, and startup warnings for risky server-mode settings."""

from __future__ import annotations

import logging
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse

from .config import Config

logger = logging.getLogger(__name__)
LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")
EXAMPLE_SECRETS = ("change-me", "changeme", "secret", "test-secret")
def _frame_src(request) -> str:
    """Custom panels embed the organization's allowed panel hosts (set by the page while rendering); nothing else may be framed."""
    hosts = [h for h in getattr(request.state, "frame_hosts", None) or [] if h == "*" or h.startswith(("https://", "http://"))]
    return ("; frame-src 'self' " + " ".join(hosts)) if hosts else ""


def _form_action(request, csp: str) -> str:
    """The OAuth consent form redirects to the app's registered redirect URI after the post, and browsers hold that redirect
    to form-action too; the page names that one checked URI (request.state.form_targets) and nothing else."""
    extra = [u for u in getattr(request.state, "form_targets", None) or [] if u.startswith(("https://", "http://")) and not any(c in u for c in " ;,'\"")]
    return csp.replace("form-action 'self'", "form-action 'self' " + " ".join(extra)) if extra else csp


CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "base-uri 'none'; object-src 'none'; form-action 'self'")


def _hostname(netloc: str) -> str:
    """Host part of a Host header or URL authority, port stripped, IPv6 kept in brackets."""
    h = netloc.rsplit("@", 1)[-1].lower()
    if h.startswith("["):
        return h[: h.find("]") + 1]
    return h.split(":", 1)[0]


def warn_insecure(config: Config) -> None:
    if not config.auth:
        return
    if not config.cookie_secure:
        logger.warning("SECURITY: server mode without OPENLOGFIRE_COOKIE_SECURE=1; session cookies lack the Secure flag. "
                       "Serve over HTTPS and set it.")
    if config.secret_key.strip().lower() in EXAMPLE_SECRETS:
        logger.warning("SECURITY: OPENLOGFIRE_SECRET_KEY is an example value; generate one with "
                       "python -c 'import secrets;print(secrets.token_hex(32))'.")


def install(app: FastAPI, config: Config, browser: bool = True) -> None:
    """Add the guards. ``browser=False`` (OTLP port) only enforces the local-mode Host check."""
    public = urlsplit(config.public_url).netloc.lower() if config.public_url else ""

    @app.middleware("http")
    async def _guards(request: Request, call_next):
        host = request.headers.get("host", "")
        if not config.auth and _hostname(host) not in LOCAL_HOSTS and not (public and host.lower() == public):
            return PlainTextResponse("unexpected Host header (local mode answers only to localhost)", status_code=400)
        if browser and request.method not in ("GET", "HEAD", "OPTIONS") and not request.url.path.startswith("/v1/"):
            origin = request.headers.get("origin")
            if origin is not None and (not urlsplit(origin).netloc or urlsplit(origin).netloc.lower() not in (host.lower(), public)):
                return PlainTextResponse("cross-origin request refused", status_code=403)
        resp = await call_next(request)
        if not browser:
            return resp
        h = resp.headers
        h.setdefault("Referrer-Policy", "same-origin")  # not no-referrer: browsers then send Origin: null on same-origin form posts
        h.setdefault("X-Content-Type-Options", "nosniff")
        if config.cookie_secure:
            h.setdefault("Strict-Transport-Security", "max-age=31536000")
        if "text/html" in h.get("content-type", ""):
            existing = h.get("Content-Security-Policy", "")
            if existing.startswith("frame-ancestors") and "default-src" in existing:  # a complete policy of its own (replay frames)
                pass
            elif existing.startswith("frame-ancestors"):  # the embed route decides who may frame it
                h["Content-Security-Policy"] = existing.rstrip("; ") + "; " + CSP
            elif not existing:
                h["Content-Security-Policy"] = "frame-ancestors 'none'; " + _form_action(request, CSP) + _frame_src(request)
                h["X-Frame-Options"] = "DENY"
        return resp
