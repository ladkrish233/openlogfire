"""Prompt management: immutable numbered versions, labels, {{variables}}, API, UI, client helper, tenant isolation."""

import http.server
import json
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from tenancy_helpers import Server, csrf_of
from traceviewer import prompts, tenancy
from traceviewer.store import Store


@pytest.fixture(autouse=True)
def fast_scrypt(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "t.db") as st:
        yield st


def test_versions_are_numbered_immutable_and_latest_is_implicit(store):
    v1 = prompts.create_version(store, 1, "greet", "text", "Hi {{ name }}, welcome to {{place}}", "first", "me")
    v2 = prompts.create_version(store, 1, "greet", "text", "Hello {{name}}", labels=["production"])
    assert (v1["version"], v2["version"]) == (1, 2)
    assert v1["variables"] == ["name", "place"]
    assert prompts.get(store, 1, "greet")["version"] == 2  # latest
    assert prompts.get(store, 1, "greet", label="production")["version"] == 2
    assert prompts.get(store, 1, "greet", version=1)["template"].startswith("Hi")
    assert prompts.get(store, 1, "greet", label="nope") is None and prompts.get(store, 1, "nope") is None


def test_moving_a_label_leaves_versions_untouched(store):
    prompts.create_version(store, 1, "p", "text", "a", labels=["production"])
    prompts.create_version(store, 1, "p", "text", "b")
    assert prompts.get(store, 1, "p", label="production")["template"] == "a"
    prompts.set_label(store, 1, "p", "production", 2)
    assert prompts.get(store, 1, "p", label="production")["template"] == "b"
    assert prompts.get(store, 1, "p", version=1)["labels"] == []
    assert prompts.delete_label(store, 1, "p", "production") and prompts.get(store, 1, "p", label="production") is None
    with pytest.raises(prompts.PromptError):
        prompts.set_label(store, 1, "p", "production", 9)  # no such version
    with pytest.raises(prompts.PromptError):
        prompts.set_label(store, 1, "p", "latest", 1)  # reserved


def test_chat_templates_and_validation(store):
    chat = [{"role": "system", "content": "You are {{persona}}"}, {"role": "user", "content": "{{q}}"}]
    v = prompts.create_version(store, 1, "c", "chat", chat)
    assert v["template"] == chat and v["variables"] == ["persona", "q"]
    for bad in [("c", "chat", "str"), ("c", "chat", [{"role": "boss", "content": "x"}]), ("c", "text", ["x"]), ("c", "text", ""),
                ("bad name", "text", "x"), ("c", "xml", "x"), ("a/b", "text", "x")]:
        with pytest.raises(prompts.PromptError):
            prompts.create_version(store, 1, *bad)


def test_diff_text_and_chat(store):
    prompts.create_version(store, 1, "d", "text", "line one\nline two")
    prompts.create_version(store, 1, "d", "text", "line one\nline 2")
    d = prompts.diff(store, 1, "d", 1, 2)
    assert "-line two" in d and "+line 2" in d
    assert prompts.diff(store, 1, "d", 1, 9) is None


def test_render():
    assert prompts.render("Hi {{ a }} {{b}}", {"a": 1, "b": "x", "extra": 0}) == "Hi 1 x"
    with pytest.raises(KeyError):
        prompts.render("Hi {{a}}", {})
    assert prompts.render("{{ a }}", {"a": "{{b}}"}) == "{{b}}"  # values are not re-expanded


def test_projects_do_not_share_prompts(store):
    prompts.create_version(store, 1, "x", "text", "mine")
    assert prompts.get(store, 2, "x") is None
    prompts.create_version(store, 2, "x", "text", "theirs")
    assert prompts.get(store, 1, "x")["template"] == "mine"
    assert prompts.delete(store, 2, "x") and prompts.get(store, 1, "x") is not None


# -- API ------------------------------------------------------------------------------------------------

@pytest.fixture
def srv(tmp_path):
    s = Server(tmp_path)
    s.user("a@x.io", "acme")
    s.user("b@x.io", "beta")
    s.user("v@x.io", "acme", "viewer")
    s.project("acme", "app")
    s.project("beta", "app")
    return s


