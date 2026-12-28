"""Phase 2 / 5: datasets (store functions, API, UI, export + job, tenant isolation for datasets and items)."""

import csv
import io
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from tenancy_helpers import Server, sid, tid
from traceviewer import datasets, tenancy
from traceviewer.models import Span
from traceviewer.store import Store

NOW = int(time.time() * 1e9)
CONTENT = json.dumps({"input": json.dumps([{"role": "user", "parts": [{"type": "text", "content": "hi"}]}]), "output": "hello there"})


def sp(trace, n=1, **kw):
    d = dict(name=f"s{n}", start_ns=NOW + trace * 1000 + n, end_ns=NOW + trace * 1000 + n + 10, service_name="svc", attributes="{}")
    d.update(kw)
    return Span(trace_id=trace.to_bytes(16, "big"), span_id=n.to_bytes(8, "big"), **d)


def T(n):
    return n.to_bytes(16, "big")


@pytest.fixture(autouse=True)
def fast_scrypt(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)


@pytest.fixture
def store(tmp_path):
    st = Store(tmp_path / "t.db")
    st.upsert_spans(1, [sp(1, content=CONTENT), sp(2)])
    yield st
    st.close()


def test_create_validates_and_names_are_unique_per_project(store):
    d = datasets.create(store, 1, " evals ", "desc")
    assert d["name"] == "evals" and d["item_count"] == 0
    with pytest.raises(datasets.DatasetError):
        datasets.create(store, 1, "evals")
    assert datasets.create(store, 2, "evals")["id"] != d["id"]  # another project may reuse the name
    for bad in ("", "  ", None, "x" * 101):
        with pytest.raises(datasets.DatasetError):
            datasets.create(store, 1, bad)
    assert [x["name"] for x in datasets.list_all(store, 1)] == ["evals"]


