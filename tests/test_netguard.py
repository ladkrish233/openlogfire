"""Outbound-request guard (SSRF): used by judge calls, webhooks and OIDC."""

import http.server
import socket
import threading

import pytest

import urllib.error

from traceviewer import netguard


@pytest.mark.parametrize("url", ["http://169.254.169.254/latest/meta-data", "http://[fe80::1]/", "http://0.0.0.0/",
                                 "http://[::ffff:169.254.169.254]/", "file:///etc/passwd", "ftp://example.com/", "http://user:pw@127.0.0.1/",
                                 "http://100.100.100.200/", "http://[fd00:ec2::254]/"])
def test_blocked_by_default(url):
    with pytest.raises(netguard.Blocked):
        netguard.check_url(url)


def test_loopback_allowed_by_default_but_not_with_block_private(monkeypatch):
    netguard.check_url("http://127.0.0.1:9/")
    monkeypatch.setenv("OPENLOGFIRE_OUTBOUND_BLOCK_PRIVATE", "1")
    for u in ("http://127.0.0.1/", "http://10.1.2.3/", "http://192.168.0.5/"):
        with pytest.raises(netguard.Blocked):
            netguard.check_url(u)


def test_allowlist_restricts_hosts(monkeypatch):
    monkeypatch.setenv("OPENLOGFIRE_OUTBOUND_ALLOW", "127.0.0.1, *.example.org")
    netguard.check_url("http://127.0.0.1:1/")
    with pytest.raises(netguard.Blocked):
        netguard.check_url("http://localhost:1/")
    with pytest.raises(netguard.Blocked):
        netguard.check_url("http://evilexample.org/")


class _H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path == "/redir":
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/")
            self.end_headers()
            return
        n = int(self.headers["content-length"])
        body = self.rfile.read(n)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body[::-1])

    def log_message(self, *a):
        pass


@pytest.fixture
def srv():
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_address[1]}"
    s.shutdown()


def test_post_roundtrip_and_redirects_are_not_followed(srv):
    status, body = netguard.request(srv + "/x", b"abc")
    assert (status, body) == (200, b"cba")
    status, _ = netguard.request(srv + "/redir", b"abc")
    assert status == 302  # surfaced, never followed to the metadata address


def test_request_refuses_blocked_target():
    with pytest.raises(netguard.Blocked):
        netguard.request("http://169.254.169.254/", b"x")

# -- faked DNS so check_url passes without a real lookup ---------------------------------------------------------

def _fake_gai(monkeypatch):
    def fake(host, port=80, *a, **k):
        return [("", 0, socket.SOCK_STREAM, 0, ("127.0.0.1", port))]
    monkeypatch.setattr(netguard.socket, "getaddrinfo", fake)


# -- policy branches not hit by the default-blocked suite --------------------------------------------------------

def test_cgnat_address_blocked_when_not_allowlisted(monkeypatch):
    # line 53-54: CGNAT (100.64/10) is blocked unless the host is on OPENLOGFIRE_OUTBOUND_ALLOW
    def fake(host, port=80, *a, **k):
        return [("", 0, socket.SOCK_STREAM, 0, ("100.64.1.2", port))]
    monkeypatch.setattr(netguard.socket, "getaddrinfo", fake)
    with pytest.raises(netguard.Blocked):
        netguard.check_url("http://cgnat.example/")


def test_unresolvable_host_is_blocked(monkeypatch):
    # lines 63-64: a DNS failure is reported as Blocked, not leaked as an exception
    def boom(*a, **k):
        raise socket.gaierror("nope")
    monkeypatch.setattr(netguard.socket, "getaddrinfo", boom)
    with pytest.raises(netguard.Blocked) as ei:
        netguard.check_url("http://unresolvable.example/")
    assert "cannot resolve" in str(ei.value)


def test_bad_port_is_blocked():
    # lines 87-88: a port outside 1..65535 raises ValueError, mapped to Blocked before any lookup
    with pytest.raises(netguard.Blocked):
        netguard.check_url("http://example.com:99999/")


# -- the guarded HTTP(S) plumbing --------------------------------------------------------------------------------

def test_https_connections_wire_the_connector():
    # lines 107-108: both connection subclasses pin _create_connection so connect time re-checks the IP
    assert netguard._HTTPS("example.example:443")._create_connection is netguard._connect
    assert netguard._HTTP("example.example:80")._create_connection is netguard._connect


def test_https_request_network_failure_raises_oserror(monkeypatch):
    # lines 118, 138-141: https path, OSError from the connector surfaces as OSError (not Blocked)
    _fake_gai(monkeypatch)

    def boom(*a, **k):
        raise OSError("net down")
    monkeypatch.setattr(netguard, "_connect", boom)
    with pytest.raises(OSError):
        netguard.request("https://example.example/x", b"x")


def test_request_re_raises_blocked_from_connector(monkeypatch):
    # lines 138-140: a Blocked reason wrapped in URLError by the connector is unwrapped and re-raised as Blocked
    _fake_gai(monkeypatch)

    class _Opener:
        def open(self, req, timeout=None):
            raise urllib.error.URLError(netguard.Blocked("nope"))

    monkeypatch.setattr(netguard, "_opener", lambda: _Opener())
    with pytest.raises(netguard.Blocked):
        netguard.request("http://example.example/x", b"x")


def test_open_stream_success(monkeypatch):
    # lines 147-151: a guarded POST whose body the caller reads, then closes
    _fake_gai(monkeypatch)

    class _Resp:
        status = 200

        def read(self, n=None):
            return b"hello"

        def close(self):
            pass

    monkeypatch.setattr(netguard, "_opener", lambda: type("O", (), {"open": staticmethod(lambda req, timeout=None: _Resp())})())
    status, r = netguard.open_stream("http://example.example/x", b"x")
    assert status == 200 and r.read() == b"hello"
    r.close()


def test_open_stream_httperror_returns_status(monkeypatch):
    # lines 152-153: a non-2xx HTTP response is returned, not raised
    _fake_gai(monkeypatch)

    class _Opener:
        def open(self, req, timeout=None):
            raise urllib.error.HTTPError("http://example.example/x", 503, "unavailable", {}, None)

    monkeypatch.setattr(netguard, "_opener", lambda: _Opener())
    status, resp = netguard.open_stream("http://example.example/x", b"x")
    assert status == 503 and resp is not None


def test_open_stream_blocked_target(monkeypatch):
    # lines 154-156: a Blocked reason wrapped in URLError is re-raised as Blocked
    _fake_gai(monkeypatch)

    class _Opener:
        def open(self, req, timeout=None):
            raise urllib.error.URLError(netguard.Blocked("nope"))

    monkeypatch.setattr(netguard, "_opener", lambda: _Opener())
    with pytest.raises(netguard.Blocked):
        netguard.open_stream("http://example.example/x", b"x")


def test_open_stream_network_failure_raises_oserror(monkeypatch):
    # line 157: a network failure from the connector surfaces as OSError
    _fake_gai(monkeypatch)

    def boom(*a, **k):
        raise OSError("net down")
    monkeypatch.setattr(netguard, "_connect", boom)
    with pytest.raises(OSError):
        netguard.open_stream("http://example.example/x", b"x")
