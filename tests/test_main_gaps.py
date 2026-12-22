"""Coverage gaps in traceviewer.__main__ not exercised by tests/test_cli.py: the background cleanup loop, the real
UvicornServer (serve/should_exit), the --auth flag and its server-mode bootstrap branch, migrate-storage and
rebuild-rollups, and the __main__ script guard. No real server starts (uvicorn is faked) and no network is touched."""

import logging
import os
import subprocess
import sys
from pathlib import Path
import threading
import time
import types

from traceviewer import admin_cli
from traceviewer.__main__ import main, start_cleanup_loop, UvicornServer
from traceviewer.config import load_config


class _FakeServer:
    """Stand-in for UvicornServer so serve() is bypassed (never starts uvicorn)."""

    def __init__(self):
        self.served_config = None

    def serve(self, config):
        self.served_config = config


# -- the --auth flag and server-mode bootstrap branch -----------------------------------------------------------------

def test_auth_flag_sets_env_and_prints_bootstrap(monkeypatch, tmp_path, capsys):
    # `serve --auth` sets OPENLOGFIRE_AUTH=1 (which load_config then reads), and in server mode runs the admin
    # bootstrap, printing any message it returns. No real server: a fake server is passed in. main() writes
    # OPENLOGFIRE_AUTH directly to os.environ (line 103), so capture/restore the true pre-test state by hand rather
    # than via monkeypatch -- otherwise teardown would re-add the value main() injected and leak it into later tests.
    had_auth = "OPENLOGFIRE_AUTH" in os.environ
    orig_auth = os.environ.get("OPENLOGFIRE_AUTH")
    os.environ.pop("OPENLOGFIRE_AUTH", None)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "a.db"))
    monkeypatch.setattr(admin_cli, "bootstrap", lambda db_path: "bootstrapped ok")

    server = _FakeServer()
    exit_code = main(["serve", "--auth"], server=server)

    assert exit_code == 0
    assert server.served_config is not None            # dispatch reached the serve branch (106-112)
    assert os.environ["OPENLOGFIRE_AUTH"] == "1"        # line 103: --auth flips server mode on
    out = capsys.readouterr().out                      # lines 108, 110-111: bootstrap import + print(msg)
    assert "bootstrapped ok" in out

    os.environ["OPENLOGFIRE_AUTH"] = orig_auth if had_auth else ""  # restore exact pre-test state (no-op value if absent)
    if not had_auth:
        os.environ.pop("OPENLOGFIRE_AUTH", None)


# -- migrate-storage and rebuild-rollups ------------------------------------------------------------------------------

def test_migrate_storage_command(monkeypatch, tmp_path, capsys):
    # migrate-storage opens the store and reports whether anything moved; a fresh db is already partitioned.
    monkeypatch.setenv("DB_PATH", str(tmp_path / "m.db"))
    exit_code = main(["migrate-storage"])
    assert exit_code == 0                                # lines 119-122
    assert "partitioned layout" in capsys.readouterr().out


def test_rebuild_rollups_command(monkeypatch, tmp_path, capsys):
    # rebuild-rollups recomputes rollup rows and reports the count.
    monkeypatch.setenv("DB_PATH", str(tmp_path / "r.db"))
    exit_code = main(["rebuild-rollups"])
    assert exit_code == 0                                # lines 124-127
    out = capsys.readouterr().out
    assert "rebuilt" in out and "rollup rows" in out


# -- the background cleanup loop --------------------------------------------------------------------------------------

def test_start_cleanup_loop_runs_and_logs_errors(monkeypatch, tmp_path, caplog):
    # The loop runs retention until stopped; an error in one interval is logged, never fatal (lines 48-58).
    monkeypatch.setenv("DB_PATH", str(tmp_path / "loop.db"))
    config = load_config()

    calls = {"n": 0}

    def boom(cfg):
        calls["n"] += 1
        raise RuntimeError("cleanup blew up")

    monkeypatch.setattr("traceviewer.__main__.run_cleanup", boom)

    stop = threading.Event()
    thread = start_cleanup_loop(config, stop, interval=0.01)
    for _ in range(3000):                                    # wait until at least one interval has run (and errored)
        if calls["n"] >= 1:
            break
        time.sleep(0.01)
    stop.set()
    thread.join(timeout=5)

    assert calls["n"] >= 1                                 # line 51: loop invoked retention
    assert not thread.is_alive()                           # lines 54, 56-58: stop.wait ends the loop, thread exits
    assert "cleanup failed" in caplog.text                 # line 53: error is logged, not raised


