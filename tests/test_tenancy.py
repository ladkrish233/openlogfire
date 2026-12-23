"""Organizations / projects / tokens / login: store seam, HTTP seam, isolation (IDOR) and roles."""

import sqlite3
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from tenancy_helpers import Server, csrf_of, otlp, sid, span, tid
from traceviewer import tenancy
from traceviewer.store import Store

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def fast_scrypt(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)


@pytest.fixture
def srv(tmp_path):
    s = Server(tmp_path)
    yield s
    s.app.state.ingest.stop()


@pytest.fixture
def world(srv):
    """Two orgs, each with an owner and a project that already holds a trace, session and content."""
    srv.user("alice@a.test", "acme")
    srv.user("bob@b.test", "bravo")
    pa, pb = srv.project("acme", "alpha"), srv.project("bravo", "beta")
    for pid, content in ((pa, '{"input": "SECRET-A"}'), (pb, '{"input": "SECRET-B"}')):
        srv.store.upsert_spans(pid, [span(1, content=content, session=f"sess-{pid}"), span(2, parent=1)])
    srv.pa, srv.pb = pa, pb
    return srv


# -- store: migration + keying ---------------------------------------------------------------------------

def test_migrates_a_0_2_1_database_in_place_keeping_spans(tmp_path):
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.executescript((FIXTURES / "schema_0_2_1.sql").read_text())
    t, s1 = b"\x01" * 16, b"\x02" * 8
    con.execute("INSERT INTO spans (trace_id, span_id, name, service_name, session_id, start_ns, end_ns, received_at) "
                "VALUES (?, ?, 'old-span', 'svc', 'sess', 10, 20, 5)", (t, s1))
    con.execute("INSERT INTO span_content VALUES (?, ?, 'old-content', 11)", (t, s1))
    con.commit()
    con.close()
    with Store(db) as st:
        assert [s.name for s in st.get_trace(1, t)] == ["old-span"]
        assert st.get_span_content(1, t, s1) == "old-content"
        assert [x.session_id for x in st.list_sessions(1)] == ["sess"]
        assert st.list_traces(1)[0].span_count == 1
        org = st.conn.execute("SELECT slug FROM organizations WHERE id = 1").fetchone()[0]
        proj = st.conn.execute("SELECT slug, org_id FROM projects WHERE id = 1").fetchone()
        assert org == "local" and tuple(proj) == ("default", 1)
        assert st.conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert st.get_trace(2, t) == []  # other projects see nothing of the old data
    with Store(db) as again:  # reopening is a no-op
        assert again.list_traces(1)[0].span_count == 1


def test_old_database_still_served_in_local_mode(tmp_path):
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.executescript((FIXTURES / "schema_0_2_1.sql").read_text())
    con.execute("INSERT INTO spans (trace_id, span_id, name, start_ns, end_ns, received_at) VALUES (?, ?, 'x', 1, 2, 3)",
                (b"\x01" * 16, b"\x02" * 8))
    con.commit()
    con.close()
    from fastapi.testclient import TestClient
    from traceviewer.app import create_app
    from traceviewer.config import Config
    items = TestClient(create_app(Config(db_path=str(db)))).get("/api/traces").json()["items"]
    assert [i["root_name"] for i in items] == ["x"]


def test_same_ids_from_two_projects_neither_overwrite_nor_leak(srv):
    a, b = srv.project("local", "one"), srv.project("local", "two")
    x, y = span(1, content="content-one"), span(1, content="content-two")
    x.name, y.name = "from-one", "from-two"
    srv.store.upsert_spans(a, [x])
    srv.store.upsert_spans(b, [y])
    t = x.trace_id
    assert [s.name for s in srv.store.get_trace(a, t)] == ["from-one"]
    assert [s.name for s in srv.store.get_trace(b, t)] == ["from-two"]
    assert srv.store.get_span_content(a, t, x.span_id) == "content-one"
    assert srv.store.get_span_content(b, t, x.span_id) == "content-two"
    assert srv.store.get_span_content(a + b + 9, t, x.span_id) is None
    srv.store.upsert_spans(a, [x])  # same project: still an idempotent upsert
    assert len(srv.store.list_traces(a)) == 1


def test_cleanup_is_global_across_projects(srv):
    a, b = srv.project("local", "one"), srv.project("local", "two")
    srv.store.upsert_spans(a, [span(1)])
    srv.store.upsert_spans(b, [span(1)])
    assert srv.store.cleanup(retention_days=1, now_ms=10 * 86_400_000) == 2
    assert srv.store.list_traces(a) == [] and srv.store.list_traces(b) == []


# -- accounts unit ---------------------------------------------------------------------------------------------

