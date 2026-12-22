"""OTel SDKs also send metrics and logs; they must get 200 (and a token check) instead of 404, and nothing is stored."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from tenancy_helpers import Server
from traceviewer import tenancy


@pytest.fixture(autouse=True)
def fast_scrypt(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)


@pytest.mark.parametrize("path", ["/v1/metrics", "/v1/logs"])
def test_metrics_and_logs_are_accepted_with_a_token_and_refused_without(tmp_path, path):
    s = Server(tmp_path)
    s.user("a@a.test", "acme")
    pid = s.project("acme", "alpha")
    tok = s.acc.create_token(pid, "write")[1]
    c = s.client()
    assert c.post(path, content=b"", headers={"content-type": "application/x-protobuf"}).status_code == 401
    ok = c.post(path, content=b"\x0a\x00", headers={"content-type": "application/x-protobuf", "authorization": f"Bearer {tok}"})
    assert ok.status_code == 200 and ok.content == b""
    j = c.post(path, content=b"{}", headers={"content-type": "application/json", "authorization": f"Bearer {tok}"})
    assert j.status_code == 200 and j.json() == {}
    big = c.post(path, content=b"x", headers={"content-type": "application/json", "authorization": f"Bearer {tok}", "content-length": str(10**9)})
    assert big.status_code in (413, 400)
    s.app.state.ingest.stop()