def J(c, method, url, body=None, **kw):
    return c.request(method, url, content=json.dumps(body) if body is not None else None, headers={"content-type": "application/json", **kw.pop("headers", {})}, **kw)


def test_api_create_get_label_and_read_token(srv):
    c = srv.login("a@x.io")
    base = "/o/acme/p/app/api/prompts"
    r = J(c, "POST", base, {"name": "greet", "type": "text", "template": "Hi {{n}}", "labels": ["production"]})
    assert r.status_code == 201 and r.json()["version"] == 1
    J(c, "POST", base, {"name": "greet", "type": "text", "template": "Yo {{n}}"})
    assert c.get(base + "/greet?label=production").json()["template"] == "Hi {{n}}"
    assert c.get(base + "/greet").json()["version"] == 2
    assert c.get(base + "/greet?version=1").json()["version"] == 1
    assert c.get(base + "/greet?version=x").status_code == 422
    assert c.get(base + "/greet?label=zzz").status_code == 404
    assert J(c, "PUT", base + "/greet/labels/production", {"version": 2}).status_code == 200
    assert c.get(base + "/greet/versions").json()[0]["labels"] == ["production"]
    assert "+Yo" in c.get(base + "/greet/diff?a=1&b=2").json()["diff"]
    assert [p["name"] for p in c.get(base).json()] == ["greet"]
    # the project's read token reads (also on the bare path) but cannot write
    pid = srv.acc.project(srv.acc.org_by_slug("acme")["id"], "app")["id"]
    _, rt = srv.acc.create_token(pid, "read")
    rc = srv.client()
    assert rc.get("/api/prompts/greet?label=production", headers={"authorization": f"Bearer {rt}"}).json()["version"] == 2
    body = {"name": "z", "type": "text", "template": "x"}
    assert J(rc, "POST", base, body, headers={"authorization": f"Bearer {rt}"}).status_code == 403
    assert J(rc, "POST", base, body).status_code == 401


def test_api_roles_and_cross_tenant_idor(srv):
    a, b, v = srv.login("a@x.io"), srv.login("b@x.io"), srv.login("v@x.io")
    base = "/o/acme/p/app/api/prompts"
    J(a, "POST", base, {"name": "secret", "type": "text", "template": "t"})
    assert J(v, "POST", base, {"name": "n", "type": "text", "template": "t"}).status_code == 403  # viewer can't write
    assert v.get(base + "/secret").status_code == 200
    assert J(v, "DELETE", base + "/secret").status_code == 403
    for method, url, body in [("GET", base + "/secret", None), ("GET", base, None), ("POST", base, {"name": "n", "type": "text", "template": "t"}),
                              ("PUT", base + "/secret/labels/x", {"version": 1}), ("DELETE", base + "/secret", None)]:
        assert J(b, method, url, body).status_code == 404, (method, url)  # not a member of acme -> 404
    J(b, "POST", "/o/beta/p/app/api/prompts", {"name": "secret", "type": "text", "template": "theirs"})
    assert a.get(base + "/secret").json()["template"] == "t"  # same name, different project: different object
    assert b.get("/o/beta/p/app/api/prompts/secret").json()["template"] == "theirs"
    assert J(a, "DELETE", base + "/secret").status_code == 204
    assert b.get("/o/beta/p/app/api/prompts/secret").status_code == 200


# -- UI -------------------------------------------------------------------------------------------------

def test_ui_create_view_diff_and_move_label(srv):
    c = srv.login("a@x.io")
    base = "/o/acme/p/app"
    page = c.get(base + "/prompts")
    assert page.status_code == 200
    r = c.post(base + "/prompts", data={"csrf": csrf_of(page.text), "name": "greet", "kind": "text", "template": "Hi {{n}}", "labels": "production"})
    assert r.status_code == 303 and r.headers["location"] == base + "/prompts/greet"
    page = c.get(base + "/prompts/greet")
    assert "Hi {{n}}" in page.text
    tok = csrf_of(page.text)
    assert c.post(base + "/prompts/greet", data={"csrf": tok, "kind": "text", "template": "Hello {{n}}", "message": "m"}).status_code == 303
    assert c.post(base + "/prompts/greet/labels", data={"csrf": tok, "label": "production", "version": "2"}).status_code == 303
    assert c.post(base + "/prompts/greet/labels", data={"csrf": "bad", "label": "production", "version": "1"}).status_code == 403
    assert c.get(base + "/api/prompts/greet?label=production").json()["version"] == 2
    d = c.get(base + "/prompts/greet?a=1&b=2")
    assert "+Hello" in d.text
    assert c.get(base + "/prompts/nope").status_code == 404
    b = srv.login("b@x.io")
    assert b.get(base + "/prompts/greet").status_code == 404
    assert b.post(base + "/prompts/greet", data={"csrf": tok, "kind": "text", "template": "x"}).status_code in (403, 404)


