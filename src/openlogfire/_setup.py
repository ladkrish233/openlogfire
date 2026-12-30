"""`openlogfire auth | init | wizard`: Logfire's CLI setup, for an openlogfire viewer.

`auth` remembers which viewer to use, `init` connects this directory to a project (sign in in the browser, pick or create
the project) and saves its write token in `.logfire/logfire_credentials.json`, the file the Logfire SDK reads, so both
`logfire.configure()` and `openlogfire.configure()` send there with no token or URL in the code. `wizard` runs both,
then can hand the rest to Claude Code or Codex, as `logfire-cli wizard` does.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from openlogfire import _viewer

CREDS_NAME = "logfire_credentials.json"  # the Logfire SDK's file name, so its configure() reads ours
LOCAL_TOKEN = "olf_local"  # local mode needs no token; the Logfire SDK still wants one in the file
LOGIN_TIMEOUT_S = 300


class SetupError(Exception):
    pass


def _say(msg: str) -> None:
    print(msg, flush=True)


def _request(url: str, data: bytes | None = None, headers: dict | None = None, timeout: float = 10) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "openlogfire-cli", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (the user's own viewer URL, http/https checked)
            body = r.read()
            return r.status, (json.loads(body) if body.strip().startswith(b"{") else {})
    except urllib.error.HTTPError as e:
        body = e.read()
        try:
            return e.code, json.loads(body)
        except ValueError:
            return e.code, {"detail": body.decode("utf-8", "replace")[:200]}
    except (urllib.error.URLError, OSError) as e:
        raise SetupError(f"could not reach {url.split('/.well-known')[0].split('/v1/')[0].split('/oauth/')[0]}: {getattr(e, 'reason', e)}") from None


def _clean_url(url: str) -> str:
    u = url.strip().rstrip("/")
    p = urlsplit(u)
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password or p.query or p.fragment:
        raise SetupError(f"give the viewer's address like https://logs.example.com or http://127.0.0.1:8080 (got {url!r})")
    return u


def _cli_file() -> Path:
    return _viewer.data_dir() / "cli.json"


def saved_url() -> str | None:
    try:
        return json.loads(_cli_file().read_text()).get("url") or None
    except (OSError, ValueError):
        return None


def _mode(url: str) -> str:
    """"server" (sign-in, organizations, tokens) or "local" (no sign-in): only server mode publishes OAuth metadata."""
    status, _ = _request(url + "/.well-known/oauth-authorization-server")
    if status == 200:
        return "server"
    if status == 404:
        return "local"
    raise SetupError(f"{url} answered {status}; is it an openlogfire viewer?")


def _local_viewer() -> tuple[str, str]:
    """(UI URL, ingest URL) of the background viewer on this machine, started if needed."""
    from openlogfire._core import resolve_endpoint

    target = resolve_endpoint()
    ui = _viewer.ensure_viewer(target)
    if not ui:
        raise SetupError(f"could not start the local viewer (log: {_viewer.data_dir() / 'viewer.log'}); try `openlogfire serve`")
    return ui.rstrip("/"), target[: -len("/v1/traces")]


def auth(url: str | None) -> str:
    """Remember the viewer for `init` (Logfire's `auth` signs in to the account; here sign-in happens in the browser during init)."""
    if url:
        url = _clean_url(url)
        mode = _mode(url)
        _cli_file().parent.mkdir(parents=True, exist_ok=True)
        _cli_file().write_text(json.dumps({"url": url}))
        if url.startswith("http://") and urlsplit(url).hostname not in ("localhost", "127.0.0.1", "::1"):
            _say("warning: this address is plain http, so tokens would cross the network unencrypted; put the viewer behind https")
        _say(f"Using {url} ({'sign-in' if mode == 'server' else 'local mode, no sign-in'}). Next: `openlogfire init` in your app's directory.")
        return url
    try:
        _cli_file().unlink()
    except OSError:
        pass
    ui, _ = _local_viewer()
    _say(f"Using the viewer on this machine ({ui}), no sign-in needed. Next: `openlogfire init` in your app's directory.")
    return ui


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    return verifier, base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def _browser_login(url: str, open_browser=webbrowser.open) -> str:
    """Sign in through the browser (OAuth code + PKCE on a loopback redirect); returns a write token for the project picked there."""
    got: dict[str, str] = {}
    state = secrets.token_urlsafe(16)

    class Callback(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 (http.server API)
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            ok = urlsplit(self.path).path == "/callback" and q.get("state") == state
            if ok:
                got.update(q)
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            msg = ("Connected. You can close this tab and go back to the terminal." if ok and "code" in q
                   else "Not connected: " + (q.get("error", "the sign-in was cancelled") if ok else "unexpected request") + ".")
            self.wfile.write(f"<!doctype html><title>openlogfire</title><p style='font:16px system-ui;margin:3em'>{msg}</p>".encode())

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Callback)
    srv.timeout = 1
    redirect = f"http://127.0.0.1:{srv.server_address[1]}/callback"
    try:
        # shortcut: registers a new client on every init (one row each); reuse a saved client_id if that table grows
        status, reg = _request(url + "/oauth/register", json.dumps({"client_name": "openlogfire CLI", "redirect_uris": [redirect],
                                                                    "scope": "project:write_otlp"}).encode(), {"Content-Type": "application/json"})
        if status != 201:
            raise SetupError(f"the viewer refused the sign-in request: {reg.get('error_description') or reg.get('detail') or status}")
        verifier, challenge = _pkce()
        link = url + "/oauth/authorize?" + urlencode({"client_id": reg["client_id"], "redirect_uri": redirect, "response_type": "code",
                                                       "scope": "project:write_otlp", "state": state, "code_challenge": challenge,
                                                       "code_challenge_method": "S256"})
        _say(f"Opening your browser to sign in and pick a project. If it does not open, go to:\n  {link}")
        open_browser(link)
        deadline = time.monotonic() + LOGIN_TIMEOUT_S
        while not got and time.monotonic() < deadline:
            srv.handle_request()
    finally:
        srv.server_close()
    if not got:
        raise SetupError("timed out waiting for the browser sign-in")
    if "code" not in got:
        raise SetupError(f"sign-in not completed: {got.get('error', 'cancelled')}")
    status, tok = _request(url + "/oauth/token", urlencode({"grant_type": "authorization_code", "code": got["code"], "redirect_uri": redirect,
                                                            "client_id": reg["client_id"], "code_verifier": verifier}).encode(),
                           {"Content-Type": "application/x-www-form-urlencoded"})
    if status != 200 or not str(tok.get("access_token", "")).startswith("olf_w_"):
        raise SetupError(f"could not get a write token: {tok.get('error') or status} (a project viewer can only read; ask an admin for member access)")
    return tok["access_token"]


def write_creds(data_dir: Path, creds: dict) -> Path:
    """`.logfire/logfire_credentials.json` (owner-only), plus a `.gitignore` so the token is never committed."""
    if data_dir.is_symlink() or (data_dir / CREDS_NAME).is_symlink():
        raise SetupError(f"{data_dir} or its credentials file is a symlink; refusing to write a token through it")
    data_dir.mkdir(parents=True, exist_ok=True)
    gi = data_dir / ".gitignore"
    if not gi.exists():
        gi.write_text("*\n")
    path = data_dir / CREDS_NAME
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(creds, f, indent=2)
    if os.name != "nt":
        os.chmod(path, 0o600)  # an existing file keeps its old mode through O_CREAT
    return path


def load_creds(data_dir: Path = Path(".logfire")) -> dict | None:
    try:
        d = json.loads((data_dir / CREDS_NAME).read_text())
        return d if isinstance(d, dict) and d.get("logfire_api_url") else None
    except (OSError, ValueError):
        return None


def init(url: str | None, data_dir: Path = Path(".logfire"), open_browser=webbrowser.open) -> dict:
    url = _clean_url(url) if url else saved_url()
    if url is None:  # the viewer on this machine
        ui, ingest = _local_viewer()
        token, api, info_url = LOCAL_TOKEN, ingest, ui
    elif _mode(url) == "local":
        token, api, info_url = LOCAL_TOKEN, url, url
    else:
        token = _browser_login(url, open_browser)
        api = info_url = url
    status, info = _request(info_url + "/v1/info", headers={"Authorization": token})
    if status != 200:
        raise SetupError(f"the viewer did not accept the new token ({status})")
    creds = {"token": token, "project_name": info["project_name"], "project_url": info["project_url"], "logfire_api_url": api}
    path = write_creds(data_dir, creds)
    _say(f"Project '{creds['project_name']}' connected: {creds['project_url']}\nSaved {path}. Now add to your app:\n"
         "  import openlogfire; openlogfire.configure()     (or keep logfire.configure() if you use the Logfire SDK)")
    return creds


AGENT_PROMPT = """Add openlogfire tracing to this app. The project is already connected: .logfire/logfire_credentials.json holds the
write token and the viewer address, and both openlogfire.configure() and logfire.configure() read it, so put no token or URL
in the code and never commit .logfire/. If the app already uses the Logfire SDK, keep it as it is. Otherwise add the
`openlogfire` package with the project's package manager, call openlogfire.configure() once at startup, and add the
openlogfire.instrument_*() calls for the libraries the app uses (instrument_fastapi(app), instrument_openai(),
instrument_pydantic_ai(), ... or instrument_all()); see https://github.com/ladkrish233/openlogfire. Then run the app, or a
short script that exercises it, and confirm a trace arrives at {project_url}."""


def wizard(url: str | None, data_dir: Path = Path(".logfire"), agent: str | None = None) -> int:
    if url:
        auth(url)
    creds = init(None, data_dir)  # the viewer `auth` saved, else the one on this machine
    prompt = AGENT_PROMPT.format(project_url=creds["project_url"])
    found = agent or next((a for a in ("claude", "codex") if shutil.which(a)), None)
    if found is None or not sys.stdin.isatty():
        _say("\nTo let a coding agent finish the setup, give it this:\n\n" + prompt)
        return 0
    name = {"claude": "Claude Code", "codex": "Codex"}.get(Path(found).name, found)
    if input(f"\nHand the rest to {name} (it adds openlogfire to this app and checks a trace arrives)? [Y/n] ").strip().lower() in ("n", "no"):
        _say("\nWhen you want it, give a coding agent this:\n\n" + prompt)
        return 0
    return subprocess.call([found, prompt])