def test_password_hash_is_salted_scrypt_and_verifies():
    h1, h2 = tenancy.hash_password("pw-long-enough"), tenancy.hash_password("pw-long-enough")
    assert h1 != h2 and h1.startswith("scrypt$") and "pw-long-enough" not in h1
    assert tenancy.verify_password("pw-long-enough", h1) and not tenancy.verify_password("nope", h1)
    assert not tenancy.verify_password("x", "garbage")


def test_token_format_and_only_hash_is_stored(srv):
    pid = srv.project("local", "p")
    _, w = srv.acc.create_token(pid, "write", "n")
    _, r = srv.acc.create_token(pid, "read", "n")
    assert w.startswith("olf_w_") and r.startswith("olf_r_") and len(w) == len("olf_w_") + 40
    rows = sqlite3.connect(srv.db).execute("SELECT token_prefix, token_hash FROM tokens").fetchall()
    assert all(w not in str(x) and r not in str(x) for x in rows) and rows[0][0] == w[:12] and len(rows[0][1]) == 64


def test_role_ordering():
    assert tenancy.role_at_least("owner", "admin") and tenancy.role_at_least("admin", "admin")
    assert not tenancy.role_at_least("member", "admin") and not tenancy.role_at_least(None, "viewer")


# -- ingest auth ---------------------------------------------------------------------------------------------

def test_ingest_requires_valid_write_token_and_lands_in_its_project(world):
    _, wa = world.acc.create_token(world.pa, "write", "w")
    assert world.ingest(wa, otlp(trace=7)).status_code == 200
    assert [t.trace_id.hex() for t in world.store.list_traces(world.pa)].count(tid(7)) == 1
    assert world.store.list_traces(world.pb)[0].trace_id.hex() != tid(7) and len(world.store.list_traces(world.pb)) == 1


@pytest.mark.parametrize("bad", [None, "olf_w_" + "x" * 40, "garbage", "olf_r_" + "y" * 40])
def test_ingest_rejects_missing_or_invalid_token_and_writes_nothing(world, bad):
    before = world.store.list_traces(world.pa) + world.store.list_traces(world.pb)
    r = world.ingest(bad, otlp(trace=9))
    assert r.status_code == 401 and "Bearer" in r.headers["www-authenticate"]
    assert world.store.list_traces(world.pa) + world.store.list_traces(world.pb) == before


def test_ingest_rejects_revoked_token_and_read_token(world):
    tid_, w = world.acc.create_token(world.pa, "write", "w")
    _, r = world.acc.create_token(world.pa, "read", "r")
    assert world.ingest(r, otlp(trace=5)).status_code == 401  # read token cannot write
    world.acc.revoke_token(world.pa, tid_)
    assert world.ingest(w, otlp(trace=5)).status_code == 401
    assert tid(5) not in [t.trace_id.hex() for t in world.store.list_traces(world.pa)]


def test_ingest_ignores_project_header_in_server_mode(world):
    _, wa = world.acc.create_token(world.pa, "write", "w")
    world.ingest(wa, otlp(trace=6), headers={"X-OpenLogfire-Project": "beta"})
    assert tid(6) in [t.trace_id.hex() for t in world.store.list_traces(world.pa)]
    assert tid(6) not in [t.trace_id.hex() for t in world.store.list_traces(world.pb)]


def test_last_used_at_is_set(world):
    _, wa = world.acc.create_token(world.pa, "write", "w")
    assert world.acc.tokens(world.pa)[0]["last_used_at"] is None
    world.ingest(wa)
    assert world.acc.tokens(world.pa)[0]["last_used_at"] >= int(time.time()) - 5


def test_unauthenticated_ingest_does_not_read_the_body(world):
    big = b"x" * 1000
    r = world.client().post("/v1/traces", content=big, headers={"content-type": "application/json"})
    assert r.status_code == 401


# -- read API / pages: isolation ---------------------------------------------------------------------------

def urls(base: str, t=1, s=1, sess="sess-X"):
    return [f"{base}/api/traces", f"{base}/api/traces/{tid(t)}", f"{base}/api/traces/{tid(t)}/spans/{sid(s)}/content",
            f"{base}/api/sessions", f"{base}/api/sessions/{sess}", f"{base}/", f"{base}/traces/{tid(t)}",
            f"{base}/traces/{tid(t)}/spans/{sid(s)}", f"{base}/traces/{tid(t)}/spans/{sid(s)}/fragment",
            f"{base}/sessions/{sess}/embed"]


def test_user_reads_own_project_everywhere_and_never_sees_the_other_orgs_data(world):
    c = world.login("alice@a.test")
    base = "/o/acme/p/alpha"
    for u in urls(base, sess=f"sess-{world.pa}"):
        r = c.get(u)
        assert r.status_code == 200, u
        assert "SECRET-B" not in r.text and "bravo" not in r.text
    assert "SECRET-A" in c.get(f"{base}/api/traces/{tid()}/spans/{sid(1)}/content").text


