"""Tests for admin_cli functions: creating users, orgs, projects, tokens, retention."""

import io
import sys

import pytest

from traceviewer import tenancy
from traceviewer.admin_cli import (
    admin_create,
    project_create,
    token_create,
    project_retention,
)
from traceviewer.tenancy import Accounts, Conflict


@pytest.fixture(autouse=True)
def _fast_scrypt(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)
    monkeypatch.delenv("OPENLOGFIRE_ADMIN_PASSWORD", raising=False)


def _setup_org_project(db: str, monkeypatch) -> tuple[str, str]:
    """Create the org + project used by most tests. Returns (org_slug, project_ref)."""
    monkeypatch.setenv("OPENLOGFIRE_ADMIN_PASSWORD", "a-long-password-1")
    admin_create(db, "Boss@Example.com", "My Org")
    result = project_create(db, "my-org", "Support Bot")
    assert "created" in result
    return "my-org", "my-org/support-bot"


def test_admin_create_success(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    monkeypatch.setenv("OPENLOGFIRE_ADMIN_PASSWORD", "a-long-password-1")
    out = admin_create(db, "Boss@Example.com", "My Org")
    assert "boss@example.com" in out
    assert "My Org" in out
    assert "my-org" in out
    acc = Accounts(db)
    user = acc.authenticate("boss@example.com", "a-long-password-1")
    assert user is not None
    org = acc.org_by_slug("my-org")
    assert org is not None
    acc.close()


def test_admin_create_none_uses_email_prefix(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    monkeypatch.setenv("OPENLOGFIRE_ADMIN_PASSWORD", "a-long-password-1")
    admin_create(db, "test@example.com", None)
    acc = Accounts(db)
    org = acc.org_by_slug("test")
    assert org is not None and org["name"] == "test"
    acc.close()


def test_admin_create_second_org_same_user(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    monkeypatch.setenv("OPENLOGFIRE_ADMIN_PASSWORD", "first-password-1")
    admin_create(db, "user@test.com", "First Org")
    # Second call: same email, different org name — creates second org without changing password
    admin_create(db, "user@test.com", "Second Org")
    acc = Accounts(db)
    assert acc.authenticate("user@test.com", "first-password-1") is not None
    o1 = acc.org_by_slug("first-org")
    o2 = acc.org_by_slug("second-org")
    assert o1 is not None and o2 is not None
    acc.close()


def test_admin_create_no_password_non_tty_raises_conflict(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    with pytest.raises(Conflict) as exc:
        admin_create(db, "new@test.com", "Some Org")
    assert "OPENLOGFIRE_ADMIN_PASSWORD" in str(exc.value)


def test_admin_create_short_password_raises_conflict(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    monkeypatch.setenv("OPENLOGFIRE_ADMIN_PASSWORD", "short")
    with pytest.raises(Conflict):
        admin_create(db, "user@test.com", "Org")


@pytest.mark.parametrize(
    "bad_days,bad_error_days",
    [(0, None), (None, 0), (-1, 5), (5, -1)],
)
def test_admin_project_retention_bad_values(tmp_path, bad_days, bad_error_days, monkeypatch):
    db = str(tmp_path / "t.db")
    _setup_org_project(db, monkeypatch)
    org_slug, project_ref = "my-org", "my-org/support-bot"
    acc = Accounts(db)
    with pytest.raises(Conflict) as exc:
        project_retention(db, project_ref, bad_days, bad_error_days)
    assert "at least 1" in str(exc.value)
    # Verify values unchanged (default)
    with acc._store.catalog() as c:
        row = c.execute(
            "SELECT retention_days, retention_error_days FROM projects WHERE slug = ?",
            ("support-bot",),
        ).fetchone()
    assert tuple(row) == (None, None)
    acc.close()


def test_project_create_success_and_unknown_org(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    monkeypatch.setenv("OPENLOGFIRE_ADMIN_PASSWORD", "a-long-password-1")
    admin_create(db, "Boss@Example.com", "My Org")
    out = project_create(db, "my-org", "Support Bot")
    assert "project my-org/support-bot created" == out
    acc = Accounts(db)
    o = acc.org_by_slug("my-org")
    p = acc.project(o["id"], "support-bot")
    assert p is not None
    acc.close()

    # Unknown org
    with pytest.raises(Conflict) as exc:
        project_create(db, "nonexistent", "X")
    assert "unknown organization" in str(exc.value)


def test_project_create_duplicate_raises_conflict(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    monkeypatch.setenv("OPENLOGFIRE_ADMIN_PASSWORD", "a-long-password-1")
    admin_create(db, "Boss@Example.com", "My Org")
    project_create(db, "my-org", "Dup Project")
    with pytest.raises(Conflict):
        project_create(db, "my-org", "Dup Project")


def test_token_create_write_and_read(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    _setup_org_project(db, monkeypatch)
    acc = Accounts(db)

    # Write token
    wtok = token_create(db, "my-org/support-bot", False, "ci")
    assert wtok.startswith("olf_w_")
    row = acc.lookup_token(wtok, "write")
    assert row is not None

    # Read token
    rtok = token_create(db, "my-org/support-bot", True, "read")
    assert rtok.startswith("olf_r_")
    row = acc.lookup_token(rtok, "read")
    assert row is not None

    # Read token NOT accepted for write
    assert acc.lookup_token(rtok, "write") is None
    # Write token NOT accepted for read (symmetry)
    assert acc.lookup_token(wtok, "read") is None
    acc.close()


@pytest.mark.parametrize(
    "project_ref",
    ["support-bot", "unknownorg/myproj", "my-org/noproj"],
)
def test_token_create_bad_project_raises_conflict(tmp_path, project_ref, monkeypatch):
    db = str(tmp_path / "t.db")
    monkeypatch.setenv("OPENLOGFIRE_ADMIN_PASSWORD", "a-long-password-1")
    admin_create(db, "Boss@Example.com", "My Org")
    project_create(db, "my-org", "Support Bot")
    with pytest.raises(Conflict) as exc:
        token_create(db, project_ref, False, "ci")
    assert "unknown project" in str(exc.value)


def test_project_retention_sets_values(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    _setup_org_project(db, monkeypatch)
    out = project_retention(db, "my-org/support-bot", 7, 30)
    assert "retention 7 days, errors 30 days" in out
    acc = Accounts(db)
    with acc._store.catalog() as c:
        row = c.execute(
            "SELECT retention_days, retention_error_days FROM projects WHERE slug = ?",
            ("support-bot",),
        ).fetchone()
    assert tuple(row) == (7, 30)

    # Defaults when both None
    out2 = project_retention(db, "my-org/support-bot", None, None)
    assert out2 == "project my-org/support-bot: retention default days, errors default days"
    with acc._store.catalog() as c:
        row2 = c.execute(
            "SELECT retention_days, retention_error_days FROM projects WHERE slug = ?",
            ("support-bot",),
        ).fetchone()
    assert tuple(row2) == (None, None)
    acc.close()


def test_project_retention_invalid_zero_leaves_values(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    _setup_org_project(db, monkeypatch)
    # First set valid values
    project_retention(db, "my-org/support-bot", 7, 30)
    acc = Accounts(db)

    # Try bad days (0)
    with pytest.raises(Conflict) as exc:
        project_retention(db, "my-org/support-bot", 0, None)
    assert "at least 1" in str(exc.value)

    with acc._store.catalog() as c:
        row = c.execute(
            "SELECT retention_days, retention_error_days FROM projects WHERE slug = ?",
            ("support-bot",),
        ).fetchone()
    # Original (7,30) should still be intact because the bad call raised before mutation
    assert tuple(row) == (7, 30)

    # Try bad error_days (-5)
    with pytest.raises(Conflict):
        project_retention(db, "my-org/support-bot", None, -5)
    with acc._store.catalog() as c:
        row2 = c.execute(
            "SELECT retention_days, retention_error_days FROM projects WHERE slug = ?",
            ("support-bot",),
        ).fetchone()
    assert tuple(row2) == (7, 30)
    acc.close()


def test_project_retention_max_bytes(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    _setup_org_project(db, monkeypatch)
    out = project_retention(db, "my-org/support-bot", 7, 30, 2048)
    assert "cap 2048 bytes" in out
    acc = Accounts(db)
    with acc._store.catalog() as c:
        pid = c.execute("SELECT id FROM projects WHERE slug = ?", ("support-bot",)).fetchone()[0]
    assert acc._store.project_retention(pid) == (7, 30, 2048)
    # setting retention again without --max-bytes clears the cap (set_project_retention replaces all values)
    project_retention(db, "my-org/support-bot", 7, 30)
    assert acc._store.project_retention(pid) == (7, 30, None)
    acc.close()


def test_project_retention_bad_max_bytes_leaves_values(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    _setup_org_project(db, monkeypatch)
    project_retention(db, "my-org/support-bot", 7, 30, 2048)
    acc = Accounts(db)
    with pytest.raises(Conflict) as exc:
        project_retention(db, "my-org/support-bot", 7, 30, 0)
    assert "at least 1" in str(exc.value)
    with acc._store.catalog() as c:
        pid = c.execute("SELECT id FROM projects WHERE slug = ?", ("support-bot",)).fetchone()[0]
    assert acc._store.project_retention(pid) == (7, 30, 2048)
    acc.close()
