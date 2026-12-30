"""Local viewer auto-start: spawn decision, detach kwargs, ports, locality, links, quiet, never raises."""

import io
import json
import socket
import subprocess
import sys

import pytest

pytest.importorskip("opentelemetry.sdk")
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from openlogfire import _core, _viewer


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    for k in ("OPENLOGFIRE_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT", "OPENLOGFIRE_QUIET", "OPENLOGFIRE_UI_URL",
              "OPENLOGFIRE_LOCAL_VIEWER", "OPENLOGFIRE_UI_PORT", "OPENLOGFIRE_INGEST_PORT", "OPENLOGFIRE_TRACE_LINKS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    monkeypatch.setattr(_core, "_provider", None)
    monkeypatch.setattr("opentelemetry.trace.set_tracer_provider", lambda p: None)
    return tmp_path


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --- locality -------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("url,local", [
    ("http://localhost:4318/v1/traces", True), ("http://127.0.0.1:9/v1/traces", True),
    ("http://[::1]:4318/v1/traces", True), ("http://otel.example.com:4318/v1/traces", False),
    ("http://10.0.0.5:4318/v1/traces", False), ("http://localhost.evil.com:4318", False)])
def test_is_local(url, local):
    assert _viewer.is_local(url) is local


# --- data dir -------------------------------------------------------------------------------------------------
@pytest.mark.skipif(sys.platform == "win32", reason="the POSIX data dir; Windows uses %LOCALAPPDATA%")
def test_data_dir_posix(home, monkeypatch):
    monkeypatch.setattr(_viewer, "is_windows", lambda: False)
    assert _viewer.data_dir() == home / ".local" / "share" / "openlogfire"


def test_data_dir_windows(home, monkeypatch):
    monkeypatch.setattr(_viewer, "is_windows", lambda: True)
    assert _viewer.data_dir() == home / "lad" / "openlogfire"


# --- detach kwargs --------------------------------------------------------------------------------------------
def test_popen_kwargs_posix(monkeypatch):
    monkeypatch.setattr(_viewer, "is_windows", lambda: False)
    kw = _viewer.detach_kwargs()
    assert kw == {"start_new_session": True}


def test_popen_kwargs_windows(monkeypatch):
    monkeypatch.setattr(_viewer, "is_windows", lambda: True)
    monkeypatch.setattr(subprocess, "DETACHED_PROCESS", 8, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000, raising=False)
    # out of the parent's job object, so `uv run` / a dev reloader closing its job does not kill the viewer
    assert _viewer.detach_kwargs() == {"creationflags": 8 | 0x200 | 0x08000000 | 0x01000000}
    assert _viewer.detach_kwargs(breakaway=False) == {"creationflags": 8 | 0x200 | 0x08000000}


def test_spawn_retries_inside_the_job_when_breakaway_is_refused_and_logs_failures(monkeypatch, tmp_path):
    monkeypatch.setattr(_viewer, "_dir", lambda: tmp_path)
    monkeypatch.setattr(_viewer, "read_state", lambda: None)
    monkeypatch.setattr(_viewer, "port_open", lambda *a: False)
    monkeypatch.setattr(_viewer, "wait_healthy", lambda port: 4242)
    monkeypatch.setattr(_viewer, "write_state", lambda st: None)
    seen = []

    def popen(cmd, **kw):
        seen.append(kw)
        if len(seen) == 1:
            raise PermissionError("access denied")  # a job object that forbids breakaway
        return object()
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(_viewer, "detach_kwargs", lambda breakaway=True: {"b": breakaway})
    assert _viewer._spawn_or_reuse("http://127.0.0.1:4318/v1/traces").startswith("http://127.0.0.1:")
    assert [k["b"] for k in seen] == [True, False]
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: (_ for _ in ()).throw(OSError("no python")))
    assert _viewer._spawn_or_reuse("http://127.0.0.1:4318/v1/traces") is None
    assert "could not start the viewer: OSError: no python" in (tmp_path / "viewer.log").read_text()


# --- ports ----------------------------------------------------------------------------------------------------
def test_pick_ui_port_prefers_default_then_next_free():
    busy = socket.socket()
    busy.bind(("127.0.0.1", 0))
    busy.listen()
    p = busy.getsockname()[1]
    try:
        nxt = _viewer.pick_ui_port(start=p)
        assert nxt != p and p < nxt <= p + 20
    finally:
        busy.close()
    assert _viewer.pick_ui_port(start=p) == p


