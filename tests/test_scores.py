"""Phase 2 / 3: scores and feedback (store, API, UI), filtering/sorting, retention, tenant isolation (IDOR)."""

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from tenancy_helpers import Server, csrf_of, sid, tid
from traceviewer import tenancy
from traceviewer.models import Span, TraceFilter
from traceviewer.partition import POOL
from traceviewer.store import Store

NOW = int(time.time() * 1e9)


def sp(trace, n=1, parent=None, **kw):
    d = dict(name=f"s{n}", start_ns=NOW + trace * 1000 + n, end_ns=NOW + trace * 1000 + n + 10, service_name="svc", error=False, attributes="{}")
    d.update(kw)
    return Span(trace_id=trace.to_bytes(16, "big"), span_id=n.to_bytes(8, "big"), parent_span_id=parent.to_bytes(8, "big") if parent else None, **d)


def T(n):
    return n.to_bytes(16, "big")


@pytest.fixture(autouse=True)
def fast_scrypt(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)


# -- store ---------------------------------------------------------------------------------------
@pytest.fixture
def store(tmp_path):
    st = Store(tmp_path / "t.db")
    st.upsert_spans(1, [sp(1), sp(1, 2, 1), sp(2), sp(3)])
    yield st
    st.close()


def test_add_and_list_scores_of_each_type(store):
    a = store.add_score(1, T(1), "quality", "numeric", 0.75, comment="ok", source="eval")
    b = store.add_score(1, T(1), "helpful", "boolean", True, source="ui", author="ann", span_id=(2).to_bytes(8, "big"))
    c = store.add_score(1, T(1), "tone", "categorical", label="friendly")
    assert (a["value"], b["value"], c["label"]) == (0.75, 1.0, "friendly") and a["source"] == "eval" and c["source"] == "api"
    got = store.list_scores(1, T(1))
    assert [g["name"] for g in got] == ["quality", "helpful", "tone"] and got[1]["span_id"] == sid_hex(2)
    assert store.list_scores(1, T(2)) == []


def sid_hex(n):
    return n.to_bytes(8, "big").hex()


@pytest.mark.parametrize("kw", [
    dict(name="", data_type="numeric", value=1),
    dict(name="x", data_type="weird", value=1),
    dict(name="x", data_type="numeric", value="high"),
    dict(name="x", data_type="numeric", value=float("nan")),
    dict(name="x", data_type="numeric", value=True),
    dict(name="x", data_type="boolean", value=2),
    dict(name="x", data_type="categorical"),
    dict(name="x", data_type="numeric", value=1, source="robot"),
    dict(name="x", data_type="numeric", value=1, comment="c" * 2001),
])
def test_invalid_scores_are_rejected(store, kw):
    with pytest.raises(ValueError):
        store.add_score(1, T(1), **kw)


def test_unknown_trace_or_span_is_none_and_other_project_cannot_see_it(store):
    assert store.add_score(1, T(99), "x", "numeric", 1) is None
    assert store.add_score(1, T(1), "x", "numeric", 1, span_id=(77).to_bytes(8, "big")) is None
    assert store.add_score(2, T(1), "x", "numeric", 1) is None  # project 2 has no such trace
    store.add_score(1, T(1), "x", "numeric", 1)
    assert store.list_scores(2, T(1)) == []


def test_ui_feedback_replaces_the_same_authors_earlier_vote(store):
    store.add_score(1, T(1), "feedback", "boolean", 1, source="ui", author="ann")
    store.add_score(1, T(1), "feedback", "boolean", 0, source="ui", author="ann")
    store.add_score(1, T(1), "feedback", "boolean", 1, source="ui", author="bob")
    assert sorted((s["author"], s["value"]) for s in store.list_scores(1, T(1))) == [("ann", 0.0), ("bob", 1.0)]


def test_delete_score_is_scoped_to_trace(store):
    s = store.add_score(1, T(1), "x", "numeric", 1)
    assert store.delete_score(1, T(2), s["id"]) is False and len(store.list_scores(1, T(1))) == 1
    assert store.delete_score(1, T(1), s["id"]) is True and store.list_scores(1, T(1)) == []


def test_filter_and_sort_by_score(store):
    store.add_score(1, T(1), "q", "numeric", 0.2)
    store.add_score(1, T(2), "q", "numeric", 0.9)
    store.add_score(1, T(3), "tone", "categorical", label="rude")
    ids = lambda **f: [t.trace_id for t in store.list_traces(1, TraceFilter(**f))]  # noqa: E731
    assert set(ids(score_name="q")) == {T(1), T(2)}
    assert ids(score_name="q", score_min=0.5) == [T(2)] and ids(score_name="q", score_max=0.5) == [T(1)]
    assert ids(score_name="tone", score_label="rude") == [T(3)] and ids(score_name="tone", score_label="kind") == []
    assert ids(score_name="q", sort="score_desc") == [T(2), T(1)] and ids(score_name="q", sort="score_asc") == [T(1), T(2)]
    assert store.score_summary(1, 0, 2**40) == [{"name": "q", "count": 2, "mean": pytest.approx(0.55)}, {"name": "tone", "count": 1, "mean": None}]