def test_list_page_shows_description_versions_updated_and_labels(srv):
    c = srv.login("a@x.io")
    base = "/o/acme/p/app"
    empty = c.get(base + "/prompts").text
    assert "No prompts yet" in empty and "Prompts will appear here once they are created" in empty and "New prompt" in empty
    tok = csrf_of(empty)
    c.post(base + "/prompts", data={"csrf": tok, "name": "greet", "kind": "text", "template": "Hi {{n}}", "labels": "production"})
    c.post(base + "/prompts/greet", data={"csrf": tok, "kind": "text", "template": "Hello {{n}}", "message": "friendlier <tone>"})
    page = c.get(base + "/prompts").text
    for head in ("<th>Name</th>", "<th>Description</th>", 'Versions</th>', "Updated", "Actions"):
        assert head in page
    assert "friendlier &lt;tone&gt;" in page and "<tone>" not in page  # the latest version's message is the description, escaped
    assert "production &rarr; v1" in page and "data-filter=" in page
    row = c.get(base + "/api/prompts").json()[0]
    assert row["versions"] == 2 and row["description"] == "friendlier <tone>" and row["updated_at"] >= row["created_at"]


# -- client helper --------------------------------------------------------------------------------------

class _Viewer(http.server.BaseHTTPRequestHandler):
    hits: list = []
    fail = False

    def do_GET(self):
        type(self).hits.append((self.path, self.headers.get("authorization")))
        if type(self).fail:
            self.send_response(500)
            self.end_headers()
            return
        body = json.dumps({"name": "greet", "version": 3, "type": "text", "template": "Hi {{n}}", "labels": ["production"]}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def viewer():
    _Viewer.hits, _Viewer.fail = [], False
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Viewer)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_address[1]}"
    s.shutdown()


def test_client_get_prompt_compiles_caches_and_tags_the_span(viewer):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    import openlogfire
    from openlogfire import _prompts

    _prompts._cache.clear()
    p = openlogfire.get_prompt("greet", label="production", ui_url=viewer, token="olf_r_abc")
    assert (p.name, p.version) == ("greet", 3) and p.compile(n="Ann") == "Hi Ann"
    assert _Viewer.hits[0] == ("/api/prompts/greet?label=production", "Bearer olf_r_abc")
    openlogfire.get_prompt("greet", label="production", ui_url=viewer, token="olf_r_abc")
    assert len(_Viewer.hits) == 1  # cached
    exp = InMemorySpanExporter()
    tp = TracerProvider()
    tp.add_span_processor(SimpleSpanProcessor(exp))
    with tp.get_tracer("t").start_as_current_span("llm"):
        p.compile(n="Bo")
    attrs = exp.get_finished_spans()[0].attributes
    assert attrs["openlogfire.prompt.name"] == "greet" and attrs["openlogfire.prompt.version"] == 3
    # once the ttl is over a failing viewer still serves the stale copy; with nothing cached it raises
    _Viewer.fail = True
    for entry in _prompts._cache.values():
        entry[0] = 0
    assert openlogfire.get_prompt("greet", label="production", ui_url=viewer, token="olf_r_abc").version == 3
    with pytest.raises(openlogfire.PromptError):
        openlogfire.get_prompt("other", ui_url=viewer, token="t")
    with pytest.raises(KeyError):
        p.compile()


def test_client_chat_compile():
    from openlogfire._prompts import Prompt

    p = Prompt("c", 1, "chat", [{"role": "user", "content": "{{q}}"}], [])
    assert p.compile(q="hi") == [{"role": "user", "content": "hi"}]
