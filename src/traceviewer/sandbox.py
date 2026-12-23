"""Agent Sandboxes: run a snippet of Python in a throwaway, locked-down Docker container.

Off unless the server operator sets OPENLOGFIRE_SANDBOX_IMAGE (e.g. python:3.12-slim) AND an admin enables it for the project.
Each run gets its own container: no network, read-only root filesystem with a small /tmp, every Linux capability dropped,
no privilege escalation, an unprivileged user, memory/CPU/process limits, and a hard wall-clock limit after which the container
is killed. The code goes in on stdin, never on the command line. Output is capped."""

from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import time

from .store import Store

IMAGE_ENV = "OPENLOGFIRE_SANDBOX_IMAGE"
TIMEOUT_S = 10
MAX_CODE = 50_000
MAX_OUTPUT = 64_000


class SandboxError(ValueError):
    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


def image() -> str:
    return os.environ.get(IMAGE_ENV, "").strip()


def docker_cmd(name: str, img: str) -> list[str]:
    """The exact `docker run` used for every snippet (kept in one place so the lockdown is easy to audit and test)."""
    return ["docker", "run", "--rm", "-i", "--name", name,
            "--network", "none", "--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "65534:65534",
            "--memory", "256m", "--memory-swap", "256m", "--cpus", "0.5", "--pids-limit", "64",
            "--env", "HOME=/tmp", "--workdir", "/tmp", img, "python", "-I", "-"]


def enabled(store: Store, project_id: int) -> bool:
    with store.catalog() as c:
        return c.execute("SELECT 1 FROM sandbox_projects WHERE project_id = ?", (project_id,)).fetchone() is not None


def set_enabled(store: Store, project_id: int, on: bool) -> None:
    with store.catalog() as c:
        if on:
            c.execute("INSERT OR IGNORE INTO sandbox_projects (project_id, enabled_at) VALUES (?, ?)", (project_id, int(time.time())))
        else:
            c.execute("DELETE FROM sandbox_projects WHERE project_id = ?", (project_id,))


def _cap(b: bytes) -> str:
    s = b[:MAX_OUTPUT].decode("utf-8", "replace")
    return s + ("\n... (output cut)" if len(b) > MAX_OUTPUT else "")


def run(store: Store, project_id: int, code: str, author: str | None = None, runner=subprocess.run) -> dict:
    """{stdout, stderr, exit_code, ms, timed_out}. ``runner`` is injectable for tests."""
    img = image()
    if not img:
        raise SandboxError(f"sandboxes are not configured on this server (set {IMAGE_ENV})", 409)
    if not enabled(store, project_id):
        raise SandboxError("Agent Sandboxes are not enabled for this project", 409)
    if not isinstance(code, str) or not code.strip():
        raise SandboxError("write some Python first")
    if len(code) > MAX_CODE:
        raise SandboxError(f"code is limited to {MAX_CODE} characters")
    if runner is subprocess.run and not shutil.which("docker"):
        raise SandboxError("the docker command is not available on this server", 503)
    name = "olf-sbx-" + secrets.token_hex(6)
    t0 = time.monotonic()
    timed_out = False
    try:
        p = runner(docker_cmd(name, img), input=code.encode(), capture_output=True, timeout=TIMEOUT_S)
        out, err, rc = p.stdout, p.stderr, p.returncode
    except subprocess.TimeoutExpired as e:
        timed_out = True
        for cmd in (["docker", "kill", name], ["docker", "rm", "-f", name]):  # the CLI stopped; the container may still run
            try:
                runner(cmd, capture_output=True, timeout=10)
            except (subprocess.SubprocessError, OSError):
                pass
        out, err, rc = e.stdout or b"", (e.stderr or b"") + f"\nstopped after {TIMEOUT_S} s".encode(), None
    ms = round((time.monotonic() - t0) * 1000)
    res = {"stdout": _cap(out), "stderr": _cap(err), "exit_code": rc, "ms": ms, "timed_out": timed_out}
    with store.catalog() as c:
        c.execute("INSERT INTO sandbox_runs (project_id, author, code, exit_code, timed_out, ms, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                  (project_id, author, code[:2000], rc, int(timed_out), ms, int(time.time())))
        c.execute("DELETE FROM sandbox_runs WHERE project_id = ? AND id NOT IN (SELECT id FROM sandbox_runs WHERE project_id = ? ORDER BY id DESC LIMIT 200)",
                  (project_id, project_id))
    return res


def recent(store: Store, project_id: int, limit: int = 20) -> list[dict]:
    with store.catalog() as c:
        return [dict(r) for r in c.execute("SELECT * FROM sandbox_runs WHERE project_id = ? ORDER BY id DESC LIMIT ?", (project_id, limit))]
