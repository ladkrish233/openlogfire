"""Saved dashboards: store functions, JSON API (roles, validation, tenant isolation) and the two pages."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from tenancy_helpers import Server
from traceviewer import dashboards, tenancy
from traceviewer.store import Store

PANEL = {"title": "Spans", "sql": "SELECT count(*) AS n FROM records", "kind": "stat", "window": "24h", "size": "m"}


@pytest.fixture(autouse=True)
def fast_scrypt(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)


@pytest.fixture
def store(tmp_path):
    st = Store(tmp_path / "t.db")
    yield st
    st.close()


def test_create_validates_and_names_are_unique_per_project(store):
    d = dashboards.create(store, 1, " Ops ", [PANEL])
    assert d["name"] == "Ops" and d["panels"] == [PANEL]
    with pytest.raises(dashboards.DashboardError, match="already exists"):
        dashboards.create(store, 1, "Ops")
    assert dashboards.create(store, 2, "Ops")["id"] != d["id"]  # another project may reuse the name
    for bad in ("", "  ", None, "x" * 101):
        with pytest.raises(dashboards.DashboardError):
            dashboards.create(store, 1, bad)
    assert [x["name"] for x in dashboards.list_all(store, 1)] == ["Ops"]


@pytest.mark.parametrize("panels", ["nope", [1], [{"sql": ""}], [{"sql": "x" * 4001}], [{"sql": "select 1", "kind": "pie"}],
                                    [{"sql": "select 1", "window": "forever"}], [{"sql": "select 1", "size": "xl"}], [PANEL] * 25])
def test_bad_panels_are_refused(store, panels):
    with pytest.raises(dashboards.DashboardError):
        dashboards.create(store, 1, "d", panels)


def test_panel_defaults_and_title_are_cleaned(store):
    d = dashboards.create(store, 1, "d", [{"sql": " SELECT 1 "}, {"title": "t" * 300, "sql": "select 2", "kind": "bar", "window": "7d"}])
    assert d["panels"][0] == {"title": "Untitled", "sql": "SELECT 1", "kind": "table", "window": "24h", "size": "m"}  # medium width by default
    assert len(d["panels"][1]["title"]) == 100 and d["panels"][1]["kind"] == "bar"
    assert dashboards.create(store, 1, "w", [{"sql": "select 1", "size": "l"}])["panels"][0]["size"] == "l"  # a panel's width is kept


def test_update_get_and_delete_are_project_scoped(store):
    d = dashboards.create(store, 1, "a", [PANEL])
    other = dashboards.create(store, 1, "b")
    assert dashboards.update(store, 1, d["id"], name="renamed")["name"] == "renamed"
    assert dashboards.update(store, 1, d["id"], panels=[])["panels"] == [] and dashboards.get(store, 1, d["id"])["name"] == "renamed"
    with pytest.raises(dashboards.DashboardError):
        dashboards.update(store, 1, d["id"], name="b")  # taken by another dashboard
    assert dashboards.update(store, 1, d["id"], name="renamed")["name"] == "renamed"  # keeping its own name is fine
    assert dashboards.get(store, 2, d["id"]) is None and dashboards.update(store, 2, d["id"], name="x") is None
    assert dashboards.delete(store, 2, d["id"]) is False and dashboards.delete(store, 1, d["id"]) is True
    assert dashboards.get(store, 1, d["id"]) is None and dashboards.get(store, 1, other["id"]) is not None


def test_delete_project_data_removes_its_dashboards(store):
    d = dashboards.create(store, 1, "gone")
    keep = dashboards.create(store, 2, "kept")
    store.drop_project_data(1)
    assert dashboards.get(store, 1, d["id"]) is None and dashboards.get(store, 2, keep["id"]) is not None


# -- HTTP ----------------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    s = Server(tmp_path)
    s.user("alice@a.test", "acme")
    s.user("mia@a.test", "acme", role="member")
    s.user("vic@a.test", "acme", role="viewer")
    s.user("bob@b.test", "bravo")
    s.project("acme", "alpha"), s.project("bravo", "beta")
    s.a, s.m, s.v, s.b = s.login("alice@a.test"), s.login("mia@a.test"), s.login("vic@a.test"), s.login("bob@b.test")
    yield s
    s.app.state.ingest.stop()


A, B = "/o/acme/p/alpha", "/o/bravo/p/beta"


def test_api_lifecycle_roles_and_isolation(world):
    r = world.m.post(f"{A}/api/dashboards", json={"name": "Ops", "panels": [PANEL]})
    assert r.status_code == 201
    d = r.json()
    base = f"{A}/api/dashboards/{d['id']}"
    assert world.m.post(f"{A}/api/dashboards", json={"name": "Ops"}).status_code == 422  # duplicate
    assert world.m.post(f"{A}/api/dashboards", json={"name": ""}).status_code == 422
    assert world.v.post(f"{A}/api/dashboards", json={"name": "x"}).status_code == 403  # viewers read only
    assert world.client().post(f"{A}/api/dashboards", json={"name": "x"}).status_code == 401
    assert world.v.get(base).json()["panels"] == [PANEL] and [x["name"] for x in world.v.get(f"{A}/api/dashboards").json()] == ["Ops"]
    assert world.m.put(base, json={"name": "Ops 2", "panels": []}).json()["name"] == "Ops 2"
    assert world.m.put(base, json={"panels": [{"sql": ""}]}).status_code == 422
    assert world.m.put(f"{A}/api/dashboards/999", json={"name": "x"}).status_code == 404
    assert world.b.get(base).status_code == 404 or world.b.get(base).status_code == 403  # another tenant cannot see it
    assert world.m.delete(base).status_code == 403  # deleting needs admin
    assert world.a.delete(base).status_code == 204 and world.a.get(base).status_code == 404


def test_pages_list_and_open_a_dashboard(world):
    empty = world.m.get(f"{A}/dashboards").text
    assert "You don't have any dashboards" in empty and "New Dashboard" in empty and "Overview" in empty  # built-in overview is listed
    assert "New Dashboard" not in world.v.get(f"{A}/dashboards").text  # viewers cannot create
    d = world.m.post(f"{A}/api/dashboards", json={"name": "<b>Ops</b>", "panels": [PANEL]}).json()
    page = world.v.get(f"{A}/dashboards").text
    assert "&lt;b&gt;Ops&lt;/b&gt;" in page and "<b>Ops</b>" not in page and f"/dashboards/{d['id']}" in page
    view = world.v.get(f"{A}/dashboards/{d['id']}")
    assert view.status_code == 200 and "&lt;b&gt;Ops&lt;/b&gt;" in view.text and 'id="dash"' in view.text
    assert world.v.get(f"{A}/dashboards/999").status_code == 404
    assert world.b.get(f"{A}/dashboards/{d['id']}").status_code in (403, 404)


def test_dashboard_variables_are_checked_and_kept(store):
    d = dashboards.create(store, 1, "vars", [PANEL], [{"name": "service", "sql": "SELECT DISTINCT service_name FROM records"},
                                                       {"name": "env", "label": "Environment", "values": "prod, staging"}])
    assert [v["name"] for v in d["variables"]] == ["service", "env"] and d["variables"][1]["values"] == ["prod", "staging"]
    assert dashboards.get(store, 1, d["id"])["variables"][1]["label"] == "Environment"
    assert dashboards.update(store, 1, d["id"], variables=[])["variables"] == [] and dashboards.get(store, 1, d["id"])["panels"] == [PANEL]
    for bad in ([{"name": "1x", "values": ["a"]}], [{"name": "a"}], [{"name": "a", "values": ["x"]}, {"name": "a", "values": ["y"]}],
                [{"name": f"v{i}", "values": ["x"]} for i in range(11)], "nope"):
        with pytest.raises(dashboards.DashboardError):
            dashboards.create(store, 1, f"bad{id(bad)}", [], bad)