def test_idor_other_orgs_project_is_404_on_every_endpoint(world):
    c = world.login("alice@a.test")
    for u in urls("/o/bravo/p/beta", sess=f"sess-{world.pb}"):
        assert c.get(u).status_code == 404, u
    # an unknown org looks the same as one you are not in (no enumeration)
    assert c.get("/o/nope/p/x/api/traces").status_code == c.get("/o/bravo/p/beta/api/traces").status_code == 404


def test_idor_ids_from_another_project_do_not_resolve_inside_mine(world):
    """Same trace/span ids exist in both projects; content must come from the authorised one only."""
    c = world.login("alice@a.test")
    r = c.get(f"/o/acme/p/alpha/api/traces/{tid()}/spans/{sid(1)}/content")
    assert "SECRET-A" in r.text and "SECRET-B" not in r.text
    world.store.upsert_spans(world.pb, [span(77, trace=77, content='{"input": "ONLY-B"}')])
    for u in (f"/o/acme/p/alpha/api/traces/{tid(77)}", f"/o/acme/p/alpha/api/traces/{tid(77)}/spans/{sid(77)}/content",
              f"/o/acme/p/alpha/traces/{tid(77)}", f"/o/acme/p/alpha/traces/{tid(77)}/spans/{sid(77)}/fragment"):
        assert c.get(u).status_code == 404, u


def test_legacy_query_scoping_is_authorized_too(world):
    c = world.login("alice@a.test")
    assert c.get("/api/traces?org=acme&project=alpha").status_code == 200
    assert c.get("/api/traces?org=bravo&project=beta").status_code == 404
    assert c.get("/api/traces").status_code == 404  # no project named


def test_read_token_reads_only_its_project_and_embed_works_without_cookie(world):
    _, ra = world.acc.create_token(world.pa, "read", "r")
    _, wa = world.acc.create_token(world.pa, "write", "w")
    anon = world.client()
    sess = f"sess-{world.pa}"
    assert anon.get(f"/sessions/{sess}/embed?token={ra}").status_code == 200
    assert anon.get(f"/o/acme/p/alpha/sessions/{sess}/embed?token={ra}").status_code == 200
    assert anon.get(f"/api/traces?count=1&token={ra}").json()["total"] == 1
    assert anon.get("/api/traces", headers={"authorization": f"Bearer {ra}"}).status_code == 200
    # the token pins the project: naming the other one is 404, never the other data
    assert anon.get(f"/o/bravo/p/beta/api/traces?token={ra}").status_code == 404
    assert anon.get(f"/o/acme/p/alpha/api/traces/{tid()}/spans/{sid(1)}/content?token={ra}").status_code == 200
    # a write token, a made-up token and no token cannot read
    assert anon.get(f"/api/traces?token={wa}").status_code == 401
    assert anon.get("/api/traces?token=olf_r_" + "z" * 40).status_code == 401
    assert anon.get("/api/traces").status_code == 401
    # embed keeps the CSP and keeps the token on its links (no cookie to fall back on)
    emb = anon.get(f"/sessions/{sess}/embed?token={ra}")
    assert "frame-ancestors 'none'" in emb.headers["content-security-policy"]
    # a read token never reaches settings
    r = anon.get(f"/o/acme/settings/projects?token={ra}")
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_revoked_read_token_stops_working(world):
    tid_, ra = world.acc.create_token(world.pa, "read", "r")
    anon = world.client()
    assert anon.get(f"/api/traces?token={ra}").status_code == 200
    world.acc.revoke_token(world.pa, tid_)
    assert anon.get(f"/api/traces?token={ra}").status_code == 401


def test_embed_origins_csp_is_kept(tmp_path):
    s = Server(tmp_path, embed_origins=("https://app.example",))
    s.user("a@a.test", "acme")
    p = s.project("acme", "p")
    s.store.upsert_spans(p, [span(1, session="S")])
    _, r = s.acc.create_token(p, "read", "r")
    resp = s.client().get(f"/sessions/S/embed?token={r}")
    assert resp.headers["content-security-policy"] .startswith("frame-ancestors https://app.example;")


def test_anonymous_gets_login_redirect_for_pages_and_401_for_api(world):
    anon = world.client()
    r = anon.get("/o/acme/p/alpha/")
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=")
    assert anon.get("/").status_code == 303
    assert anon.get("/o/acme/p/alpha/api/traces").status_code == 401
    assert anon.get("/o/acme/settings/projects").status_code == 303


# -- login, logout, csrf, rate limit --------------------------------------------------------------------------

