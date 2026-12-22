"""Unit coverage of sso.* paths the end-to-end flow in tests/test_sso.py does not exercise: malformed tokens,
key/claims parsing failures, discovery & exchange error handling, account mapping and the callback error branch.
No real IdP except one test that drives the callback route (tests/fake_idp.py)."""

import hashlib
import hmac
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from traceviewer import sso, tenancy
from traceviewer.netguard import Blocked
sys.path.insert(0, str(Path(__file__).parent))


@pytest.fixture
def idp():
    from fake_idp import FakeIdP
    p = FakeIdP()
    yield p
    p.close()


def _disc(issuer="https://idp.example"):
    return (200, json.dumps({"issuer": issuer, "authorization_endpoint": issuer + "/a",
                             "token_endpoint": issuer + "/t", "jwks_uri": issuer + "/j"}).encode())


def make(tmp_path, idp, **cfg):
    from tenancy_helpers import Server
    kw = dict(oidc_issuer=idp.url, oidc_client_id="cid", oidc_client_secret="csec", public_url="http://testserver",
              oidc_default_org="acme", oidc_default_role="viewer")
    s = Server(tmp_path, **{**kw, **cfg})
    s.user("owner@x.io", "acme")
    return s


# ---- token / key helpers -----------------------------------------------------

def test_b64d_malformed_raises():
    with pytest.raises(sso.SSOError):
        sso.b64d("!!! not base64 !!!")  # lines 55-56


def test_verify_rs256_missing_key_fields():
    assert sso.verify_rs256(b"x", b"\x00" * 32, {}) is False  # lines 62-63: KeyError/SSOError -> False


def test_pick_key_ambiguous_and_exact():
    a = {"kty": "RSA", "use": "sig", "kid": "a"}
    b = {"kty": "RSA", "use": "sig", "kid": "b"}
    assert sso._pick_key([a, b], None) is None      # line 79: more than one key, no kid -> None
    assert sso._pick_key([a], None) is a            # line 79: exactly one key
    assert sso._pick_key([a, b], "a") is a          # line 78: pick by kid


# ---- claim parsing -----------------------------------------------------------

def test_claims_of_wrong_part_count():
    with pytest.raises(sso.SSOError):  # line 85: not three parts
        sso._claims_of("only.two")


def test_claims_of_non_json_body():
    tok = f"eyJhbGciOiJSMjU2In0.bm90anNvZw.sig"  # header JSON, body decodes to non-JSON
    with pytest.raises(sso.SSOError):  # lines 88-89: json.loads raises ValueError
        sso._claims_of(tok)


def test_claims_of_non_dict_claims():
    tok = f"{sso.b64u(b'123')}.{sso.b64u(b'456')}.sig"  # both parse as JSON, but are ints not dicts
    with pytest.raises(sso.SSOError):  # line 91: header/claims are not dicts
        sso._claims_of(tok)


# ---- policy / discovery / exchange errors ------------------------------------

def test_secure_url_requires_https_or_loopback():
    with pytest.raises(sso.SSOError):  # line 127: http on a non-loopback host
        sso._secure_url("http://evil.example", "issuer")


def test_get_json_errors(tmp_path, monkeypatch):
    oidc = sso.OIDC(SimpleNamespace(oidc_issuer="https://idp.example", oidc_client_id="cid",
                                    oidc_client_secret="csec", oidc_scopes="openid email"))

    def req_blocked(*a, **k):
        raise Blocked("no")

    def req_oserror(*a, **k):
        raise OSError("down")

    cases = {
        "non-200": (lambda *a, **k: (500, b""), "HTTP 500"),                 # line 142
        "blocked": (req_blocked, "refused"),                                 # line 144
        "oserror": (req_oserror, "unreachable"),                             # lines 146-147
        "bad-json": (lambda *a, **k: (200, b"not json"), "unreachable"),     # lines 146-147
        "not-doc": (lambda *a, **k: (200, b"[]"), "unexpected document"),    # line 149
    }
    for name, (fake, needle) in cases.items():
        monkeypatch.setattr(sso.netguard, "request", fake)
        with pytest.raises(sso.SSOError) as ei:
            oidc._get_json("https://idp.example/doc")
        assert needle in str(ei.value), name


