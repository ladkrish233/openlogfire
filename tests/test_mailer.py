"""Tests for traceviewer.mailer: address parsing, password source, the three security modes, header injection
and SMTP errors. smtplib.SMTP / SMTP_SSL are faked with monkeypatch, so nothing here opens a socket or sleeps."""

import smtplib as _real_smtplib
import types

import pytest

from traceviewer import mailer

SMTP_KEYS = ("HOST", "PORT", "SECURITY", "USER", "PASSWORD", "PASSWORD_FILE", "FROM")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in SMTP_KEYS:
        monkeypatch.delenv(f"OPENLOGFIRE_SMTP_{k}", raising=False)


def configure(monkeypatch, **overrides):
    """Set a sane SMTP config; override any key with kwargs."""
    base = {"HOST": "smtp.example.com", "SECURITY": "starttls", "FROM": "sender@example.com"}
    base.update(overrides)
    for k, v in base.items():
        monkeypatch.setenv(f"OPENLOGFIRE_SMTP_{k}", v)


# -- fakes for smtplib -------------------------------------------------------------------------------------------
class FakeConn:
    """One recorded SMTP connection (context-manager aware)."""

    def __init__(self, name, host, port):
        self.name = name  # "SMTP" or "SMTP_SSL"
        self.host = host
        self.port = port
        self.starttls_called = False
        self.logins = []
        self.sent = []
        self.entered = self.exited = False

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, *exc):
        self.exited = True
        return False

    def starttls(self, context=None):
        self.starttls_called = True

    def login(self, user, password):
        if FakeSMTPLib.raise_on_login is not None:
            FakeSMTPLib.raise_on_login()
        self.logins.append((user, password))

    def send_message(self, msg, to_addrs=None):
        if FakeSMTPLib.raise_on_send is not None:
            FakeSMTPLib.raise_on_send()
        self.sent.append((msg, to_addrs))


class FakeSMTPLib:
    """Drop-in for the smtplib module. Records connections; hooks raise before/after connect."""

    connections = []
    raise_on_connect = None
    raise_on_login = None
    raise_on_send = None

    @classmethod
    def SMTP(cls, host, port=0, **kw):
        if cls.raise_on_connect is not None:
            cls.raise_on_connect()
        c = FakeConn("SMTP", host, port)
        cls.connections.append(c)
        return c

    @classmethod
    def SMTP_SSL(cls, host, port=0, **kw):
        if cls.raise_on_connect is not None:
            cls.raise_on_connect()
        c = FakeConn("SMTP_SSL", host, port)
        cls.connections.append(c)
        return c


@pytest.fixture
def fake_smtp(monkeypatch):
    FakeSMTPLib.connections = []
    FakeSMTPLib.raise_on_connect = None
    FakeSMTPLib.raise_on_login = None
    FakeSMTPLib.raise_on_send = None
    # A module-shaped object: has SMTP/SMTP_SSL and the real SMTPException for the except clause.
    fake = types.SimpleNamespace(SMTPException=_real_smtplib.SMTPException)
    fake.SMTP = FakeSMTPLib.SMTP
    fake.SMTP_SSL = FakeSMTPLib.SMTP_SSL
    monkeypatch.setattr(mailer, "smtplib", fake)
    return FakeSMTPLib


def last_conn(fake_smtp):
    assert fake_smtp.connections, "no SMTP connection was made"
    return fake_smtp.connections[-1]


# -- configured() -----------------------------------------------------------------------------------------------
def test_configured_reflects_the_host_env(monkeypatch):
    assert mailer.configured() is False
    monkeypatch.setenv("OPENLOGFIRE_SMTP_HOST", "")
    assert mailer.configured() is False
    monkeypatch.setenv("OPENLOGFIRE_SMTP_HOST", "  smtp.example.com  ")
    assert mailer.configured() is True


