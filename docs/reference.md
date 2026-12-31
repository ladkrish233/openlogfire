# openlogfire reference

Everything in detail: setup options, frameworks, server mode, scaling, configuration. The short version is the [README](../README.md).

Free, self-hosted observability with the same pages and workflow as Pydantic Logfire, in **one container on SQLite**.
MIT licensed, no billing, no seat limits, every feature on. Not affiliated with Pydantic or Logfire.

It takes **OTLP/HTTP** traces, metrics and logs from anything OpenTelemetry-instrumented (Logfire SDK, Pydantic AI,
LangChain / LangGraph, OpenAI, plain `opentelemetry-sdk`, OpenTelemetry Collector, browsers) and shows them the way
Logfire does: Live view with SQL filters, agent runs as conversations, services, metrics, logs, dashboards, alerts,
infrastructure, frontend monitoring with session replays, and an MCP server for coding agents.

- **Simple to attach**: three lines of code locally; no account, no token, no project.
- **Light**: one process (~55 MiB RAM idle), SQLite files, no Postgres, Redis or ClickHouse.
- **Private**: data stays on your machine or server. Audio is never recorded; browser inputs are masked before upload.

## What is in it

| Area | Pages (as in Logfire) |
|---|---|
| **Explore** | **Live** (SQL filter, agent command in plain English, timeline you can shift back, filter history), **Agents** (honeycomb, per-agent Metrics / Runs / Info / Optimize), **Services**, **Metrics**, **Logs** (columns, timeline, Summarize with AI), **SQL Workbench** (with an AI SQL assistant), **Dashboards** |
| **Product & behavior** | **Frontend** (Web Vitals, errors, CSP reports), **Session replays** (rrweb-style recording and player), **Error tracking** with Issues (fingerprints, resolve / ignore, regression alerts) |
| **Infrastructure** | **Hosts**, **Docker**, **Kubernetes**, **Integrations** (25 integrations with prebuilt dashboards and on/off-by-default alerts, Detect and Install), **Fleet management** (SDKs, Collectors, Collector policies with published configs, YAML import, Flows, Settings) |
| **AI runtime** | **Agent Sandboxes**, **Managed variables** (with JSON-schema Types), **LLM Gateway** (one OpenAI-compatible endpoint: encrypted keys, aliases, fallbacks, budgets, cache, streaming; [docs/gateway.md](gateway.md)) |
| **AI inference & evals** | **LLMs and providers**, **Playground** (streaming, tools, structured output, compare), **Datasets**, **Experiments**, LLM-as-judge **Evals**, scores and feedback, **Prompts** |
| **Reliability** | **SLOs**, metric and **SQL alerts** that can be turned on and off, channels (webhook, Slack, Teams, PagerDuty, email) |
| **MCP** | A read-only MCP server at `/mcp` for Claude Code, Cursor, Codex and others; setup for 11 clients, a skill file, Dev Sessions |
| **Organizations** | General, Projects, Members, Connections, and **Security & access** (with Roles): API keys with expiry, Key policy, SSO (OIDC), MCP access, Trust policies (CI tokens without stored keys), OAuth apps. See [docs/security.md](security.md) |

Every project has Logfire's **Project settings** (General with rename, description and a danger zone, Members, Security & access, Add data, Fleet, Public traces, Delivery for alert channels, Custom panels) and an **Add data** page (set up with your coding agent, step-by-step guides, or just an API key, plus Ask AI). The sidebar's Environment picker filters every page. Favorites, What's new, log columns, Playground settings and the theme are saved on your account, so they follow you
across browsers. Every link switches pages in place without reloading, as in Logfire, and the sidebar keeps its scroll position.
**Search or jump to** (`Ctrl+K`) finds pages, traces, services, agents, dashboards, alerts, issues, prompts and settings, and runs a query with a leading `!`.
Logfire-style links such as `?last=30d` open the same time range.