def test_login_logout_cycle_and_cookie_flags(world):
    c = world.client()
    page = c.get("/login")
    r = c.post("/login", data={"email": "alice@a.test", "password": "correct horse battery", "csrf": csrf_of(page.text)})
    assert r.status_code == 303 and r.headers["location"] == f"/o/acme/p/alpha/"
    cookie = [h for h in r.headers.get_list("set-cookie") if h.startswith("olf_session=")][0].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "secure" not in cookie
    assert len(cookie.split("=")[1].split(";")[0]) == 64
    assert c.get("/o/acme/p/alpha/").status_code == 200
    out = world.post(c, "/logout", "/o/acme/p/alpha/")
    assert out.status_code == 303 and c.get("/o/acme/p/alpha/").status_code == 303  # session is dead server side


def test_session_id_is_stored_hashed(world):
    c = world.login("alice@a.test")
    raw = c.cookies.get("olf_session")
    stored = [r[0] for r in sqlite3.connect(world.db).execute("SELECT id FROM sessions")]
    assert raw and raw not in stored and tenancy.sha256(raw) in stored


def test_secure_cookie_flag_when_configured(tmp_path):
    s = Server(tmp_path, cookie_secure=True)
    s.user("a@a.test", "acme")
    c = s.client(base_url="https://testserver")
    page = c.get("/login")
    assert "secure" in page.headers["set-cookie"].lower()
    r = c.post("/login", data={"email": "a@a.test", "password": "correct horse battery", "csrf": csrf_of(page.text)})
    assert any("secure" in h.lower() for h in r.headers.get_list("set-cookie") if h.startswith("olf_session="))


def test_login_errors_are_generic_no_user_enumeration(world):
    def attempt(email, pw):
        c = world.client()
        page = c.get("/login")
        return c.post("/login", data={"email": email, "password": pw, "csrf": csrf_of(page.text)})
    a, b = attempt("alice@a.test", "wrong-password-1"), attempt("ghost@x.test", "wrong-password-1")
    assert a.status_code == b.status_code == 401
    assert "Invalid email or password." in a.text and "Invalid email or password." in b.text
    assert "olf_session" not in a.headers.get("set-cookie", "") and "olf_session" not in b.headers.get("set-cookie", "")


def test_login_requires_csrf(world):
    c = world.client()
    c.get("/login")
    assert c.post("/login", data={"email": "alice@a.test", "password": "correct horse battery"}).status_code == 403
    assert c.post("/login", data={"email": "alice@a.test", "password": "correct horse battery", "csrf": "0" * 64}).status_code == 403
    # a token from a different visitor does not work either (bound to the cookie)
    other = world.client()
    tok = csrf_of(other.get("/login").text)
    assert c.post("/login", data={"email": "alice@a.test", "password": "correct horse battery", "csrf": tok}).status_code == 403


def test_login_rate_limit_blocks_even_the_right_password(world):
    c = world.client()
    tok = csrf_of(c.get("/login").text)
    for _ in range(5):
        assert c.post("/login", data={"email": "alice@a.test", "password": "bad-bad-bad-1", "csrf": tok}).status_code == 401
    r = c.post("/login", data={"email": "alice@a.test", "password": "correct horse battery", "csrf": tok})
    assert r.status_code == 429 and "session" not in r.headers.get("set-cookie", "")
    other_email = c.post("/login", data={"email": "bob@b.test", "password": "correct horse battery", "csrf": tok})
    assert other_email.status_code == 303  # the limit is per email+ip, not global


def test_login_next_is_never_an_open_redirect(world):
    for bad in ("https://evil.test", "//evil.test", "/\\evil.test"):
        c = world.client()
        tok = csrf_of(c.get("/login").text)
        r = c.post("/login", data={"email": "alice@a.test", "password": "correct horse battery", "csrf": tok, "next": bad})
        assert r.headers["location"] == "/o/acme/p/alpha/"


def test_state_changing_routes_reject_missing_csrf(world):
    c = world.login("alice@a.test")
    for url, data in (("/o/acme/settings/projects", {"name": "x"}), ("/o/acme/settings/projects/alpha/delete", {}),
                      ("/o/acme/settings/tokens", {"project": "alpha"}), ("/o/acme/settings/members", {"email": "q@q.test"}),
                      ("/o/acme/settings/organization", {"name": "n"}), ("/logout", {}), ("/account/password", {})):
        assert c.post(url, data=data).status_code == 403, url
    assert world.acc.project(world.acc.org_by_slug("acme")["id"], "x") is None


def test_no_open_signup_and_no_default_credentials(srv):
    assert srv.client().get("/signup").status_code == 404 and srv.client().post("/register").status_code in (404, 405)
    assert sqlite3.connect(srv.db).execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0


# -- roles ---------------------------------------------------------------------------------------------------------

def _roles_world(srv):
    srv.user("owner@a.test", "acme")
    for email, role in (("admin@a.test", "admin"), ("member@a.test", "member"), ("viewer@a.test", "viewer")):
        srv.user(email, "acme", role)
    pid = srv.project("acme", "alpha")
    srv.store.upsert_spans(pid, [span(1)])
    return pid


