"""`openlogfire.cli.main`: exit codes and stdout, with the viewer and the traceviewer server faked."""

import os

import pytest

from openlogfire import cli, _viewer
from traceviewer import tenancy as tenancy_mod

STATE = {"ui_port": 8765, "ingest_port": 4318, "db_path": "/x/t.db"}


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.delenv("OPENLOGFIRE_ADMIN_PASSWORD", raising=False)
    monkeypatch.setattr(tenancy_mod, "SCRYPT_N", 2**10)
    monkeypatch.setattr(_viewer, "data_dir", lambda: tmp_path)


def _running(monkeypatch):
    monkeypatch.setattr(cli._viewer, "read_state", lambda: dict(STATE))
    monkeypatch.setattr(cli._viewer, "healthz_pid", lambda port: 4242)
    monkeypatch.setattr(cli._viewer, "ui_url", lambda state: "http://127.0.0.1:8765")


def _admin(monkeypatch):
    monkeypatch.setenv("OPENLOGFIRE_ADMIN_PASSWORD", "a-long-password-1")
    assert cli.main(["admin", "create", "--email", "boss@example.com", "--org", "My Org"]) == 0


def _setup(monkeypatch, capsys):
    _admin(monkeypatch)
    assert cli.main(["project", "create", "Support Bot", "--org", "my-org"]) == 0
    capsys.readouterr()


@pytest.mark.parametrize(
    "outcome,line",
    [("stopped", "openlogfire viewer stopped (data kept)"),
     ("not-running", "openlogfire viewer is not running")],
)
def test_stop(monkeypatch, capsys, outcome, line):
    monkeypatch.setattr(cli._viewer, "stop_viewer", lambda: outcome)
    assert cli.main(["stop"]) == 0
    assert capsys.readouterr().out.strip() == line


def test_status_no_state(monkeypatch, capsys):
    monkeypatch.setattr(cli._viewer, "read_state", lambda: None)
    assert cli.main(["status"]) == 1
    out = capsys.readouterr().out
    assert "not running" in out and "data dir" in out


def test_status_state_but_dead(monkeypatch, capsys):
    monkeypatch.setattr(cli._viewer, "read_state", lambda: dict(STATE))
    monkeypatch.setattr(cli._viewer, "healthz_pid", lambda port: None)
    assert cli.main(["status"]) == 1
    out = capsys.readouterr().out
    assert "not running" in out and "/x/t.db" in out


def test_status_running(monkeypatch, capsys):
    _running(monkeypatch)
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "running" in out and "4242" in out and "4318" in out


def test_open_not_running(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(cli.webbrowser, "open", calls.append)
    monkeypatch.setattr(cli._viewer, "read_state", lambda: None)
    assert cli.main(["open"]) == 1
    assert capsys.readouterr().out.strip() == "openlogfire viewer is not running"
    assert not calls


def test_open_running(monkeypatch):
    _running(monkeypatch)
    calls = []
    monkeypatch.setattr(cli.webbrowser, "open", calls.append)
    assert cli.main(["open"]) == 0
    assert calls == ["http://127.0.0.1:8765"]


def test_admin_create(monkeypatch, capsys):
    monkeypatch.setenv("OPENLOGFIRE_ADMIN_PASSWORD", "a-long-password-1")
    assert cli.main(["admin", "create", "--email", "boss@example.com", "--org", "My Org"]) == 0
    assert "boss@example.com" in capsys.readouterr().out


def test_project_create(monkeypatch, capsys):
    _admin(monkeypatch)
    capsys.readouterr()
    assert cli.main(["project", "create", "Support Bot", "--org", "my-org"]) == 0
    assert capsys.readouterr().out.strip() == "project my-org/support-bot created"


def test_project_create_unknown_org(monkeypatch, capsys):
    _setup(monkeypatch, capsys)
    assert cli.main(["project", "create", "X", "--org", "nosuch"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("error:") and "unknown organization" in err


@pytest.mark.parametrize("extra,prefix", [([], "olf_w_"), (["--read"], "olf_r_")])
def test_token_create(monkeypatch, capsys, extra, prefix):
    _setup(monkeypatch, capsys)
    assert cli.main(["token", "create", "--project", "my-org/support-bot"] + extra) == 0
    assert capsys.readouterr().out.strip().startswith(prefix)


def test_token_create_unknown_project(monkeypatch, capsys):
    _setup(monkeypatch, capsys)
    assert cli.main(["token", "create", "--project", "nosuch/x"]) == 1
    assert "error:" in capsys.readouterr().err


def test_project_retention(monkeypatch, capsys):
    _setup(monkeypatch, capsys)
    assert cli.main(["project", "retention", "my-org/support-bot", "--days", "7", "--error-days", "30"]) == 0
    assert "retention 7 days, errors 30 days" in capsys.readouterr().out


def test_project_retention_zero_days(monkeypatch, capsys):
    _setup(monkeypatch, capsys)
    assert cli.main(["project", "retention", "my-org/support-bot", "--days", "0"]) == 1
    assert "at least 1" in capsys.readouterr().err


def test_project_retention_max_bytes(monkeypatch, capsys):
    _setup(monkeypatch, capsys)
    assert cli.main(["project", "retention", "my-org/support-bot", "--days", "7", "--max-bytes", "2048"]) == 0
    out = capsys.readouterr().out
    assert "retention 7 days, errors default days" in out
    assert "cap 2048 bytes" in out


def test_storage_commands_pass_through(monkeypatch):
    import traceviewer.__main__ as tvmain

    calls = []
    monkeypatch.setattr(tvmain, "main", lambda argv: calls.append(argv) or 0)
    assert cli.main(["migrate-storage", "--delete-backup"]) == 0
    assert cli.main(["rebuild-rollups"]) == 0
    assert calls == [["migrate-storage", "--delete-backup"], ["rebuild-rollups"]]


def test_serve_auth(monkeypatch):
    import traceviewer.__main__ as tvmain

    for var in ("OPENLOGFIRE_AUTH", "OTLP_LISTEN_ADDR", "UI_LISTEN_ADDR"):
        monkeypatch.setenv(var, "x")  # setenv first, so teardown removes what cli.main() sets (delenv alone restores nothing)
        monkeypatch.delenv(var)
    calls = []
    monkeypatch.setattr(tvmain, "main", lambda argv: calls.append(argv) or 7)
    assert cli.main(["serve", "--auth"]) == 7
    assert os.environ["OPENLOGFIRE_AUTH"] == "1"
    assert calls == [["serve"]]


def test_no_command_exits():
    with pytest.raises(SystemExit):
        cli.main([])