def test_scores_go_with_the_trace_on_retention(tmp_path):
    st = Store(tmp_path / "t.db")
    old = NOW - 100 * 86_400 * 10**9
    st.upsert_spans(1, [sp(1, start_ns=old, end_ns=old + 5), sp(2, start_ns=old + 1, end_ns=old + 6)])
    st.add_score(1, T(1), "x", "numeric", 1)
    path = st.partitions(1)[0]["path"]
    assert st.cleanup(retention_days=10, min_idle_s=0) == 2
    c = POOL.reader(path)
    assert c is None or c.execute("SELECT COUNT(*) FROM score").fetchone()[0] == 0
    st.close()


# -- HTTP ----------------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    s = Server(tmp_path)
    s.user("alice@a.test", "acme")
    s.user("mia@a.test", "acme", role="member")
    s.user("vic@a.test", "acme", role="viewer")
    s.user("bob@b.test", "bravo")
    s.pa, s.pb = s.project("acme", "alpha"), s.project("bravo", "beta")
    s.store.upsert_spans(s.pa, [sp(1), sp(1, 2, 1), sp(2)])
    s.store.upsert_spans(s.pb, [sp(5)])
    s.a, s.m, s.v = s.login("alice@a.test"), s.login("mia@a.test"), s.login("vic@a.test")
    s.wa, s.wb = s.acc.create_token(s.pa, "write")[1], s.acc.create_token(s.pb, "write")[1]
    s.ra = s.acc.create_token(s.pa, "read")[1]
    yield s
    s.app.state.ingest.stop()


A = "/o/acme/p/alpha"
BODY = {"name": "quality", "data_type": "numeric", "value": 0.8, "comment": "good"}


def test_api_create_list_delete_score(world):
    r = world.a.post(f"{A}/api/traces/{tid(1)}/scores", json={**BODY, "span_id": sid(2)})
    assert r.status_code == 201, r.text
    s = r.json()
    assert s["source"] == "api" and s["author"] == "alice@a.test" and s["span_id"] == sid(2)
    assert [x["id"] for x in world.a.get(f"{A}/api/traces/{tid(1)}/scores").json()] == [s["id"]]
    assert world.a.delete(f"{A}/api/traces/{tid(1)}/scores/{s['id']}").status_code == 204
    assert world.a.get(f"{A}/api/traces/{tid(1)}/scores").json() == []
    assert world.a.delete(f"{A}/api/traces/{tid(1)}/scores/{s['id']}").status_code == 404


def test_api_validation(world):
    url = f"{A}/api/traces/{tid(1)}/scores"
    assert world.a.post(url, json={**BODY, "value": "x"}).status_code == 422
    assert world.a.post(url, json={**BODY, "source": "ui"}).status_code == 422  # the ui source is the UI's own
    assert world.a.post(url, json=[1]).status_code == 422
    assert world.a.post(url, content="{", headers={"content-type": "application/json"}).status_code == 400
    assert world.a.post(url, data={"name": "x"}).status_code == 415  # form posts (cross-site) never reach it
    assert world.a.post(f"{A}/api/traces/{tid(99)}/scores", json=BODY).status_code == 404
    assert world.a.post(url, json={**BODY, "span_id": sid(99)}).status_code == 404
    assert world.a.post(url, json={**BODY, "span_id": "zz"}).status_code == 422


def test_api_roles(world):
    url = f"{A}/api/traces/{tid(1)}/scores"
    assert world.m.post(url, json=BODY).status_code == 201  # member may
    assert world.v.post(url, json=BODY).status_code == 403  # viewer may not
    assert world.v.get(url).status_code == 200  # but reads
    assert world.client().post(url + f"?token={world.ra}", json=BODY).status_code == 403  # read token never writes
    assert world.client().get(url + f"?token={world.ra}").status_code == 200
    assert world.client().post(url, json=BODY).status_code == 401  # anonymous


def test_write_token_can_score_only_its_own_project(world):
    h = lambda t: {"authorization": f"Bearer {t}"}  # noqa: E731
    r = world.client().post(f"{A}/api/traces/{tid(1)}/scores", json=BODY, headers=h(world.wa))
    assert r.status_code == 201 and r.json()["author"] is None
    assert world.client().post(f"{A}/api/traces/{tid(1)}/scores", json=BODY, headers=h(world.wb)).status_code == 404  # bravo's token, acme's path
    assert world.client().post("/o/bravo/p/beta/api/traces/" + tid(5) + "/scores", json=BODY, headers=h(world.wa)).status_code == 404
    assert world.client().post(f"{A}/api/traces/{tid(1)}/scores", json=BODY, headers=h("olf_w_nope")).status_code == 401


