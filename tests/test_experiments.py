"""Experiments: run a dataset through a gateway model. The model is a local FAKE OpenAI-compatible provider."""

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_gateway import Up  # the fake provider
from tenancy_helpers import Server, csrf_of
from traceviewer import experiments, tenancy

API = "/o/acme/p/app/api"


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)
    experiments._active.clear()
    for k in ("OPENLOGFIRE_GATEWAY_URL", "OPENLOGFIRE_GATEWAY_CONFIG", "OPENLOGFIRE_JUDGE_URL"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def up():
    made = []

    def make(status=200):
        u = Up(status)
        made.append(u)
        return u

    yield make
    for u in made:
        u.close()


class World:
    def __init__(self, tmp_path, up):
        self.srv = Server(tmp_path)
        for email, org, role in (("a@x.io", "acme", "owner"), ("m@x.io", "acme", "member"), ("v@x.io", "acme", "viewer"), ("b@x.io", "beta", "owner")):
            self.srv.user(email, org, role) if org == "acme" and role != "owner" else self.srv.user(email, org)
        self.pid = self.srv.project("acme", "app")
        self.pid_b = self.srv.project("beta", "app")
        self.up = up(200)
        self.a, self.m, self.v, self.b = (self.srv.login(e) for e in ("a@x.io", "m@x.io", "v@x.io", "b@x.io"))
        assert self.a.post(f"{API}/gateway/models", json={"name": "fast", "url": self.up.url, "key": "k" * 12}).status_code == 201
        self.read = self.srv.acc.create_token(self.pid, "read")[1]

    def dataset(self, rows, name="qa", client=None):
        c = client or self.a
        ds = c.post(f"{API}/datasets", json={"name": name}).json()["id"]
        assert c.post(f"{API}/datasets/{ds}/import?format=json", content=json.dumps(rows)).status_code == 201
        return ds

    def run(self, ds, **kw):
        body = {"name": "run", "dataset_id": ds, "model": "fast", **kw}
        return self.a.post(f"{API}/experiments", json=body)

    def wait(self, eid, client=None, secs=15):
        end = time.time() + secs
        while time.time() < end:
            j = (client or self.a).get(f"{API}/experiments/{eid}").json()
            if j["status"] != "running":
                return j
            time.sleep(0.05)
        raise AssertionError("experiment did not finish")


@pytest.fixture
def w(tmp_path, up):
    return World(tmp_path, up)


ROWS = [{"input": "what is 1+1", "expected_output": "Hello"}, {"input": "say hi", "expected_output": "  hello "}, {"input": "unrelated", "expected_output": "Nope"}]


# -- running ---------------------------------------------------------------------------------------------------------
def test_run_calls_the_model_per_item_and_grades_against_the_expected_output(w):
    ds = w.dataset(ROWS)
    r = w.run(ds, system_prompt="Be brief.", template="Q: {{input}}")
    assert r.status_code == 201 and r.json()["status"] == "running" and r.json()["total"] == 3
    j = w.wait(r.json()["id"])
    assert j["status"] == "done" and j["done"] == 3 and j["failed"] == 0
    sent = [b for _, _, b in w.up.seen if b.get("messages")]
    assert len(sent) == 3 and sent[0]["messages"] == [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Q: what is 1+1"}]
    assert [x["match"] for x in j["results"]] == [True, True, False]  # normalised exact match: case and spaces ignored
    assert j["match_rate"] == 67 and j["graded"] == 3 and j["tokens"] == 30 and all(x["output"] == "Hello" and x["trace_id"] for x in j["results"])
    w.srv.app.state.ingest.flush()
    assert len(w.srv.store.list_traces(w.pid, None, 50)) == 3  # each item is a gateway trace


def test_chat_inputs_are_sent_as_they_are_and_items_without_expected_output_are_not_graded(w):
    ds = w.dataset([{"input": [{"role": "user", "content": "hi there"}]}, {"input": "plain"}])
    j = w.wait(w.run(ds, template="IGNORED {{input}}").json()["id"])
    msgs = [b["messages"] for _, _, b in w.up.seen if b.get("messages")]
    assert msgs[0] == [{"role": "user", "content": "hi there"}] and msgs[1] == [{"role": "user", "content": "IGNORED plain"}]
    assert j["graded"] == 0 and j["match_rate"] is None and all(x["match"] is None for x in j["results"])


def test_failures_are_recorded_and_a_run_stops_after_five_in_a_row(tmp_path, up):
    w = World(tmp_path, up)
    w.up.status = 500
    ds = w.dataset([{"input": f"q{i}"} for i in range(8)])
    j = w.wait(w.run(ds).json()["id"])
    assert j["status"] == "failed" and j["done"] == 5 and j["failed"] == 5 and "stopped after 5 failures" in j["error"]
    assert sum(1 for x in j["results"] if x["error"]) == 5 and sum(1 for x in j["results"] if x["pending"]) == 3


def test_validation(w):
    ds = w.dataset(ROWS)
    empty = w.a.post(f"{API}/datasets", json={"name": "empty"}).json()["id"]
    for body, status, msg in (({"name": ""}, 422, "name"), ({"dataset_id": 999}, 404, "dataset"), ({"dataset_id": empty}, 422, "0 items"), ({"model": "nope"}, 422, "one of the gateway's models"),
                              ({"template": "no placeholder"}, 422, "{{input}}"), ({"system_prompt": "x" * 9000}, 422, "limited"), ({"dataset_id": "1"}, 404, "dataset")):
        r = w.a.post(f"{API}/experiments", json={"name": "n", "dataset_id": ds, "model": "fast", **body})
        assert r.status_code == status and msg in r.text, (body, r.text)


def test_one_run_at_a_time_and_a_restart_marks_orphans_failed(w):
    ds = w.dataset(ROWS)
    with w.srv.store.catalog() as c:
        eid = c.execute("INSERT INTO experiments (project_id, dataset_id, name, model, total, created_at) VALUES (?, ?, 'busy', 'fast', 3, 1)", (w.pid, ds)).lastrowid
    experiments._active.add(eid)
    assert w.run(ds).status_code == 409
    experiments._active.discard(eid)  # the "server restarted": nothing is running it
    j = w.a.get(f"{API}/experiments/{eid}").json()
    assert j["status"] == "failed" and "interrupted" in j["error"]
    assert w.wait(w.run(ds).json()["id"])["status"] == "done"


# -- access ----------------------------------------------------------------------------------------------------------
def test_permissions_and_tenancy(w):
    ds = w.dataset(ROWS)
    assert w.v.post(f"{API}/experiments", json={"name": "n", "dataset_id": ds, "model": "fast"}).status_code == 403
    eid = w.m.post(f"{API}/experiments", json={"name": "by member", "dataset_id": ds, "model": "fast"}).json()["id"]
    w.wait(eid)
    assert w.srv.client().get(f"{API}/experiments/{eid}?token={w.read}").status_code == 200 and w.v.get(f"{API}/experiments").status_code == 200
    assert w.b.get(f"/o/acme/p/app/api/experiments/{eid}").status_code == 404 and w.b.delete(f"/o/acme/p/app/api/experiments/{eid}").status_code == 404
    assert w.m.delete(f"{API}/experiments/{eid}").status_code == 403
    assert w.a.delete(f"{API}/experiments/{eid}").status_code == 204 and w.a.get(f"{API}/experiments/{eid}").status_code == 404
    other = w.b.post("/o/beta/p/app/api/datasets", json={"name": "theirs"}).json()["id"]
    assert w.a.post(f"{API}/experiments", json={"name": "n", "dataset_id": other, "model": "fast"}).status_code == 404  # another project's dataset


# -- pages -----------------------------------------------------------------------------------------------------------
def test_pages_form_detail_compare_and_delete(w):
    ds = w.dataset(ROWS)
    page = w.a.get("/o/acme/p/app/experiments")
    assert page.status_code == 200 and "New experiment" in page.text and f'<option value="{ds}">qa (3)</option>' in page.text and "<option>fast</option>" in page.text
    assert "New experiment" not in w.v.get("/o/acme/p/app/experiments").text and "Experiments" in page.text
    tok = csrf_of(page.text)
    form = {"name": "from form", "dataset_id": str(ds), "model": "fast", "system_prompt": "", "template": "{{input}}"}
    assert w.a.post("/o/acme/p/app/experiments", data={**form, "csrf": "bad"}).status_code == 403
    r = w.a.post("/o/acme/p/app/experiments", data={**form, "csrf": tok})
    assert r.status_code == 303
    eid = int(r.headers["location"].rsplit("/", 1)[1])
    w.wait(eid)
    detail = w.a.get(r.headers["location"]).text
    assert "from form" in detail and "Exact match" in detail and "67%" in detail and "match" in detail and "differs" in detail and "Hello" in detail
    eid2 = w.run(ds, name="second").json()["id"]
    w.wait(eid2)
    cmp_ = w.a.get(f"/o/acme/p/app/experiments/compare?a={eid}&b={eid2}").text
    assert "Compare runs" in cmp_ and "A: fast" in cmp_ and "B: fast" in cmp_ and "what is 1+1" in cmp_
    other_ds = w.dataset([{"input": "x"}], name="other")
    eid3 = w.run(other_ds, name="third").json()["id"]
    w.wait(eid3)
    assert w.a.get(f"/o/acme/p/app/experiments/compare?a={eid}&b={eid3}").status_code == 422
    assert w.a.get("/o/acme/p/app/experiments/compare?a=999").status_code == 404 and w.a.get("/o/acme/p/app/experiments/compare").status_code == 200
    assert w.m.post(f"/o/acme/p/app/experiments/{eid}/delete", data={"csrf": csrf_of(w.m.get("/o/acme/p/app/experiments").text)}).status_code == 403
    assert w.a.post(f"/o/acme/p/app/experiments/{eid}/delete", data={"csrf": tok}).status_code == 303
    assert w.a.get(f"/o/acme/p/app/experiments/{eid}").status_code == 404


def test_page_escapes_telemetry_text_and_the_running_page_refreshes(w):
    ds = w.dataset([{"input": "<script>alert(1)</script>", "expected_output": "<b>x</b>"}])
    eid = w.run(ds, name="<img src=x onerror=alert(1)>").json()["id"]
    w.wait(eid)
    html = w.a.get(f"/o/acme/p/app/experiments/{eid}").text
    assert "<script>alert(1)</script>" not in html and "<img src=x" not in html and "&lt;script&gt;" in html
    with w.srv.store.catalog() as c:
        c.execute("UPDATE experiments SET status = 'running' WHERE id = ?", (eid,))
    experiments._active.add(eid)
    assert 'http-equiv="refresh"' in w.a.get(f"/o/acme/p/app/experiments/{eid}").text
    experiments._active.discard(eid)


def test_detail_page_shows_the_real_creation_date(w):
    ds = w.dataset(ROWS)
    eid = w.run(ds).json()["id"]
    w.wait(eid)
    html = w.a.get(f"/o/acme/p/app/experiments/{eid}").text
    sub = html.split('<p class="sub">', 1)[1].split("</p>", 1)[0]  # the date line only: random ids elsewhere on the page may hold any digits
    assert "1970" not in sub and str(time.gmtime().tm_year) in sub, sub


def test_pydantic_evals_runs_from_code_are_listed_with_their_cases(w):
    """pydantic-evals' Dataset.evaluate() spans (as the Logfire SDK sends them) show on the Experiments page, project-scoped."""
    from traceviewer.models import Span

    now, tid = time.time_ns(), (7).to_bytes(16, "big")

    def sp(n, parent, attrs, error=False):
        return Span(trace_id=tid, span_id=n.to_bytes(8, "big"), parent_span_id=parent and parent.to_bytes(8, "big"), name="x", kind=1, start_ns=now + n,
                    end_ns=now + n + 10**6, status=0, service_name="evals", attributes=json.dumps(attrs), resource="{}", received_at=1, semantic_kind="other", error=error)
    case = {"task_name": "capital", "expected_output": "Berlin", "task_duration": 0.0001, "scores": json.dumps({"acc": {"value": 0.5, "reason": None}}), "labels": "{}"}
    w.srv.store.upsert_spans(w.pid, [
        sp(1, None, {"gen_ai.operation.name": "experiment", "task_name": "capital", "dataset_name": "capitals", "n_cases": 2, "assertion_pass_rate": 0.75}),
        sp(2, 1, {**case, "case_name": "fr", "inputs": "France", "output": "Paris",
                  "assertions": json.dumps({"EqualsExpected": {"value": True, "reason": None}})}),
        sp(3, 1, {**case, "case_name": "de", "inputs": "Germany", "output": "Bonn",
                  "assertions": json.dumps({"EqualsExpected": {"value": False, "reason": "not equal"}})}),
        sp(4, 1, {"evaluator_name": "EqualsExpected"})])  # not a case
    page = w.a.get("/o/acme/p/app/experiments").text
    link = f"/o/acme/p/app/experiments/code/{tid.hex()}/{(1).to_bytes(8, 'big').hex()}"
    assert link in page and "capitals" in page and "75%" in page
    d = w.a.get(link)
    assert d.status_code == 200 and d.text.count("✔ EqualsExpected") == 1 and d.text.count("✘ EqualsExpected") == 1 and "Bonn" in d.text and "not equal" in d.text and "acc 0.5" in d.text
    assert w.b.get(link.replace("acme", "beta")).status_code == 404  # another org's project does not see it
    assert w.a.get(link.replace(tid.hex(), "zz" * 16)).status_code == 404  # ids are checked before they reach SQL
