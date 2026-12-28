"""Phase 2 / 2: users, sessions, tags, metadata (store, migration, API, UI, tenant isolation)."""

import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from tenancy_helpers import Server, tid
from traceviewer import identity, tenancy
from traceviewer.models import Span, TraceFilter
from traceviewer.normalizer import resolve_sessions
from traceviewer.partition import SHARD_VERSION
from traceviewer.store import Store

NOW = int(time.time() * 1e9)


def sp(trace, n, parent=None, attrs=None, **kw):
    d = dict(name=f"s{n}", start_ns=NOW + trace * 1000 + n, end_ns=NOW + trace * 1000 + n + 10, service_name="svc",
             error=False, attributes=json.dumps(attrs or {}), tokens_in=1, tokens_out=2, cost=0.5)
    d.update(kw)
    return Span(trace_id=tid_b(trace), span_id=n.to_bytes(8, "big"), parent_span_id=parent.to_bytes(8, "big") if parent else None, **d)


def tid_b(n):
    return n.to_bytes(16, "big")


@pytest.fixture(autouse=True)
def fast_scrypt(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)


def test_identity_extraction_vendors():
    assert identity.user_of({"langfuse.user.id": "u1"}) == "u1"
    assert identity.user_of({"enduser.id": 7}) == "7"
    assert identity.user_of({"user.id": ""}) is None
    assert identity.tags_of({"langfuse.trace.tags": ["a", "b"], "tag.tags": ["c"]}) == ["a", "b", "c"]
    assert identity.tags_of({"tags": '["x","y"]'}) == ["x", "y"]
    assert identity.tags_of({"logfire.tags": "solo"}) == ["solo"]
    md = identity.metadata_of({"langfuse.trace.metadata.plan": "pro", "metadata.region": "eu", "langsmith.metadata.k": 1, "other": 2})
    assert md == {"plan": "pro", "region": "eu", "k": 1}
    assert identity.metadata_of({"metadata": '{"a": 1}'}) == {"a": 1}


def test_langfuse_session_id_is_a_session():
    s = sp(1, 1, attrs={"langfuse.session.id": "sess-9"})
    resolve_sessions([s])
    assert s.session_id == "sess-9"


def test_store_filters_by_user_tag_session(tmp_path):
    st = Store(tmp_path / "t.db")
    st.upsert_spans(1, [sp(1, 1, attrs={"user.id": "ann", "langfuse.trace.tags": ["beta", "vip"]}), sp(1, 2, 1),
                        sp(2, 1, attrs={"langfuse.user.id": "bob", "tags": ["beta"]}, session_id="s1"),
                        sp(3, 1)])
    ids = lambda **f: {t.trace_id for t in st.list_traces(1, TraceFilter(**f))}  # noqa: E731
    assert ids(user_id="ann") == {tid_b(1)} and ids(user_id="nobody") == set()
    assert ids(tag="beta") == {tid_b(1), tid_b(2)} and ids(tag="vip") == {tid_b(1)}
    assert ids(session_id="s1") == {tid_b(2)}
    assert st.get_trace_summary(1, tid_b(1)).user_id == "ann"
    # a later span of the same trace must not drop the user
    st.upsert_spans(1, [sp(1, 3, 1)])
    assert st.get_trace_summary(1, tid_b(1)).user_id == "ann" and ids(tag="vip") == {tid_b(1)}
    st.close()


def test_list_users_counts_cost_last_seen(tmp_path):
    st = Store(tmp_path / "t.db")
    st.upsert_spans(1, [sp(1, 1, attrs={"user.id": "ann"}), sp(2, 1, attrs={"user.id": "ann"}, error=True), sp(3, 1, attrs={"user.id": "bob"}),
                        sp(4, 1)])
    users = {u["user_id"]: u for u in st.list_users(1)}
    assert set(users) == {"ann", "bob"}
    assert users["ann"]["traces"] == 2 and users["ann"]["errors"] == 1 and users["ann"]["cost"] == 1.0
    assert users["ann"]["last_seen_ns"] == NOW + 2000 + 1 and users["bob"]["traces"] == 1
    assert st.list_users(1)[0]["user_id"] == "ann"  # most traces first
    st.close()


