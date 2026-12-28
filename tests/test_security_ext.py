"""Security & access: key policy, MCP access switch, trust policies (OIDC token exchange) and OAuth apps (auth code + PKCE,
dynamic registration for MCP clients)."""

import base64
import hashlib
import time
from urllib.parse import parse_qs, urlsplit

import pytest

from fake_idp import E, KEYS, jwt
from tenancy_helpers import Server, csrf_of
from traceviewer import security_ext as sx
from traceviewer import tenancy
from traceviewer.sso import b64u

ISS = "https://token.actions.example.com"


@pytest.fixture(autouse=True)
def fast_scrypt(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)


@pytest.fixture
def srv(tmp_path):
    s = Server(tmp_path)
    s.user("owner@a.test", "acme")
    s.user("admin@a.test", "acme", "admin")
    s.user("view@a.test", "acme", "viewer")
    s.pid = s.project("acme", "app")
    s.a, s.v = s.login("admin@a.test"), s.login("view@a.test")
    s.org_id = s.acc.org_by_slug("acme")["id"]
    yield s


def form(c, path, **data):
    return c.post(path, data={"csrf": csrf_of(c.get("/account").text), **data}, follow_redirects=False)


def test_key_policy_caps_new_tokens_and_expired_tokens_stop_working(srv):
    page = srv.a.get("/o/acme/settings/security").text
    assert "Maximum key lifetime" in page and "Trust policies" in page and "OAuth apps" in page
    assert srv.v.get("/o/acme/settings/security").status_code == 403
    assert form(srv.a, "/o/acme/settings/security/keys", max_key_days="30").status_code == 303
    _, tok = srv.acc.create_token(srv.pid, "read", "no expiry asked")
    row = srv.acc._one("SELECT expires_at FROM tokens WHERE token_prefix = ?", (tok[:12],))
    assert row[0] and abs(row[0] - (time.time() + 30 * 86400)) < 60
    assert srv.acc.lookup_token(tok, "read") is not None
    srv.acc._exec("UPDATE tokens SET expires_at = ? WHERE token_prefix = ?", (int(time.time()) - 1, tok[:12]))
    assert srv.acc.lookup_token(tok, "read") is None
    assert form(srv.a, "/o/acme/settings/security/keys", max_key_days="11").status_code == 303  # unknown value: refused, kept 30
    assert sx.settings(srv.acc, srv.org_id)["max_key_days"] == 30


def test_mcp_needs_a_token_points_at_oauth_and_can_be_switched_off(srv):
    c = srv.client()
    r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 401 and "oauth-protected-resource" in r.headers["www-authenticate"]
    meta = c.get("/.well-known/oauth-protected-resource").json()
    assert meta["resource"].endswith("/mcp") and c.get("/.well-known/oauth-authorization-server").json()["code_challenge_methods_supported"] == ["S256"]
    _, tok = srv.acc.create_token(srv.pid, "read", "mcp")
    h = {"authorization": f"Bearer {tok}"}
    assert c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 200
    assert form(srv.a, "/o/acme/settings/security/mcp").status_code == 303  # checkbox unticked = off
    assert c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 403
    assert form(srv.a, "/o/acme/settings/security/mcp", mcp_enabled="1").status_code == 303
    assert c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 200