def test_ui_port_env_override(monkeypatch):
    monkeypatch.setenv("OPENLOGFIRE_UI_PORT", "12345")
    assert _viewer.pick_ui_port() == 12345


def test_ingest_port_env_sets_default_endpoint(monkeypatch):
    monkeypatch.setenv("OPENLOGFIRE_INGEST_PORT", "14318")
    assert _core.resolve_endpoint() == "http://localhost:14318/v1/traces"


# --- spawn decision -------------------------------------------------------------------------------------------
class FakePopen:
    calls: list = []

    def __init__(self, args, **kw):
        FakePopen.calls.append((args, kw))
        self.pid = 4242


@pytest.fixture
def spawn(monkeypatch):
    FakePopen.calls = []
    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    monkeypatch.setattr(_viewer, "wait_healthy", lambda ui_port, timeout=8.0: 4242)
    return FakePopen


def test_spawns_detached_viewer_on_default_endpoint(spawn, home, monkeypatch):
    monkeypatch.setattr(_viewer, "port_open", lambda host, port: False)
    monkeypatch.setattr(_viewer, "pick_ui_port", lambda start=8765: 8765)
    url = _viewer.ensure_viewer("http://localhost:4318/v1/traces")
    assert url == "http://127.0.0.1:8765"
    (args, kw), = spawn.calls
    assert args == [sys.executable, "-m", "traceviewer", "serve"]
    assert kw["env"]["OTLP_LISTEN_ADDR"] == "127.0.0.1:4318"
    assert kw["env"]["UI_LISTEN_ADDR"] == "127.0.0.1:8765"
    assert kw["env"]["DB_PATH"] == str(_viewer.data_dir() / "traces.db")
    assert all(kw[k] == v for k, v in _viewer.detach_kwargs().items()) and kw["stdin"] == subprocess.DEVNULL  # new session / detached process
    state = json.loads((_viewer.data_dir() / "state.json").read_text())
    assert state["pid"] == 4242 and state["ingest_port"] == 4318 and state["ui_port"] == 8765


def test_no_spawn_for_remote_endpoint(spawn):
    assert _viewer.ensure_viewer("http://otel.example.com:4318/v1/traces") is None
    assert spawn.calls == []


def test_no_spawn_when_ingest_port_taken_by_someone_else(spawn, monkeypatch):
    monkeypatch.setattr(_viewer, "port_open", lambda host, port: True)
    assert _viewer.ensure_viewer("http://localhost:4318/v1/traces") is None
    assert spawn.calls == []


def test_reuses_healthy_viewer_of_ours(spawn, monkeypatch):
    _viewer.write_state({"pid": 7, "ingest_port": 4318, "ui_port": 8766, "db_path": "x"})
    monkeypatch.setattr(_viewer, "healthz_pid", lambda port: 7)
    assert _viewer.ensure_viewer("http://localhost:4318/v1/traces") == "http://127.0.0.1:8766"
    assert spawn.calls == []


def test_launcher_pid_mismatch_uses_real_pid(monkeypatch, home, capsys):
    """Windows venv launcher: Popen.pid (100) is the launcher, /healthz reports the real interpreter (200)."""
    class Launcher(FakePopen):
        def __init__(self, args, **kw):
            super().__init__(args, **kw)
            self.pid = 100
    monkeypatch.setattr(subprocess, "Popen", Launcher)
    monkeypatch.setattr(_viewer, "port_open", lambda host, port: False)
    monkeypatch.setattr(_viewer, "pick_ui_port", lambda start=8765: 8765)
    monkeypatch.setattr(_viewer, "healthz_pid", lambda port: 200)
    assert _viewer.ensure_viewer("http://localhost:4318/v1/traces") == "http://127.0.0.1:8765"
    assert _viewer.read_state()["pid"] == 200
    assert capsys.readouterr().err == ""


def test_stale_state_with_wrong_pid_is_reused_and_repaired(spawn, monkeypatch):
    _viewer.write_state({"pid": 7, "ingest_port": 4318, "ui_port": 8766, "db_path": "x"})
    monkeypatch.setattr(_viewer, "healthz_pid", lambda port: 99)
    assert _viewer.ensure_viewer("http://localhost:4318/v1/traces") == "http://127.0.0.1:8766"
    assert spawn.calls == [] and _viewer.read_state()["pid"] == 99


