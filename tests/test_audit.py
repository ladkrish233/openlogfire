"""Audit log: sensitive changes are recorded (who, what, target), failures and bodies are not; the page is for admins."""

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from tenancy_helpers import Server, csrf_of
from traceviewer import audit, tenancy

PW = "temporary-pass-1"
KEY = "sk-never-in-the-audit-log-123456"


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)


@pytest.fixture
def srv(tmp_path):
    s = Server(tmp_path)
    s.user("owner@a.test", "acme")
    s.user("admin@a.test", "acme", "admin")
    s.user("mem@a.test", "acme", "member")
    s.user("view@a.test", "acme", "viewer")
    s.user("bob@b.test", "bravo")
    s.pid = s.project("acme", "alpha")
    s.o, s.a, s.m, s.v, s.b = (s.login(e) for e in ("owner@a.test", "admin@a.test", "mem@a.test", "view@a.test", "bob@b.test"))
    return s


def events(srv, org="acme", **kw):
    return audit.recent(srv.store, srv.acc.org_by_slug(org)["id"], **kw)


def acts(srv):
    return [(e["actor"], e["action"], e["target"]) for e in reversed(events(srv))]


def test_member_project_token_and_org_changes_are_recorded_with_actor_and_target(srv):
    assert srv.post(srv.o, "/o/acme/settings/members", "/account", email="new@x.test", role="viewer", password=PW).status_code == 303
    uid = srv.acc.user_by_email("new@x.test")["id"]
    assert srv.post(srv.o, f"/o/acme/settings/members/{uid}/role", "/account", role="member").status_code == 303
    assert srv.post(srv.o, f"/o/acme/settings/members/{uid}/remove", "/account").status_code == 303
    assert srv.post(srv.a, "/o/acme/settings/projects", "/account", name="beta project").status_code == 303
    srv.post(srv.a, "/o/acme/settings/tokens", "/account", project="alpha", kind="read", name="embed")
    assert srv.post(srv.o, "/o/acme/settings/organization", "/account", name="Acme Inc").status_code == 303
    got = acts(srv)
    assert ("owner@a.test", "member.add", "acme") in got and ("owner@a.test", "member.role", f"#{uid}") in got and ("owner@a.test", "member.remove", f"#{uid}") in got
    assert ("admin@a.test", "project.create", "acme") in got and ("admin@a.test", "token.create", "acme") in got and ("owner@a.test", "org.rename", "acme") in got
    e = events(srv)[-1]
    assert e["ip"] and e["ts"] >= int(time.time()) - 5 and e["project_id"] is None


def test_failed_or_forbidden_actions_are_not_recorded_and_bodies_never_are(srv):
    before = len(events(srv))
    assert srv.post(srv.m, "/o/acme/settings/members", "/account", email="x@x.test", role="viewer", password=PW).status_code == 403  # a member may not
    assert srv.post(srv.o, "/o/acme/settings/members", "/account", email="bad", role="viewer", password=PW).status_code >= 400
    assert srv.post(srv.b, "/o/acme/settings/members", "/account", email="x@x.test", role="viewer", password=PW).status_code == 404  # another tenant's org
    assert len(events(srv)) == before
    srv.post(srv.o, "/o/acme/settings/members", "/account", email="secret@x.test", role="viewer", password=PW)
    blob = str(events(srv))
    assert PW not in blob and "temporary" not in blob and "secret@x.test" not in blob  # only ids and slugs, never what was typed


