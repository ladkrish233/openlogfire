# Phase 2 features

Five features on top of the sharded storage ([storage.md](storage.md)). Every route lives under
`/o/<org>/p/<project>/...` (bare legacy paths redirect into a project, as before), every lookup is scoped by the
caller's project, and anything outside it answers 404. Roles: **viewer** reads, **member** writes (scores, dataset
items), **admin** deletes a dataset. A read token never writes. UI POSTs carry a CSRF token; API writes must send
`application/json` (a cross-site form cannot).

## Where the new data lives

| data | where | why |
|---|---|---|
| user id, tags | shard: `trace_summary.user_id`, table `trace_tag(tag, trace_id)` | per trace, rebuilt with the summary, dropped with the trace by retention |
| scores | shard: table `score` | per trace or span, so they follow the trace's retention |
| tool call counts | shard: table `rollup_tool(hour, tool, calls, errors)` | dashboard reads rollups only; adjusted by delta like `rollup_hourly`, rebuilt by `rebuild-rollups` |
| datasets and items | catalog: `datasets`, `dataset_items` | small, project-wide, must outlive retention; an item *copies* its input/output and only references the trace |

Shard schema version is `PRAGMA user_version = 3`. A version 1 shard is upgraded when the viewer opens the data
directory (`Store.__init__`): new tables, `ALTER TABLE trace_summary ADD COLUMN user_id`, then one pass over the shard's
spans to fill `user_id`, `trace_tag` and `rollup_tool` for old traces. A version 2 shard gets the v3 rollup columns
(`rollup_hourly.dur_ms` and `.error_traces`) and the `rollup_model` / `rollup_agent` / `rollup_error` tables, each
backfilled from the shard's existing spans so the summary pages show the old data without a manual
`rebuild-rollups`. Those passes read every span of the shard once (seconds per million spans); they run in one
transaction and roll back on error. The catalog tables are `CREATE TABLE IF NOT EXISTS`, applied on every open, so
the catalog stays at version 2.

## 1. Agent runs and All traces

The live page has a toggle, **Agent runs** (default) and **All traces** (`?all=1`). Agent runs lists only traces
with agent/LLM/tool/retriever/embedding spans and hides plumbing inside them. `is_noise` now also hides FastAPI /
Starlette / ASGI spans (`... http send`, `... http receive`, `FastAPI arguments`, spans from a scope named
`*fastapi*`, `*starlette*`, `*asgi*`, spans carrying `fastapi.*` attributes). Errors are never hidden. When hiding a
parent leaves several top-level rows, they hang under one row named after the agent run (`gen_ai.agent.name`, else the
`invoke_agent <name>` span name); that row is synthetic and has no span panel.

## 2. Users, sessions, tags, metadata

Read from: `user.id`, `enduser.id`, `langfuse.user.id`; `session.id`, `gen_ai.conversation.id`,
`langfuse.session.id` (plus the existing Traceloop/LangSmith keys); tags from `tag`, `tags`, `logfire.tags`,
`langfuse.trace.tags`, `tag.tags` (list, JSON list text, or one string); metadata from `langfuse.trace.metadata.*`,
`langsmith.metadata.*`, `metadata.*` or a JSON `metadata` attribute (shown on the trace page, not indexed).

- Filters on the live page (Filter menu) and `GET .../api/traces?user=&tag=&session=`.
- `GET .../api/users` and the **Users** page: traces, errors, tokens, cost, last seen.
- A trace's user is the first user id in start order; its tags are the union over its spans.

## 3. Scores and feedback

A score has a `name`, a type (`numeric`, `boolean`, `categorical`), a `value` or `label`, an optional `comment`, a
`source` (`api`, `ui`, `eval`) and attaches to a trace or one span.

```
POST   .../api/traces/<trace>/scores   {"name":"quality","data_type":"numeric","value":0.8,"comment":"...","span_id":"<hex>"}
GET    .../api/traces/<trace>/scores
DELETE .../api/traces/<trace>/scores/<id>
```

POST also accepts the project's **write token** (`Authorization: Bearer olf_w_...`), so an instrumented app can score its
own traces; that token only reaches its own project. Thumbs up/down on the trace page and in the span panel store a
boolean score named `feedback` (source `ui`); voting again replaces your earlier vote on the same target.

List filters: `score=<name>`, `score_min`, `score_max`, `score_label`; `sort=score_desc|score_asc` orders by the mean
value of that score (offset paging only, no cursor). The dashboard shows count and mean per score name.
Not done: scores in the hourly rollups (a scan of the small `score` table is cheap enough for the dashboard).