# -- cleanup command + run_cleanup ------------------------------------------------------------------------------------

def test_cleanup_command_runs_retention(monkeypatch, tmp_path, caplog):
    # cleanup runs the real retention path: Store.cleanup then purge_jobs (lines 36-40) and returns 0 (116-117).
    monkeypatch.setenv("DB_PATH", str(tmp_path / "c.db"))
    caplog.set_level(logging.INFO, logger="traceviewer")
    exit_code = main(["cleanup"])
    assert exit_code == 0                                # lines 116-117: cleanup branch
    assert "deleted" in caplog.text                      # line 39: run_cleanup logs the span count


# -- UvicornServer.should_exit ----------------------------------------------------------------------------------------

def test_should_exit_marks_all_servers():
    # should_exit flips every running server so they shut down (lines 64-69).
    class _One:
        def __init__(self):
            self.should_exit = False

    server = UvicornServer()
    server.servers = [_One(), _One()]
    server.should_exit()
    assert all(s.should_exit for s in server.servers)


# -- UvicornServer.serve (uvicorn faked, no real server) --------------------------------------------------------------

def test_serve_starts_both_apps_then_stops(monkeypatch, tmp_path):
    # serve builds the UI + OTLP servers, starts the cleanup loop, runs OTLP in a thread and blocks on the UI;
    # when the UI returns it tears everything down. uvicorn is faked so nothing binds a port.
    monkeypatch.setenv("DB_PATH", str(tmp_path / "srv.db"))
    config = load_config()

    class _FakeUvicornApp:
        def __init__(self, *a, **k):
            self.should_exit = False

        def run(self):
            pass

    fake_uvicorn = types.ModuleType("uvicorn")
    fake_uvicorn.Server = _FakeUvicornApp
    fake_uvicorn.Config = lambda *a, **k: None
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)   # serve() does `import uvicorn` locally (line 72)

    monkeypatch.setattr("traceviewer.__main__.Ingestor", lambda *a, **k: object())        # line 74
    monkeypatch.setattr("traceviewer.__main__.create_app", lambda *a, **k: object())       # line 75
    monkeypatch.setattr("traceviewer.__main__.create_otlp_app", lambda *a, **k: object())  # line 77

    cleanup_calls = {"n": 0}

    def record_cleanup(cfg, stop, interval=3600):
        cleanup_calls["n"] += 1

    monkeypatch.setattr("traceviewer.__main__.start_cleanup_loop", record_cleanup)  # line 81

    server = UvicornServer()
    server.serve(config)

    assert len(server.servers) == 2                       # line 79: UI + OTLP both created
    assert cleanup_calls["n"] == 1                        # line 81: background loop started once
    assert server.servers[1].should_exit is True          # line 87: finally tears down the OTLP server


# -- the defensive fallthrough --------------------------------------------------------------------------------------

def test_unknown_command_returns_1(monkeypatch):
    # Defensive branch: if dispatch ever sees a command none of the four handlers recognise, main returns 1 (line 129).
    class _Args:
        command = "nope"

    class _Parser:
        def parse_args(self, argv=None):
            return _Args()

    monkeypatch.setattr("traceviewer.__main__.build_parser", lambda *a, **k: _Parser())
    exit_code = main([])
    assert exit_code == 1                                # line 129: unrecognised command falls through


# -- the __main__ script guard ----------------------------------------------------------------------------------------

def test_entrypoint_runs_as_script(tmp_path):
    # Running the module as a script executes the `raise SystemExit(main())` guard (line 133). cleanup starts no
    # server, so this needs neither uvicorn nor network. PYTHONPATH=src lets the child import traceviewer.
    env = dict(os.environ)
    env["DB_PATH"] = str(tmp_path / "guard.db")
    env.pop("OPENLOGFIRE_AUTH", None)
    src = str(Path(__file__).parent.parent / "src")
    kept = [x for x in env.get("PYTHONPATH", "").split(os.pathsep) if x]
    if src not in kept:
        kept.append(src)
    env["PYTHONPATH"] = os.pathsep.join(kept)
    proc = subprocess.run([sys.executable, "-m", "traceviewer.__main__", "cleanup"],
                          env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0                           # SystemExit(main()) -> 0 (lines 132-133)