def test_viewer_and_member_read_but_cannot_manage(srv):
    _roles_world(srv)
    for email in ("viewer@a.test", "member@a.test"):
        c = srv.login(email)
        assert c.get("/o/acme/p/alpha/api/traces").status_code == 200
        assert c.get("/o/acme/settings/projects").status_code == 200
        for url in ("/o/acme/settings/tokens", "/o/acme/settings/members"):
            assert c.get(url).status_code == 403
        tok = csrf_of(c.get("/account").text)
        for url, data in (("/o/acme/settings/projects", {"name": "n"}), ("/o/acme/settings/projects/alpha/delete", {}),
                          ("/o/acme/settings/tokens", {"project": "alpha"}), ("/o/acme/settings/members", {"email": "z@z.test"}),
                          ("/o/acme/settings/organization", {"name": "hax"}), ("/o/acme/settings/organization/delete", {"confirm": "acme"})):
            assert c.post(url, data={"csrf": tok, **data}).status_code == 403, (email, url)
    assert srv.acc.org_by_slug("acme")["name"] == "acme" and srv.acc.project(srv.acc.org_by_slug("acme")["id"], "alpha")


def test_admin_manages_projects_tokens_members_but_not_owners_or_the_org(srv):
    _roles_world(srv)
    c = srv.login("admin@a.test")
    r = srv.post(c, "/o/acme/settings/projects", "/account", name="Gamma Project")
    assert r.status_code == 303 and r.headers["location"] == "/o/acme/p/gamma-project/"
    assert srv.post(c, "/o/acme/settings/tokens", "/account", project="gamma-project", kind="write", name="ci").status_code == 303
    assert srv.post(c, "/o/acme/settings/members", "/account", email="new@x.test", role="viewer", password="temp-password-1").status_code == 303
    owner_id = srv.acc.user_by_email("owner@a.test")["id"]
    assert srv.post(c, f"/o/acme/settings/members/{owner_id}/role", "/account", role="viewer").status_code == 400
    assert srv.post(c, f"/o/acme/settings/members/{owner_id}/remove", "/account", ).status_code == 400
    assert srv.post(c, "/o/acme/settings/members", "/account", email="n2@x.test", role="owner", password="temp-password-1").status_code == 400
    assert srv.post(c, "/o/acme/settings/organization", "/account", name="hax").status_code == 403
    assert srv.acc.role_of(owner_id, srv.acc.org_by_slug("acme")["id"]) == "owner"


def test_owner_can_rename_and_delete_org_last_owner_is_protected(srv):
    _roles_world(srv)
    c = srv.login("owner@a.test")
    oid = srv.acc.user_by_email("owner@a.test")["id"]
    assert srv.post(c, f"/o/acme/settings/members/{oid}/remove", "/account").status_code == 400  # last owner
    assert srv.post(c, f"/o/acme/settings/members/{oid}/role", "/account", role="admin").status_code == 400
    assert srv.post(c, "/o/acme/settings/organization", "/account", name="Acme Inc").status_code == 303
    assert srv.acc.org_by_slug("acme")["name"] == "Acme Inc"
    assert srv.post(c, "/o/acme/settings/organization/delete", "/account", confirm="wrong").status_code == 400
    assert srv.post(c, "/o/acme/settings/organization/delete", "/account", confirm="acme").status_code == 303
    assert srv.acc.org_by_slug("acme") is None
    with Store(srv.db) as st:
        assert [x for x in st.partitions() if x["project_id"] > 1] == []  # the org's span shards are gone too


def test_cross_org_admin_cannot_touch_other_orgs_settings_or_tokens(world):
    c = world.login("alice@a.test")
    # alice owns acme only: every bravo settings page is 404, and a token id of bravo's cannot be revoked via acme
    assert c.get("/o/bravo/settings/projects").status_code == 404
    _, wb = world.acc.create_token(world.pb, "write", "b")
    tid_b = world.acc.tokens(world.pb)[0]["id"]
    r = world.post(c, f"/o/acme/settings/tokens/{tid_b}/revoke", "/o/acme/settings/projects", project="alpha")
    assert r.status_code == 303 and world.acc.tokens(world.pb)[0]["revoked_at"] is None
    assert world.post(c, f"/o/acme/settings/tokens/{tid_b}/revoke", "/o/acme/settings/projects", project="beta").status_code == 404
    assert world.post(c, "/o/bravo/settings/projects", "/o/acme/settings/projects", name="x").status_code == 404
    bob = world.acc.user_by_email("bob@b.test")["id"]
    assert world.post(c, f"/o/acme/settings/members/{bob}/remove", "/o/acme/settings/projects").status_code == 404
    assert world.acc.role_of(bob, world.acc.org_by_slug("bravo")["id"]) == "owner"


