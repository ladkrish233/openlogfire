"""ClickHouse tier benchmark: insert N spans (8 per trace, 30 days, 300-byte bodies) straight through chstore.insert, then
trace open, body read and Workbench queries over 30 days. CLICKHOUSE_URL must point at a scratch database."""
import json, os, random, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from traceviewer import chquery, chstore
from traceviewer.models import Span
N = int(sys.argv[1]) if len(sys.argv) > 1 else 2_000_000
NOW, rnd, SP = time.time_ns(), random.Random(1), 8
chstore.ensure()
t0, batch, done = time.time(), [], 0
for t in range(N // SP):
    start = NOW - rnd.randrange(29 * 86400) * 10**9
    for n in range(SP):
        batch.append(Span(trace_id=t.to_bytes(16, "big"), span_id=n.to_bytes(8, "big"), parent_span_id=None if n == 0 else b"\0" * 8,
                          name=f"op{n}", kind=1, start_ns=start + n * 10**6, end_ns=start + n * 10**6 + 5 * 10**8, status=0, service_name=f"svc{t % 10}",
                          attributes='{"http.route": "/r%d", "user.id": "u%d"}' % (t % 50, t % 900), resource="{}", error=t % 37 == 0,
                          received_at=start // 10**6, content=("user asked about order %d. " % t) * 10))
    if len(batch) >= 100_000:
        chstore.insert(1, batch); done += len(batch); batch = []
if batch:
    chstore.insert(1, batch); done += len(batch)
el = time.time() - t0
res = {"spans": done, "insert_s": round(el, 1), "spans_per_s": round(done / el)}
def pct(xs): xs = sorted(xs); return round(xs[len(xs) // 2], 1), round(xs[int(len(xs) * .95)], 1)
ids = [rnd.randrange(N // SP).to_bytes(16, "big") for _ in range(200)]
xs = []
for tid in ids:
    a = time.perf_counter(); assert len(chstore.get_trace(1, tid)) == SP; xs.append((time.perf_counter() - a) * 1000)
res["trace_open_ms_p50_p95"] = pct(xs)
xs = []
for tid in ids[:60]:
    a = time.perf_counter(); chstore.get_content(1, tid, (3).to_bytes(8, "big")); xs.append((time.perf_counter() - a) * 1000)
res["body_ms_p50_p95"] = pct(xs)
lo = NOW - 30 * 86400 * 10**9
for k, q in {"count": "SELECT count(*) FROM records", "by service": "SELECT service_name, count(*), avg(duration_ms) FROM records GROUP BY 1 ORDER BY 1",
             "text search": "SELECT count(*) FROM records WHERE attributes LIKE '%u42\"%'",
             "per day": "SELECT strftime('%Y-%m-%d', start_ns / 1e9, 'unixepoch') d, count(*) FROM records GROUP BY d ORDER BY d",
             "traces per user": "SELECT user_id, count(*) FROM traces GROUP BY user_id ORDER BY 2 DESC LIMIT 5"}.items():
    a = time.perf_counter(); r = chquery.run(1, q, lo, 100, "", 60); res[k + "_ms"] = round((time.perf_counter() - a) * 1000)
print(json.dumps(res, indent=1))
size = chstore._select("SELECT formatReadableSize(sum(bytes_on_disk)) AS s FROM system.parts WHERE active AND database = currentDatabase() AND table = 'spans'")
print("on disk:", size[0]["s"])