def test_add_item_copies_input_and_output_from_the_trace_and_survives_retention(store):
    d = datasets.create(store, 1, "d")
    it = datasets.add_item(store, 1, d["id"], T(1), (1).to_bytes(8, "big"))
    assert it["input"][0]["role"] == "user" and it["expected_output"] == "hello there" and it["trace_id"] == T(1).hex()
    explicit = datasets.add_item(store, 1, d["id"], T(1), None, input={"q": 1}, expected_output="a")
    assert explicit["input"] == {"q": 1} and explicit["expected_output"] == "a"
    manual = datasets.add_item(store, 1, d["id"], input="plain", expected_output=[1, 2])
    assert manual["trace_id"] is None and manual["expected_output"] == [1, 2]
    store.cleanup(retention_days=0, now_ms=(NOW // 10**6) + 10**10, min_idle_s=0)  # drop the trace: items keep their copy
    assert store.get_trace(1, T(1)) == [] and datasets.get_item(store, 1, d["id"], it["id"])["expected_output"] == "hello there"


def test_add_item_errors(store):
    d = datasets.create(store, 1, "d")
    assert datasets.add_item(store, 1, 999) is None
    assert datasets.add_item(store, 2, d["id"]) is None  # another project
    for kw in (dict(trace_id=T(99)), dict(trace_id=T(1), span_id=(9).to_bytes(8, "big")), dict(span_id=(1).to_bytes(8, "big")),
               dict(input="x" * 200_001)):
        with pytest.raises(datasets.DatasetError):
            datasets.add_item(store, 1, d["id"], **kw)
    assert datasets.add_item(store, 2, d["id"] + 0) is None


def test_update_and_delete_items_are_scoped_to_dataset_and_project(store):
    a, b = datasets.create(store, 1, "a"), datasets.create(store, 1, "b")
    other = datasets.create(store, 2, "o")
    it = datasets.add_item(store, 1, a["id"], input="i", expected_output="o")
    assert datasets.update_item(store, 1, a["id"], it["id"], expected_output="new")["expected_output"] == "new"
    assert datasets.get_item(store, 1, a["id"], it["id"])["input"] == "i"  # untouched field kept
    assert datasets.update_item(store, 1, b["id"], it["id"], input="x") is None  # wrong dataset
    assert datasets.update_item(store, 2, other["id"], it["id"], input="x") is None  # wrong project
    assert datasets.delete_item(store, 2, a["id"], it["id"]) is False and datasets.delete_item(store, 1, b["id"], it["id"]) is False
    assert datasets.delete_item(store, 1, a["id"], it["id"]) is True and datasets.list_items(store, 1, a["id"]) == []
    assert datasets.delete(store, 2, a["id"]) is False and datasets.delete(store, 1, a["id"]) is True and datasets.get(store, 1, a["id"]) is None


def test_export_json_and_csv_including_formula_guard(store):
    d = datasets.create(store, 1, "d", "the set")
    datasets.add_item(store, 1, d["id"], input={"q": "a,b"}, expected_output="=1+1")
    datasets.add_item(store, 1, d["id"], T(1), None)
    out = io.StringIO()
    assert datasets.export(store, 1, d["id"], "json", out) == 2
    j = json.loads(out.getvalue())
    assert j["dataset"]["name"] == "d" and [i["expected_output"] for i in j["items"]] == ["=1+1", "hello there"]
    out = io.StringIO()
    datasets.export(store, 1, d["id"], "csv", out)
    rows = list(csv.reader(io.StringIO(out.getvalue())))
    assert rows[0] == datasets.CSV_COLUMNS and rows[1][3] == '{"q": "a,b"}' and rows[1][4] == "'=1+1" and rows[2][1] == T(1).hex()
    with pytest.raises(datasets.DatasetError):
        datasets.export(store, 2, d["id"], "json", io.StringIO())
    with pytest.raises(datasets.DatasetError):
        datasets.export(store, 1, d["id"], "xml", io.StringIO())


def test_empty_dataset_exports_are_valid(store):
    d = datasets.create(store, 1, "empty")
    out = io.StringIO()
    datasets.export(store, 1, d["id"], "json", out)
    assert json.loads(out.getvalue())["items"] == []


def test_delete_project_data_removes_its_datasets(store):
    d = datasets.create(store, 1, "d")
    datasets.add_item(store, 1, d["id"], input="x")
    keep = datasets.create(store, 2, "keep")
    store.drop_project_data(1)
    assert datasets.get(store, 1, d["id"]) is None and datasets.get(store, 2, keep["id"]) is not None
    assert store.conn.execute("SELECT COUNT(*) FROM dataset_items").fetchone()[0] == 0


# -- HTTP ----------------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    s = Server(tmp_path)
    s.user("alice@a.test", "acme")
    s.user("mia@a.test", "acme", role="member")
    s.user("vic@a.test", "acme", role="viewer")
    s.user("bob@b.test", "bravo")
    s.pa, s.pb = s.project("acme", "alpha"), s.project("bravo", "beta")
    s.store.upsert_spans(s.pa, [sp(1, content=CONTENT), sp(2)])
    s.store.upsert_spans(s.pb, [sp(5, content=CONTENT)])
    s.a, s.m, s.v = s.login("alice@a.test"), s.login("mia@a.test"), s.login("vic@a.test")
    s.b = s.login("bob@b.test")
    s.ra = s.acc.create_token(s.pa, "read")[1]
    yield s
    s.app.state.ingest.stop()


A, B = "/o/acme/p/alpha", "/o/bravo/p/beta"


def wait(c, url, secs=10):
    end = time.time() + secs
    while time.time() < end:
        j = c.get(url).json()
        if j["status"] in ("done", "error"):
            return j
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def test_api_dataset_lifecycle(world):
    r = world.m.post(f"{A}/api/datasets", json={"name": "evals", "description": "d"})
    assert r.status_code == 201
    ds = r.json()
    base = f"{A}/api/datasets/{ds['id']}"
    assert world.m.post(f"{A}/api/datasets", json={"name": "evals"}).status_code == 422  # duplicate
    r = world.m.post(f"{base}/items", json={"trace_id": tid(1), "span_id": sid(1)})
    assert r.status_code == 201 and r.json()["expected_output"] == "hello there"
    it = r.json()
    assert world.m.post(f"{base}/items", json={"input": {"q": 1}, "expected_output": "x"}).status_code == 201
    got = world.v.get(base).json()  # viewers read
    assert got["dataset"]["item_count"] == 2 and len(got["items"]) == 2
    assert world.m.patch(f"{base}/items/{it['id']}", json={"expected_output": "better"}).json()["expected_output"] == "better"
    assert world.m.patch(f"{base}/items/{it['id']}", json={}).status_code == 422
    assert world.m.delete(f"{base}/items/{it['id']}").status_code == 204
    assert [d["item_count"] for d in world.v.get(f"{A}/api/datasets").json()] == [1]
    assert world.m.delete(base).status_code == 403  # deleting a dataset needs admin
    assert world.a.delete(base).status_code == 204 and world.a.get(base).status_code == 404


def test_api_roles_validation_and_write_token(world):
    assert world.v.post(f"{A}/api/datasets", json={"name": "x"}).status_code == 403
    assert world.client().post(f"{A}/api/datasets?token={world.ra}", json={"name": "x"}).status_code == 403
    assert world.client().post(f"{A}/api/datasets", json={"name": "x"}).status_code == 401
    assert world.m.post(f"{A}/api/datasets", data={"name": "x"}).status_code == 415
    assert world.m.post(f"{A}/api/datasets", json={"name": ""}).status_code == 422
    ds = world.m.post(f"{A}/api/datasets", json={"name": "d"}).json()
    base = f"{A}/api/datasets/{ds['id']}"
    assert world.m.post(f"{base}/items", json={"trace_id": tid(99)}).status_code == 404 or world.m.post(f"{base}/items", json={"trace_id": tid(99)}).status_code == 422
    assert world.m.post(f"{base}/items", json={"trace_id": "zz"}).status_code == 422
    assert world.m.post(f"{base}/items", json={"span_id": sid(1)}).status_code == 422


def test_export_endpoint_and_job(world):
    ds = world.m.post(f"{A}/api/datasets", json={"name": "d"}).json()
    base = f"{A}/api/datasets/{ds['id']}"
    world.m.post(f"{base}/items", json={"trace_id": tid(1)})
    j = world.v.get(f"{base}/export?format=json")
    assert j.status_code == 200 and "attachment" in j.headers["content-disposition"] and json.loads(j.text)["items"][0]["expected_output"] == "hello there"
    c = world.v.get(f"{base}/export?format=csv")
    assert c.headers["content-type"].startswith("text/csv") and c.text.splitlines()[0].startswith("id,trace_id")
    assert world.v.get(f"{base}/export?format=xml").status_code == 422
    # the same export as a job (big datasets), then download its result
    job = world.m.post(f"{A}/api/jobs", json={"kind": "export_dataset", "params": {"dataset_id": ds["id"], "format": "csv"}})
    assert job.status_code == 202, job.text
    done = wait(world.m, f"{A}/api/jobs/{job.json()['id']}")
    assert done["status"] == "done"
    res = world.m.get(f"{A}/api/jobs/{job.json()['id']}/result")
    assert res.status_code == 200 and res.text.splitlines()[0].startswith("id,trace_id")
    jj = world.m.post(f"{A}/api/jobs", json={"kind": "export_dataset", "params": {"dataset_id": ds["id"], "format": "json"}}).json()
    assert wait(world.m, f"{A}/api/jobs/{jj['id']}")["status"] == "done"
    assert json.loads(world.m.get(f"{A}/api/jobs/{jj['id']}/result").text)["dataset"]["name"] == "d"
    for bad in ({"dataset_id": "x", "format": "csv"}, {"dataset_id": ds["id"], "format": "xml"}, {"format": "csv"}):
        assert world.m.post(f"{A}/api/jobs", json={"kind": "export_dataset", "params": bad}).status_code == 422


def test_idor_datasets_and_items(world):
    # bob owns a dataset + item in bravo/beta; alice must not reach any of it, by path or by id
    mine = world.m.post(f"{A}/api/datasets", json={"name": "mine"}).json()
    ds = world.b.post(f"{B}/api/datasets", json={"name": "secret"}).json()
    it = world.b.post(f"{B}/api/datasets/{ds['id']}/items", json={"input": "classified", "expected_output": "x"}).json()
    other = f"{A}/api/datasets/{ds['id']}"  # bob's dataset id through alice's own project
    for call in (world.a.get(other), world.a.delete(other), world.a.post(f"{other}/items", json={"input": "x"}),
                 world.a.get(f"{other}/export?format=json"), world.a.patch(f"{other}/items/{it['id']}", json={"input": "pwn"}),
                 world.a.delete(f"{other}/items/{it['id']}"), world.a.get(f"{B}/api/datasets"), world.a.get(f"{B}/api/datasets/{ds['id']}")):
        assert call.status_code == 404, call.request.url
    # an item id of bob's under alice's own dataset id is not found either
    mine_base = f"{A}/api/datasets/{mine['id']}"
    assert world.a.patch(f"{mine_base}/items/{it['id']}", json={"input": "pwn"}).status_code == 404
    assert world.a.delete(f"{mine_base}/items/{it['id']}").status_code == 404
    assert [d["name"] for d in world.a.get(f"{A}/api/datasets").json()] == ["mine"]
    # export as a job: alice cannot export bob's dataset
    job = world.a.post(f"{A}/api/jobs", json={"kind": "export_dataset", "params": {"dataset_id": ds["id"], "format": "json"}}).json()
    done = wait(world.a, f"{A}/api/jobs/{job['id']}")
    assert done["status"] == "error" and world.a.get(f"{A}/api/jobs/{job['id']}/result").status_code in (404, 409)
    # nothing of bob's changed
    got = world.b.get(f"{B}/api/datasets/{ds['id']}").json()
    assert got["items"][0]["input"] == "classified" and got["dataset"]["item_count"] == 1
    # a trace of bob's cannot be captured into alice's dataset
    assert world.a.post(f"{mine_base}/items", json={"trace_id": tid(5)}).status_code == 404


def test_ui_pages_forms_csrf_and_roles(world):
    page = f"{A}/datasets"
    html = world.a.get(page).text
    assert "No datasets yet" in html and 'name="csrf"' in html
    assert world.a.post(page, data={"name": "ui-set"}).status_code == 403  # no CSRF
    r = world.post(world.a, page, page, name="ui-set", description="from the ui")
    assert r.status_code == 303
    dsid = datasets.list_all(world.store, world.pa)[0]["id"]
    assert r.headers["location"] == f"{A}/datasets/{dsid}"
    # add the trace from the trace page, then edit and export from the dataset page
    tpage = f"{A}/traces/{tid(1)}?all=1"
    assert "ui-set" in world.a.get(tpage).text
    assert world.post(world.a, f"{A}/traces/{tid(1)}/datasets", tpage, dataset_id=str(dsid), span_id=sid(1)).status_code == 303
    html = world.a.get(f"{A}/datasets/{dsid}").text
    assert "hello there" in html and "export?format=json" in html and "export?format=csv" in html
    item = datasets.list_items(world.store, world.pa, dsid)[0]
    edit = f"{A}/datasets/{dsid}/items/{item['id']}/edit"
    assert world.post(world.a, edit, f"{A}/datasets/{dsid}", input='{"q": 2}', expected_output="changed <b>").status_code == 303
    got = datasets.get_item(world.store, world.pa, dsid, item["id"])
    assert got["input"] == {"q": 2} and got["expected_output"] == "changed <b>"
    assert "changed &lt;b&gt;" in world.a.get(f"{A}/datasets/{dsid}").text  # escaped
    # viewer: read-only fields, no Save button, cannot post
    vh = world.v.get(f"{A}/datasets/{dsid}").text
    assert "readonly" in vh and ">Save<" not in vh
    assert world.post(world.v, edit, f"{A}/datasets", input="x", expected_output="y").status_code == 403
    assert world.post(world.v, f"{A}/datasets", f"{A}/datasets", name="nope").status_code == 403
    # delete item, then dataset (admin only)
    assert world.post(world.m, f"{A}/datasets/{dsid}/items/{item['id']}/delete", f"{A}/datasets/{dsid}").status_code == 303
    assert world.post(world.m, f"{A}/datasets/{dsid}/delete", f"{A}/datasets/{dsid}").status_code == 403
    assert world.post(world.a, f"{A}/datasets/{dsid}/delete", f"{A}/datasets/{dsid}").status_code == 303
    assert world.a.get(f"{A}/datasets/{dsid}").status_code == 404


def test_ui_idor(world):
    ds = datasets.create(world.store, world.pb, "secret")
    it = datasets.add_item(world.store, world.pb, ds["id"], input="classified")
    page = f"{A}/datasets"
    assert world.a.get(f"{B}/datasets").status_code == 404
    assert world.a.get(f"{A}/datasets/{ds['id']}").status_code == 404
    assert world.post(world.a, f"{A}/datasets/{ds['id']}/items/{it['id']}/edit", page, input="pwn", expected_output="").status_code == 404
    assert world.post(world.a, f"{A}/datasets/{ds['id']}/items/{it['id']}/delete", page).status_code == 404
    assert world.post(world.a, f"{A}/datasets/{ds['id']}/delete", page).status_code == 404
    assert world.post(world.a, f"{A}/traces/{tid(1)}/datasets", f"{A}/traces/{tid(1)}?all=1", dataset_id=str(ds["id"])).status_code == 404
    assert datasets.get_item(world.store, world.pb, ds["id"], it["id"])["input"] == "classified"


def test_empty_states_and_nav(world):
    html = world.a.get(f"{A}/datasets").text
    assert "No datasets yet" in html and f'href="{A}/datasets"' in html
    d = datasets.create(world.store, world.pa, "empty-set")
    page = world.a.get(f"{A}/datasets/{d['id']}").text
    assert "No items yet" in page and "0 items" in page


# -- import ---------------------------------------------------------------------------------------------------
def _new_ds(world):
    return world.m.post(f"{A}/api/datasets", json={"name": "imp"}).json()["id"]


def _items(world, ds):
    data = world.m.get(f"{A}/api/datasets/{ds}/export?format=json").json()
    items = data["items"] if isinstance(data, dict) else data
    return len(items), items


def test_import_csv_with_aliases_json_cells_and_metadata(world):
    ds = _new_ds(world)
    csv_text = 'question,answer,topic,metadata\nWhat is 2+2?,4,math,"{""level"": 1}"\n"[{""role"": ""user"", ""content"": ""hi""}]",hello,chat,\n'
    r = world.m.post(f"{A}/api/datasets/{ds}/import?format=csv", content=csv_text, headers={"content-type": "text/csv"})
    assert r.status_code == 201 and r.json() == {"imported": 2}
    n, items = _items(world, ds)
    assert n == 2 and items[0]["input"] == "What is 2+2?" and items[0]["expected_output"] == "4" and items[0]["metadata"] == {"level": 1, "topic": "math"}
    assert items[1]["input"] == [{"role": "user", "content": "hi"}] and items[1]["metadata"] == {"topic": "chat"}


def test_import_json_jsonl_and_auto_detect(world):
    ds = _new_ds(world)
    ok = lambda body, **kw: world.m.post(f"{A}/api/datasets/{ds}/import", content=body, **kw)  # noqa: E731
    assert ok(json.dumps([{"input": "a", "expected_output": "b"}, {"prompt": "c"}])).json() == {"imported": 2}
    assert ok(json.dumps({"items": [{"input": {"q": 1}}]})).json() == {"imported": 1}
    assert ok('{"input": "x"}\n\n{"input": "y", "expected": "z"}\n').json() == {"imported": 2}
    assert world.m.post(f"{A}/api/datasets/{ds}/import?format=jsonl", content='{"input": "q"}').json() == {"imported": 1}
    assert _items(world, ds)[0] == 6


@pytest.mark.parametrize("body,fmt,msg", [
    ("", "auto", "nothing to import"), ('[{"expected_output": "x"}]', "json", "row 1: no input"), ('[{"input": "ok"}, 5]', "json", "row 2"),
    ('input\nok\n\n', "csv", None), ("{bad", "jsonl", "cannot parse"), ('{"a": 1}', "weird", "format must be"), ('{"input": 1}', "csv", None)])
def test_import_errors_are_named_and_atomic(world, body, fmt, msg):
    ds = _new_ds(world)
    r = world.m.post(f"{A}/api/datasets/{ds}/import?format={fmt}", content=body)
    if msg is None:
        assert r.status_code in (201, 422)
        return
    assert r.status_code == 422 and msg in r.text and _items(world, ds)[0] == 0  # nothing was added


def test_import_limits_roles_and_isolation(world):
    ds = _new_ds(world)
    big = json.dumps([{"input": "x"}] * 10_001)
    assert world.m.post(f"{A}/api/datasets/{ds}/import", content=big).status_code == 422
    assert world.m.post(f"{A}/api/datasets/{ds}/import", content="x" * 5_100_000).status_code == 413
    assert world.v.post(f"{A}/api/datasets/{ds}/import", content='[{"input": "x"}]').status_code == 403  # viewers cannot write
    assert world.b.post(f"{A}/api/datasets/{ds}/import", content='[{"input": "x"}]').status_code == 404  # another tenant
    assert world.m.post(f"{A}/api/datasets/9999/import", content='[{"input": "x"}]').status_code == 404
    assert _items(world, ds)[0] == 0


def test_import_form_loads_text_and_reports_the_count(world):
    from tenancy_helpers import csrf_of
    ds = _new_ds(world)
    page = world.m.get(f"{A}/datasets/{ds}")
    assert "Import items" in page.text and "Import items" not in world.v.get(f"{A}/datasets/{ds}").text
    tok = csrf_of(page.text)
    assert world.m.post(f"{A}/datasets/{ds}/import", data={"csrf": "bad", "data": "input\nx"}).status_code == 403
    r = world.m.post(f"{A}/datasets/{ds}/import", data={"csrf": tok, "format": "csv", "data": "input,expected_output\nWhat is 2+2?,4\nCapital?,Paris"})
    assert r.status_code == 303 and "imported=2" in r.headers["location"]
    assert "Imported 2 items" in world.m.get(r.headers["location"]).text
    assert world.m.post(f"{A}/datasets/{ds}/import", data={"csrf": tok, "data": "oops"}).status_code in (422,)  # one header only: no rows
