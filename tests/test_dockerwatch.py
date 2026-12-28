"""Docker checks run on canned `docker inspect` documents, so no Docker is needed."""

import pytest

from traceviewer import dockerwatch as dw


def box(name="app", **kw):
    c = {"Name": "/" + name, "Id": "a" * 64, "RestartCount": 0, "Mounts": [],
         "Config": {"Image": "repo/app:1.2", "User": "1000"},
         "HostConfig": {"Memory": 512, "NetworkMode": "bridge"},
         "State": {"Status": "running", "Running": True, "Health": {"Status": "healthy"}},
         "NetworkSettings": {"Ports": {}}}
    for k, v in kw.items():
        c[k].update(v) if isinstance(c.get(k), dict) else c.__setitem__(k, v)
    return c


def rules(*cs):
    return {(f["container"], f["rule"]) for f in dw.findings(list(cs))}


def test_clean_container_has_no_findings_and_is_ok():
    assert dw.findings([box()]) == []
    s = dw.statuses([box()])[0]
    assert s["ok"] and s["name"] == "app" and s["id"] == "a" * 12 and s["health"] == "healthy"


@pytest.mark.parametrize("patch,rule", [
    ({"HostConfig": {"Privileged": True}}, "privileged"),
    ({"HostConfig": {"NetworkMode": "host"}}, "host-network"),
    ({"HostConfig": {"PidMode": "host"}}, "host-pid"),
    ({"HostConfig": {"CapAdd": ["SYS_ADMIN"]}}, "capabilities"),
    ({"Mounts": [{"Source": "/var/run/docker.sock", "RW": False}]}, "docker-socket"),
    ({"Mounts": [{"Source": "/etc", "RW": True}]}, "host-mount"),
    ({"NetworkSettings": {"Ports": {"5432/tcp": [{"HostIp": "0.0.0.0", "HostPort": "5433"}]}}}, "public-database-port"),
    ({"Config": {"User": ""}}, "runs-as-root"),
    ({"HostConfig": {"Memory": 0}}, "no-memory-limit"),
    ({"Config": {"Image": "redis"}}, "unpinned-image"),
    ({"Config": {"Image": "redis:latest"}}, "unpinned-image"),
    ({"State": {"Health": {"Status": "unhealthy"}}}, "unhealthy"),
    ({"RestartCount": 7}, "restart-loop"),
    ({"State": {"OOMKilled": True}}, "oom-killed"),
])
def test_each_rule_fires(patch, rule):
    assert ("app", rule) in rules(box(**patch))


def test_no_false_positives_for_safe_variants():
    assert rules(box(NetworkSettings={"Ports": {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "5433"}]}})) == set()
    assert rules(box(Mounts=[{"Source": "/etc", "RW": False}])) == set()
    assert rules(box(Config={"Image": "repo/app@sha256:abc"})) == set()
    assert ("app", "no-healthcheck") in rules(box(State={"Health": None}) | {"State": {"Status": "running", "Running": True}})


def test_exited_and_ordering():
    dead = box("dead", State={"Status": "exited", "Running": False, "ExitCode": 137})
    bad = box("bad", HostConfig={"Privileged": True, "Memory": 1})
    f = dw.findings([dead, bad])
    assert f[0]["severity"] == "critical" and ("dead", "crashed") in {(x["container"], x["rule"]) for x in f}
    assert dw.statuses([box(), dead])[0]["name"] == "dead"  # problems first


def test_docker_error_when_socket_missing(monkeypatch, tmp_path):
    monkeypatch.setenv(dw.SOCKET, str(tmp_path / "nope.sock"))
    with pytest.raises(dw.DockerError, match="socket"):
        dw.inspect_all()


@pytest.mark.skipif(not hasattr(__import__("socket"), "AF_UNIX"), reason="no Unix sockets here (Docker on Windows uses a named pipe)")
def test_reads_over_a_real_unix_socket_and_only_sends_get(monkeypatch, tmp_path):
    import json, socket, threading
    path = str(tmp_path / "d.sock")
    srv = socket.socket(socket.AF_UNIX); srv.bind(path); srv.listen(2)
    seen = []

    def serve():
        for _ in range(2):
            c, _ = srv.accept(); line = c.recv(4096).split(b"\r\n")[0].decode(); seen.append(line)
            body = json.dumps([{"Id": "abc"}] if "json?all" in line else {"Name": "/x", "Id": "abc"}).encode()
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(body) + body); c.close()
    threading.Thread(target=serve, daemon=True).start()
    monkeypatch.setenv(dw.SOCKET, path)
    assert dw.inspect_all()[0]["Name"] == "/x" and all(x.startswith("GET ") for x in seen)
    srv.close()


def test_usage_matches_docker_stats_math():
    st = {"cpu_stats": {"cpu_usage": {"total_usage": 300}, "system_cpu_usage": 2000, "online_cpus": 2},
          "precpu_stats": {"cpu_usage": {"total_usage": 100}, "system_cpu_usage": 1000},
          "memory_stats": {"usage": 600, "limit": 1000, "stats": {"inactive_file": 100}}}
    assert dw.usage(st) == {"cpu": 40.0, "mem": 500, "mem_limit": 1000, "mem_pct": 50.0}
    assert dw.usage({}) == {"cpu": 0.0, "mem": 0, "mem_limit": 0, "mem_pct": 0.0}


def test_stats_all_skips_containers_that_fail(monkeypatch):
    def fake(path):
        if "bad" in path:
            raise dw.DockerError("x")
        return {"memory_stats": {"usage": 10, "limit": 100}}
    monkeypatch.setattr(dw, "_get", fake)
    assert dw.stats_all(["good" + "0" * 10, "bad" + "0" * 10]) == {"good" + "0" * 8: {"cpu": 0.0, "mem": 10, "mem_limit": 100, "mem_pct": 10.0}}


def test_log_frames_are_split_for_tty_and_multiplexed_streams():
    from traceviewer.dockerwatch import _frames
    one = b"\x01\x00\x00\x00" + (12).to_bytes(4, "big") + b"hello\nworld\n"
    two = b"\x02\x00\x00\x00" + (6).to_bytes(4, "big") + b"oops!\n"
    assert _frames(one + two, False) == ["hello", "world", "oops!"]
    assert _frames(b"plain line\nsecond\n", True) == ["plain line", "second"]
    assert _frames(b"\x01\x00\x00", False) == []  # a truncated header is ignored, not an error
