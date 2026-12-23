"""Read API tests at the HTTP/JSON seam against a temp store (ticket #19)."""

import pytest
from fastapi.testclient import TestClient

from traceviewer.app import create_app
from traceviewer.config import Config
from traceviewer.models import Span
from traceviewer.store import Store


def tid(n):
    return n.to_bytes(16, "big")


def sid(n):
    return n.to_bytes(8, "big")


def span(t, s, parent=None, **kw):
    d = dict(name=f"span{s}", start_ns=t * 1000 + s, end_ns=t * 1000 + s + 10,
             service_name="svc-a", error=False)
    d.update(kw)
    return Span(trace_id=tid(t), span_id=sid(s), parent_span_id=sid(parent) if parent else None, **d)


@pytest.fixture
def client(tmp_path):
    store = Store(tmp_path / "t.db")
    store.upsert_spans(1, [
        span(1, 1, name="root1", session_id="S1"),
        span(1, 2, parent=1, name="llm call", content='{"msg":"hi"}'),
        span(1, 3, parent=1, name="tool", error=True),
        span(1, 4, parent=2, name="nested"),
        span(2, 5, name="root2", session_id="S1", service_name="svc-b"),
        span(3, 6, name="root3"),
    ])
    yield TestClient(create_app(Config(db_path=str(tmp_path / "t.db")), store=store))
    store.close()


def test_list_traces_paginates_newest_first(client):
    body = client.get("/api/traces", params={"limit": 2, "count": 1}).json()
    assert body["total"] == 3 and body["limit"] == 2 and body["offset"] == 0
    assert [i["trace_id"] for i in body["items"]] == [tid(3).hex(), tid(2).hex()]
    page2 = client.get("/api/traces", params={"limit": 2, "offset": 2}).json()
    assert [i["trace_id"] for i in page2["items"]] == [tid(1).hex()]
    assert page2["items"][0]["root_name"] == "root1"
    assert "content" not in page2["items"][0]


def test_list_traces_filters(client):
    ids = lambda **p: [i["trace_id"] for i in client.get("/api/traces", params=p).json()["items"]]
    assert ids(service="svc-b") == [tid(2).hex()]
    assert ids(error_only="true") == [tid(1).hex()]
    assert ids(q="llm") == [tid(1).hex()]
    assert ids(start_ns=2000, end_ns=2999) == [tid(2).hex()]


def test_get_trace_nested_tree(client):
    body = client.get(f"/api/traces/{tid(1).hex()}").json()
    assert body["summary"]["span_count"] == 4
    root = body["roots"][0]
    assert root["name"] == "root1" and root["duration_ns"] == 10
    assert [c["name"] for c in root["children"]] == ["llm call", "tool"]
    assert root["children"][0]["children"][0]["name"] == "nested"
    assert root["children"][1]["error"] is True
    assert "content" not in root["children"][0]


def test_get_trace_unknown_404_and_bad_id_422(client):
    assert client.get(f"/api/traces/{tid(99).hex()}").status_code == 404
    assert client.get("/api/traces/nothex").status_code == 422


def test_sessions_group_traces(client):
    sessions = client.get("/api/sessions").json()
    assert [(s["session_id"], s["trace_count"]) for s in sessions] == [("S1", 2)]
    detail = client.get("/api/sessions/S1").json()
    assert [t["trace_id"] for t in detail["traces"]] == [tid(1).hex(), tid(2).hex()]
    assert client.get("/api/sessions/nope").status_code == 404


def test_span_content_on_demand(client):
    url = f"/api/traces/{tid(1).hex()}/spans/{sid(2).hex()}/content"
    assert client.get(url).json() == {"span_id": sid(2).hex(), "content": '{"msg":"hi"}'}
    assert client.get(f"/api/traces/{tid(1).hex()}/spans/{sid(3).hex()}/content").status_code == 404


def test_retention_local_mode(client):
    # local mode: the caller is the owner, no token or CSRF needed
    assert client.get("/api/retention").json() == {"days": None, "error_days": None, "max_bytes": None}
    r = client.post("/api/retention", json={"days": 7, "max_bytes": 1024})
    assert r.status_code == 200 and r.json() == {"days": 7, "error_days": None, "max_bytes": 1024}
    assert client.get("/api/retention").json() == {"days": 7, "error_days": None, "max_bytes": 1024}