def test_idor_scores_across_projects(world):
    # alice (acme) vs bravo's data: path, trace id and score id are all project-scoped
    assert world.a.post(f"/o/bravo/p/beta/api/traces/{tid(5)}/scores", json=BODY).status_code == 404
    assert world.a.get(f"/o/bravo/p/beta/api/traces/{tid(5)}/scores").status_code == 404
    assert world.a.post(f"{A}/api/traces/{tid(5)}/scores", json=BODY).status_code == 404  # bravo's trace id in alice's project
    theirs = world.store.add_score(world.pb, T(5), "secret", "numeric", 1)
    assert world.a.get(f"{A}/api/traces/{tid(5)}/scores").json() == []  # not in alice's project: empty, not bravo's
    assert world.a.delete(f"{A}/api/traces/{tid(5)}/scores/{theirs['id']}").status_code == 404
    assert world.a.delete(f"/o/bravo/p/beta/api/traces/{tid(5)}/scores/{theirs['id']}").status_code == 404
    assert [x["name"] for x in world.store.list_scores(world.pb, T(5))] == ["secret"]


def test_api_traces_filter_by_score(world):
    world.a.post(f"{A}/api/traces/{tid(1)}/scores", json={"name": "feedback", "data_type": "boolean", "value": True})
    world.a.post(f"{A}/api/traces/{tid(2)}/scores", json={"name": "feedback", "data_type": "boolean", "value": False})
    items = lambda q: [i["trace_id"] for i in world.a.get(f"{A}/api/traces?{q}").json()["items"]]  # noqa: E731
    assert items("score=feedback&score_min=1") == [tid(1)]
    assert items("score=feedback&sort=score_asc") == [tid(2), tid(1)] and items("score=feedback&sort=score_desc") == [tid(1), tid(2)]
    assert world.a.get(f"{A}/api/traces?score=feedback&sort=bogus").status_code == 422


def test_ui_thumbs_need_csrf_and_role(world):
    url = f"{A}/traces/{tid(1)}/scores"
    page = f"{A}/traces/{tid(1)}?all=1"
    assert world.a.post(url, data={"thumb": "up"}).status_code == 403  # no CSRF token
    r = world.post(world.a, url, page, thumb="up")
    assert r.status_code == 303 and r.headers["location"] == page.split("?")[0]
    html = world.a.get(page).text
    assert "feedback" in html and 'name="thumb" value="down"' in html
    s = world.store.list_scores(world.pa, T(1))[0]
    assert (s["name"], s["value"], s["source"], s["author"]) == ("feedback", 1.0, "ui", "alice@a.test")
    world.post(world.a, url, page, thumb="down", span_id=sid(2))
    assert {x["value"] for x in world.store.list_scores(world.pa, T(1))} == {0.0, 1.0}  # span-level vote is separate
    # viewer: forbidden (even with a valid CSRF token taken from any page)
    assert world.post(world.v, url, f"{A}/datasets", thumb="up").status_code == 403
    assert 'name="thumb"' not in world.v.get(page).text


def test_ui_custom_score_form_and_delete(world):
    url, page = f"{A}/traces/{tid(1)}/scores", f"{A}/traces/{tid(1)}?all=1"
    r = world.post(world.m, url, page, name="tone", data_type="categorical", label="warm", comment="nice <b>")
    assert r.status_code == 303
    html = world.m.get(page).text
    assert "warm" in html and "nice &lt;b&gt;" in html
    sc = world.store.list_scores(world.pa, T(1))[0]
    assert world.post(world.m, url, page, name="x", data_type="numeric", value="abc").status_code == 422
    assert world.m.post(f"{url}/{sc['id']}/delete", data={}).status_code == 403  # CSRF
    assert world.post(world.m, f"{url}/{sc['id']}/delete", page).status_code == 303
    assert world.store.list_scores(world.pa, T(1)) == []


def test_ui_idor_and_unknown_trace(world):
    page = f"{A}/traces/{tid(1)}?all=1"
    assert world.post(world.a, f"/o/bravo/p/beta/traces/{tid(5)}/scores", page, thumb="up").status_code == 404
    assert world.post(world.a, f"{A}/traces/{tid(5)}/scores", page, thumb="up").status_code == 404  # bravo's trace in alice's project
    assert world.post(world.a, f"{A}/traces/{tid(99)}/scores", page, thumb="up").status_code == 404
    assert world.store.list_scores(world.pb, T(5)) == []


def test_live_page_filters_by_score_and_shows_empty_state(world):
    world.post(world.a, f"{A}/traces/{tid(1)}/scores", f"{A}/traces/{tid(1)}?all=1", thumb="up")
    live = world.a.get(f"{A}/?all=1&score=feedback&score_min=1").text
    assert "s1" in live and 'name="score" value="feedback"' in live
    assert 'data-id="' + sid(1) not in world.a.get(f"{A}/?all=1&score=feedback&score_max=0").text
    assert world.a.get(f"{A}/?score_min=abc&score=x").status_code == 422
    html = world.a.get(f"{A}/traces/{tid(2)}?all=1").text
    assert "No scores yet" in html
