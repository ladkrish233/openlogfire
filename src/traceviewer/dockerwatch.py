"""Docker health and security checks. Read-only: only GET requests to the Docker Engine API over the unix socket
(``OPENLOGFIRE_DOCKER_SOCKET``, default /var/run/docker.sock; mount it read-only and prefer a socket proxy). Nothing here can start,
stop or change a container. ``findings`` is pure so it is tested without Docker."""

from __future__ import annotations

import http.client
import json
import os
import socket
import time

SOCKET = "OPENLOGFIRE_DOCKER_SOCKET"
SEVERITY = {"critical": 0, "high": 1, "medium": 2, "low": 3}
DANGEROUS_CAPS = {"SYS_ADMIN", "NET_ADMIN", "SYS_PTRACE", "SYS_MODULE", "DAC_READ_SEARCH", "ALL"}
DB_PORTS = {5432, 3306, 6379, 27017, 9200, 5433, 1433}


class DockerError(RuntimeError):
    pass


class _Unix(http.client.HTTPConnection):
    def __init__(self, path: str):
        super().__init__("docker", timeout=5)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5)
        self.sock.connect(self._path)


def _get(path: str):
    sock = os.environ.get(SOCKET, "/var/run/docker.sock")
    if not os.path.exists(sock):
        raise DockerError("the Docker socket was not found; mount it or set " + SOCKET)
    c = _Unix(sock)
    try:
        c.request("GET", path)  # the only verb this module ever sends
        r = c.getresponse()
        data = r.read(8_000_000)
        if r.status != 200:
            raise DockerError(f"Docker answered HTTP {r.status}")
        return json.loads(data)
    except (OSError, ValueError) as e:
        raise DockerError("could not read from Docker") from e
    finally:
        c.close()


def inspect_all() -> list[dict]:
    """Every container (running or not) with its inspect document."""
    return [_get(f"/containers/{c['Id']}/json") for c in _get("/containers/json?all=1")]


def _status(c: dict) -> dict:
    s = c.get("State") or {}
    h = (s.get("Health") or {}).get("Status")
    state = s.get("Status", "unknown")
    ok = state == "running" and h in (None, "healthy")
    return {"name": (c.get("Name") or "").lstrip("/"), "id": (c.get("Id") or "")[:12], "image": (c.get("Config") or {}).get("Image", ""),
            "state": state, "health": h or "none", "ok": ok, "restarts": c.get("RestartCount", 0), "started_at": s.get("StartedAt", ""),
            "exit_code": s.get("ExitCode")}


def statuses(containers: list[dict]) -> list[dict]:
    return sorted((_status(c) for c in containers), key=lambda x: (x["ok"], x["name"]))


def findings(containers: list[dict]) -> list[dict]:
    """Security and reliability findings: [{severity, container, rule, message}], worst first."""
    out: list[dict] = []

    def add(c, sev, rule, msg):
        out.append({"severity": sev, "container": (c.get("Name") or "").lstrip("/"), "rule": rule, "message": msg})

    for c in containers:
        hc, cfg, st = c.get("HostConfig") or {}, c.get("Config") or {}, c.get("State") or {}
        running = st.get("Running")
        if hc.get("Privileged"):
            add(c, "critical", "privileged", "runs privileged: it has almost full access to the host")
        for m in c.get("Mounts") or []:
            if "docker.sock" in (m.get("Source") or ""):
                add(c, "critical", "docker-socket", "mounts the Docker socket: anything inside can control every container on this host")
            elif m.get("Source") in ("/", "/etc", "/root", "/var/run") and m.get("RW"):
                add(c, "high", "host-mount", f"mounts {m['Source']} from the host read-write")
        if hc.get("NetworkMode") == "host":
            add(c, "high", "host-network", "uses the host network: it is not isolated from host ports")
        if hc.get("PidMode") == "host":
            add(c, "high", "host-pid", "shares the host process namespace")
        caps = set(hc.get("CapAdd") or []) & DANGEROUS_CAPS
        if caps:
            add(c, "high", "capabilities", "has extra Linux capabilities: " + ", ".join(sorted(caps)))
        for port, binds in ((c.get("NetworkSettings") or {}).get("Ports") or {}).items():
            n = int(port.split("/")[0]) if port.split("/")[0].isdigit() else 0
            for b in binds or []:
                if b.get("HostIp") in ("0.0.0.0", "::", "") and n in DB_PORTS:
                    add(c, "high", "public-database-port", f"database port {n} is published on every network interface (bind it to 127.0.0.1)")
        if running and not (cfg.get("User") or "").strip():
            add(c, "medium", "runs-as-root", "runs as root inside the container")
        if running and not hc.get("Memory"):
            add(c, "low", "no-memory-limit", "has no memory limit")
        image = cfg.get("Image", "")
        if image and (":" not in image.split("/")[-1].split("@")[0] and "@" not in image or image.endswith(":latest")):
            add(c, "low", "unpinned-image", f"uses an unpinned image tag ({image})")
        if running and "Health" not in st:
            add(c, "low", "no-healthcheck", "defines no health check")
        if (st.get("Health") or {}).get("Status") == "unhealthy":
            add(c, "high", "unhealthy", "its health check is failing")
        if st.get("Restarting") or c.get("RestartCount", 0) >= 5:
            add(c, "high", "restart-loop", f"keeps restarting ({c.get('RestartCount', 0)} restarts)")
        if st.get("Status") == "exited" and st.get("ExitCode") not in (0, None):
            add(c, "medium", "crashed", f"exited with code {st.get('ExitCode')}")
        if st.get("OOMKilled"):
            add(c, "high", "oom-killed", "was killed for running out of memory")
    return sorted(out, key=lambda f: (SEVERITY[f["severity"]], f["container"], f["rule"]))


