"""Local viewer lifecycle: spawn a detached `traceviewer serve`, reuse it, find it, stop it. Stdlib only."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

DEFAULT_INGEST_PORT = 4318
DEFAULT_UI_PORT = 8765  # not 8080: too commonly taken
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def is_windows() -> bool:
    return sys.platform == "win32"


def is_local(endpoint: str) -> bool:
    return (urlparse(endpoint).hostname or "") in _LOCAL_HOSTS


def data_dir() -> Path:
    """Per-user data dir; created on demand. Falls back to ~/.openlogfire when the XDG-style path is unwritable."""
    if is_windows():
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "openlogfire"
    else:
        base = Path.home() / ".local" / "share" / "openlogfire"
    return base


def _dir() -> Path:
    d = data_dir()
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        d = Path.home() / ".openlogfire"
        d.mkdir(parents=True, exist_ok=True)
    return d


def read_state() -> dict[str, Any] | None:
    try:
        return json.loads((data_dir() / "state.json").read_text())
    except (OSError, ValueError):
        return None


def write_state(state: dict[str, Any]) -> None:
    (_dir() / "state.json").write_text(json.dumps(state))


def clear_state() -> None:
    with contextlib.suppress(OSError):
        (data_dir() / "state.json").unlink()


def port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.3):
            return True
    except OSError:
        return False


def _bindable(port: int) -> bool:
    with socket.socket() as s:
        if not is_windows():  # as uvicorn binds: old connections in TIME_WAIT must not make a free port look taken
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def pick_ui_port(start: int = DEFAULT_UI_PORT) -> int:
    """OPENLOGFIRE_UI_PORT, else the first bindable port from `start` (default 8765)."""
    if os.environ.get("OPENLOGFIRE_UI_PORT"):
        return int(os.environ["OPENLOGFIRE_UI_PORT"])
    return next((p for p in range(start, start + 21) if _bindable(p)), start)


def healthz_pid(ui_port: int) -> int | None:
    """pid reported by an openlogfire viewer's /healthz on that port, else None (down or not ours)."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{ui_port}/healthz", timeout=0.5) as r:
            body = json.loads(r.read())
        return int(body["pid"]) if body.get("service") == "traceviewer" else None
    except Exception:
        return None


def wait_healthy(ui_port: int, timeout: float = 8.0) -> int | None:
    """Real pid reported by our viewer's /healthz once it answers (polled every 0.1 s), else None after `timeout`."""
    deadline = time.monotonic() + timeout
    while True:
        pid = healthz_pid(ui_port)
        if pid is not None or time.monotonic() >= deadline:
            return pid
        time.sleep(0.1)


def _reuse(state: dict[str, Any] | None) -> str | None:
    """UI url if our viewer answers on the state's ui_port; refreshes a stale pid (Windows launcher != real pid)."""
    if not state:
        return None
    pid = healthz_pid(state["ui_port"])
    if pid is None:
        return None
    if pid != state.get("pid"):
        state = {**state, "pid": pid}
        write_state(state)
    return ui_url(state)


def detach_kwargs(breakaway: bool = True) -> dict[str, Any]:
    """Popen kwargs that let the child outlive this process. On Windows it also leaves the parent's job object: `uv run`
    and dev reloaders put the app in a kill-on-close job, which took the viewer down with every app restart."""
    if is_windows():
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        return {"creationflags": flags | (subprocess.CREATE_BREAKAWAY_FROM_JOB if breakaway else 0)}
    return {"start_new_session": True}


def ui_url(state: dict[str, Any]) -> str:
    return f"http://127.0.0.1:{state['ui_port']}"


@contextlib.contextmanager
def spawn_lock(timeout: float = 12.0, stale: float = 10.0) -> Iterator[None]:
    """Cross-process lock (exclusive-create file) so concurrent configure() calls spawn one viewer.

    Never blocks past `timeout` (then proceeds unlocked); a lock older than `stale` seconds is broken.
    shortcut: age-only staleness, a crashed holder delays others by up to `stale`.
    """
    path = _dir() / "spawn.lock"
    deadline, held = time.monotonic() + timeout, False
    while not held:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w") as f:
                f.write(str(os.getpid()))
            held = True
        except FileExistsError:
            try:
                if time.time() - path.stat().st_mtime > stale:
                    path.unlink()
                    continue
            except OSError:
                continue  # vanished or unreadable: retry
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        except OSError:
            break
    try:
        yield
    finally:
        if held:
            with contextlib.suppress(OSError):
                path.unlink()


def ensure_viewer(endpoint: str) -> str | None:
    """UI url of a healthy local viewer, spawning a detached one if needed. None when not applicable or failed.

    Never raises. Spawns only for a loopback endpoint whose ingest port nobody is listening on.
    """
    try:
        if not is_local(endpoint) or urlparse(endpoint).port is None:
            return None
        if url := _reuse(read_state()):
            return url
        with spawn_lock():  # another process may have spawned while we waited: re-decide inside
            return _spawn_or_reuse(endpoint)
    except Exception:
        return None


def _spawn_or_reuse(endpoint: str) -> str | None:
    try:
        if url := _reuse(read_state()):
            return url
        host, port = urlparse(endpoint).hostname or "127.0.0.1", urlparse(endpoint).port
        host = "::1" if host == "::1" else "127.0.0.1"
        db = _dir() / "traces.db"
        if port_open(host, port):  # a viewer (ours, Docker, other) or something else already ingests here
            pid = healthz_pid(DEFAULT_UI_PORT)  # shortcut: adopts only on the default UI port
            if pid is None:
                return None
            state = {"pid": pid, "ingest_port": port, "ui_port": DEFAULT_UI_PORT, "db_path": str(db)}
            write_state(state)
            return ui_url(state)
        ui_port = pick_ui_port()
        env = {**os.environ, "OTLP_LISTEN_ADDR": f"{host}:{port}", "UI_LISTEN_ADDR": f"127.0.0.1:{ui_port}",
               "DB_PATH": str(db)}
        cmd = [sys.executable, "-m", "traceviewer", "serve"]
        with open(_dir() / "viewer.log", "ab") as log:
            try:
                proc = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, close_fds=True,
                                        **detach_kwargs())
            except PermissionError:  # a job that forbids breakaway: start inside it (it then ends with the app)
                proc = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, close_fds=True,
                                        **detach_kwargs(breakaway=False))
        pid = wait_healthy(ui_port)  # the real pid: on Windows proc.pid is the venv launcher
        if pid is None:
            return None
        state = {"pid": pid, "ingest_port": port, "ui_port": ui_port, "db_path": str(db)}
        write_state(state)
        return ui_url(state)
    except Exception as e:  # say why in the log the user is pointed to
        _note(f"could not start the viewer: {type(e).__name__}: {e}")
        return None


def _note(msg: str) -> None:
    try:
        with open(_dir() / "viewer.log", "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} openlogfire (pid {os.getpid()}): {msg}\n")
    except OSError:
        pass


def stop_viewer() -> str:
    """'stopped' | 'not-running'. Kills only the pid that our viewer's own /healthz reports. DB stays."""
    state = read_state()
    pid = healthz_pid(state["ui_port"]) if state else None
    if pid is None:
        return "not-running"
    os.kill(pid, signal.SIGTERM)  # on Windows os.kill terminates the process
    deadline = time.monotonic() + 5
    # until the ports are free too, so a viewer started right after gets the same address (bookmarks keep working)
    while time.monotonic() < deadline and (healthz_pid(state["ui_port"]) is not None or not _bindable(state["ui_port"])):
        time.sleep(0.1)
    clear_state()
    return "stopped"