def test_retention_deletes_tags(tmp_path):
    st = Store(tmp_path / "t.db")
    old = NOW - 100 * 86_400 * 10**9
    st.upsert_spans(1, [sp(1, 1, attrs={"tags": ["t"]}, start_ns=old, end_ns=old + 5)])
    assert st.cleanup(retention_days=10, min_idle_s=0) == 1
    from traceviewer.partition import POOL
    for p in st.partitions():
        c = POOL.reader(p["path"])
        assert c is None or c.execute("SELECT COUNT(*) FROM trace_tag").fetchone()[0] == 0
    st.close()


def test_v1_shard_is_upgraded_and_backfilled(tmp_path):
    """A shard written before this feature (user_version 1, no user_id/trace_tag/score) is migrated on open."""
    st = Store(tmp_path / "t.db")
    st.upsert_spans(1, [sp(1, 1, attrs={"user.id": "ann", "tags": ["t1"]}), sp(1, 2, 1, name="execute_tool lookup", operation_name="execute_tool")])
    path = st.partitions(1)[0]["path"]
    st.close()
    con = sqlite3.connect(path)
    for stmt in ("DROP INDEX IF EXISTS idx_ts_user", "ALTER TABLE trace_summary DROP COLUMN user_id", "DROP TABLE trace_tag",
                 "DROP TABLE score", "DROP TABLE rollup_tool", "PRAGMA user_version = 1"):
        con.execute(stmt)
    con.commit()
    con.close()
    st = Store(tmp_path / "t.db")  # opening upgrades every shard
    assert sqlite3.connect(path).execute("PRAGMA user_version").fetchone()[0] == SHARD_VERSION
    assert st.get_trace_summary(1, tid_b(1)).user_id == "ann"
    assert {t.trace_id for t in st.list_traces(1, TraceFilter(tag="t1"))} == {tid_b(1)}
    assert st.tool_metrics(1, 0, 2**40)[0]["tool"] == "lookup"
    st.close()


# -- HTTP ------------------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    s = Server(tmp_path)
    s.user("alice@a.test", "acme")
    s.user("bob@b.test", "bravo")
    s.pa, s.pb = s.project("acme", "alpha"), s.project("bravo", "beta")
    s.store.upsert_spans(s.pa, [sp(1, 1, attrs={"user.id": "ann", "tags": ["vip"]}, session_id="sess")])
    s.store.upsert_spans(s.pb, [sp(2, 1, attrs={"user.id": "zed", "tags": ["vip"]}, session_id="sess")])
    s.a = s.login("alice@a.test")
    yield s
    s.app.state.ingest.stop()


def test_api_users_and_filters(world):
    base = "/o/acme/p/alpha"
    assert [u["user_id"] for u in world.a.get(f"{base}/api/users").json()] == ["ann"]
    items = world.a.get(f"{base}/api/traces?user=ann&tag=vip&session=sess").json()["items"]
    assert [i["trace_id"] for i in items] == [tid(1)] and items[0]["user_id"] == "ann"
    assert world.a.get(f"{base}/api/traces?user=zed").json()["items"] == []


def test_users_page_and_filtered_live_page(world):
    r = world.a.get("/o/acme/p/alpha/users", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/o/acme/p/alpha/"  # no Users page in Logfire: Live's user filter
    live = world.a.get("/o/acme/p/alpha/?all=1&user=ann").text
    assert 's1' in live and 'name="user" value="ann"' in live
    assert "s1" not in world.a.get("/o/acme/p/alpha/?all=1&user=zed").text


def test_users_isolation_and_empty_state(world):
    # alice cannot read bravo's project at all, and its users never leak into hers
    assert world.a.get("/o/bravo/p/beta/users").status_code == 404
    assert world.a.get("/o/bravo/p/beta/api/users").status_code == 404
    assert "zed" not in world.a.get("/o/acme/p/alpha/api/users").text
    empty = world.project("acme", "empty")
    assert empty
    assert world.a.get("/o/acme/p/empty/api/users").json() == []


def test_trace_page_shows_user_tags_metadata(tmp_path):
    s = Server(tmp_path, auth=False)
    s.store.upsert_spans(1, [sp(1, 1, attrs={"user.id": "ann", "tags": ["vip"], "langfuse.trace.metadata.plan": "pro"}, session_id="sess")])
    html = s.client().get(f"/o/local/p/default/traces/{tid(1)}?all=1", follow_redirects=True).text
    assert "ann" in html and "vip" in html and "plan" in html and "pro" in html
    s.app.state.ingest.stop()
