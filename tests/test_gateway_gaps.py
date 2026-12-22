"""Gateway source-coverage gaps. The provider is a local FAKE OpenAI-compatible server: nothing here talks to a real provider.

These tests drive ``traceviewer.gateway`` directly -- a real store over a temp database, with the upstream call faked on
``netguard.request`` / ``netguard.open_stream`` and ``effective_config`` patched -- so every error branch of the proxy can be
exercised without a network. The HTTP-level behaviour already covered in ``test_gateway.py`` is not repeated here."""

import json
import logging
import queue
import time
from collections import OrderedDict, deque

import pytest

from traceviewer import gateway, netguard
from traceviewer.store import Store

SUCCESS_BODY = b'{"model":"m","choices":[{"message":{"role":"assistant","content":"Hello"}}],"usage":{"prompt_tokens":7,"completion_tokens":3}}'


# -- fixtures / helpers -----------------------------------------------------------------------------------
@pytest.fixture
def store(tmp_path):
    s = Store(str(tmp_path / "t.db"))
    yield s
    s.close()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("OPENLOGFIRE_GATEWAY_CONFIG", "OPENLOGFIRE_GATEWAY_URL", "OPENLOGFIRE_GATEWAY_KEY", "OPENLOGFIRE_GATEWAY_RPM",
              "OPENLOGFIRE_GATEWAY_DAILY_BUDGET_USD", "OPENLOGFIRE_GATEWAY_CACHE_TTL_S", "OPENLOGFIRE_GATEWAY_MODEL",
              "OPENLOGFIRE_GATEWAY_HEALTH_HOURS", "OPENLOGFIRE_GATEWAY_HEALTH_NOTIFY", "OPENLOGFIRE_JUDGE_URL", "OPENLOGFIRE_JUDGE_KEY",
              "OPENLOGFIRE_JUDGE_MODEL"):
        monkeypatch.delenv(k, raising=False)


def cfg(models=None, **kw):
    c = {**gateway.DEFAULTS}
    c.update(kw)
    c["models"] = models or [{"name": "m", "url": "https://x/v1"}]
    return c


def _ok_request(url, data=None, headers=None, timeout=10.0, method=None, max_bytes=None):
    return (200, SUCCESS_BODY)


def install(monkeypatch, c, request=_ok_request, stream=None):
    """Point effective_config + the upstream helpers at fakes."""
    monkeypatch.setattr(gateway, "effective_config", lambda s, p: c)
    monkeypatch.setattr(gateway.netguard, "request", request)
    if stream is not None:
        monkeypatch.setattr(gateway.netguard, "open_stream", stream)


class FakeStream:
    """A response object for the faked ``netguard.open_stream`` / ``netguard.request``."""

    def __init__(self, chunks=None, read_exc=None, body=b""):
        self._c = list(chunks or [])
        self._exc = read_exc
        self._body = body
        self.closed = False

    def read1(self, n=8192):
        if self._exc is not None:
            e, self._exc = self._exc, None
            raise e
        return self._c.pop(0) if self._c else b""

    def read(self, n=None):
        b, self._body = self._body, b""
        return b[:n] if n is not None else b

    def close(self):
        self.closed = True


def chat(model="m", **kw):
    return {"model": model, "messages": [{"role": "user", "content": "hi"}], **kw}


# -- config loading (75-76, 78, 84-85) ------------------------------------------------------------------
def test_bad_json_config_file_raises_503(tmp_path, monkeypatch):
    p = tmp_path / "gw.json"
    p.write_text("{ not valid json")
    monkeypatch.setenv("OPENLOGFIRE_GATEWAY_CONFIG", str(p))
    with pytest.raises(gateway.GatewayError) as e:
        gateway.load_config()
    assert e.value.status == 503


def test_config_must_be_a_json_object(tmp_path, monkeypatch):
    p = tmp_path / "gw.json"
    p.write_text(json.dumps([]))
    monkeypatch.setenv("OPENLOGFIRE_GATEWAY_CONFIG", str(p))
    with pytest.raises(gateway.GatewayError) as e:
        gateway.load_config()
    assert e.value.status == 503 and "object" in e.value.args[0].lower()