def test_adopts_running_viewer_without_state(spawn, home, monkeypatch):
    monkeypatch.setattr(_viewer, "port_open", lambda host, port: True)
    monkeypatch.setattr(_viewer, "healthz_pid", lambda port: 55 if port == 8765 else None)
    assert _viewer.ensure_viewer("http://localhost:4318/v1/traces") == "http://127.0.0.1:8765"
    assert spawn.calls == []
    st = _viewer.read_state()
    assert st == {"pid": 55, "ingest_port": 4318, "ui_port": 8765, "db_path": str(_viewer.data_dir() / "traces.db")}


def test_foreign_ingest_server_no_spawn_no_print(spawn, monkeypatch, capsys):
    monkeypatch.setattr(_viewer, "port_open", lambda host, port: True)
    monkeypatch.setattr(_viewer, "healthz_pid", lambda port: None)
    assert _viewer.ensure_viewer("http://localhost:4318/v1/traces") is None
    assert spawn.calls == [] and capsys.readouterr().err == "" and _viewer.read_state() is None


def test_wait_healthy_slow_start(monkeypatch):
    t = [0.0]
    monkeypatch.setattr(_viewer.time, "monotonic", lambda: t[0])
    monkeypatch.setattr(_viewer.time, "sleep", lambda d: t.__setitem__(0, t[0] + d))
    monkeypatch.setattr(_viewer, "healthz_pid", lambda port: 200 if t[0] >= 1.5 else None)
    assert _viewer.wait_healthy(8765) == 200
    monkeypatch.setattr(_viewer, "healthz_pid", lambda port: None)
    assert _viewer.wait_healthy(8765, timeout=0.5) is None


def test_ensure_viewer_never_raises(monkeypatch, capsys):
    def boom(*a, **k):
        raise OSError("no")
    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(_viewer, "port_open", lambda host, port: False)
    assert _viewer.ensure_viewer("http://localhost:4318/v1/traces") is None


def test_unhealthy_after_spawn_returns_none(spawn, monkeypatch):
    monkeypatch.setattr(_viewer, "wait_healthy", lambda ui_port, timeout=8.0: None)
    monkeypatch.setattr(_viewer, "port_open", lambda host, port: False)
    assert _viewer.ensure_viewer("http://localhost:4318/v1/traces") is None


# --- stop ------------------------------------------------------------------------------------------------------
def test_stop_kills_verified_pid_and_keeps_db(monkeypatch, home):
    killed = []
    seq = iter([200, None])
    monkeypatch.setattr(_viewer.os, "kill", lambda pid, sig: killed.append(pid))
    db = _viewer.data_dir() / "traces.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_text("x")
    _viewer.write_state({"pid": 7, "ingest_port": 1, "ui_port": 2, "db_path": str(db)})
    monkeypatch.setattr(_viewer, "healthz_pid", lambda port: next(seq, None))
    assert _viewer.stop_viewer() == "stopped"
    assert killed == [200] and _viewer.read_state() is None and db.exists()


def test_stop_without_state():
    assert _viewer.stop_viewer() == "not-running"


def test_stop_when_nothing_answers_kills_nothing(monkeypatch):
    killed = []
    monkeypatch.setattr(_viewer.os, "kill", lambda pid, sig: killed.append(pid))
    _viewer.write_state({"pid": 7, "ingest_port": 1, "ui_port": 2, "db_path": "x"})
    monkeypatch.setattr(_viewer, "healthz_pid", lambda port: None)
    assert _viewer.stop_viewer() == "not-running" and killed == []


# --- links + configure ----------------------------------------------------------------------------------------
def provider_with_links(stream, **kw):
    exp = InMemorySpanExporter()
    prov = TracerProvider()
    prov.add_span_processor(_core._link_processor("http://127.0.0.1:8765", stream, **kw))
    prov.add_span_processor(SimpleSpanProcessor(exp))
    return prov


def test_root_span_end_prints_trace_link_once_per_trace():
    out = io.StringIO()
    t = provider_with_links(out).get_tracer("t")
    with t.start_as_current_span("root") as root:
        with t.start_as_current_span("child"):
            pass
    with t.start_as_current_span("root2"):
        pass
    tid = format(root.get_span_context().trace_id, "032x")
    lines = out.getvalue().splitlines()
    assert lines[0] == f"openlogfire trace URL: http://127.0.0.1:8765/traces/{tid}"
    assert len(lines) == 2 and lines[0] != lines[1]  # child printed nothing