def test_trust_policy_exchanges_a_matching_oidc_token_for_a_short_lived_project_token(srv, monkeypatch):
    n = KEYS["k1"][0]
    jwks = {"keys": [{"kty": "RSA", "kid": "k1", "n": b64u(n.to_bytes((n.bit_length() + 7) // 8, "big")), "e": b64u(E.to_bytes(3, "big"))}]}
    monkeypatch.setattr(sx, "_get_json", lambda url: {"jwks_uri": ISS + "/jwks"} if url.endswith("openid-configuration") else jwks)
    sx._JWKS.clear()
    assert form(srv.a, "/o/acme/settings/security/trust", name="deploys", project="app", issuer="http://plain.example", audience="olf",
                subject="*", kind="write", ttl_min="30").headers["location"].count("error=") == 1  # https only
    assert form(srv.a, "/o/acme/settings/security/trust", name="deploys", project="app", issuer=ISS, audience="olf",
                subject="repo:acme/api:ref:refs/heads/*", kind="write", ttl_min="30").status_code == 303
    assert "deploys" in srv.a.get("/o/acme/settings/security?tab=trust").text
    c = srv.client()
    now = int(time.time())
    good = jwt({"iss": ISS, "aud": "olf", "sub": "repo:acme/api:ref:refs/heads/main", "exp": now + 300})
    r = c.post("/v1/token/exchange", json={"token": good})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["expires_in"] == 1800 and body["scope"] == "project:write_otlp"
    assert srv.acc.lookup_token(body["access_token"], "write")["project_id"] == srv.pid
    for bad, why in [(jwt({"iss": ISS, "aud": "olf", "sub": "repo:other/x:ref:refs/heads/main", "exp": now + 300}), "audience and subject"),
                     (jwt({"iss": ISS, "aud": "nope", "sub": "repo:acme/api:ref:refs/heads/main", "exp": now + 300}), "audience and subject"),
                     (jwt({"iss": ISS, "aud": "olf", "sub": "repo:acme/api:ref:refs/heads/main", "exp": now - 600}), "expired"),
                     (jwt({"iss": ISS, "aud": "olf", "sub": "repo:acme/api:ref:refs/heads/main", "exp": now + 300}, sign_with="k2"), "signature"),
                     (jwt({"iss": "https://evil.example", "aud": "olf", "sub": "x", "exp": now + 300}), "issuer")]:
        r = c.post("/v1/token/exchange", json={"token": bad})
        assert r.status_code == 400 and why in r.json()["error_description"], (why, r.text)


def test_oauth_app_code_flow_with_secret_and_pkce_public_client(srv):
    assert form(srv.a, "/o/acme/settings/security/oauth", name="Dash", redirect_uris="http://evil.example/cb", **{"scope.project:read": "1"}).headers["location"].count("error=") == 1
    r = form(srv.a, "/o/acme/settings/security/oauth", name="Dash", redirect_uris="https://dash.example/cb", **{"scope.project:read": "1"})
    page = srv.a.get(r.headers["location"]).text
    assert "client_secret: olf_cs_" in page and "Dash" in page
    app = sx.list_apps(srv.acc, srv.org_id)[0]
    secret = page.split("client_secret: ")[1].split("<")[0].strip()
    q = {"client_id": app["client_id"], "redirect_uri": "https://dash.example/cb", "response_type": "code", "state": "xyz"}
    anon = srv.client()
    assert anon.get("/oauth/authorize", params=q, follow_redirects=False).headers["location"].startswith("/login?next=")
    assert srv.v.get("/oauth/authorize", params={**q, "redirect_uri": "https://other.example/cb"}).status_code == 400
    consent = srv.v.get("/oauth/authorize", params=q).text
    assert "Authorize Dash" in consent and "acme / app" in consent
    tok = csrf_of(srv.v.get("/account").text)
    deny = srv.v.post("/oauth/authorize", data={"csrf": tok, **q, "decision": "deny"}, follow_redirects=False)
    assert "error=access_denied" in deny.headers["location"] and "state=xyz" in deny.headers["location"]
    ok = srv.v.post("/oauth/authorize", data={"csrf": tok, **q, "decision": "approve", "project": str(srv.pid)}, follow_redirects=False)
    code = parse_qs(urlsplit(ok.headers["location"]).query)["code"][0]
    c = srv.client()
    assert c.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": q["redirect_uri"], "client_id": app["client_id"],
                                        "client_secret": "wrong"}).status_code == 401
    r = c.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": q["redirect_uri"], "client_id": app["client_id"], "client_secret": secret})
    assert r.status_code == 200 and srv.acc.lookup_token(r.json()["access_token"], "read")["project_id"] == srv.pid
    assert c.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": q["redirect_uri"], "client_id": app["client_id"],
                                        "client_secret": secret}).status_code == 400  # single use

    # an MCP client registers itself, then signs the user in with PKCE; its token reads the project over MCP
    reg = c.post("/oauth/register", json={"client_name": "Claude Code", "redirect_uris": ["http://localhost:33418/callback"]})
    assert reg.status_code == 201
    cid = reg.json()["client_id"]
    verifier = "v" * 50
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    q2 = {"client_id": cid, "redirect_uri": "http://localhost:33418/callback", "response_type": "code", "code_challenge": challenge, "code_challenge_method": "S256"}
    assert srv.v.get("/oauth/authorize", params={k: v for k, v in q2.items() if not k.startswith("code_")}).status_code == 400  # PKCE required
    ok = srv.v.post("/oauth/authorize", data={"csrf": tok, **q2, "decision": "approve", "project": str(srv.pid)}, follow_redirects=False)
    code = parse_qs(urlsplit(ok.headers["location"]).query)["code"][0]
    base = {"grant_type": "authorization_code", "code": code, "redirect_uri": q2["redirect_uri"], "client_id": cid}
    r = c.post("/oauth/token", data={**base, "code_verifier": verifier})
    assert r.status_code == 200, r.text
    h = {"authorization": f"Bearer {r.json()['access_token']}"}
    res = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "trace_link", "arguments": {"trace_id": "a" * 32}}})
    assert res.status_code == 200 and "/traces/" + "a" * 32 in res.text


