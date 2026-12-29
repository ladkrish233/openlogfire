# Image size and memory under load (2026-12-29)

Docker image (`docker build .`, python:3.12.11-slim base): **221 MB** (was 230 MB; our layers are about 31 MB on top of the
base image, which is the rest).

Memory, measured on the image and on a local viewer with the same numbers. Load: 8 senders posting 500-span OTLP/JSON
batches (each span with a 400-character attribute), retrying on 429 like OpenTelemetry exporters; then the Live, Services and
Agents pages.

| Moment | Process memory (anonymous RSS) |
|---|---|
| idle, empty | 52 MB |
| after 200k spans (13.8k spans/s accepted) | 220 MB |
| after 600k / 1.0M / 1.4M spans in bursts | 319 / 322 / 337 MB (levels off) |
| 30 s after the last burst | 306 MB |

Memory levels off: it is held by caches (SQLite and the trace-to-month hints), not leaked. Python objects grow only about
17 MB per 200k-span burst (tracemalloc). Settings that keep a burst from growing it further: `INGEST_MAX_QUEUED_SPANS`
(default 250,000 spans queued per project; above it senders get 429 and retry), `MALLOC_ARENA_MAX=2` in the image, and
freed memory handed back to the system when a queue drains after 20,000+ spans.

A lower span cap (50,000) was tried: it made a burst 3x slower (senders back off on 429) without lowering memory, so it
was not kept.