## 4. Dashboard

`/o/<org>/p/<project>/dashboard?range=24h|7d|30d`: traces, error spans, latency p50/p95 (upper edge of the histogram
bucket), tokens and cost, charts over time (traces + errors, latency, tokens per model) as inline SVG, tables for
models, top tools, top users and scores. It reads `rollup_hourly` and `rollup_tool` only. Caveats: "errors" counts
error *spans*; the top-users table counts spans that carry the user attribute (the rollup has no per-trace user), so it is
spans, not traces, and has no cost (the Users page, from `trace_summary`, has whole-trace cost).

## 5. Datasets

```
POST   .../api/datasets {"name","description"}      GET .../api/datasets      GET/DELETE .../api/datasets/<id>
POST   .../api/datasets/<id>/items {"trace_id","span_id","input","expected_output","metadata"}
PATCH  .../api/datasets/<id>/items/<item> {"input","expected_output"}     DELETE .../api/datasets/<id>/items/<item>
GET    .../api/datasets/<id>/export?format=json|csv                       (up to 5000 items)
POST   .../api/jobs {"kind":"export_dataset","params":{"dataset_id":1,"format":"csv"}}   (any size, then poll and download)
```

Adding an item with a `trace_id` copies the span's recorded input and output (default span: the agent run) unless you
pass them. The UI: **Datasets** page, "Add to dataset" on the trace page and span panel, editable items, export links.
CSV cells that start with `= + - @` are prefixed with `'` so spreadsheets do not run them. Dataset names are unique per
project; deleting a project deletes its datasets.

## Phase 3

Prompt management ([prompts.md](prompts.md)), LLM-as-judge evals ([evals.md](evals.md)), alerts and webhooks
([alerts.md](alerts.md)) and OIDC single sign-on ([sso.md](sso.md)). Their tables (`prompts`, `prompt_versions`,
`prompt_labels`, `evals`, `alert_rules`, `webhooks`, `webhook_deliveries`, `org_settings`, `oidc_identities`) are small and
project- or org-wide, so they live in the catalog and are created with `CREATE TABLE IF NOT EXISTS` on open (like
datasets); the catalog `user_version` stays 2 and older databases gain the tables when the new version opens them.

## Adding users

The Users page lists the ids your app puts on spans. With the client: `with openlogfire.user("alice@example.com"), openlogfire.session("chat-42"): ...`.
Without it: set `user.id` (or `langfuse.user.id`, `enduser.id`) as a span attribute. Through the gateway: header `x-openlogfire-user` or the OpenAI `user` field.


## Importing datasets

On a dataset page, **Import items** takes a CSV, JSON or JSONL file (or pasted text). The same thing over the API:
`POST /api/datasets/<id>/import?format=auto|csv|json|jsonl` with the file as the request body (member role or a write token; up to 10,000 rows and 5 MB).

```csv
input,expected_output,topic
What is 2+2?,4,math
Capital of France?,Paris,geo
```

The input is the first of `input`, `prompt`, `question`, `messages`; the expected output is the first of `expected_output`, `expected`, `output`,
`answer`, `completion`, `response`; `metadata` and every other column are kept as metadata. A cell (or JSON field) holding an object or array is stored as
JSON, so chat messages import as messages. JSON files are a list of objects or `{"items": [...]}`; JSONL is one object per line. An import is all-or-nothing:
a bad row cancels it and the error names the row. Imported items can be used by evals like any other.

## Experiments

**From code:** runs of [pydantic-evals](https://ai.pydantic.dev/evals/)' `Dataset.evaluate()` are listed with their dataset, case count and
assertion pass rate; a run's page shows each case's inputs, expected output, output, assertions, scores and labels. pydantic-evals sends
them through the Logfire SDK, so install `logfire pydantic-evals`, run `openlogfire init` and call `logfire.configure()` first. Runs are
read from the spans (the last 90 days).

**Through the gateway:** **Experiments** (AI Evaluations) run every item of a dataset through one model of your gateway and keep each output: choose a dataset, a model, an optional
system prompt and a user-message template (`{{input}}` is the item's input; items that are already chat-message lists are sent as is). Each item is a gateway
call, so it is a trace with tokens and cost and obeys the project's limits. The detail page shows progress, the exact-match rate against each item's expected output
(case and spacing ignored), average latency and cost, and per-item results that link to their traces. **Compare** puts two runs of one dataset side by side.
Limits: 500 items per run, one running experiment per project, a run stops after five failures in a row, and a server restart marks a running experiment as failed.
API: `GET/POST /api/experiments`, `GET/DELETE /api/experiments/<id>`.