# -- settings UI flows ------------------------------------------------------------------------------------------

def test_token_is_shown_once_then_only_the_prefix(world):
    c = world.login("alice@a.test")
    r = world.post(c, "/o/acme/settings/tokens", "/o/acme/settings/tokens", project="alpha", kind="write", name="ci")
    assert r.status_code == 303
    page = c.get(r.headers["location"]).text
    import re
    full = re.search(r"olf_w_[A-Za-z0-9_\-]{40}", page).group(0)
    assert 'data-copy-target="code-token"' in page and "OPENLOGFIRE_TOKEN=" in page
    again = c.get(r.headers["location"]).text
    assert full not in again and full[:12] in again  # gone after the first view, prefix stays listed
    assert world.acc.lookup_token(full, "write")["project_id"] == world.pa
    tok_id = world.acc.tokens(world.pa)[0]["id"]
    assert world.post(c, f"/o/acme/settings/tokens/{tok_id}/revoke", "/o/acme/settings/tokens", project="alpha").status_code == 303
    assert world.acc.lookup_token(full, "write") is None
    assert "revoked" in c.get("/o/acme/settings/tokens?project=alpha").text


def test_new_project_shows_ready_to_copy_snippet_with_its_token_once(world):
    c = world.login("alice@a.test")
    r = world.post(c, "/o/acme/settings/projects", "/o/acme/settings/projects", name="Fresh")
    page = c.get(r.headers["location"])
    assert "pip install openlogfire" in page.text and "openlogfire.configure(token=&#34;olf_w_" in page.text or 'configure(token="olf_w_' in page.text
    assert 'project="fresh"' in page.text or "project=&#34;fresh&#34;" in page.text
    assert "olf_w_..." in c.get(r.headers["location"]).text  # second view: placeholder only


def test_delete_project_removes_its_spans_and_tokens_only(world):
    c = world.login("alice@a.test")
    world.acc.create_token(world.pa, "write", "x")
    r = world.post(c, "/o/acme/settings/projects/alpha/delete", "/o/acme/settings/projects")
    assert r.status_code == 303
    con = sqlite3.connect(world.db)
    assert world.store.partitions(world.pa) == [] and not (world.store.spans_dir / str(world.pa)).exists()
    assert con.execute("SELECT COUNT(*) FROM tokens WHERE project_id = ?", (world.pa,)).fetchone()[0] == 0
    assert len(world.store.get_trace(world.pb, (1).to_bytes(16, "big"))) == 2  # beta keeps its spans


def test_breadcrumb_shows_org_and_project_with_only_my_orgs_in_the_switcher(world):
    c = world.login("alice@a.test")
    html = c.get("/o/acme/p/alpha/").text
    assert 'class="swt org"' in html and 'class="swt proj"' in html and "acme" in html and "alpha" in html and "bravo" not in html and "beta" not in html


def test_members_invite_link_is_single_use_and_expires(srv):
    _roles_world(srv)
    c = srv.login("admin@a.test")
    r = srv.post(c, "/o/acme/settings/members", "/account", email="fresh@x.test", role="member")
    assert r.status_code == 303
    page = c.get("/o/acme/settings/members").text
    import re
    token = re.search(r"/invite/([A-Za-z0-9_\-]{20,})", page).group(1)
    assert "/invite/" not in c.get("/o/acme/settings/members").text
    guest = srv.client()
    form = guest.get(f"/invite/{token}")
    assert form.status_code == 200 and "fresh@x.test" in form.text
    ok = guest.post(f"/invite/{token}", data={"csrf": csrf_of(form.text), "password": "my-new-password", "password2": "my-new-password"})
    assert ok.status_code == 303 and "olf_session=" in ok.headers["set-cookie"]
    assert srv.acc.role_of(srv.acc.user_by_email("fresh@x.test")["id"], srv.acc.org_by_slug("acme")["id"]) == "member"
    assert srv.client().get(f"/invite/{token}").status_code == 404  # used
    t2 = srv.acc.create_invite(srv.acc.org_by_slug("acme")["id"], "late@x.test", "viewer")
    sqlite3.connect(srv.db).execute("UPDATE invites SET expires_at = 1").connection.commit()
    assert srv.client().get(f"/invite/{t2}").status_code == 404