def test_gateway_and_alert_changes_carry_the_project_and_no_keys(srv):
    api = "/o/acme/p/alpha/api"
    r = srv.a.post(f"{api}/gateway/credentials", json={"name": "prod", "base_url": "http://127.0.0.1:9/v1", "key": KEY})
    cid = r.json()["id"]
    srv.a.post(f"{api}/gateway/credentials/{cid}/key", json={"key": KEY + "2"})
    mid = srv.a.post(f"{api}/gateway/models", json={"name": "fast", "credential_id": cid}).json()["id"]
    srv.a.post(f"{api}/gateway/limits", json={"rpm": 3})
    srv.a.post(f"{api}/gateway/settings", json={"health_hours": 6})
    srv.a.post(f"{api}/alerts", json={"name": "r", "metric": "trace_count", "threshold": 5})
    srv.a.delete(f"{api}/gateway/models/{mid}")
    srv.a.delete(f"{api}/gateway/credentials/{cid}")
    got = [e["action"] for e in reversed(events(srv))]
    assert got == ["gateway.credential.add", "gateway.credential.rotate", "gateway.model.add", "gateway.limits", "gateway.health_interval", "alert.create",
                   "gateway.model.remove", "gateway.credential.remove"]
    assert all(e["project_id"] == srv.pid and e["actor"] == "admin@a.test" for e in events(srv)) and KEY not in str(events(srv))
    assert srv.m.post(f"{api}/gateway/limits", json={"rpm": 1}).status_code == 403 and len(events(srv)) == 8  # forbidden: not recorded


def test_audit_events_api_permissions_and_filter(srv):
    """No Audit log page (Logfire has none): events stay recorded and admins read them as JSON."""
    srv.post(srv.o, "/o/acme/settings/projects", "/account", name="audited project")
    srv.a.post("/o/acme/p/alpha/api/gateway/limits", json={"rpm": 2})
    ev = srv.a.get("/o/acme/api/audit").json()["events"]
    acts = {e["action"] for e in ev}
    assert {"project.create", "gateway.limits"} <= acts and any(e.get("actor_email") == "owner@a.test" or "owner@a.test" in str(e) for e in ev)
    assert srv.m.get("/o/acme/api/audit").status_code == 403 and srv.v.get("/o/acme/api/audit").status_code == 403 and srv.b.get("/o/acme/api/audit").status_code == 404
    only = {e["action"] for e in srv.a.get("/o/acme/api/audit", params={"action": "gateway"}).json()["events"]}
    assert "gateway.limits" in only and "project.create" not in only
    assert srv.a.get("/o/acme/api/audit", params={"action": "nothing%_"}).json()["events"] == []  # wildcard characters are literal
    assert srv.a.get("/o/acme/settings/audit", follow_redirects=False).status_code == 303
    assert "Audit log" not in srv.a.get("/o/acme/settings/roles").text


def test_a_failing_audit_never_breaks_the_request(srv, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(audit, "record", boom)
    assert srv.post(srv.o, "/o/acme/settings/projects", "/account", name="still works").status_code == 303
    assert srv.acc.project(srv.acc.org_by_slug("acme")["id"], "still-works") is not None


def test_old_events_are_pruned_and_other_orgs_stay_separate(srv):
    oid, bid = srv.acc.org_by_slug("acme")["id"], srv.acc.org_by_slug("bravo")["id"]
    audit.record(srv.store, oid, None, "x", "old.event", "", None, now=1000)
    audit.record(srv.store, bid, None, "y", "other.org", "", None, now=time.time())
    audit.record(srv.store, oid, None, "z", "new.event", "", None, now=(int(time.time()) // 50 + 1) * 50)  # a multiple of 50 triggers the prune
    assert [e["action"] for e in audit.recent(srv.store, oid)] == ["new.event"] and [e["action"] for e in audit.recent(srv.store, bid)] == ["other.org"]


def test_roles_page_is_readable_by_every_member_and_matches_the_rules(srv):
    for c in (srv.v, srv.m, srv.a, srv.o):
        page = c.get("/o/acme/settings/roles")
        assert page.status_code == 200 and "Viewer" in page.text and "Owner" in page.text and "custom roles are not supported" in page.text
    assert "<b>viewer</b>" in srv.v.get("/o/acme/settings/roles").text and srv.b.get("/o/acme/settings/roles").status_code == 404
