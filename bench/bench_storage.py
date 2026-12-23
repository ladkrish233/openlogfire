"""Storage benchmark: synthetic agent traces -> ingest -> reads -> retention. Stdlib + the package only.

    python bench/bench_storage.py --label baseline --sizes 100000,1000000 --http-sizes 100000
    python bench/bench_storage.py --markdown bench/results-baseline.json

Results go to bench/results-<label>.json (kept small); generated DBs live under --work and are deleted.
Reads go through HTTP against a real viewer subprocess, so the same script measures any storage layout.

Phase-A scale mode (--scale) measures one large project at 10M/50M spans -- the summary pages (the A2 subject),
a SQL-workbench list query and a trace open -- before and after the rollup changes. Point BENCH_SRC at another
checkout to measure it (e.g. the pre-A2 worktree); --spread-days 7 keeps real load in the default 24 h window:

    BENCH_SRC=/path/to/pre-a2/src python bench/bench_storage.py --scale --label pre-a2 --spread-days 7 --scale-sizes 10000000
    python bench/bench_storage.py --scale --label post-a2 --spread-days 7 --scale-sizes 10000000
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import platform
import queue
import random
import shutil
import socket
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = Path(os.environ.get("BENCH_SRC", ROOT / "src"))  # BENCH_SRC: measure another checkout of the package
sys.path.insert(0, str(SRC))

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest  # noqa: E402
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue  # noqa: E402

DAY_NS = 86_400 * 10**9
PROJECTS = ["alpha", "beta", "gamma", "delta"]
PROJECT_WEIGHTS = [50, 25, 15, 10]
SERVICES = ["support-agent", "research-agent", "billing-agent"]
MODELS = ["gpt-4o-mini", "gpt-4.1", "gpt-4o"]
SPREAD_DAYS = int(os.environ.get("BENCH_SPREAD_DAYS", 180))  # 180 = the published runs; longer = more monthly shards


class Gen:
    """Deterministic synthetic traces. Text is drawn from a Zipf-ish vocabulary so it compresses like prose (~2-3x)."""

    def __init__(self, seed: int = 7, now_ns: int | None = None):
        self.rng = random.Random(seed)
        r = self.rng
        letters = "etaoinshrdlucmfwypvbgkqjxz"
        vocab = ["".join(r.choices(letters, weights=range(26, 0, -1), k=r.randint(2, 9))) for _ in range(4000)]
        self.vocab, self.vw = vocab, [1 / (i + 1) for i in range(len(vocab))]
        self.pool = [" ".join(r.choices(vocab, weights=self.vw, k=4000))[:24_000] for _ in range(48)]
        self.now = now_ns or time.time_ns()
        self.t0 = self.now - SPREAD_DAYS * DAY_NS
        self.session_of: dict[str, tuple[str, int]] = {}

    def text(self, n: int) -> str:
        p = self.rng.choice(self.pool)
        o = self.rng.randrange(0, max(1, len(p) - n))
        return p[o:o + n] + f" #{self.rng.getrandbits(40):x}"

    @staticmethod
    def kv(d: dict) -> list:
        out = []
        for k, v in d.items():
            a = AnyValue()
            if isinstance(v, bool):
                a.bool_value = v
            elif isinstance(v, int):
                a.int_value = v
            elif isinstance(v, float):
                a.double_value = v
            else:
                a.string_value = str(v)
            out.append(KeyValue(key=k, value=a))
        return out

    def msgs(self, role: str, n: int) -> str:
        return json.dumps([{"role": role, "parts": [{"type": "text", "content": self.text(n)}]}])

    def add_trace(self, scope_spans, project: str, service: str, start_ns: int, trace_no: int) -> int:
        r = self.rng
        n = r.randint(4, 12)
        tid = r.getrandbits(128).to_bytes(16, "big")
        sess = None
        if r.random() < 0.6:  # ~5 traces per session
            cur = self.session_of.get(project + service)
            if cur is None or cur[1] >= r.randint(3, 8):
                cur = (f"s-{project}-{trace_no}", 0)
            self.session_of[project + service] = (cur[0], cur[1] + 1)
            sess = cur[0]
        err = r.random() < 0.03
        spans, t = [], start_ns
        root_id = r.getrandbits(64).to_bytes(8, "big")
        total = 0
        kids = []
        for i in range(n - 1):
            dur = int(r.uniform(0.2, 6) * 1e9) if i % 2 == 0 else int(r.uniform(0.05, 2) * 1e9)
            kids.append((t, t + dur, i % 2 == 0))
            t += dur + int(0.01e9)
        end = t
        sp = scope_spans.spans.add(trace_id=tid, span_id=root_id, name="invoke_agent " + service, kind=1,
                                   start_time_unix_nano=start_ns, end_time_unix_nano=end)
        sp.attributes.extend(self.kv({"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": service,
                                      **({"gen_ai.conversation.id": sess} if sess else {})}))
        spans.append(sp)
        for i, (s, e, is_chat) in enumerate(kids):
            c = scope_spans.spans.add(trace_id=tid, span_id=r.getrandbits(64).to_bytes(8, "big"), parent_span_id=root_id,
                                      start_time_unix_nano=s, end_time_unix_nano=e, kind=3)
            if is_chat:
                m = r.choice(MODELS)
                c.name = f"chat {m}"
                tin, tout = r.randint(200, 6000), r.randint(20, 900)
                n_in = r.randint(2_000, 20_000)
                c.attributes.extend(self.kv({"gen_ai.operation.name": "chat", "gen_ai.request.model": m,
                                             "gen_ai.usage.input_tokens": tin, "gen_ai.usage.output_tokens": tout,
                                             "gen_ai.input.messages": self.msgs("user", n_in),
                                             "gen_ai.output.messages": self.msgs("assistant", max(300, n_in // 5))}))
            else:
                c.name = "execute_tool search"
                c.attributes.extend(self.kv({"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "search",
                                             "gen_ai.tool.call.arguments": json.dumps({"q": self.text(60)}),
                                             "gen_ai.tool.call.result": self.text(r.randint(800, 4000))}))
                if err and i == len(kids) - 1 or (err and r.random() < 0.3):
                    c.status.code = 2
                    c.status.message = "tool failed"
        return n

    def request(self, project: str, service: str, start_ns: int, span_budget: int, trace_no: int):
        """One OTLP request of ~span_budget spans from one service. Returns (req, n_spans, [(tid, root_sid)])."""
        req = ExportTraceServiceRequest()
        rs = req.resource_spans.add()
        rs.resource.attributes.extend(self.kv({"service.name": service}))
        ss = rs.scope_spans.add()
        n = 0
        ids = []
        while n < span_budget:
            t = start_ns + n * 10**6
            before = len(ss.spans)
            n += self.add_trace(ss, project, service, t, trace_no + len(ids))
            ids.append((bytes(ss.spans[before].trace_id), bytes(ss.spans[before].span_id)))
        return req, n, ids

    def stream(self, total: int, req_spans: int = 200, project: str | None = None):
        """Yield (project, service, req, n, ids) in chronological order across SPREAD_DAYS. ``project`` pins
        every span to one project — the scale benchmark measures a single large project, as Phase A targets."""
        r, done, tno = self.rng, 0, 0
        while done < total:
            frac = done / total
            start = self.t0 + int(frac * (self.now - self.t0 - 3600 * 10**9))
            proj = project or r.choices(PROJECTS, PROJECT_WEIGHTS)[0]
            svc = r.choices(SERVICES, [60, 30, 10])[0]
            req, n, ids = self.request(proj, svc, start, req_spans, tno)
            tno += len(ids)
            done += n
            yield proj, svc, req, n, ids


# ------------------------------------------------------------------------------------------ helpers
def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def dir_bytes(p: Path) -> int:
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())


def machine() -> dict:
    cpu = next((l.split(":")[1].strip() for l in open("/proc/cpuinfo") if l.startswith("model name")), "?")
    mem = next((int(l.split()[1]) // 1024 for l in open("/proc/meminfo") if l.startswith("MemTotal")), 0)
    return {"cpu": cpu, "threads": os.cpu_count(), "ram_mb": mem, "kernel": platform.release(), "python": platform.python_version()}


class Server:
    """A real viewer process (python -m traceviewer serve) on free ports over one data dir."""

    def __init__(self, data: Path, env: dict | None = None):
        self.data, self.ui, self.otlp = data, free_port(), free_port()
        e = {**os.environ, "PYTHONPATH": str(SRC), "DB_PATH": str(data / "traces.db"),
             "UI_LISTEN_ADDR": f"127.0.0.1:{self.ui}", "OTLP_LISTEN_ADDR": f"127.0.0.1:{self.otlp}", **(env or {})}
        for k in ("RETENTION_DAYS", "MAX_BYTES"):
            e.pop(k, None) if k not in (env or {}) else None
        self.env = e
        self.p = subprocess.Popen([sys.executable, "-m", "traceviewer", "serve"], env=e, stdout=subprocess.DEVNULL,
                                  stderr=open(data.parent / (data.name + ".server.log"), "wb"))
        for _ in range(300):
            try:
                c = http.client.HTTPConnection("127.0.0.1", self.ui, timeout=2)
                c.request("GET", "/healthz")
                if c.getresponse().status == 200:
                    return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("viewer did not start")

    def rss_mb(self) -> float:
        for l in open(f"/proc/{self.p.pid}/status"):
            if l.startswith("VmRSS"):
                return int(l.split()[1]) / 1024
        return 0.0

    def stop(self) -> None:
        self.p.terminate()
        try:
            self.p.wait(15)
        except subprocess.TimeoutExpired:
            self.p.kill()


def timed_get(conn: http.client.HTTPConnection, path: str) -> tuple[float, int]:
    t = time.perf_counter()
    conn.request("GET", path)
    r = conn.getresponse()
    r.read()
    return (time.perf_counter() - t) * 1000, r.status


def measure(srv: Server, name: str, paths: list[str], budget_s: float = 45.0, max_n: int = 60) -> dict:
    """A fresh connection per request: an error response (the pre-A2 summary pages time out and 500) can close the
    connection, and reusing a dead one would report a bogus ~0 ms instead of the real latency. A dropped connection
    counts as an error, not a fast answer."""
    lat, t_end = [], time.time() + budget_s
    bad = 0
    for i in range(max_n):
        conn = http.client.HTTPConnection("127.0.0.1", srv.ui, timeout=600)
        t = time.perf_counter()
        try:
            conn.request("GET", paths[i % len(paths)])
            st = conn.getresponse().status
        except (ConnectionResetError, BrokenPipeError, OSError):
            st = 0  # the server dropped the connection instead of answering
        finally:
            conn.close()
        ms = (time.perf_counter() - t) * 1000
        bad += st != 200
        lat.append(ms)
        if time.time() > t_end and len(lat) >= 3:
            break
    return {"n": len(lat), "p50_ms": round(pct(lat, 50), 1), "p95_ms": round(pct(lat, 95), 1), "errors": bad}


# ------------------------------------------------------------------------------------------ phases
def ingest_direct(data: Path, total: int, seed: int) -> tuple[dict, dict]:
    from traceviewer.ingest import Ingestor

    data.mkdir(parents=True, exist_ok=True)
    gen = Gen(seed)
    ing = Ingestor(str(data / "traces.db"), 100)
    # project ids come from the catalog: create them the way local mode does
    from traceviewer.tenancy import Accounts
    acc = Accounts(data / "traces.db")
    pid = {p: acc.local_project_id(p) for p in PROJECTS}
    sample: dict = {"projects": PROJECTS, "traces": [], "errors_service": SERVICES[0]}
    spent, spans, chunk_n, traces = 0.0, 0, 0, 0
    chunk = []
    stream = gen.stream(total)
    for proj, svc, req, n, ids in stream:
        chunk.append((proj, req, n))
        traces += len(ids)
        if traces % 40 < len(ids):
            sample["traces"].append([proj, ids[0][0].hex(), ids[0][1].hex()])
        chunk_n += n
        if chunk_n >= 5000 or spans + chunk_n >= total:
            t = time.perf_counter()
            for proj_, req_, _ in chunk:
                while True:
                    try:
                        ing.submit(req_, pid[proj_])
                        break
                    except queue.Full:
                        time.sleep(0.005)
            ing.flush()
            spent += time.perf_counter() - t
            spans += chunk_n
            chunk, chunk_n = [], 0
    ing.stop()
    acc.close()
    sample["traces"] = sample["traces"][-4000:]
    return {"spans": spans, "traces": traces, "seconds": round(spent, 1), "spans_per_s": round(spans / spent)}, sample


def ingest_http(data: Path, total: int, seed: int, workers: int = 4) -> dict:
    data.mkdir(parents=True, exist_ok=True)
    srv = Server(data)
    gen = Gen(seed)
    q: queue.Queue = queue.Queue(maxsize=64)
    stats = {"429": 0, "err": 0}
    last: dict[str, tuple[bytes, float]] = {}

    def worker():
        c = http.client.HTTPConnection("127.0.0.1", srv.otlp, timeout=60)
        while True:
            item = q.get()
            if item is None:
                return
            proj, body = item
            while True:
                c.request("POST", "/v1/traces", body, {"Content-Type": "application/x-protobuf", "X-OpenLogfire-Project": proj})
                r = c.getresponse()
                r.read()
                if r.status == 429:
                    stats["429"] += 1
                    time.sleep(0.05)
                    continue
                if r.status != 200:
                    stats["err"] += 1
                break

    spans, spent = 0, 0.0
    chunk = []
    threads = [threading.Thread(target=worker) for _ in range(workers)]
    for t in threads:
        t.start()
    sent_ids: dict[str, bytes] = {}
    for proj, svc, req, n, ids in gen.stream(total):
        chunk.append((proj, req.SerializeToString(), n, ids[-1][0]))
        if sum(c[2] for c in chunk) >= 5000 or spans + sum(c[2] for c in chunk) >= total:
            t = time.perf_counter()
            for proj_, body, n_, tid in chunk:
                q.put((proj_, body))
                sent_ids[proj_] = tid
                spans += n_
            spent += time.perf_counter() - t
            chunk = []
    t = time.perf_counter()
    for _ in threads:
        q.put(None)
    for t_ in threads:
        t_.join()
    # catch-up: a project's last trace is readable once its writer queue has drained (FIFO per project)
    c = http.client.HTTPConnection("127.0.0.1", srv.ui, timeout=60)
    for proj_, tid in sent_ids.items():
        for _ in range(6000):
            if timed_get(c, f"/api/traces/{tid.hex()}?project={proj_}")[1] == 200:
                break
            time.sleep(0.05)
    spent += time.perf_counter() - t
    out = {"spans": spans, "seconds": round(spent, 1), "spans_per_s": round(spans / spent), "http_429_retries": stats["429"],
           "http_errors": stats["err"], "workers": workers}
    srv.stop()
    return out


def read_bench(data: Path, sample: dict) -> dict:
    srv = Server(data)
    time.sleep(3)
    res: dict = {"idle_rss_mb": round(srv.rss_mb(), 1)}
    tr = sample["traces"]
    rng = random.Random(1)
    proj = PROJECTS
    res["list_first_page"] = measure(srv, "list", [f"/api/traces?project={p}&limit=50" for p in proj])
    res["list_service"] = measure(srv, "svc", [f"/api/traces?project={p}&limit=50&service={SERVICES[0]}" for p in proj])
    res["list_errors"] = measure(srv, "err", [f"/api/traces?project={p}&limit=50&error_only=true" for p in proj])
    pick = [rng.choice(tr) for _ in range(60)]
    res["open_trace"] = measure(srv, "open", [f"/api/traces/{t[1]}?project={t[0]}" for t in pick], max_n=120)
    res["sessions_list"] = measure(srv, "sess", [f"/api/sessions?project={p}" for p in proj], max_n=12)
    res["service_card"] = measure(srv, "card", [f"/o/local/p/{t[0]}/traces/{t[1]}/spans/{t[2]}" for t in pick], max_n=40)
    if os.environ.get("BENCH_EXTRA"):  # worst cases: a span-name filter that matches nothing scans every trace; counting scans too
        res["list_text_nomatch"] = measure(srv, "q", [f"/api/traces?project={p}&limit=50&q=zzzz-no-such-span" for p in proj], max_n=8, budget_s=120)
        res["list_count"] = measure(srv, "count", [f"/api/traces?project={p}&limit=50&count=1" for p in proj], max_n=8, budget_s=120)
    res["rss_after_reads_mb"] = round(srv.rss_mb(), 1)
    srv.stop()
    return res


def cleanup_bench(data: Path, keep_frac: float, timeout_s: float) -> dict:
    before = dir_bytes(data)
    env = {**os.environ, "PYTHONPATH": str(SRC), "DB_PATH": str(data / "traces.db"), "MAX_BYTES": str(int(before * keep_frac))}
    env.pop("RETENTION_DAYS", None)
    t = time.perf_counter()
    try:
        subprocess.run([sys.executable, "-m", "traceviewer", "cleanup"], env=env, check=True, timeout=timeout_s,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        status = "ok"
    except subprocess.TimeoutExpired:
        status = f"TIMEOUT after {timeout_s:.0f}s"
    return {"seconds": round(time.perf_counter() - t, 1), "status": status, "target": f"MAX_BYTES={keep_frac:.0%} of size",
            "bytes_before": before, "bytes_after": dir_bytes(data)}


# ------------------------------------------------------------------------------------------ scale mode (Phase A3)
# One large project, measured before and after the A2 rollup changes. BENCH_SRC points the whole run at another
# checkout (the pre-A2 worktree), so the same script measures both storage layouts end to end. SPREAD_DAYS is
# shortened (default 7 here) so the default 24 h window holds real load, the way the Phase-0 probe did.
SCALE_PROJECT = "scale"
SCALE_WINDOW = "24h"  # a rollup window: after A2 the summary pages read the hourly rollups, before they scan spans
WORKBENCH_SQL = "SELECT trace_id, service_name, span_count, duration_ms, error_count FROM traces ORDER BY start_ns DESC"


def ingest_scale(data: Path, total: int, seed: int) -> tuple[dict, dict]:
    """Ingest ``total`` spans into ONE project (the scale benchmark's subject). Same Ingestor path as ingest_direct."""
    from traceviewer.ingest import Ingestor
    from traceviewer.tenancy import Accounts

    data.mkdir(parents=True, exist_ok=True)
    gen = Gen(seed)
    ing = Ingestor(str(data / "traces.db"), 100)
    acc = Accounts(data / "traces.db")
    pid = acc.local_project_id(SCALE_PROJECT)
    sample: dict = {"project": SCALE_PROJECT, "traces": []}
    spent, spans, traces, chunk_n = 0.0, 0, 0, 0
    chunk = []
    for _proj, _svc, req, n, ids in gen.stream(total, project=SCALE_PROJECT):
        chunk.append((req, n))
        traces += len(ids)
        if traces % 40 < len(ids):
            sample["traces"].append([SCALE_PROJECT, ids[0][0].hex(), ids[0][1].hex()])
        chunk_n += n
        if chunk_n >= 5000 or spans + chunk_n >= total:
            t = time.perf_counter()
            for req_, _ in chunk:
                while True:
                    try:
                        ing.submit(req_, pid)
                        break
                    except queue.Full:
                        time.sleep(0.005)
            ing.flush()
            spent += time.perf_counter() - t
            spans += chunk_n
            chunk, chunk_n = [], 0
    ing.stop()
    acc.close()
    sample["traces"] = sample["traces"][-4000:]
    return {"spans": spans, "traces": traces, "seconds": round(spent, 1), "spans_per_s": round(spans / spent)}, sample


def measure_query(srv: Server, sql: str, window: str, limit: int, budget_s: float = 60.0, max_n: int = 15) -> dict:
    """Time the SQL-workbench list query (POST /api/query). Local mode needs no session; no Origin header is sent,
    so the cross-origin guard does not fire. Fresh connection per request, wall-clock, like the GET measurements."""
    body = json.dumps({"sql": sql, "window": window, "limit": limit})
    lat, t_end = [], time.time() + budget_s
    bad = 0
    for _ in range(max_n):
        conn = http.client.HTTPConnection("127.0.0.1", srv.ui, timeout=600)
        t = time.perf_counter()
        try:
            conn.request("POST", f"/api/query?project={SCALE_PROJECT}", body, {"Content-Type": "application/json"})
            st = conn.getresponse().status
        except (ConnectionResetError, BrokenPipeError, OSError):
            st = 0
        finally:
            conn.close()
        bad += st != 200
        lat.append((time.perf_counter() - t) * 1000)
        if time.time() > t_end and len(lat) >= 3:
            break
    return {"n": len(lat), "p50_ms": round(pct(lat, 50), 1), "p95_ms": round(pct(lat, 95), 1), "errors": bad}


def scale_reads(data: Path, sample: dict) -> dict:
    """The Phase-A read set against one large project: the four summary pages (the A2 subject), a SQL-workbench
    list query and a trace open (both controls A2 does not touch). Pages at SCALE_WINDOW, which is a rollup
    window after A2 and a raw scan before it."""
    srv = Server(data)
    time.sleep(3)
    res: dict = {"idle_rss_mb": round(srv.rss_mb(), 1)}
    base = f"/o/local/p/{SCALE_PROJECT}"
    for key, path in [("page_services", f"{base}/services?window={SCALE_WINDOW}"),
                      ("page_agents", f"{base}/agents?window={SCALE_WINDOW}"),
                      ("page_errors", f"{base}/errors?window={SCALE_WINDOW}"),
                      ("page_llms", f"{base}/llms?window={SCALE_WINDOW}")]:
        res[key] = measure(srv, key, [path], budget_s=120.0, max_n=15)
        print("  ", key, res[key], flush=True)
    res["sql_list"] = measure_query(srv, WORKBENCH_SQL, SCALE_WINDOW, 100)
    rng = random.Random(1)
    pick = [rng.choice(sample["traces"]) for _ in range(60)]
    res["open_trace"] = measure(srv, "open", [f"/api/traces/{t[1]}?project={SCALE_PROJECT}" for t in pick], budget_s=60.0, max_n=60)
    res["rss_after_reads_mb"] = round(srv.rss_mb(), 1)
    srv.stop()
    return res


def run_scale(args) -> None:
    global SPREAD_DAYS
    SPREAD_DAYS = args.spread_days
    out_path = ROOT / "bench" / f"results-{args.label}.json"
    results = json.loads(out_path.read_text()) if out_path.exists() else {}
    results["machine"] = machine()
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    for size in [int(x) for x in args.scale_sizes.split(",") if x]:
        key = str(size)
        r = results.setdefault(key, {})
        d = work / f"{args.label}-scale-{size}"
        shutil.rmtree(d, ignore_errors=True)
        print(f"== {size:,} spans in one project '{SCALE_PROJECT}' over {SPREAD_DAYS} d: ingest (Ingestor)", flush=True)
        r["ingest_direct"], sample = ingest_scale(d, size, args.seed)
        r["db_bytes"] = dir_bytes(d)
        print(r["ingest_direct"], r["db_bytes"] // 2**20, "MiB", flush=True)
        print("   reads", flush=True)
        r["reads"] = scale_reads(d, sample)
        print(r["reads"], flush=True)
        shutil.rmtree(d, ignore_errors=True)  # synthetic data never outlives a run
        out_path.write_text(json.dumps(results, indent=1))
    shutil.rmtree(work, ignore_errors=True) if not any(work.iterdir()) else None


def scale_markdown(path: str) -> str:
    res = json.loads(Path(path).read_text())
    m = res["machine"]
    lines = [f"Machine: {m['cpu']}, {m['threads']} threads, {m['ram_mb']} MiB RAM, kernel {m['kernel']}, Python {m['python']}.", ""]
    sizes = sorted((k for k in res if k.isdigit()), key=int)
    lines += ["| metric | " + " | ".join(f"{int(s):,} spans" for s in sizes) + " |", "|---|" + "---|" * len(sizes)]

    def row(name, fn):
        vals = []
        for s in sizes:
            try:
                vals.append(str(fn(res[s])))
            except (KeyError, TypeError, IndexError):
                vals.append("-")
        lines.append(f"| {name} | " + " | ".join(vals) + " |")

    row("ingest spans/s", lambda r: f"{r['ingest_direct']['spans_per_s']:,}")
    row("ingest seconds", lambda r: f"{r['ingest_direct']['seconds']:,}")
    for k, label in [("page_services", "Services page p50 / p95 (ms)"), ("page_agents", "Agents page p50 / p95 (ms)"),
                     ("page_errors", "Errors page p50 / p95 (ms)"), ("page_llms", "LLMs page p50 / p95 (ms)"),
                     ("sql_list", "SQL-workbench list p50 / p95 (ms)"), ("open_trace", "open one trace p50 / p95 (ms)")]:
        row(label, lambda r, k=k: f"{r['reads'][k]['p50_ms']:,} / {r['reads'][k]['p95_ms']:,}")
    row("summary-page non-200s", lambda r: sum(r["reads"][k]["errors"] for k in ("page_services", "page_agents", "page_errors", "page_llms")))
    row("DB size on disk (MiB)", lambda r: f"{r['db_bytes'] // 2**20:,}")
    row("idle RSS (MiB)", lambda r: r["reads"]["idle_rss_mb"])
    row("RSS after reads (MiB)", lambda r: r["reads"]["rss_after_reads_mb"])
    return "\n".join(lines)


def run(args) -> None:
    out_path = ROOT / "bench" / f"results-{args.label}.json"
    results = json.loads(out_path.read_text()) if out_path.exists() else {}
    results["machine"] = machine()
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    for size in [int(x) for x in args.sizes.split(",") if x]:
        key = str(size)
        r = results.setdefault(key, {})
        d = work / f"{args.label}-{size}"
        shutil.rmtree(d, ignore_errors=True)
        print(f"== {size} spans: ingest (Ingestor)", flush=True)
        r["ingest_direct"], sample = ingest_direct(d, size, args.seed)
        r["db_bytes"] = dir_bytes(d)
        print(r["ingest_direct"], r["db_bytes"] // 2**20, "MiB", flush=True)
        if "reads" not in args.skip:
            print("   reads", flush=True)
            r["reads"] = read_bench(d, sample)
            print(r["reads"], flush=True)
        if "cleanup" not in args.skip:
            print("   cleanup", flush=True)
            r["cleanup"] = cleanup_bench(d, 0.7, args.cleanup_timeout)
            print(r["cleanup"], flush=True)
        shutil.rmtree(d, ignore_errors=True)
        out_path.write_text(json.dumps(results, indent=1))
    for size in [int(x) for x in args.http_sizes.split(",") if x]:
        d = work / f"{args.label}-http-{size}"
        shutil.rmtree(d, ignore_errors=True)
        print(f"== {size} spans: ingest via HTTP", flush=True)
        results.setdefault(str(size), {})["ingest_http"] = ingest_http(d, size, args.seed)
        print(results[str(size)]["ingest_http"], flush=True)
        shutil.rmtree(d, ignore_errors=True)
        out_path.write_text(json.dumps(results, indent=1))
    shutil.rmtree(work, ignore_errors=True) if not any(work.iterdir()) else None


def markdown(path: str) -> str:
    res = json.loads(Path(path).read_text())
    m = res["machine"]
    lines = [f"Machine: {m['cpu']}, {m['threads']} threads, {m['ram_mb']} MiB RAM, kernel {m['kernel']}, Python {m['python']}.", ""]
    sizes = sorted((k for k in res if k.isdigit()), key=int)
    lines += ["| metric | " + " | ".join(f"{int(s):,} spans" for s in sizes) + " |", "|---|" + "---|" * len(sizes)]

    def row(name, fn):
        vals = []
        for s in sizes:
            try:
                vals.append(str(fn(res[s])))
            except (KeyError, TypeError):
                vals.append("-")
        lines.append(f"| {name} | " + " | ".join(vals) + " |")

    row("ingest via Ingestor (spans/s)", lambda r: f"{r['ingest_direct']['spans_per_s']:,}")
    row("ingest via HTTP POST (spans/s)", lambda r: f"{r['ingest_http']['spans_per_s']:,}")
    for k, label in [("list_first_page", "list traces, first page"), ("list_service", "list traces, service filter"),
                     ("list_errors", "list traces, errors only"), ("open_trace", "open one trace"),
                     ("sessions_list", "sessions list"), ("service_card", "service-card / span page")]:
        row(f"{label} p50 / p95 (ms)", lambda r, k=k: f"{r['reads'][k]['p50_ms']:,} / {r['reads'][k]['p95_ms']:,}")
    row("retention cleanup to 70% size (s)", lambda r: f"{r['cleanup']['seconds']:,} ({r['cleanup']['status']})")
    row("DB size on disk (MiB)", lambda r: f"{r['db_bytes'] // 2**20:,}")
    row("idle RSS (MiB)", lambda r: r["reads"]["idle_rss_mb"])
    row("RSS after reads (MiB)", lambda r: r["reads"]["rss_after_reads_mb"])
    return "\n".join(lines)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="run")
    ap.add_argument("--sizes", default="100000")
    ap.add_argument("--http-sizes", default="")
    ap.add_argument("--work", default="/tmp/claude-1003/bench")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--cleanup-timeout", type=float, default=900)
    ap.add_argument("--skip", default="", help="comma list: reads,cleanup")
    ap.add_argument("--scale", action="store_true", help="Phase-A scale mode: one large project, summary pages + workbench + trace open")
    ap.add_argument("--scale-sizes", default="10000000,50000000")
    ap.add_argument("--spread-days", type=int, default=180, help="days the synthetic data is spread over (scale runs use 7 so the 24 h window holds real load)")
    ap.add_argument("--markdown", default="")
    a = ap.parse_args()
    if a.markdown:
        print(scale_markdown(a.markdown) if a.scale else markdown(a.markdown))
    elif a.scale:
        run_scale(a)
    else:
        run(a)