def test_temp_password_member_can_log_in_and_change_password(srv):
    _roles_world(srv)
    c = srv.login("owner@a.test")
    srv.post(c, "/o/acme/settings/members", "/account", email="tmp@x.test", role="viewer", password="temporary-pass-1")
    u = srv.login("tmp@x.test", "temporary-pass-1")
    assert u.get("/o/acme/p/alpha/api/traces").status_code == 403  # a temporary password only opens the account page
    r = srv.post(u, "/account/password", "/account", current="temporary-pass-1", password="brand-new-pass-9", password2="brand-new-pass-9")
    assert r.status_code == 303
    assert srv.acc.authenticate("tmp@x.test", "brand-new-pass-9") and not srv.acc.authenticate("tmp@x.test", "temporary-pass-1")
    assert srv.login("tmp@x.test", "brand-new-pass-9").get("/o/acme/p/alpha/api/traces").status_code == 200


def test_deactivated_user_cannot_use_existing_session(world):
    c = world.login("alice@a.test")
    sqlite3.connect(world.db).execute("UPDATE users SET is_active = 0").connection.commit()
    assert c.get("/o/acme/p/alpha/").status_code == 303


# -- retention API: per-project settings, admin only (issue #27 step A) --------------------------------------

def test_retention_api_owner_sets_and_reads(world):
    c = world.login("alice@a.test")
    base = "/o/acme/p/alpha/api/retention"
    assert c.get(base).json() == {"days": None, "error_days": None, "max_bytes": None}
    r = c.post(base, json={"days": 7, "error_days": 30, "max_bytes": 2048})
    assert r.status_code == 200 and r.json() == {"days": 7, "error_days": 30, "max_bytes": 2048}
    assert c.get(base).json() == {"days": 7, "error_days": 30, "max_bytes": 2048}
    assert world.store.project_retention(world.pa) == (7, 30, 2048)


def test_retention_api_replaces_every_field(world):
    # same semantics as the CLI: omitted (or null) fields go back to the server default
    c = world.login("alice@a.test")
    base = "/o/acme/p/alpha/api/retention"
    c.post(base, json={"days": 7, "error_days": 30, "max_bytes": 2048})
    r = c.post(base, json={"days": 14})
    assert r.json() == {"days": 14, "error_days": None, "max_bytes": None}
    assert c.get(base).json() == {"days": 14, "error_days": None, "max_bytes": None}


def test_retention_api_rejects_bad_values(world):
    c = world.login("alice@a.test")
    base = "/o/acme/p/alpha/api/retention"
    assert c.post(base, json={"days": 0}).status_code == 422
    assert c.post(base, json={"max_bytes": -1}).status_code == 422
    assert c.post(base, json={"days": "7"}).status_code == 422
    assert c.post(base, json={"days": True}).status_code == 422  # a bool is not an int here
    assert c.post(base, data={"days": "7"}).status_code == 415   # form posts stay out (json_body)
    assert c.get(base).json() == {"days": None, "error_days": None, "max_bytes": None}


def test_retention_api_needs_admin(srv):
    _roles_world(srv)
    base = "/o/acme/p/alpha/api/retention"
    for email in ("viewer@a.test", "member@a.test"):
        c = srv.login(email)
        assert c.get(base).status_code == 403
        assert c.post(base, json={"days": 7}).status_code == 403
    assert srv.login("admin@a.test").get(base).status_code == 200
    assert srv.login("admin@a.test").post(base, json={"days": 7}).status_code == 200
    assert srv.login("owner@a.test").post(base, json={"days": 14}).status_code == 200


def test_retention_api_tokens_cannot_touch_it(world):
    _, ra = world.acc.create_token(world.pa, "read", "r")
    _, wa = world.acc.create_token(world.pa, "write", "w")
    anon = world.client()
    base = "/o/acme/p/alpha/api/retention"
    assert anon.get(f"{base}?token={ra}").status_code == 403   # read token: role None never passes need()
    assert anon.get(base, headers={"authorization": f"Bearer {wa}"}).status_code == 401  # write token is not a read scope


def test_retention_api_session_write_needs_csrf(world):
    c = world.login("alice@a.test", api_csrf=False)
    base = "/o/acme/p/alpha/api/retention"
    assert c.post(base, json={"days": 7}).status_code == 403
    tok = csrf_of(c.get("/account").text)
    assert c.post(base, json={"days": 7}, headers={"X-CSRF-Token": tok}).status_code == 200


# -- retention settings page (issue #27 step A) -------------------------------------------------------------