def test_non_numeric_env_limit_raises_503(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENLOGFIRE_GATEWAY_RPM", "abc")
    with pytest.raises(gateway.GatewayError) as e:
        gateway.load_config()
    assert e.value.status == 503 and "number" in e.value.args[0].lower()


def test_effective_config_reports_load_error_when_the_project_has_models(store, tmp_path, monkeypatch):
    p = tmp_path / "gw.json"
    p.write_text("{bad")
    monkeypatch.setenv("OPENLOGFIRE_GATEWAY_CONFIG", str(p))
    monkeypatch.setattr(gateway, "project_models", lambda s, pid: [{"name": "m", "url": "https://x/v1"}])
    c = gateway.effective_config(store, 1)   # load fails; the project has a model, so the error is recorded not raised
    assert any(d["name"] == "m" for d in c["models"])


def test_effective_config_raises_when_the_project_has_no_models(store, tmp_path, monkeypatch):
    p = tmp_path / "gw.json"
    p.write_text("{bad")
    monkeypatch.setenv("OPENLOGFIRE_GATEWAY_CONFIG", str(p))
    monkeypatch.setattr(gateway, "project_models", lambda s, pid: [])
    with pytest.raises(gateway.GatewayError) as e:
        gateway.effective_config(store, 1)
    assert e.value.status == 503


# -- small pure helpers (102-106, 114, 150-151) ----------------------------------------------------------
def test_key_from_file_and_missing_file(tmp_path):
    kf = tmp_path / "secret"
    kf.write_text("sekret\n")
    assert gateway._key({"name": "m", "url": "u", "key_file": str(kf)}) == "sekret"   # read the key file
    assert gateway._key({"name": "m", "url": "u", "key_file": str(tmp_path / "nope")}) == ""  # OSError -> empty


def test_url_strips_the_provider_suffix():
    assert gateway._url({"name": "m", "url": "https://x/v1/chat/completions"}, "embeddings") == "https://x/v1/embeddings"  # strip the chat suffix
    assert gateway._url({"name": "m", "url": "https://y/v1/embeddings"}, "chat/completions") == "https://y/v1/chat/completions"  # strip the embeddings suffix


def test_traceparent_bad_hex_and_valid():
    assert gateway._traceparent("00-" + "z" * 32 + "-" + "c" * 16 + "-01") is None   # bad hex -> ValueError -> None
    assert gateway._traceparent(None) is None
    t, s = gateway._traceparent("00-" + "ab" * 16 + "-" + "cd" * 8 + "-01")
    assert len(t) == 16 and len(s) == 8


# -- routing error (276) --------------------------------------------------------------------------------
def test_route_unknown_model_is_404(store):
    g = gateway.Gateway(store=store)
    with pytest.raises(gateway.GatewayError) as e:
        g._route(cfg(models=[]), "ghost", chat(), "chat/completions", False)   # no deployment, no fallback -> not configured
    assert e.value.status == 404 and "not configured" in e.value.args[0].lower()


# -- limits (285-287) -----------------------------------------------------------------------------------
def test_rate_limit_pops_stale_then_appends(store):
    g = gateway.Gateway(store=store)
    now = time.time()
    g._hits[1] = deque([now - 120])   # a request outside the 60s window
    g._limits(1, cfg(rpm=5), now)     # stale entry is dropped, then this one recorded
    assert len(g._hits[1]) == 1


def test_rate_limit_raises_when_window_full(store):
    g = gateway.Gateway(store=store)
    now = time.time()
    g._hits[1] = deque([now] * 5)     # rpm == 5 requests already in the window
    with pytest.raises(gateway.GatewayError) as e:
        g._limits(1, cfg(rpm=5), now)
    assert e.value.status == 429


# -- spend counters (295-302) ---------------------------------------------------------------------------
def test_spent_reads_and_injects_spend(store):
    g = gateway.Gateway(store=store)
    now = time.time()
    assert g._spent(1, now) == 0.0    # nothing spent yet -> the `else 0.0` branch
    with store.catalog() as c:
        c.execute("INSERT INTO gateway_spend (project_id, day, usd, calls) VALUES (?, ?, ?, ?)", (1, gateway._day(now), 4.5, 2))
    assert g._spent(1, now) == pytest.approx(4.5)     # the `r[0]` branch
    g._add_spend(1, 1.0, now)
    with store.catalog() as c:
        row = c.execute("SELECT usd, calls FROM gateway_spend WHERE project_id = ? AND day = ?", (1, gateway._day(now))).fetchone()
    assert row["usd"] == pytest.approx(5.5) and row["calls"] == 3


# -- entry point: request validation (309, 311, 314-318) ------------------------------------------------
def test_unknown_endpoint_is_404(store):
    g = gateway.Gateway(store=store)
    with pytest.raises(gateway.GatewayError) as e:
        g.handle(1, "nope", b"{}", {})
    assert e.value.status == 404


def test_overlarge_request_is_413(store):
    g = gateway.Gateway(store=store)
    with pytest.raises(gateway.GatewayError) as e:
        g.handle(1, "chat/completions", b"x" * (gateway.MAX_BODY + 1), {})
    assert e.value.status == 413


def test_non_json_body_is_400(store):
    g = gateway.Gateway(store=store)
    with pytest.raises(gateway.GatewayError) as e:
        g.handle(1, "chat/completions", b"{not json", {})
    assert e.value.status == 400


def test_missing_model_is_400(store):
    g = gateway.Gateway(store=store)
    with pytest.raises(gateway.GatewayError) as e:
        g.handle(1, "chat/completions", json.dumps({"messages": []}).encode(), {})
    assert e.value.status == 400


# -- entry point: success, cache (351-355) --------------------------------------------------------------
def test_cache_evicts_the_oldest_entry_over_max(store, monkeypatch):
    g = gateway.Gateway(store=store)
    install(monkeypatch, cfg(cache_ttl_s=60))
    g._cache = OrderedDict((("k%03d" % i, (9e9, 200, b"x")) for i in range(257)))   # already over CACHE_MAX
    r = g.handle(1, "chat/completions", json.dumps(chat().copy()).encode(), {})
    assert r.status == 200 and len(g._cache) == gateway.CACHE_MAX


def test_cache_hit_is_served_free(store, monkeypatch):
    g = gateway.Gateway(store=store)
    install(monkeypatch, cfg(cache_ttl_s=60))
    g.handle(1, "chat/completions", json.dumps(chat().copy()).encode(), {})        # populate
    r = g.handle(1, "chat/completions", json.dumps(chat().copy()).encode(), {})     # hit
    assert r.headers.get("x-openlogfire-cache") == "hit" and r.cost == 0.0


def test_bad_json_upstream_body_is_recorded_not_fatal(store, monkeypatch):
    def bad(url, data=None, headers=None, timeout=10.0, method=None, max_bytes=None):
        return (200, b"this is not json")   # a 200 whose body is not JSON -> the ValueError path in _record
    g = gateway.Gateway(store=store)
    install(monkeypatch, cfg(), request=bad)
    r = g.handle(1, "chat/completions", json.dumps(chat()).encode(), {})
    assert r.status == 200


def test_ingest_queue_full_is_logged_not_fatal(store, monkeypatch, caplog):
    class Full:
        def submit_spans(self, *a, **k):
            raise queue.Full()

    g = gateway.Gateway(store=store)
    g.ingest = Full()
    install(monkeypatch, cfg())
    with caplog.at_level(logging.WARNING, logger="traceviewer"):
        r = g.handle(1, "chat/completions", json.dumps(chat()).encode(), {})
    assert r.status == 200 and "queue full" in caplog.text.lower()


def test_recording_that_raises_is_swallowed(store, monkeypatch, caplog):
    g = gateway.Gateway(store=store)
    with caplog.at_level(logging.ERROR, logger="traceviewer"):
        tid, cost = g._record(1, "chat", {"model": "m", "messages": set()}, 200, SUCCESS_BODY,
                              int(time.time_ns()), int(time.time_ns()), {"name": "m", "url": "https://x"}, None, {}, 1)
    # json.dumps(set()) raises inside _record -> the generic except swallows it and returns (None, None)
    assert (tid, cost) == (None, None) and "recording a call failed" in caplog.text.lower()


# -- stream: _send error body (251-254) + relay (362-380) -----------------------------------------------
def test_streaming_client_error_reads_and_closes_the_body(store, monkeypatch):
    g = gateway.Gateway(store=store)

    def os_4xx(url, data=None, headers=None, timeout=120.0):
        return (400, FakeStream(body=b'{"error":{"message":"boom 400"}}'))

    install(monkeypatch, cfg(), stream=os_4xx)
    r = g.handle(1, "chat/completions", json.dumps(chat(stream=True)).encode(), {})
    assert r.status == 400 and b"boom 400" in r.body


def test_streaming_happy_path_is_relayed_and_parsed(store, monkeypatch):
    g = gateway.Gateway(store=store)

    def os_ok(url, data=None, headers=None, timeout=120.0):
        return (200, FakeStream(chunks=[b'data: {"choices":[{"delta":{"content":"Hi"}}],"usage":{"prompt_tokens":7,"completion_tokens":3}}\n',
                                        b"data: [DONE]\n\n"]))

    install(monkeypatch, cfg(), stream=os_ok)
    r = g.handle(1, "chat/completions", json.dumps(chat(stream=True)).encode(), {})
    chunks = list(r.stream)   # draining runs the relay body: parse the data lines and record
    assert r.status == 200 and chunks and b"Hi" in b"".join(chunks)


def test_streaming_bad_json_line_is_skipped(store, monkeypatch):
    g = gateway.Gateway(store=store)

    def os_ok(url, data=None, headers=None, timeout=120.0):
        return (200, FakeStream(chunks=[b"data: not json\n",
                                        b'data: {"choices":[{"delta":{"content":"Hi"}}],"usage":{"prompt_tokens":1,"completion_tokens":1}}\n',
                                        b"data: [DONE]\n\n"]))

    install(monkeypatch, cfg(), stream=os_ok)
    r = g.handle(1, "chat/completions", json.dumps(chat(stream=True)).encode(), {})
    chunks = list(r.stream)
    assert r.status == 200 and b"Hi" in b"".join(chunks)   # the bad line was skipped, the good one parsed


def test_streaming_read_error_is_recorded_as_error(store, monkeypatch):
    g = gateway.Gateway(store=store)

    def os_ok(url, data=None, headers=None, timeout=120.0):
        return (200, FakeStream(read_exc=OSError("upstream dropped the connection")))

    install(monkeypatch, cfg(), stream=os_ok)
    r = g.handle(1, "chat/completions", json.dumps(chat(stream=True)).encode(), {})
    chunks = list(r.stream)   # the OSError is caught by the relay; nothing escapes
    assert r.status == 200


# -- _probe (451, 457-458, 465-466) ---------------------------------------------------------------------
def test_probe_without_a_model_returns_an_error():
    err = gateway._probe({"name": "*", "url": "https://x/v1"})[2]   # "*" with no env model -> nothing to probe
    assert err and "no model to probe" in err.lower()


def test_probe_blocked_and_io_error(store, monkeypatch):
    def blocked(url, data=None, headers=None, timeout=30.0, method=None, max_bytes=None):
        raise netguard.Blocked("localhost is not allowed")

    def oops(url, data=None, headers=None, timeout=30.0, method=None, max_bytes=None):
        raise OSError("no route to host")

    monkeypatch.setattr(gateway.netguard, "request", blocked)
    status, ms, err = gateway._probe({"name": "m", "url": "https://x/v1", "model": "gpt"})
    assert status is None and err and "not allowed" in err.lower()
    monkeypatch.setattr(gateway.netguard, "request", oops)
    status, ms, err = gateway._probe({"name": "m", "url": "https://x/v1", "model": "gpt"})
    assert status is None and err


def test_probe_error_message_parsing(store, monkeypatch):
    def bad_json(url, data=None, headers=None, timeout=30.0, method=None, max_bytes=None):
        return (500, b"not json")     # json.loads fails -> ValueError -> m = None

    def non_dict(url, data=None, headers=None, timeout=30.0, method=None, max_bytes=None):
        return (502, b"123")          # .get("error") on an int -> AttributeError -> m = None

    monkeypatch.setattr(gateway.netguard, "request", bad_json)
    status, ms, err = gateway._probe({"name": "m", "url": "https://x/v1", "model": "gpt"})
    assert status == 500 and err == "HTTP 500"
    monkeypatch.setattr(gateway.netguard, "request", non_dict)
    status, ms, err = gateway._probe({"name": "m", "url": "https://x/v1", "model": "gpt"})
    assert status == 502 and err == "HTTP 502"


# -- health check (479, 525-526, 552-553) ---------------------------------------------------------------
def test_health_skips_deployments_with_health_off(store, monkeypatch):
    monkeypatch.setattr(gateway, "project_models", lambda s, pid: [{"name": "m", "url": "https://x/v1", "health": False}])
    assert gateway.check_health(store, time.time(), project_id=1) == []


def test_health_skips_an_unmarked_pass_through(store, monkeypatch):
    monkeypatch.setattr(gateway, "project_models", lambda s, pid: [{"name": "*", "url": "https://x/v1"}])
    assert gateway.check_health(store, time.time(), project_id=1) == []


def test_health_hours_invalid_env_falls_back_to_default(store):
    import os
    os.environ["OPENLOGFIRE_GATEWAY_HEALTH_HOURS"] = "not-a-number"
    try:
        assert gateway.health_hours(store, 0) == 24.0   # ValueError -> default
    finally:
        del os.environ["OPENLOGFIRE_GATEWAY_HEALTH_HOURS"]


def test_sweep_health_catches_a_config_error(store):
    import pathlib, tempfile
    p = pathlib.Path(tempfile.mkdtemp()) / "gw.json"
    p.write_text("{bad")
    import os
    os.environ["OPENLOGFIRE_GATEWAY_CONFIG"] = str(p)
    try:
        assert gateway.sweep_health(store) is False   # load fails -> no scopes, nothing runs
    finally:
        del os.environ["OPENLOGFIRE_GATEWAY_CONFIG"]