def test_link_processor_never_raises():
    class Bad:
        def write(self, s):
            raise ValueError

        def flush(self):
            pass
    t = provider_with_links(Bad()).get_tracer("t")
    with t.start_as_current_span("root"):
        pass


def fake_endpoint_env(monkeypatch, ui=None):
    monkeypatch.setattr(_viewer, "ensure_viewer", lambda endpoint: ui)
    monkeypatch.setattr(_core, "_exporter", lambda endpoint: InMemorySpanExporter())


def test_configure_prints_viewer_url_on_every_run(monkeypatch, capsys):
    fake_endpoint_env(monkeypatch, "http://127.0.0.1:8765")
    _core.configure()
    assert capsys.readouterr().err.splitlines() == ["openlogfire viewer URL: http://127.0.0.1:8765"]


def test_configure_quiet_prints_nothing(monkeypatch, capsys):
    fake_endpoint_env(monkeypatch, "http://127.0.0.1:8765")
    monkeypatch.setenv("OPENLOGFIRE_QUIET", "1")
    _core.configure(trace_links=True)
    assert capsys.readouterr().err == ""


def test_configure_failed_start_prints_one_hint_line(monkeypatch, capsys):
    fake_endpoint_env(monkeypatch, None)
    monkeypatch.setattr(_viewer, "port_open", lambda host, port: False)
    _core.configure()
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 1 and err[0].startswith("openlogfire: could not start the local viewer")


def test_configure_foreign_ingest_listener_prints_nothing(monkeypatch, capsys):
    fake_endpoint_env(monkeypatch, None)  # e.g. a Docker viewer already owns 4318
    monkeypatch.setattr(_viewer, "port_open", lambda host, port: True)
    _core.configure()
    assert capsys.readouterr().err == ""


def test_ui_url_param_wins_and_no_spawn_for_remote(monkeypatch, capsys):
    monkeypatch.setattr(_core, "_exporter", lambda endpoint: InMemorySpanExporter())
    called = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: called.append(1))
    _core.configure(endpoint="http://remote.example.com:4318", ui_url="https://view.example.com/")
    assert capsys.readouterr().err.strip() == "openlogfire viewer URL: https://view.example.com"
    assert called == []


def test_local_viewer_false_does_not_spawn(monkeypatch, capsys):
    monkeypatch.setattr(_core, "_exporter", lambda endpoint: InMemorySpanExporter())
    monkeypatch.setattr(_viewer, "ensure_viewer", lambda endpoint: pytest.fail("spawned"))
    _core.configure(local_viewer=False)
    monkeypatch.setattr(_core, "_provider", None)
    monkeypatch.setenv("OPENLOGFIRE_LOCAL_VIEWER", "0")
    _core.configure()
    assert capsys.readouterr().err == ""


def test_trace_links_are_opt_in(monkeypatch, capsys):
    fake_endpoint_env(monkeypatch, "http://127.0.0.1:8765")
    _core.configure()
    t = _core._provider.get_tracer("t")
    with t.start_as_current_span("root"):
        pass
    assert "trace URL" not in capsys.readouterr().err
    monkeypatch.setattr(_core, "_provider", None)
    monkeypatch.setenv("OPENLOGFIRE_TRACE_LINKS", "1")
    _core.configure()
    capsys.readouterr()
    with _core._provider.get_tracer("t").start_as_current_span("root"):
        pass
    assert "openlogfire trace URL: http://127.0.0.1:8765/traces/" in capsys.readouterr().err


def test_viewer_failure_never_breaks_configure(monkeypatch, capsys):
    def boom(endpoint):
        raise RuntimeError("x")
    monkeypatch.setattr(_viewer, "ensure_viewer", boom)
    monkeypatch.setattr(_core, "_exporter", lambda endpoint: InMemorySpanExporter())
    _core.configure()
    assert _core._provider is not None


# --- cli ------------------------------------------------------------------------------------------------------
def test_cli_status_and_stop(monkeypatch, capsys):
    from openlogfire import cli
    assert cli.main(["status"]) == 1
    _viewer.write_state({"pid": 7, "ingest_port": 4318, "ui_port": 8766, "db_path": "/d/traces.db"})
    monkeypatch.setattr(_viewer, "healthz_pid", lambda port: 99)  # real pid differs from state's
    capsys.readouterr()
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "http://127.0.0.1:8766" in out and "pid 99" in out and "/d/traces.db" in out
    monkeypatch.setattr(_viewer, "healthz_pid", lambda port: None)
    assert cli.main(["stop"]) == 0