def test_retention_settings_page_server(srv):
    _roles_world(srv)
    pid = srv.acc.project(srv.acc.org_by_slug("acme")["id"], "alpha")["id"]
    # viewers can read the page but not save
    c = srv.login("viewer@a.test")
    assert c.get("/o/acme/settings/retention").status_code == 200
    tok = csrf_of(c.get("/account").text)
    assert c.post("/o/acme/settings/retention", data={"csrf": tok, "project": "alpha", "days": "7"}).status_code == 403
    # admins and owners can
    c = srv.login("admin@a.test")
    tok = csrf_of(c.get("/account").text)
    r = c.post("/o/acme/settings/retention", data={"csrf": tok, "project": "alpha", "days": "7", "error_days": "30", "max_bytes": "2048"})
    assert r.status_code == 303 and r.headers["location"] == "/o/acme/settings/retention?project=alpha"
    assert srv.store.project_retention(pid) == (7, 30, 2048)
    # the page shows the saved values and the storage in use
    page = c.get("/o/acme/settings/retention?project=alpha").text
    assert "7 days" in page and "30 days" in page and "2.0 KiB" in page and "shard" in page
    # bad values come back on the page, nothing is written
    r = c.post("/o/acme/settings/retention", data={"csrf": tok, "project": "alpha", "days": "0"})
    assert r.status_code == 400 and "at least 1" in r.text
    assert srv.store.project_retention(pid) == (7, 30, 2048)
    # an unknown project is a 404, like the other settings pages
    assert c.get("/o/acme/settings/retention?project=nope").status_code == 404


def test_retention_settings_page_local_mode(local):
    # retention works in local mode too, like the projects page
    local.ingest(None, otlp(trace=1), headers={"X-OpenLogfire-Project": "My Agent"})
    c = local.client()
    page = c.get("/o/local/settings/retention")
    assert page.status_code == 200 and "my-agent" in page.text  # local projects are named by their slug
    r = local.post(c, "/o/local/settings/retention", "/o/local/settings/retention", project="my-agent", days="7", max_bytes="2048")
    assert r.status_code == 303
    p = local.acc.project(local.acc.org_by_slug("local")["id"], "my-agent")
    assert local.store.project_retention(p["id"]) == (7, None, 2048)
    assert "7 days" in c.get("/o/local/settings/retention?project=my-agent").text


# -- local mode --------------------------------------------------------------------------------------------------

@pytest.fixture
def local(tmp_path):
    s = Server(tmp_path, auth=False)
    yield s
    s.app.state.ingest.stop()


def test_local_mode_header_auto_creates_project_and_no_header_means_default(local):
    assert local.ingest(None, otlp(trace=1), headers={"X-OpenLogfire-Project": "My Agent"}).status_code == 200
    assert local.ingest(None, otlp(trace=2)).status_code == 200
    c = local.client()
    assert c.get("/o/local/p/my-agent/api/traces?count=1").json()["total"] == 1
    assert c.get("/o/local/p/default/api/traces?count=1").json()["total"] == 1
    assert tid(1) not in c.get("/o/local/p/default/api/traces?count=1").text


def test_local_mode_legacy_urls_redirect_to_the_default_project(local):
    local.ingest(None, otlp(trace=3))
    c = local.client()
    r = c.get("/")
    assert r.status_code == 307 and r.headers["location"] == "/o/local/p/default/"
    r = c.get(f"/traces/{tid(3)}?all=1")
    assert r.headers["location"] == f"/o/local/p/default/traces/{tid(3)}?all=1"
    assert local.client().get("/", follow_redirects=True).status_code == 200
    assert c.get("/api/traces?count=1").json()["total"] == 1  # API keeps working at the old path


def test_local_mode_needs_no_login_and_has_switcher_and_settings(local):
    local.ingest(None, otlp(trace=1), headers={"X-OpenLogfire-Project": "other"})
    c = local.client()
    page = c.get("/o/local/p/other/")
    assert page.status_code == 200
    assert "/o/local/p/default/" in page.text and "/o/local/p/other/" in page.text  # project switcher
    assert c.get("/o/local/settings/projects").status_code == 200
    assert c.get("/login").status_code == 303
    for hidden in ("tokens", "members", "organization"):
        assert c.get(f"/o/local/settings/{hidden}").status_code == 404
    assert c.get("/o/acme/p/x/api/traces").status_code == 404


def test_local_mode_project_create_delete_with_csrf(local):
    c = local.client()
    assert c.post("/o/local/settings/projects", data={"name": "x"}).status_code == 403
    r = local.post(c, "/o/local/settings/projects", "/o/local/settings/projects", name="Brand New")
    assert r.status_code == 303 and r.headers["location"] == "/o/local/p/brand-new/"
    page = c.get(r.headers["location"]).text
    assert "pip install openlogfire" in page and 'project="brand-new"' in page.replace("&#34;", '"')
    assert local.post(c, "/o/local/settings/projects/brand-new/delete", "/o/local/settings/projects").status_code == 303
    assert c.get("/o/local/p/brand-new/").status_code == 404


def test_local_mode_project_flood_is_capped(local, monkeypatch):
    monkeypatch.setattr(tenancy, "MAX_LOCAL_PROJECTS", 3)
    codes = [local.ingest(None, otlp(trace=i + 1), headers={"X-OpenLogfire-Project": f"p{i}"}).status_code for i in range(5)]
    assert codes[:2] == [200, 200] and 400 in codes
