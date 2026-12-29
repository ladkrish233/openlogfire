"""End-to-end cold tier benchmark through the real Store: seed N traces over 30 days, then measure trace open and span
body before and after moving days older than 7 to Parquet, the compaction rate, SQL Workbench queries over 30 days
(DuckDB over both tiers) and a restore. Needs the [cold] extra and `traceviewer cold-setup` for the SQL part.

    python bench/cold_bench.py 250000 /tmp/coldbench      # 250k traces x 8 spans = 2M spans
"""
import json
import os
import random
import shutil
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
os.environ.setdefault("OPENLOGFIRE_HOT_DAYS", "7")
from traceviewer import coldquery, coldstore, sqlquery  # noqa: E402
from traceviewer.models import Span  # noqa: E402
from traceviewer.store import Store  # noqa: E402

N = int(sys.argv[1]) if len(sys.argv) > 1 else 50_000
D = sys.argv[2] if len(sys.argv) > 2 else "/tmp/coldbench"
SPANS = 8
shutil.rmtree(D, ignore_errors=True)
os.makedirs(D)
NOW, rnd = time.time_ns(), random.Random(1)
s = Store(D + "/traces.db")
res = {"spans": N * SPANS}
t0, batch = time.time(), []
for t in range(N):
    start = NOW - rnd.randrange(29 * 86400) * 10**9  # inside the 30-day window even after the minutes the run takes
    for n in range(SPANS):
        batch.append(Span(trace_id=t.to_bytes(16, "big"), span_id=n.to_bytes(8, "big"), parent_span_id=None if n == 0 else b"\0" * 8,
                          name=f"op{n}", kind=1, start_ns=start + n * 10**6, end_ns=start + n * 10**6 + 5 * 10**8, status=0,
                          service_name=f"svc{t % 10}", attributes='{"http.route": "/r%d", "user.id": "u%d"}' % (t % 50, t % 900), resource="{}",
                          error=t % 37 == 0, received_at=start // 10**6, content=("user asked about order %d. " % t) * 40 + os.urandom(300).hex()))
    if len(batch) >= 4000:
        s.upsert_spans(1, batch)
        batch = []
if batch:
    s.upsert_spans(1, batch)
res["seed_s"] = round(time.time() - t0)
ids = [rnd.randrange(N).to_bytes(16, "big") for _ in range(200)]


def pct(xs):
    xs = sorted(xs)
    return round(xs[len(xs) // 2], 2), round(xs[int(len(xs) * .95)], 2)


def opens():
    xs = []
    for tid in ids:
        a = time.perf_counter()
        s.get_trace(1, tid)
        xs.append((time.perf_counter() - a) * 1000)
    return pct(xs)


def bodies():
    xs = []
    for tid in ids[:60]:
        a = time.perf_counter()
        s.get_span_content(1, tid, (3).to_bytes(8, "big"))
        xs.append((time.perf_counter() - a) * 1000)
    return pct(xs)


QUERIES = {"count": "SELECT count(*) FROM records", "by service": "SELECT service_name, count(*), avg(duration_ms) FROM records GROUP BY 1 ORDER BY 1",
           "text search": "SELECT count(*) FROM records WHERE attributes LIKE '%u42\"%'",
           "per day": "SELECT strftime('%Y-%m-%d', start_ns / 1e9, 'unixepoch') d, count(*) FROM records GROUP BY d ORDER BY d"}


def queries():
    out = {}
    for k, q in QUERIES.items():
        a = time.perf_counter()
        r = sqlquery.run(s, 1, q, "30d", 100, internal=True)
        out[k] = {"ms": round((time.perf_counter() - a) * 1000), "engine": r.get("engine", "sqlite"), "first": r["rows"][0]}
    return out


spans_before = [len(s.get_trace(1, t)) for t in ids]
res["hot_open_ms"], res["hot_body_ms"] = opens(), bodies()
res["sql_30d_before"] = queries()
t0 = time.time()
moved = coldstore.compact(s, max_days=100)
el = time.time() - t0
res.update(moved=moved, compact_s=round(el, 1), compact_spans_per_s=round(moved / el))
res["cold_open_ms"], res["cold_body_ms"] = opens(), bodies()
assert [len(s.get_trace(1, t)) for t in ids] == spans_before, "trace contents changed"
if coldquery.ready():
    res["sql_30d_after"] = queries()
    diff = {k: (res["sql_30d_before"][k]["first"], res["sql_30d_after"][k]["first"]) for k in QUERIES
            if res["sql_30d_after"][k]["first"] != res["sql_30d_before"][k]["first"]}
    assert not diff, f"query answers changed: {diff}"
t0 = time.time()
res["restored"] = coldstore.restore(s)
res["restore_s"] = round(time.time() - t0, 1)
assert [len(s.get_trace(1, t)) for t in ids] == spans_before, "restore changed trace contents"
print(json.dumps(res, indent=1, default=str))