def test_preferences_follow_the_user_across_browsers(srv):
    """Favorites, log columns and the like are stored on the account; every page carries them in <head> (with "<" escaped)."""
    tok = csrf_of(srv.a.get("/account").text)
    h = {"X-CSRF-Token": tok}
    assert srv.client().put("/api/prefs/olf.favs", content="[]").status_code == 401
    assert srv.login("admin@a.test", api_csrf=False).put("/api/prefs/olf.favs", content="[]").status_code == 403  # no CSRF header
    assert srv.a.put("/api/prefs/olf.secret", content="x", headers=h).status_code == 404
    assert srv.a.put("/api/prefs/olf.favs", content='["/logs","</script><b>"]', headers=h).status_code == 200
    other_browser = srv.login("admin@a.test")
    page = other_browser.get("/o/acme/p/app/logs").text
    assert 'id="olf-prefs"' in page and '\\"/logs\\"' in page and "</script><b>" not in page and "\\u003c/script>" in page
    assert "olf.favs" not in srv.v.get("/o/acme/p/app/logs").text  # another user's are not shown
    assert srv.a.put("/api/prefs/olf.favs", content="", headers=h).status_code == 200
    assert "olf.favs" not in other_browser.get("/o/acme/p/app/logs").text


def test_connections_page_lists_channel_types_and_where_they_are_used(srv):
    from traceviewer import alerts
    alerts.create_webhook(srv.store, srv.pid, "pd", "R0UTINGKEY0123456789abcdef012345", "pagerduty")
    page = srv.a.get("/o/acme/settings/connections").text
    assert "Incident management" in page and "PagerDuty" in page and "Connected in" in page and "Slack" in page and "Not connected" in page
    assert "PagerDuty" not in srv.a.get("/o/acme/settings/connections", params={"q": "slack"}).text


def test_add_data_page_options_guides_and_key(srv):
    """Add data, as in Logfire: coding-agent setup (MCP command + prompt), guides with this project's endpoint, and the key page."""
    base = "/o/acme/p/app/settings/setup"
    page = srv.v.get(base).text
    assert "Set up with my coding agent" in page and "Set it up myself" in page and "Just give me an API key" in page and "Stuck? Ask AI" in page
    agent = srv.v.get(base, params={"setup": "agent"}).text
    assert "claude mcp add --transport http openlogfire" in agent and "Authorization: Bearer &lt;read token&gt;" in agent and "Waiting for data" in agent
    ts = srv.v.get(base, params={"guide": "typescript"}).text
    assert "OTEL_EXPORTER_OTLP_ENDPOINT=http" in ts and "authorization=Bearer%20&lt;write token&gt;" in ts and "{endpoint}" not in ts
    assert "Create a write token" in srv.v.get(base, params={"setup": "key"}).text
    assert "Agent frameworks" in srv.v.get(base, params={"setup": "manual"}).text


