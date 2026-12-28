"""API probes, Docker alerts and the Infrastructure page."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from tenancy_helpers import Server
from traceviewer import dockerwatch, infra, netguard, tenancy
from traceviewer.store import Store


@pytest.fixture(autouse=True)
def fast_scrypt(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)


@pytest.fixture
def store(tmp_path):
    st = Store(tmp_path / "t.db")
    yield st
    st.close()


def hooks(store, pid=1):
    with store.catalog() as c:
        c.execute("INSERT INTO webhooks (project_id, name, url, secret, kind, enabled, created_at) VALUES (?, 'h', 'https://h.test/x', 's', 'webhook', 1, 1)", (pid,))


def deliveries(store, event=None):
    with store.catalog() as c:
        return [r[0] for r in c.execute("SELECT event FROM webhook_deliveries ORDER BY id")]


def test_docker_sweep_alerts_high_findings_once_a_day(store, monkeypatch):
    with store.catalog() as c:
        org, proj, pid = c.execute("SELECT o.slug, p.slug, p.id FROM projects p JOIN organizations o ON o.id = p.org_id LIMIT 1").fetchone()
    hooks(store, pid)
    bad = [{"Name": "/db", "Id": "x" * 64, "Mounts": [], "Config": {"Image": "pg:16", "User": "1"}, "State": {"Status": "running", "Running": True, "Health": {"Status": "healthy"}},
            "HostConfig": {"Privileged": True, "Memory": 1}, "NetworkSettings": {"Ports": {}}}]
    assert infra.sweep_docker(store, 1000, bad) == 0  # no alert project configured
    monkeypatch.setenv("OPENLOGFIRE_DOCKER_ALERT_PROJECT", f"{org}/{proj}")
    assert infra.sweep_docker(store, 1000, bad) == 1 and infra.sweep_docker(store, 1100, bad) == 0 and infra.sweep_docker(store, 1000 + 86401, bad) == 1
    assert deliveries(store) == ["docker.finding", "docker.finding"]
    monkeypatch.setenv("OPENLOGFIRE_DOCKER_ALERT_PROJECT", f"{org}/none")
    assert infra.alert_project(store) is None
    monkeypatch.setenv("OPENLOGFIRE_DOCKER_ALERT_PROJECT", f"{org}/{proj}")
    monkeypatch.setattr(dockerwatch, "inspect_all", lambda: (_ for _ in ()).throw(dockerwatch.DockerError("x")))
    assert infra.sweep_docker(store, 9e6) == 0  # docker unreachable: quiet


@pytest.fixture
def world(tmp_path):
    s = Server(tmp_path)
    s.user("alice@a.test", "acme"); s.user("vic@a.test", "acme", role="viewer"); s.user("mia@a.test", "acme", role="member")
    s.pid = s.project("acme", "alpha")
    s.a, s.v, s.m = s.login("alice@a.test"), s.login("vic@a.test"), s.login("mia@a.test")
    yield s
    s.app.state.ingest.stop()


A = "/o/acme/p/alpha"


def form(world, c, name, target):
    from tenancy_helpers import csrf_of
    tok = csrf_of(c.get(f"{A}/infrastructure?tab=api").text)
    return c.post(f"{A}/infrastructure/probes", data={"csrf": tok, "name": name, "url": target})


def test_docker_page_roles_and_no_extra_tabs(world, monkeypatch):
    """Logfire's Docker page has no tabs: the old Security and API health views are gone (the tab is ignored)."""
    monkeypatch.setenv(dockerwatch.SOCKET, "/no/such.sock")
    page = world.a.get(f"{A}/infrastructure").text
    assert "Docker is not connected" in page and "OPENLOGFIRE_DOCKER_SOCKET" in page and "API health" not in page and "New API probe" not in page
    assert "Admins only" in world.v.get(f"{A}/infrastructure").text
    assert "Docker is not connected" in world.a.get(f"{A}/infrastructure?tab=api").text
    assert world.post(world.a, f"{A}/infrastructure/probes", f"{A}/infrastructure", name="x").status_code in (404, 405)


def test_page_lists_containers_and_findings(world, monkeypatch):
    bad = [{"Name": "/db", "Id": "x" * 64, "Mounts": [], "RestartCount": 0, "Config": {"Image": "pg:16", "User": "1"},
            "State": {"Status": "running", "Running": True, "Health": {"Status": "healthy"}}, "HostConfig": {"Privileged": True, "Memory": 1}, "NetworkSettings": {"Ports": {}}}]
    monkeypatch.setattr(dockerwatch, "inspect_all", lambda: bad)
    assert "db" in world.a.get(f"{A}/infrastructure").text


def test_stats_api_is_admin_only_and_reports_docker_errors(world, monkeypatch):
    monkeypatch.setattr(dockerwatch, "_get", lambda p: [{"Id": "a" * 64}] if p == "/containers/json" else {"memory_stats": {"usage": 5, "limit": 10}})
    assert world.a.get(f"{A}/api/infra/stats").json() == {"a" * 12: {"cpu": 0.0, "mem": 5, "mem_limit": 10, "mem_pct": 50.0}}
    assert world.v.get(f"{A}/api/infra/stats").status_code == 403 and world.m.get(f"{A}/api/infra/stats").status_code == 403
    monkeypatch.setattr(dockerwatch, "_get", lambda p: (_ for _ in ()).throw(dockerwatch.DockerError("no docker")))
    assert world.a.get(f"{A}/api/infra/stats").status_code == 503


def test_docker_resource_alert_fires_for_hot_containers_once_an_hour(store, monkeypatch):
    with store.catalog() as c:
        org, proj, pid = c.execute("SELECT o.slug, p.slug, p.id FROM projects p JOIN organizations o ON o.id = p.org_id LIMIT 1").fetchone()
    hooks(store, pid)
    monkeypatch.setenv("OPENLOGFIRE_DOCKER_ALERT_PROJECT", f"{org}/{proj}")
    box = {"Name": "/api", "Id": "b" * 64, "Mounts": [], "RestartCount": 0, "Config": {"Image": "a:1", "User": "1"},
           "State": {"Status": "running", "Running": True, "Health": {"Status": "healthy"}}, "HostConfig": {"Memory": 1}, "NetworkSettings": {"Ports": {}}}
    hot = {"b" * 12: {"cpu": 5.0, "mem": 95, "mem_limit": 100, "mem_pct": 95.0}}
    cool = {"b" * 12: {"cpu": 5.0, "mem": 10, "mem_limit": 100, "mem_pct": 10.0}}
    assert infra.sweep_docker(store, 1000, [box], cool) == 0
    assert infra.sweep_docker(store, 1001, [box], hot) == 1 and infra.sweep_docker(store, 1002, [box], hot) == 0
    assert infra.sweep_docker(store, 1001 + 3601, [box], {"b" * 12: {"cpu": 99.0, "mem": 1, "mem_limit": 100, "mem_pct": 1.0}}) == 1
    assert deliveries(store) == ["docker.resources", "docker.resources"]
    monkeypatch.setattr(dockerwatch, "stats_all", lambda ids: (_ for _ in ()).throw(dockerwatch.DockerError("x")))
    assert infra.sweep_docker(store, 1e7, [box]) == 0
    calls = []
    monkeypatch.setattr(dockerwatch, "stats_all", lambda ids: calls.append(ids) or {})
    infra.sweep_docker(store, 2e7, [box]), infra.sweep_docker(store, 2e7 + 10, [box])
    assert len(calls) == 1  # throttled to one sampling per five minutes
