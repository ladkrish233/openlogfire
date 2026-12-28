"""Scale step B spike (docs/scale-parquet.md): is a DuckDB-over-Parquet cold tier fast enough on this machine?
Generates N synthetic spans over 7 UTC days as sorted per-day Parquet files (analytic columns; message bodies in a
separate file for one day), then measures the design's go/no-go numbers."""
import json
import os
import random
import shutil
import statistics
import sys
import time

import duckdb

N = int(sys.argv[1]) if len(sys.argv) > 1 else 50_000_000
OUT = sys.argv[2] if len(sys.argv) > 2 else "/tmp/claude-1003/spike"
DAYS, SPANS_PER_TRACE = 7, 8
DAY0 = (int(time.time()) // 86400 - DAYS) * 86400
res = {"spans": N, "days": DAYS}
shutil.rmtree(OUT, ignore_errors=True)
os.makedirs(OUT)
con = duckdb.connect()
con.execute("SET threads = 8; SET memory_limit = '8GB'; SET preserve_insertion_order = false")

per_day = N // DAYS
traces_per_day = per_day // SPANS_PER_TRACE
t0 = time.time()
for d in range(DAYS):
    os.makedirs(f"{OUT}/day={d}")
    con.execute(f"""
    COPY (
      WITH t AS (SELECT range AS t FROM range({d * traces_per_day}, {(d + 1) * traces_per_day})),
      s AS (SELECT t, range AS s FROM t, range({SPANS_PER_TRACE}))
      SELECT unhex(md5(t::VARCHAR)) AS trace_id,
             unhex(substr(md5((t * 16 + s)::VARCHAR), 1, 16)) AS span_id,
             CASE WHEN s = 0 THEN NULL ELSE unhex(substr(md5((t * 16)::VARCHAR), 1, 16)) END AS parent_span_id,
             'op-' || ((t * 31 + s) % 200)::VARCHAR AS name,
             'svc-' || (t % 20)::VARCHAR AS service_name,
             ({DAY0 + d * 86400}::BIGINT + (t * 7919) % 86400) * 1000000000 + s * 1000000 AS start_ns,
             ({DAY0 + d * 86400}::BIGINT + (t * 7919) % 86400) * 1000000000 + s * 1000000 + (t % 997) * 100000 AS end_ns,
             CASE s WHEN 0 THEN 'agent' WHEN 1 THEN 'llm' WHEN 2 THEN 'tool' ELSE 'other' END AS semantic_kind,
             CASE WHEN s = 1 THEN 'gpt-4o-mini' ELSE NULL END AS model,
             (t % 50 = 0) AS is_exception,
             '{{"http.route": "/r' || (t % 300)::VARCHAR || '", "user.id": "u' || (t % 5000)::VARCHAR || '", "gen_ai.agent.name": "agent-' || (t % 40)::VARCHAR || '", "note": "' || md5(t::VARCHAR) || '"}}' AS attributes
      FROM s ORDER BY trace_id, start_ns
    ) TO '{OUT}/day={d}/spans.parquet' (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 131072)""")
res["write_s"] = round(time.time() - t0, 1)
res["write_spans_per_s"] = round(N / res["write_s"])

# message bodies for one day only (the 88% column), small row groups so one trace reads little
t0 = time.time()
con.execute(f"""COPY (SELECT trace_id, span_id, unhex(md5(span_id::VARCHAR || '0') || md5(span_id::VARCHAR || '1') || md5(span_id::VARCHAR || '2') || md5(span_id::VARCHAR || '3') || md5(span_id::VARCHAR || '4') || md5(span_id::VARCHAR || '5') || md5(span_id::VARCHAR || '6') || md5(span_id::VARCHAR || '7') || md5(span_id::VARCHAR || '8') || md5(span_id::VARCHAR || '9') || md5(span_id::VARCHAR || '10') || md5(span_id::VARCHAR || '11') || md5(span_id::VARCHAR || '12') || md5(span_id::VARCHAR || '13') || md5(span_id::VARCHAR || '14') || md5(span_id::VARCHAR || '15') || md5(span_id::VARCHAR || '16') || md5(span_id::VARCHAR || '17') || md5(span_id::VARCHAR || '18') || md5(span_id::VARCHAR || '19') || md5(span_id::VARCHAR || '20') || md5(span_id::VARCHAR || '21') || md5(span_id::VARCHAR || '22') || md5(span_id::VARCHAR || '23') || md5(span_id::VARCHAR || '24') || md5(span_id::VARCHAR || '25') || md5(span_id::VARCHAR || '26') || md5(span_id::VARCHAR || '27') || md5(span_id::VARCHAR || '28') || md5(span_id::VARCHAR || '29') || md5(span_id::VARCHAR || '30') || md5(span_id::VARCHAR || '31') || md5(span_id::VARCHAR || '32') || md5(span_id::VARCHAR || '33') || md5(span_id::VARCHAR || '34') || md5(span_id::VARCHAR || '35') || md5(span_id::VARCHAR || '36') || md5(span_id::VARCHAR || '37') || md5(span_id::VARCHAR || '38') || md5(span_id::VARCHAR || '39') || md5(span_id::VARCHAR || '40') || md5(span_id::VARCHAR || '41') || md5(span_id::VARCHAR || '42') || md5(span_id::VARCHAR || '43') || md5(span_id::VARCHAR || '44') || md5(span_id::VARCHAR || '45') || md5(span_id::VARCHAR || '46') || md5(span_id::VARCHAR || '47') || md5(span_id::VARCHAR || '48') || md5(span_id::VARCHAR || '49') || md5(span_id::VARCHAR || '50') || md5(span_id::VARCHAR || '51') || md5(span_id::VARCHAR || '52') || md5(span_id::VARCHAR || '53') || md5(span_id::VARCHAR || '54') || md5(span_id::VARCHAR || '55') || md5(span_id::VARCHAR || '56') || md5(span_id::VARCHAR || '57') || md5(span_id::VARCHAR || '58') || md5(span_id::VARCHAR || '59') || md5(span_id::VARCHAR || '60') || md5(span_id::VARCHAR || '61') || md5(span_id::VARCHAR || '62') || md5(span_id::VARCHAR || '63')) AS content FROM read_parquet('{OUT}/day=3/spans.parquet') ORDER BY trace_id)
  TO '{OUT}/day=3/content.parquet' (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 2048)""")
res["content_write_s"] = round(time.time() - t0, 1)

size = lambda pat: sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(OUT) for f in fs if f.startswith(pat))
res["spans_bytes_per_million"] = round(size("spans") / (N / 1e6))
res["content_bytes_per_span"] = round(size("content") / per_day)