# -- parse_addresses -------------------------------------------------------------------------------------------
def test_parse_addresses_accepts_single_and_separated(monkeypatch):
    configure(monkeypatch)
    assert mailer.parse_addresses("a@b.co") == ["a@b.co"]
    assert mailer.parse_addresses("a@b.co,c@d.org") == ["a@b.co", "c@d.org"]
    assert mailer.parse_addresses("a@b.co c@d.org") == ["a@b.co", "c@d.org"]
    assert mailer.parse_addresses("a@b.co; c@d.org") == ["a@b.co", "c@d.org"]


def test_parse_addresses_rejects_empty_too_many_and_garbage(monkeypatch):
    with pytest.raises(mailer.MailError, match="at least one"):
        mailer.parse_addresses("")
    with pytest.raises(mailer.MailError, match="at least one"):
        mailer.parse_addresses("   ")
    many = ", ".join(f"u{i}@x.io" for i in range(11))
    with pytest.raises(mailer.MailError, match="at most 10"):
        mailer.parse_addresses(many)
    for bad in ("not-an-address", "a@b", "no-tld@", "Name <a@b.co>", "a@@b.co"):
        with pytest.raises(mailer.MailError):
            mailer.parse_addresses(bad)


# -- password source -------------------------------------------------------------------------------------------
def test_password_prefers_direct_env_and_reads_file(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENLOGFIRE_SMTP_PASSWORD", "from-env")
    monkeypatch.setenv("OPENLOGFIRE_SMTP_PASSWORD_FILE", str(tmp_path / "missing"))
    assert mailer._password() == "from-env"  # direct wins over a file

    monkeypatch.delenv("OPENLOGFIRE_SMTP_PASSWORD", raising=False)
    f = tmp_path / "pw.txt"
    f.write_text("  file-secret\n")
    monkeypatch.setenv("OPENLOGFIRE_SMTP_PASSWORD_FILE", str(f))
    assert mailer._password() == "file-secret"  # stripped

    f.unlink()
    with pytest.raises(mailer.MailError, match="cannot be read"):
        mailer._password()


# -- send(): configuration errors before any connection --------------------------------------------------------
def test_send_requires_a_host(monkeypatch):
    monkeypatch.delenv("OPENLOGFIRE_SMTP_HOST", raising=False)
    with pytest.raises(mailer.MailError, match="not configured"):
        mailer.send(["a@b.co"], "s", "b")


def test_send_requires_a_sender(monkeypatch, fake_smtp):
    configure(monkeypatch, FROM="", USER="")  # neither FROM nor USER -> no sender
    with pytest.raises(mailer.MailError, match="OPENLOGFIRE_SMTP_FROM"):
        mailer.send(["a@b.co"], "s", "b")
    assert fake_smtp.connections == []  # never connected


def test_send_rejects_bad_security_and_never_connects(monkeypatch, fake_smtp):
    configure(monkeypatch, SECURITY="tls")
    with pytest.raises(mailer.MailError, match="must be starttls, ssl or none"):
        mailer.send(["a@b.co"], "s", "b")
    assert fake_smtp.connections == []


# -- send(): the three security modes --------------------------------------------------------------------------
def test_starttls_uses_smtp_and_upgrades(fake_smtp, monkeypatch):
    configure(monkeypatch, USER="user", PASSWORD="pw")
    mailer.send(["a@b.co", "c@d.org"], "Hi", "body")
    c = last_conn(fake_smtp)
    assert c.name == "SMTP"  # plain SMTP, upgraded with STARTTLS
    assert c.starttls_called is True
    assert c.logins == [("user", "pw")]
    assert c.sent[0][1] == ["a@b.co", "c@d.org"]
    assert c.entered and c.exited  # used as a context manager


def test_ssl_uses_smtp_ssl_and_does_not_starttls(fake_smtp, monkeypatch):
    configure(monkeypatch, SECURITY="ssl", USER="user", PASSWORD="pw")
    mailer.send(["a@b.co"], "Hi", "body")
    c = last_conn(fake_smtp)
    assert c.name == "SMTP_SSL"
    assert c.starttls_called is False  # TLS is implicit on this connection
    assert c.logins == [("user", "pw")]


def test_none_opens_plain_smtp_without_upgrade_or_login(fake_smtp, monkeypatch):
    configure(monkeypatch, SECURITY="none")  # no USER -> no login
    mailer.send(["a@b.co"], "Hi", "body")
    c = last_conn(fake_smtp)
    assert c.name == "SMTP"
    assert c.starttls_called is False
    assert c.logins == []


# -- send(): ports ---------------------------------------------------------------------------------------------
def test_port_defaults_per_security_and_respects_explicit(fake_smtp, monkeypatch):
    for security, expected in (("starttls", 587), ("ssl", 465), ("none", 25)):
        configure(monkeypatch, SECURITY=security)
        mailer.send(["a@b.co"], "s", "b")
        assert last_conn(fake_smtp).port == expected, security

    configure(monkeypatch, SECURITY="starttls", PORT="2525")
    mailer.send(["a@b.co"], "s", "b")
    assert last_conn(fake_smtp).port == 2525


# -- send(): header injection & subject handling ---------------------------------------------------------------
def test_subject_crlf_is_flattened_not_injected(fake_smtp, monkeypatch):
    configure(monkeypatch)
    mailer.send(["a@b.co"], "subject\r\nBcc: evil@x.io", "body")
    msg = last_conn(fake_smtp).sent[0][0]
    assert msg["Subject"] == "subject  Bcc: evil@x.io"  # \r\n -> two spaces, still one Subject header
    assert msg["Bcc"] is None  # no second header was injected


def test_to_address_injection_is_rejected(monkeypatch, fake_smtp):
    configure(monkeypatch)
    with pytest.raises(mailer.MailError):
        mailer.send(["a@b.co\r\nBcc: evil@x.io"], "s", "b")
    assert fake_smtp.connections == []


def test_subject_is_truncated_to_200_chars(fake_smtp, monkeypatch):
    configure(monkeypatch)
    long_subject = "x" * 500
    mailer.send(["a@b.co"], long_subject, "body")
    assert len(last_conn(fake_smtp).sent[0][0]["Subject"]) == 200


# -- send(): SMTP errors are reported, never the password ------------------------------------------------------
def _recipients_error():
    raise _real_smtplib.SMTPRecipientsRefused({"recipient": (550, "nope")})


def _auth_error():
    raise _real_smtplib.SMTPAuthenticationError(403, "denied")


def test_send_message_failure_is_reported_without_password(fake_smtp, monkeypatch):
    configure(monkeypatch, USER="user", PASSWORD="hunter2-secret")
    FakeSMTPLib.raise_on_send = _recipients_error
    with pytest.raises(mailer.MailError) as e:
        mailer.send(["a@b.co"], "s", "b")
    assert "SMTPRecipientsRefused" in str(e.value)
    assert "hunter2-secret" not in str(e.value)


def test_login_failure_is_reported_without_password(fake_smtp, monkeypatch):
    configure(monkeypatch, USER="user", PASSWORD="hunter2-secret")
    FakeSMTPLib.raise_on_login = _auth_error
    with pytest.raises(mailer.MailError) as e:
        mailer.send(["a@b.co"], "s", "b")
    assert "SMTPAuthenticationError" in str(e.value)
    assert "hunter2-secret" not in str(e.value)


def test_connection_error_is_reported(fake_smtp, monkeypatch):
    configure(monkeypatch)
    FakeSMTPLib.raise_on_connect = lambda: (_ for _ in ()).throw(ConnectionRefusedError(111, "refused"))
    with pytest.raises(mailer.MailError) as e:
        mailer.send(["a@b.co"], "s", "b")
    assert "ConnectionRefusedError" in str(e.value)