def _cpu_pct(st: dict) -> float:
    cpu, pre = st.get("cpu_stats") or {}, st.get("precpu_stats") or {}
    d = (cpu.get("cpu_usage") or {}).get("total_usage", 0) - (pre.get("cpu_usage") or {}).get("total_usage", 0)
    sd = cpu.get("system_cpu_usage", 0) - pre.get("system_cpu_usage", 0)
    n = cpu.get("online_cpus") or len((cpu.get("cpu_usage") or {}).get("percpu_usage") or []) or 1
    return round(100.0 * d / sd * n, 1) if d > 0 and sd > 0 else 0.0


def usage(st: dict) -> dict:
    """CPU percent and memory (cache excluded, like ``docker stats``) from one stats sample."""
    m = st.get("memory_stats") or {}
    cache = (m.get("stats") or {}).get("inactive_file", (m.get("stats") or {}).get("cache", 0))
    used, limit = max(m.get("usage", 0) - cache, 0), m.get("limit", 0)
    return {"cpu": _cpu_pct(st), "mem": used, "mem_limit": limit, "mem_pct": round(100.0 * used / limit, 1) if limit else 0.0}


def stats_all(ids: list[str]) -> dict[str, dict]:
    """{container id (12 chars): usage}. Samples run in parallel; a container that fails to answer is left out."""
    from concurrent.futures import ThreadPoolExecutor

    def one(i):
        try:
            return i[:12], usage(_get(f"/containers/{i}/stats?stream=false"))
        except DockerError:
            return None
    with ThreadPoolExecutor(max_workers=8) as ex:
        return dict(r for r in ex.map(one, ids) if r)


def _get_raw(path: str, limit: int = 2_000_000) -> bytes:
    sock = os.environ.get(SOCKET, "/var/run/docker.sock")
    if not os.path.exists(sock):
        raise DockerError("the Docker socket was not found; mount it or set " + SOCKET)
    c = _Unix(sock)
    try:
        c.request("GET", path)
        r = c.getresponse()
        data = r.read(limit)
        if r.status != 200:
            raise DockerError(f"Docker answered HTTP {r.status}")
        return data
    except OSError as e:
        raise DockerError("could not read from Docker") from e
    finally:
        c.close()


def _frames(data: bytes, tty: bool) -> list[str]:
    """Lines of a /logs response: raw text for a TTY, else 8-byte-header frames (stream, size)."""
    if tty:
        return data.decode("utf-8", "replace").splitlines()
    out, i = [], 0
    while i + 8 <= len(data):
        size = int.from_bytes(data[i + 4:i + 8], "big")
        out.extend(data[i + 8:i + 8 + size].decode("utf-8", "replace").splitlines())
        i += 8 + size
    return out


def container_logs(since_s: int, tail: int = 200) -> list[dict]:
    """Recent output of every running container: [{ts_ns, level, source, service, body}], newest not guaranteed (the caller sorts)."""
    from datetime import datetime, timezone
    from .logs import level_of_text
    out = []
    for c in _get("/containers/json"):
        name = (c.get("Names") or ["?"])[0].lstrip("/")
        try:
            info = _get(f"/containers/{c['Id']}/json")
            raw = _get_raw(f"/containers/{c['Id']}/logs?stdout=1&stderr=1&timestamps=1&tail={int(tail)}&since={int(time.time()) - int(since_s)}")
        except DockerError:
            continue
        for line in _frames(raw, bool((info.get("Config") or {}).get("Tty"))):
            stamp, _, text = line.partition(" ")
            try:
                ts = datetime.fromisoformat(stamp[:26].rstrip("Z") + "+00:00").astimezone(timezone.utc).timestamp()
            except ValueError:
                ts, text = time.time(), line
            out.append({"ts_ns": int(ts * 1e9), "level": level_of_text(text), "source": "docker", "service": name, "body": text})
    return out