def timed(sql, params=None, n=1):
    xs = []
    for _ in range(n):
        a = time.perf_counter()
        con.execute(sql, params or []).fetchall()
        xs.append((time.perf_counter() - a) * 1000)
    return xs


def p(xs, q):
    return round(sorted(xs)[min(len(xs) - 1, int(len(xs) * q))], 1)


# open one trace by id: the summary says the day, so only that day's file is read
rng = random.Random(7)
opens = []
for _ in range(60):
    d = rng.randrange(DAYS)
    t = rng.randrange(d * traces_per_day, (d + 1) * traces_per_day)
    tid = bytes.fromhex(__import__("hashlib").md5(str(t).encode()).hexdigest())
    opens += timed(f"SELECT * FROM read_parquet('{OUT}/day={d}/spans.parquet') WHERE trace_id = ?", [tid])
res["trace_open_ms_p50"], res["trace_open_ms_p95"] = p(opens, 0.5), p(opens, 0.95)

content = []
for _ in range(30):
    t = rng.randrange(3 * traces_per_day, 4 * traces_per_day)
    tid = bytes.fromhex(__import__("hashlib").md5(str(t).encode()).hexdigest())
    content += timed(f"SELECT content FROM read_parquet('{OUT}/day=3/content.parquet') WHERE trace_id = ?", [tid])
res["content_fetch_ms_p50"], res["content_fetch_ms_p95"] = p(content, 0.5), p(content, 0.95)

g24 = timed(f"SELECT service_name, count(*) FROM read_parquet('{OUT}/day=6/spans.parquet') GROUP BY 1", n=5)
g7 = timed(f"SELECT service_name, count(*) FROM read_parquet('{OUT}/day=*/spans.parquet') GROUP BY 1", n=5)
like7 = timed(f"SELECT count(*) FROM read_parquet('{OUT}/day=*/spans.parquet') WHERE attributes LIKE '%u4242\"%'", n=3)
agent7 = timed(f"SELECT json_extract_string(attributes, '$.\"gen_ai.agent.name\"') a, count(*), avg(end_ns - start_ns) FROM read_parquet('{OUT}/day=*/spans.parquet') WHERE semantic_kind = 'agent' GROUP BY 1", n=3)
res.update(groupby_24h_ms=p(g24, 0.5), groupby_7d_ms=p(g7, 0.5), like_7d_ms=p(like7, 0.5), agents_json_7d_ms=p(agent7, 0.5))
res["go_trace_open"] = res["trace_open_ms_p95"] < 100
res["go_7d_scan"] = res["groupby_7d_ms"] < 5000
print(json.dumps(res, indent=1))