Switching an app from Logfire: [docs/switch-from-logfire.md](switch-from-logfire.md). Deploy with one container and
a volume: [docs/deploy.md](deploy.md). See [What it does not do](#what-it-does-not-do) for the gaps.

> **Status:** v0.6.1, on PyPI and GHCR. One package, no Docker needed: `pip install openlogfire` includes the
> viewer and the client. Docker is optional, for a shared viewer.

### What's new

- **0.6.1**: Windows fixes (the auto-started viewer survives `uv run` / `fastapi dev` reloads; the client sends to
  `127.0.0.1`, not the slow `localhost`); Logfire SDK data is not shown twice (its "still running" copies are skipped)
  and Live and trace trees show the filled-in message (`handle where is my order`, not `handle {q}`);
  `openlogfire.exception()` marks its span failed, so Error tracking counts it; the Docker page works with the image
  (the guide gives the full `docker run` with `--group-add`); a SQL query can no longer make the server allocate
  gigabytes (one value is capped at 50 MB); long traces save about twice as fast; `openlogfire --version`; type hints
  for editors (`py.typed`); images also on Docker Hub (`krishna26l/openlogfire`).
- **0.6.0**: set up the Logfire way (`openlogfire init` / `auth` / `wizard`: sign in in the browser, pick or
  create the project; the Logfire SDK's own `logfire.configure()` then sends here); `span()`, `info()`/`warn()`/
  `error()`/`exception()`, a `LoggingHandler` and `metric_*()` in the client, and metrics sent by `configure()`;
  tracebacks shown for every exception (they were dropped); runs of pydantic-evals' `Dataset.evaluate()` on the
  Experiments page with per-case assertions and scores; Logfire's `records` column names in SQL (`message`,
  `exception_type`, `exception_message`, `http_response_status_code`, ...); the Alerts page says where alerts go.
  After upgrading, run `openlogfire rebuild-rollups` once so older model calls show their provider instead of Unknown.
- **0.5.0**: optional ClickHouse backend for large data (`[clickhouse]` extra, `CLICKHOUSE_URL`, works with a
  `CLICKHOUSE_CLUSTER`; spans, metrics and logs are copied there and the SQL Workbench and pages query it, falling back
  to SQLite); app logs (OTLP) appear in Live with level badges; Logfire-style Metrics (landing cards, namespaces,
  breakdown per attribute); Logfire-style trace detail and full-view Share; viewer time zone; readable error pages
  instead of raw JSON; AI buttons say what to set up when no model is configured; Logs Summarize covers the rows on
  screen; the Live SQL filter searches the picked range; security fixes (WebSocket origin check, ReDoS patterns).
- **0.4.0**: optional cold storage in Parquet for large data (`[cold]` extra: old days move to Parquet, traces and SQL
  queries still see them, `cold-restore` to roll back); Fleet pushes policies to Collectors over OpAMP; the Logfire SDK reads
  managed variables (`logfire.var`); metrics explorer (aggregate, group by, filters); dashboard drag, widths and variables;
  Windows tested in CI (retention now deletes old data on Windows); shorter README with screenshots.
- **0.3.1**: new logo (the flame with a dot) in the top bar and as the browser tab icon.
- **0.3.0**: every Logfire sidebar page, with Logfire's layout and look; in-place navigation; Ctrl+K search across the
  project; a real, moving Live timeline (every record counted on the server, sliding with the clock, 7 and 30 day ranges);
  Services chart per service; Agents list table; integration pages with brand logos, numbered setup steps and plain-English
  alerts; project rename and description; Organization overview; alert channels moved to Project settings > Delivery;
  per-project retention, hourly rollups and storage format v3 (upgraded automatically with a backup).

## Quickstart

```sh
pip install openlogfire                   # client + viewer in one package
pip install "openlogfire[langchain]"      # + OpenInference for LangChain / LangGraph
pip install "openlogfire[openai]"         # + OpenInference for the OpenAI SDK
pip install "openlogfire[fastapi,httpx]"  # + any web framework / client / DB integration (see below)
```

If `pip` is not found (common on Windows or in a venv without pip), run it through
Python: `python -m pip install openlogfire`. With uv: `uv pip install openlogfire` or
`uv add openlogfire`. Python 3.10 or newer. It does not install pydantic-ai:
`instrument_pydantic_ai()` uses the one you already have.

Add three lines to your agent:

```python
import openlogfire
openlogfire.configure()                 # like logfire.configure()
openlogfire.instrument_pydantic_ai()    # like logfire.instrument_pydantic_ai()
```

Run your app as usual. On every run `configure()` prints one line to stderr:

```
openlogfire viewer URL: http://127.0.0.1:8765
```

Click it. The first run starts the viewer in the background for you; later runs reuse it,
and it keeps running after your script exits, so the link still works and history persists.

For LangChain / LangGraph use `openlogfire.instrument_langchain()`, for the OpenAI SDK
`openlogfire.instrument_openai()`.

### How the local viewer works

`configure()` starts a viewer only when the endpoint is the default or a loopback host
(`localhost`, `127.0.0.1`, `::1`) and nothing is listening on the ingest port yet. It runs
`python -m traceviewer serve` detached, bound to `127.0.0.1` (OTLP on 4318, UI on 8765, or
the next free port if 8765 is taken), waits up to ~3 s for it to be healthy, and records
pid and ports in a state file. If anything fails it prints one hint line and your app
carries on (spans just fail to export, as without a viewer). A remote endpoint never
starts anything.

- **Local only, no auth.** The viewer listens on `127.0.0.1` and has no login. Anyone with
  access to your machine's loopback can read your traces. For a shared viewer see the
  Docker section below.
- **Where data lives**: Linux/macOS `~/.local/share/openlogfire` (or `~/.openlogfire` if
  that is not writable); Windows `%LOCALAPPDATA%\openlogfire`. It holds `traces.db`,
  `viewer.log` and `state.json`. Windows support is written but has not been run on a
  real Windows host. The Windows venv `python.exe` launcher starts the real interpreter as a child, so
  openlogfire records the pid the viewer reports on `/healthz` (not the spawned one); `openlogfire status`/`stop` work the same way.

### Command line

| Command | What it does |
|---|---|
| `openlogfire status` | Is the background viewer running? URL, pid, ingest port, database path. |
| `openlogfire stop` | Stops the background viewer, by asking the viewer's `/healthz` for its pid, and only if an openlogfire viewer answers. The database is kept. |
| `openlogfire open` | Opens the viewer in your browser. |
| `openlogfire serve` | Runs the viewer in the foreground (same as `traceviewer serve`, with local defaults: `127.0.0.1`, port 4318/8765, database in the data dir). |

### Settings

| Parameter | Environment variable | Default |
|---|---|---|
| `endpoint` | `OPENLOGFIRE_ENDPOINT`, then `OTEL_EXPORTER_OTLP_ENDPOINT` | `http://localhost:4318` |
| `local_viewer` | `OPENLOGFIRE_LOCAL_VIEWER=0` turns it off | on |
| `ui_url` | `OPENLOGFIRE_UI_URL` | the auto-started viewer |
| `quiet` | `OPENLOGFIRE_QUIET=1` (no printing at all) | off |
| `trace_links` | `OPENLOGFIRE_TRACE_LINKS=1` | off |
| `service_name` | `OPENLOGFIRE_SERVICE_NAME`, then `OTEL_SERVICE_NAME` | the script name |
| `token` | `OPENLOGFIRE_TOKEN` | none. Sent as `Authorization: Bearer <token>` on every OTLP export, never logged |
| `project` | `OPENLOGFIRE_PROJECT` | none. Sent as `X-OpenLogfire-Project: <name>` (local mode of a multi-user viewer) |
| `send_content` | | `True` |
| | `OPENLOGFIRE_UI_PORT`, `OPENLOGFIRE_INGEST_PORT` | 8765, 4318 |

Service name order: the `service_name` argument, `OPENLOGFIRE_SERVICE_NAME`, `OTEL_SERVICE_NAME`, then the
script name. A configured token does not change the local-viewer rule: the viewer is auto-started only for a
loopback endpoint, never for a remote one.

With `trace_links` on, a root span ending also prints
`openlogfire trace URL: http://127.0.0.1:8765/traces/<trace id>`, once per trace; that page
opens with the agent run selected. Links are printed only when the UI URL is known (an
auto-started viewer, or `ui_url`).

### Client API

| Call | What it does |
|---|---|
| `configure(endpoint=None, service_name=None, send_content=True, local_viewer=True, ui_url=None, quiet=False, trace_links=False, tracer_provider=None)` | Sets up the OTLP exporter and the local viewer. Idempotent. |
| `instrument_pydantic_ai()` | Turns on pydantic-ai instrumentation for all agents. |
| `instrument_<name>(...)`, `instrument("<name>", ...)` | Any integration in [Frameworks and servers](#frameworks-and-servers). |
| `instrument_all()` | Instruments every instrumentor installed in the environment (see below). |
| `available()` | Lists the instrumentors installed in the environment. |
| `with session("id"):` | Spans started inside carry `gen_ai.conversation.id` and `session.id`, so a chat groups into one session. |

- **Never breaks your app**: if the viewer is down, export times out after 3 s, one
  warning is logged, and your agent carries on.
- **`send_content=False`** drops prompts, completions and tool data.
- A missing optional package raises a clear `ImportError` that names what to install.

## Frameworks and servers

openlogfire is framework agnostic: each `instrument_<name>()` lazily imports the matching
OpenTelemetry-contrib (`opentelemetry-instrumentation-*`) or OpenInference instrumentor, hands it
openlogfire's tracer provider, and calls `configure()` first if you have not. Calls are idempotent. The
instrumentors are optional extras, not base dependencies: without one you get
`ImportError: ... pip install "openlogfire[fastapi]"`.

```python
import openlogfire
openlogfire.configure()
openlogfire.instrument_fastapi(app)     # app object (FastAPI/Flask/Starlette); no arg = every app created after
openlogfire.instrument_flask(app)
openlogfire.instrument_httpx()
```

Servers it cannot patch globally after the fact (an app object that already exists) need the explicit
call with the app: `instrument_fastapi(app)`, `instrument_flask(app)`, `instrument_starlette(app)`. For any
other ASGI/WSGI server or framework (Litestar, Quart, Bottle, Falcon, Pyramid, ...) wrap the app:
`app = openlogfire.instrument_asgi(app)` / `app = openlogfire.instrument_wsgi(app)`. Django: call
`openlogfire.instrument_django()` before `django.setup()` (e.g. at the top of `manage.py` / `wsgi.py`).
SQLAlchemy: pass the engine on the first call, `instrument_sqlalchemy(engine=engine)`.

Run for real = exercised against a live viewer in a throwaway venv (Linux, Python 3.12, Dec 2026) with the
span read back through `GET /api/traces/<id>`; mocked only = unit-tested with a fake instrumentor, so
the wiring is checked but not the library. Windows is untested.

| Call | Extra | Tested |
|---|---|---|
| `instrument_fastapi(app)` | `fastapi` | run for real |
| `instrument_starlette(app)` | `starlette` | run for real |
| `instrument_flask(app)` | `flask` | run for real |
| `instrument_django()` | `django` | run for real |
| `instrument_asgi(app)`, `instrument_wsgi(app)` | `asgi`, `wsgi` | run for real |
| `instrument_httpx()` | `httpx` | run for real |
| `instrument_requests()` | `requests` | run for real |
| `instrument_urllib3()` | `urllib3` | run for real |
| `instrument_aiohttp_client()` | `aiohttp` | run for real |
| `instrument_sqlalchemy(engine=...)` | `sqlalchemy` | run for real (sqlite) |
| `instrument_openai()` | `openai` | run for real (mock transport) |
| `instrument_anthropic()` | `anthropic` | run for real (mock transport) |
| `instrument_asyncpg()`, `instrument_psycopg()`, `instrument_psycopg2()` | `asyncpg`, `psycopg`, `psycopg2` | mocked only |
| `instrument_redis()`, `instrument_pymongo()`, `instrument_celery()` | `redis`, `pymongo`, `celery` | mocked only |
| `instrument_botocore()` (alias `"boto3"`) | `boto3` | mocked only |
| `instrument_langchain()` | `langchain` | run for real (see Framework support) |
| `instrument_google_genai()`, `instrument_litellm()`, `instrument_llama_index()`, `instrument_openai_agents()`, `instrument_crewai()`, `instrument_dspy()`, `instrument_groq()`, `instrument_mistralai()`, `instrument_vertexai()`, `instrument_bedrock()`, `instrument_haystack()`, `instrument_instructor()`, `instrument_smolagents()` | `google-genai`, `litellm`, `llamaindex`, `openai-agents`, `crewai`, `dspy`, `groq`, `mistralai`, `vertexai`, `bedrock`, `haystack`, `instructor`, `smolagents` | mocked only (packages exist on PyPI and install; not run) |
| `instrument_pydantic_ai()` | `pip install pydantic-ai` | run for real (`TestModel`) |

`pip install "openlogfire[all]"` installs every extra.

**Everything installed, one call.** `openlogfire.instrument_all()` instruments every instrumentor found under the
standard entry-point groups `opentelemetry_instrumentor` and `openinference_instrumentor`, so it also picks up
third-party instrumentors. One that fails or whose library is not installed is skipped with a one-line note on
stderr. It returns the names it instrumented, and `openlogfire.available()` lists what is installed. It patches
frameworks globally, so call it before you create your app (or call `instrument_fastapi(app)` for an existing one).
`openlogfire.instrument("httpx")` does the same by name (`"boto3"`, `"aiohttp"`, `"llamaindex"` are accepted aliases).

**Not included:** Logfire's `instrument_system_metrics` (metrics, not traces) and instrumentors that have no
maintained PyPI package.

**Service name `unknown_service:python`.** When openlogfire attaches to a provider you created without a
`Resource`, the viewer shows `unknown_service:...`. Name it with `OTEL_SERVICE_NAME=my-app` (or
`OPENLOGFIRE_SERVICE_NAME`), or give your own provider a `Resource`. openlogfire does not change a provider it
did not create.

Without the client you can point any OpenTelemetry exporter at the viewer:

```sh
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
```

**Logfire vs openlogfire:** the same three-line shape and a printed link, but no account,
token or project. It is plain OTLP/HTTP to a viewer on your machine (or one you host).

## Using with an existing OpenTelemetry setup

`configure()` never fights over the global provider. It picks one in this order:

1. `tracer_provider=` if you pass an SDK `TracerProvider`: openlogfire attaches to it.
2. Else, if some other code already set a global SDK `TracerProvider` (your app, Pipecat tracing, a
   leftover `logfire.configure()`): openlogfire attaches to that one. It keeps your Resource and
   service name, calls no `set_tracer_provider` and so logs no `Overriding of current TracerProvider`.
3. Else it creates its own provider and sets it as the global one.
4. If the global provider is a non-SDK one, openlogfire uses its own provider (not global) for
   `instrument_*()` and prints one note on stderr (silence with `quiet=True`).

"Attach" means adding an OTLP exporter next to whatever exporters the provider already has, which keep working.
To send to the viewer and another backend (Grafana, Jaeger, ...), keep your own exporter on the provider and call
`openlogfire.configure()` after you set it up. Spans from `trace.get_tracer(...)` then reach both.

**`uvicorn --reload` / multi-worker / Pipecat:** each restart or worker runs `configure()` again. A lock file
in the data dir makes sure only one local viewer is started; the others reuse it. For Pipecat, enable its
tracing first, then call `openlogfire.configure()` so it attaches to Pipecat's provider.

## Optional: shared viewer in Docker

Docker is not needed for local use. Use it when a team or a server should share one viewer.
Point clients at it with `OPENLOGFIRE_ENDPOINT=http://<host>:4318` and
`OPENLOGFIRE_UI_URL=http://<host>:8080` (a remote endpoint never starts a local viewer).

```sh
docker run --rm \
  -p 127.0.0.1:8080:8080 \
  -p 127.0.0.1:4318:4318 \
  -v openlogfire-data:/data \
  ghcr.io/ladkrish233/openlogfire:latest
```

The image `ghcr.io/ladkrish233/openlogfire:latest` (also tagged `0.6.1` and `0.6`) is built from this
single package. From a checkout you can also run
`docker compose up`, or build it with `docker build -t openlogfire-viewer .`. Ports bind
to `127.0.0.1` in the example and the UI has **no auth** unless you set `OPENLOGFIRE_AUTH=1` (add `-e OPENLOGFIRE_AUTH=1 -e OPENLOGFIRE_SECRET_KEY=...`, then create the first admin with `docker exec -it <container> openlogfire admin create --email ...`); do not expose it without that to an untrusted
network. If 8080 is taken, change the host side (for example `-p 127.0.0.1:8090:8080`).


## Server mode: organizations, projects, tokens

Local mode (the default) is unchanged: no login, `127.0.0.1`. It now has one implicit organization
`local` and one project per name: spans go to project `default` unless the client sends the header
`X-OpenLogfire-Project: <name>`, which creates the project on first use. The UI lives at
`/o/<org>/p/<project>/` with a project switcher; old URLs (`/`, `/traces/...`) redirect to the
`default` project. Existing 0.2.x databases are migrated in place on first start (spans move to
`local` / `default`; take a copy of the file first if the data matters).

Server mode (`OPENLOGFIRE_AUTH=1` or `openlogfire serve --auth`) is for a shared viewer:

```sh
export DB_PATH=/data/traces.db OPENLOGFIRE_SECRET_KEY=$(python -c 'import secrets;print(secrets.token_hex(32))')
openlogfire admin create --email you@example.com --org "My Org"   # prompts for a password
#   or non-interactive: OPENLOGFIRE_ADMIN_PASSWORD=... openlogfire admin create --email ...
openlogfire project create --org my-org my-agent
openlogfire token create --project my-org/my-agent            # write token olf_w_..., prints it once
openlogfire token create --project my-org/my-agent --read     # read token olf_r_... (API / embed)
openlogfire serve --auth
```

Clients send `Authorization: Bearer <write token>` (env `OPENLOGFIRE_TOKEN`); a missing, invalid or
revoked token gets `401` and nothing is written. A write token ingests into exactly its project.
A read token reads exactly its project, so an iframe needs no cookie:
`/sessions/<id>/embed?token=olf_r_...` (CSP `frame-ancestors` from `EMBED_ORIGINS` still applies).
The UI needs a login; `Settings` has Projects, Tokens (a new token is shown once, only its sha256
is stored), Members (add with a temporary password, or a single-use invite link valid 3 days) and
Organization (rename / delete). Roles: `owner` (everything, delete org), `admin` (projects, tokens,
members; cannot touch owners), `member` and `viewer` (read traces; currently identical). Anything
outside your organizations answers 404.

| Variable | Description |
|---|---|
| `OPENLOGFIRE_AUTH` | `1` = server mode. |
| `OPENLOGFIRE_SECRET_KEY` | Signs CSRF tokens. If unset, one is generated once into `<data dir>/secret.key` (mode 0600). |
| `OPENLOGFIRE_COOKIE_SECURE` | `1` = `Secure` flag on cookies. Set it behind HTTPS. |
| `OPENLOGFIRE_ADMIN_PASSWORD` | Password for non-interactive `admin create`. |

Security notes:
- **Put it behind HTTPS** (a reverse proxy) and set `OPENLOGFIRE_COOKIE_SECURE=1`; tokens and
  passwords otherwise cross the network in clear. Keep `/v1/traces` ingest on the same TLS.
- Passwords: scrypt (N=2^15, r=8, p=1, 16-byte random salt), constant-time compare, min 10 chars.
  Sessions: random 256-bit id in an `HttpOnly; SameSite=Lax` cookie, stored hashed, 14 days.
  Every form carries a CSRF token. Login errors are generic; failed logins are limited to 5 per
  15 minutes per email+IP, **in memory** (per process, reset on restart; behind a proxy all clients
  share its IP).
- **Security & access** (Settings > Security & access, admins): tokens can expire (pick a lifetime when creating one);
  **Key policy** caps the lifetime of every new token; **MCP access** switches the MCP server off for the organization;
  **Trust policies** let a CI job trade its OIDC token (GitHub Actions, GitLab, cloud identities) at `POST /v1/token/exchange`
  for a short-lived project token, matched on issuer, audience and a subject pattern; **OAuth apps** use the authorization
  code flow with PKCE (`/oauth/authorize`, `/oauth/token`, metadata at `/.well-known/oauth-authorization-server`). MCP
  clients register themselves (`/oauth/register`) and sign the user in through the browser, so no token is pasted.
- **Not done:** sending email (invites are links you hand over), password reset by email (an admin sets a new password
  via the CLI or removes/re-adds the member), 2FA, OAuth refresh tokens (an OAuth token lasts 30 days, or less under the
  key policy), trusting `X-Forwarded-For`. Retention (`RETENTION_DAYS`,
  `MAX_BYTES`) is global unless a project overrides it (`openlogfire project retention <org>/<project> --days N --error-days M`). The SQLite files are not encrypted.
- In local mode anyone who can reach the port is the owner; keep it on `127.0.0.1`.

## Scaling and limits

One process, one box, SQLite. Span data is stored per project per month (`spans/<project>/<YYYY-MM>.db` next to
`traces.db`), so the newest month is the only hot file, old data is removed by deleting files, and one busy project
cannot stall another (each has its own writer and bounded queue; a full queue answers `429` for that project only).

Measured on a 16-thread desktop with NVMe (details in [docs/perf/results.md](perf/results.md)):

- **Ingest:** ~7,000 spans/s sustained from 100k to 5M spans (about 900 agent traces/s), more over HTTP with several senders.
- **Reads stay flat:** trace list first page, opening a trace and filtered lists take 1-3 ms at 5M spans (21 GB); they
  were 1-6 s before. The trace list uses cursor pagination (`next_cursor`); counting (`?count=1`) and span-name search
  scan and are the first things to slow down (~70 ms at 1M spans).
- **Size:** ~4.4 KB per span with content compressed; `MAX_BYTES`/`RETENTION_DAYS` drop whole monthly files.
- **Metrics without scanning spans:** `GET /o/<org>/p/<project>/api/metrics?from=&to=&group_by=model,service&interval=hour|day`
  reads hourly rollups (counts, errors, tokens, cost, latency histogram; also by `user.id` and `tag` when present).
- **Heavy reads in the background:** `POST .../api/jobs {"kind":"export_traces","params":{"format":"csv"}}` (or
  `"export_dataset"`), poll
  `GET .../api/jobs/<id>`, download `.../result`.

Who it fits: a team or a product with agent traffic up to a few million spans per day on one machine, with a
retention window you can afford in disk (about 4-5 GB per million spans). What it does not do: more than one writer
process, replication or failover, a real-time firehose beyond ~7k spans/s per box, queries over many months of detail.

Beyond that, the span-storage surface is one small interface (`traceviewer/spanstore.py`, `SpanStore`): write a
batch, get a trace, list traces, sessions, content, metrics, retention. Another backend (Postgres, ClickHouse)
implements it; [docs/storage.md](storage.md) says how each method maps. Nothing else in the app touches storage.

**ClickHouse (optional, when one machine is outgrown).** With `pip install "openlogfire[clickhouse]"` and
`CLICKHOUSE_URL=http://user:pass@host:8123/database`, every stored span is also copied to ClickHouse in the background;
SQL Workbench, dashboard and alert queries run there over any window (still written in SQLite SQL, translated and sandboxed
to the project), and traces past SQLite's retention open from it (`CLICKHOUSE_RETENTION_DAYS`, default 365).
`openlogfire clickhouse-backfill` copies existing spans once. Details: [docs/clickhouse.md](clickhouse.md).

**Cold storage (optional, for large data).** With `pip install "openlogfire[cold]"` and `OPENLOGFIRE_COLD=1`, spans and message
bodies of days older than `OPENLOGFIRE_HOT_DAYS` (default 7) move each hour from the SQLite shards into one Parquet folder per day
under `cold/<project>/`, read back with DuckDB. Lists, summaries, metrics and scores stay in SQLite, so pages are unchanged; opening
an old trace reads Parquet (about 2 ms, against 0.1 ms hot). Rows leave SQLite only after the Parquet copy is read back and counted,
and retention deletes whole cold days as folders. `traceviewer cold-compact` runs it once by hand. SQL Workbench queries whose window reaches cold days run on DuckDB over
both tiers after a one-time `traceviewer cold-setup` (downloads DuckDB's signed sqlite extension; offline afterwards): the
query is still written for SQLite and is translated (LIKE case, json_extract, 'unixepoch' and 'now' dates, integer division,
grouped bare columns, positional GROUP BY, scalar min/max, iif, total, typeof, json_type, NULL order), sandboxed to the
project's own files. A query that still uses SQLite-only syntax (json_each, char(), date modifiers such as '-1 day') runs on
SQLite for the days not yet moved, and the result says which days it left out. Without the setup the page says the same.
`traceviewer cold-compact --dry-run` lists what would move; `traceviewer cold-restore [--project N] [--day YYYY-MM-DD]` moves days
back into SQLite (the rollback; a span re-sent later wins). `bench/cold_bench.py` measures all of it end to end. Measured: 42,000 spans/s moved; at 50M spans a trace opens in
18 ms p95 and a 7-day group-by takes 27 ms ([scale-parquet.md](scale-parquet.md)).

Upgrading from an older single-file database is automatic (backup `traces.db.bak-<time>` kept; counts are compared
before anything is dropped); `openlogfire migrate-storage` does it on demand and `openlogfire rebuild-rollups` recomputes
the metric tables from span data.

## What the UI shows

- **Live view**: search (press `/`), time range from 5 minutes to 30 days, filters, and a timeline like Logfire's: it
  counts every record in the window on the server (following the environment and search), slides with the clock while
  Live is on, and lets you drag to pick a window or shift it back. Traces are grouped under the day they happened, one
  monospace row per span. Traces start collapsed to their root row with a
  `+N` child count. Rows carry a service pill, `LLM` and token badges (`∑` sums
  the children), a scope pill, and a red `exception` pill on errors.
- **Details panel** (click a row; the divider is draggable):
  - **Agent Run**: the conversation. System prompt and Thinking are collapsed.
    Each tool call is a card titled by tool name with its arguments and result.
  - **Details**: arguments and attributes as JSON trees (Pretty / JSON toggle).
  - **Metrics**: input and output tokens, cache and thinking tokens, cost.
  - **Raw Data**: the full flattened record, searchable.
- **Tool spans** show as the plain tool name (for example `list_reminders`) with
  a Tool panel for arguments, result and any traceback.
- **Embeddable**: `/sessions/<session-id>/embed?theme=dark|light` is a chrome-free
  page for one conversation. Allowed parent sites come from `EMBED_ORIGINS`.
- Light and dark themes follow the OS setting, or pick one in the profile menu (top right).

Only agent, LLM, tool, retriever and embedding spans are shown by default. Error
spans are never hidden. Details for the sections below: [docs/features.md](features.md).

### Agent runs and All traces

A toggle above the list switches between **Agent runs** (default: agent traces, with FastAPI/ASGI/HTTP/MCP plumbing
hidden, and several top rows grouped under one row named after the agent run) and **All traces** (`?all=1`).

### Users, sessions, tags, metadata

`user.id` / `langfuse.user.id`, `session.id` / `langfuse.session.id` / `gen_ai.conversation.id`, tags and metadata are
read from OpenTelemetry attributes. Filter the list by user, tag or session (Filter menu, or
`/api/traces?user=&tag=&session=`).

### Scores and feedback

Thumbs up/down on a trace or span, or any numeric / boolean / categorical score with a comment, from the UI or
`POST .../api/traces/<id>/scores` (session as member, or the project's write token). Filter and sort the list by score
(`?score=feedback&score_min=1&sort=score_desc`).

### Dashboards

Build your own dashboards from SQL panels, or install the prebuilt ones that come with each integration. The overview at
`/o/<org>/p/<project>/dashboard` (traces, errors, latency p50/p95, tokens and cost by model, top tools, top users) reads the
rollups, so it needs no span scan. Charts are inline SVG, no chart library.

### Datasets

Collect traces or spans as (input, expected output) items, edit them, and export JSON or CSV
(`.../api/datasets/<id>/export?format=csv`; big ones through `POST .../api/jobs {"kind":"export_dataset",...}`).
Items copy their data, so they outlive retention.

## Prompts, evals, alerts, SSO

Four optional features, all per project (SSO per server), off until you use them. Details in `docs/`.

- **Prompts** ([docs/prompts.md](prompts.md)): named prompts with immutable numbered versions and labels such as
  `production`, text or chat templates with `{{variables}}`, diff view, and `openlogfire.get_prompt("name", label="production").compile(**vars)`
  (read token, cached 60 s, tags the current span with the prompt name and version).
- **Evals** ([docs/evals.md](evals.md)): LLM-as-judge scoring through any OpenAI-compatible endpoint set in the
  viewer's environment (`OPENLOGFIRE_JUDGE_URL`, `OPENLOGFIRE_JUDGE_KEY`; the key is env-only, never stored). Runs on new
  traces or on demand over a dataset and writes scores with source `eval`. *Tested only against a local fake server.*
- **Alerts and webhooks** ([docs/alerts.md](alerts.md)): channels live in Project settings > Delivery; rules on error rate, p95 latency, cost or trace count over
  hour-aligned windows (read from the rollups), cooldowns, HMAC-signed JSON / Slack / Teams webhooks, PagerDuty (Events API v2,
  one incident per rule), email, retries with
  backoff, a delivery log and a "Test webhook" button. Outbound calls are SSRF-guarded (link-local and metadata
  addresses are always blocked; `OPENLOGFIRE_OUTBOUND_ALLOW` and `OPENLOGFIRE_OUTBOUND_BLOCK_PRIVATE` tighten it).
- **SSO** ([docs/sso.md](sso.md)): OpenID Connect authorization-code flow with PKCE, RS256 ID tokens verified against the
  issuer's JWKS, auto-provisioning into a default org, an org-level "require SSO" switch (owners keep a password).
  *Tested only against a local fake IdP.*

The `evals` and `sso` extras (`pip install "openlogfire[evals,sso]"`) add no packages: everything runs on the standard
library.

## Quick how-tos

- **Connect Claude Code (MCP):** `claude mcp add --transport http openlogfire http://127.0.0.1:8765/mcp` for the local viewer. On a
  server, Claude Code signs you in through the browser (OAuth), or add `--header "Authorization: Bearer <read token>"`.
  The MCP page (top bar) has setup for 11 clients and a skill file. Tools: `query`, `schema`, `find_exceptions`,
  `get_trace`, `list_agents`, `trace_link`.
- **Session replays:** add `data-replay="on"` to the browser script tag (Frontend > Add app shows the tag). Inputs are
  masked in the browser; mark more with `data-olf-mask`, leave parts out with `data-olf-block`.
- **Error tracking Issues:** Error tracking > Enable Issues groups repeats of an exception into one issue; new issues and
  regressions go to the project's alert channels.
- **Fleet:** Fleet management > Policies > Add host or Add Kubernetes cluster (or import your `config.yaml`), Publish,
  then run the Collector with `--config <the policy's private link>`.
- **Fleet with OpAMP (push config to running Collectors):** run the Collector under the
  [OpAMP Supervisor](https://github.com/open-telemetry/opentelemetry-collector-contrib/tree/main/cmd/opampsupervisor) with
  `server.endpoint: <viewer>/v1/opamp` (Fleet > Collectors shows a ready `supervisor.yaml`). The Collector appears with its health and
  running config; pick a policy for it and it is pushed and applied, again whenever the policy changes, and a config the Collector
  rejects shows as Failed with its error. Both OpAMP transports work: `http://…/v1/opamp` (the Collector checks in every 30 s)
and `ws://…/v1/opamp`, where a changed policy is pushed at once (applied in about 7 s, including the Collector's restart).
Proven with Supervisor and Collector 0.166.0.
- **CI without stored keys:** Settings > Security & access > Trust policies, then exchange the job's OIDC token at
  `POST /v1/token/exchange` (the page shows a GitHub Actions snippet).

## What it does not do

Honest gaps against Logfire:

- **Scale:** one process and one box (about 7,000 spans/s ingest; see [Scaling and limits](#scaling-and-limits)). No
  replication or failover, and no cross-region data.
- **Environment picker**: a picked environment makes the overview pages read span rows instead of hourly rollups (exact, slower on very large projects). Metric points sent before this version carry no environment, so they drop out when one is picked.
- **Only Logfire's pages.** Earlier extras are gone: API health probes, the Docker Security tab, the Users page (Live's user filter covers it), the org-wide Retention page (retention is per project in Project settings > General) and the Audit log page (events are still recorded; admins read them at `/o/<org>/api/audit`).
- **Hosted extras:** no billing or plans (everything is on), no Pydantic-hosted AI. The AI features (SQL assistant, Live
  agent command, Summarize logs, agent Optimize, Playground) use any model you add on the Gateway page; they were checked
  with a local reasoning model and a stand-in.
- **Session replay** records the DOM and its changes (no canvas or video content, no cross-origin iframes, no network
  panel).
- **OAuth** issues 30-day access tokens without refresh tokens.

## Framework support

Tested with a fake chat model (no API keys) driving a LangGraph `create_agent`
that calls two tools (`list_reminders` ok, `list_checkins` failing), langchain
1.6 / langgraph 1.3, Dec 2026. Fixtures are real captured spans
(`tests/langchain_fixtures.json`). Pydantic AI is tested with the `TestModel` and
with the OneRock harness in a dev stack.

| Route (package) | Ran | Works | Does not |
|---|---|---|---|
| Pydantic AI (`instrument_pydantic_ai()`) | yes | Agent run conversation, tool args and results, tokens, session id | Not run against real model providers or streaming in this repo's tests |
| OpenInference (`openinference-instrumentation-langchain` 0.1.93) | yes | Kinds, session (`session.id`), tokens (`llm.token_count.*`), LLM messages with tool calls, agent-run conversation on the root span, tool args paired from the LLM call, errors | Tool span `input.value` is a bare string, so args come from the conversation; no system prompt card on the agent run; no exception message |
| Traceloop / OpenLLMetry (`opentelemetry-instrumentation-langchain` 0.64.0) | yes | `gen_ai.*` kinds, session (`gen_ai.conversation.id`), tokens, tool args/result (`traceloop.entity.*`), agent-run conversation, errors | Chat spans carry no messages and the model is `unknown` (no content emitted for the fake model); `create_agent` is its own trace; older `gen_ai.prompt.N.*` flat keys not tested |
| LangSmith OTel export (`langsmith[otel]` 0.16.12, `LANGSMITH_OTEL_ENABLED`) | yes | Kinds, session (`langsmith.metadata.session_id` / `thread_id`), tokens, LLM messages, tool args/result, agent-run conversation | Failed tool spans carry no exception message |
| OpenAI SDK (`instrument_openai()`) | partly | LLM span with tokens and cost, checked against a mock transport through the API | Not checked in the UI or with a real key |
| Any route, failed run | yes | Error flags and badges | A run that raises has no output, so its root shows no conversation |
| LangChain's own OTel callback | no | | Nothing official found on PyPI today; not tested |

Real model providers, streaming, and agents not built on LangGraph were not
tested. Model name and cost come from `gen_ai.*` / `llm.model_name`; cost uses a
small built-in price table, so unknown models show no cost (an `operation.cost`
attribute is used when present).

## Viewer configuration

The viewer itself (`traceviewer serve`, the Docker image) is configured by environment variable (no config file). The auto-started local viewer sets the first three for you.

| Variable | Default | Description |
|---|---|---|
| `OTLP_LISTEN_ADDR` | `0.0.0.0:4318` | OTLP/HTTP ingest server (`POST /v1/traces`). |
| `UI_LISTEN_ADDR` | `0.0.0.0:8080` | UI and read API (`/healthz` for health checks). The UI port also accepts `POST /v1/traces`. |
| `DB_PATH` | `/data/traces.db` | The small catalog database (accounts, projects, tokens, jobs); span data lives next to it in `spans/<project>/<YYYY-MM>.db`. Mount `/data` to persist. Falls back to `traces.db` in the working directory when `/data` is not writable. An older single-file database is migrated automatically on first start (backup: `traces.db.bak-<time>`). |
| `RETENTION_DAYS` | unset (keep all) | Remove traces that started longer ago than this. Whole monthly files are dropped (fast); only the month the cutoff falls in is trimmed row by row. Applied hourly by `serve` and by `traceviewer cleanup`. |
| `RETENTION_ERROR_DAYS` | unset | Keep traces with errors this long (at least `RETENTION_DAYS`). |
| `MAX_BYTES` | unset (keep all) | Drop the oldest monthly files until span data fits this size. Same schedule. |
| `JOB_TTL_S` | 86400 | Finished export jobs and their result files are removed after this. |
| `EMBED_ORIGINS` | unset | Sites allowed to frame the `/sessions/<id>/embed` page (CSP `frame-ancestors`). |
| `OPENLOGFIRE_AUTH` | unset (local mode) | `1` enables server mode; see [Server mode](#server-mode-organizations-projects-tokens). |
| `MAX_REQUEST_BYTES` | 64 MiB | Largest accepted ingest request (`413` above it). |
| `SCHEDULER_INTERVAL_S` | 30 | Tick of the in-process scheduler (alert rules, webhook retries, eval runs); `0` turns it off. |
| `OPENLOGFIRE_JUDGE_URL`, `_KEY`, `_MODEL` | unset | Eval judge endpoint; a `__<PROJECT_SLUG>` suffix overrides per project. See [docs/evals.md](evals.md). |
| `OPENLOGFIRE_OUTBOUND_ALLOW`, `OPENLOGFIRE_OUTBOUND_BLOCK_PRIVATE` | unset | Outbound policy for webhooks, judge and OIDC calls. See [docs/alerts.md](alerts.md#outbound-request-guard). |
| `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `OPENLOGFIRE_PUBLIC_URL`, `OIDC_DEFAULT_ORG`, `OIDC_DEFAULT_ROLE`, `OIDC_ALLOWED_DOMAINS`, `OIDC_SCOPES` | unset | Single sign-on. See [docs/sso.md](sso.md). |
| `INGEST_QUEUE_SIZE` | 1000 | Bounded ingest queue **per project**; when a project's queue is full its sender gets `429` and retries, other projects are unaffected. |

By default **nothing is deleted**. Heavy payloads (messages, tool arguments and
results) are stored separately from spans and are only loaded when you open a
span.

`GET /healthz` on the UI port returns `{"status": "ok"}`. The image ships a
`HEALTHCHECK` (Python, no `curl`) that polls it.

## Layout

```
src/openlogfire/   the client + CLI (configure, instrument_*, local viewer lifecycle)
src/traceviewer/   the viewer (OTLP ingest, partitioned SQLite store, rollups, jobs, UI)
bench/             storage benchmark (`bench_storage.py`); docs/perf has the measurements, docs/storage.md the design
tests/             all tests
pyproject.toml     one distribution: openlogfire (console scripts: openlogfire, traceviewer)
docs/specs/v1.md   the v1 spec
```

## Development

```sh
python -m venv .venv
.venv/bin/pip install -r requirements-dev.txt      # Windows: .venv\Scripts\pip.exe
.venv/bin/python -m pytest
```

Tests that need pydantic-ai or the OpenInference instrumentors skip when those packages
are not installed.

## LLM gateway

Point any OpenAI client at `<viewer>/o/<org>/p/<project>/gateway/v1` with the project's write token and every call is traced: model list and aliases, load balancing,
retries, fallbacks, rate limit, daily budget, cache, streaming, and a daily health check that notifies your webhooks. See [docs/gateway.md](gateway.md)
and, for running it on a server, [docs/deploy.md](deploy.md).

## Publishing

- **PyPI**: `openlogfire` is the single package (client + viewer); the latest is 0.6.1. A fix needs a new version,
  because PyPI does not allow re-uploading one. Release: bump the version in `pyproject.toml` and
  `src/traceviewer/__init__.py`, `uv build`, `twine upload`, then tag `vX.Y.Z`.
- **Image**: built and pushed to GHCR on version tags (`.github/workflows/publish.yml`), `linux/amd64` only.
  `v0.6.1` is published (`latest`, `0.6.1`, `0.6`).
- **Docker Hub**: `krishna26l/openlogfire` (`latest`, `0.6.1`, `0.6`). The same workflow pushes it once the repository has two secrets:
  `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` (an access token from Docker Hub > Account settings > Personal access
  tokens, Read & Write). Without them that step is skipped. To publish an existing tag after adding them, re-run its
  `publish` workflow.

## License

MIT, see [LICENSE](../LICENSE).