def test_project_settings_sections_public_traces_and_custom_panels(srv):
    """Project settings like Logfire: every section renders; public traces can be revoked; custom panels need an allowed panel
    host and show (filled in) on a span's details."""
    import time as _t
    from traceviewer.models import Span
    base = "/o/acme/p/app"
    for sec, needle in [("general", "Delete project"), ("members", "admin@a.test"), ("security", "New API key"), ("public", "Public links will appear here"),
                        ("delivery", "Delivery log"), ("panels", "Allowed panel hosts")]:
        page = srv.a.get(f"{base}/settings/{sec}").text
        assert needle in page and "Exit project settings" in page, sec
    assert srv.a.get(f"{base}/settings").headers.get("location", "").endswith("/settings/general") or srv.a.get(f"{base}/settings", follow_redirects=False).status_code == 303
    assert srv.a.get(f"{base}/settings/nope").status_code == 404
    # rename and describe the project (the slug, and so the URLs, stay the same)
    assert form(srv.v, f"{base}/settings/general/details", name="X").status_code == 403
    assert form(srv.a, f"{base}/settings/general/details", name="Checkout app", description="the shop").status_code == 303
    page = srv.a.get(f"{base}/settings/general").text
    assert 'value="Checkout app"' in page and ">the shop</textarea>" in page and srv.a.get(f"{base}/settings/general").status_code == 200
    assert "error=" in form(srv.a, f"{base}/settings/general/details", name="  ").headers["location"]
    r = form(srv.a, f"{base}/settings/panels", name="Admin", url="https://admin.example.com/t/{trace_id}?s={service_name}")
    assert "not+an+allowed" in r.headers["location"] or "not%20an%20allowed" in r.headers["location"]
    assert form(srv.a, f"{base}/settings/panels/hosts", hosts="ftp://bad").headers["location"].count("error=") == 1
    assert form(srv.a, f"{base}/settings/panels/hosts", hosts="https://*.example.com").status_code == 303
    assert form(srv.a, f"{base}/settings/panels", name="Admin", url="https://admin.example.com/t/{trace_id}?s={service_name}").status_code == 303
    assert form(srv.v, f"{base}/settings/panels", name="X", url="https://x.example.com/").status_code == 403
    now = _t.time_ns()
    srv.store.upsert_spans(srv.pid, [Span(trace_id=(7).to_bytes(16, "big"), span_id=(7).to_bytes(8, "big"), name="checkout", kind=1, start_ns=now, end_ns=now + 10**6,
                                          status=0, service_name="shop api", attributes="{}", resource="{}", received_at=1, error=False)])
    tid, sid = (7).to_bytes(16, "big").hex(), (7).to_bytes(8, "big").hex()
    frag = srv.v.get(f"{base}/traces/{tid}/spans/{sid}/fragment").text
    assert f"https://admin.example.com/t/{tid}?s=shop%20api" in frag and ">Panels<" in frag
    assert f'<iframe src="https://admin.example.com/t/{tid}?s=shop%20api"' in frag  # drawn inside the page, like Logfire
    csp = srv.v.get(f"{base}/").headers["content-security-policy"]
    assert "frame-src 'self' https://*.example.com" in csp  # only the allowed panel hosts may be framed
    with srv.store.catalog() as c:
        c.execute("INSERT INTO trace_shares (token, project_id, trace_id, created_at) VALUES ('tok123', ?, ?, 1)", (srv.pid, tid))
    assert "tok123" in srv.a.get(f"{base}/settings/public").text
    assert form(srv.a, f"{base}/settings/public/tok123/revoke").status_code == 303 and "tok123" not in srv.a.get(f"{base}/settings/public").text