def test_discovery_issuer_and_shape(tmp_path, monkeypatch):
    oidc = sso.OIDC(SimpleNamespace(oidc_issuer="https://idp.example", oidc_client_id="cid",
                                    oidc_client_secret="csec", oidc_scopes="openid email"))
    monkeypatch.setattr(sso.netguard, "request", lambda *a, **k: _disc("https://other"))
    with pytest.raises(sso.SSOError) as ei:  # line 157: issuer mismatch
        oidc.discovery()
    assert "issuer does not match" in str(ei.value)

    monkeypatch.setattr(sso.netguard, "request", lambda *a, **k: (200, _disc()[1].replace(b"authorization_endpoint", b"x")))
    with pytest.raises(sso.SSOError) as ei:  # line 160: missing a required endpoint field
        oidc.discovery()
    assert "has no" in str(ei.value)


def test_exchange_url_refused_and_unreachable(tmp_path, monkeypatch):
    oidc = sso.OIDC(SimpleNamespace(oidc_issuer="https://idp.example", oidc_client_id="cid",
                                    oidc_client_secret="csec", oidc_scopes="openid email"))
    calls = {"n": 0}

    def blocked_second(*a, **k):
        calls["n"] += 1
        return _disc() if calls["n"] == 1 else (_ for _ in ()).throw(Blocked("no"))

    def oseccond_second(*a, **k):
        calls["n"] += 1
        return _disc() if calls["n"] == 1 else (_ for _ in ()).throw(OSError("down"))

    monkeypatch.setattr(sso.netguard, "request", blocked_second)
    with pytest.raises(sso.SSOError) as ei:  # lines 189-190: token endpoint Blocked
        oidc.exchange("code", "https://redir", "verifier")
    assert "refused" in str(ei.value)

    monkeypatch.setattr(sso.netguard, "request", oseccond_second)
    with pytest.raises(sso.SSOError) as ei:  # lines 191-192: token endpoint OSError
        oidc.exchange("code", "https://redir", "verifier")
    assert "unreachable" in str(ei.value)


# ---- account mapping ---------------------------------------------------------

def _auth(cfg, acc):
    return SimpleNamespace(config=cfg, accounts=acc)


def _accounts(user_by_identity=None, user_by_email=None, org_by_slug=None, create_sso_user=None, link_identity=None):
    return SimpleNamespace(user_by_identity=user_by_identity, user_by_email=user_by_email,
                           org_by_slug=org_by_slug, create_sso_user=create_sso_user, link_identity=link_identity)


def _cfg(**kw):
    base = dict(oidc_issuer="https://idp", oidc_allowed_domains=None, oidc_default_org="acme", oidc_default_role="viewer")
    base.update(kw)
    return SimpleNamespace(**base)


def test_resolve_user_requires_valid_email():
    with pytest.raises(sso.SSOError):  # line 217: no email
        sso.resolve_user(_auth(_cfg(), _accounts()), {})
    with pytest.raises(sso.SSOError):  # line 217: invalid email
        sso.resolve_user(_auth(_cfg(), _accounts()), {"email": "nope"})


def test_resolve_user_conflict_on_provision():
    def conflict(*a, **k):
        raise tenancy.Conflict()

    acc = _accounts(user_by_identity=lambda iss, sub: None, user_by_email=lambda email: None,
                    org_by_slug=lambda slug: {"id": 7} if slug else None, create_sso_user=conflict, link_identity=lambda *a, **k: None)
    with pytest.raises(sso.SSOError):  # lines 234-235: create raised Conflict
        sso.resolve_user(_auth(_cfg(), acc), {"sub": "u1", "email": "new@x.io", "email_verified": True})


# ---- flow cookie / callback --------------------------------------------------

def test_unseal_rejects_valid_mac_but_non_json_body():
    a = SimpleNamespace(secret=b"secret" * 8)
    raw = sso.b64u(b"not-json-at-all")
    mac = hmac.new(a.secret, b"oidc|" + raw.encode(), hashlib.sha256).hexdigest()
    assert sso._unseal(a, raw + "." + mac) is None  # passes the MAC check, body is not JSON (lines 255-256)


def test_callback_error_branch(tmp_path, idp, monkeypatch):
    s = make(tmp_path, idp)
    monkeypatch.setattr(sso, "_unseal", lambda a, v: {"s": "S", "n": "n", "v": "v", "next": "", "exp": time.time() + 600})
    r = s.client().get("/auth/oidc/callback?error=access_denied&state=S")  # flow valid, state matches, IdP reported an error
    assert r.status_code == 401  # line 307


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-v"]))
