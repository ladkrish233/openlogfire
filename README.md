<p align="center">
  <img src="https://raw.githubusercontent.com/ladkrish233/openlogfire/master/src/traceviewer/static/favicon.svg" width="72" alt="openlogfire logo">
</p>

<h1 align="center">openlogfire</h1>

<p align="center"><b>Logfire's observability, free and on your own machine.</b></p>

<p align="center">
  <a href="https://pypi.org/project/openlogfire/"><img src="https://img.shields.io/pypi/v/openlogfire" alt="PyPI"></a>
  <a href="https://pypi.org/project/openlogfire/"><img src="https://img.shields.io/pypi/pyversions/openlogfire" alt="Python versions"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue" alt="MIT license"></a>
</p>

![Live view with an agent run open](https://raw.githubusercontent.com/ladkrish233/openlogfire/master/docs/images/live.png)

openlogfire shows your traces, metrics and logs the way Pydantic Logfire does: the same pages, the same layout, the same
workflow. It runs as one small process on SQLite, so there is nothing else to install, no account and no bill.
It takes data from anything OpenTelemetry-instrumented, including the Logfire SDK. Not affiliated with Pydantic or Logfire.

## Why openlogfire

- **Every Logfire page**: Live, Agents, Services, Metrics, Logs, SQL Workbench, Dashboards, Error tracking, Integrations, Alerts and more.
- **Built for AI apps**: agent runs read as conversations with tool calls, plus LLM costs, a Playground, prompts, datasets and evals.
- **Free and open**: MIT licensed, every feature on, no seats or usage limits.
- **Light**: one process (about 55 MB of memory), SQLite files, no Postgres, Redis or ClickHouse.
- **Private**: your data stays on your machine or server. Audio is never recorded; browser inputs are masked.

## Quickstart

The same steps as Logfire's "send your first trace", with nothing to sign up for:

```sh
pip install "openlogfire[fastapi,openai]"    # the extras are the libraries you instrument, as with logfire[...]
```

```python
import logging
import openlogfire

openlogfire.configure()                      # like logfire.configure(); starts the viewer on your machine
openlogfire.instrument_fastapi(app)          # every request (also flask, django, httpx, sqlalchemy, ...)
openlogfire.instrument_openai()              # every model call, with messages, tokens and cost
logging.basicConfig(level=logging.INFO, handlers=[openlogfire.LoggingHandler()])   # your logs

with openlogfire.span("greeting"):
    openlogfire.info("Hello, {name}!", name="world")
```

Run your app. It prints a link; open it to see your traces, logs and metrics:

```
openlogfire viewer URL: http://127.0.0.1:8765
```

`span`, `info`/`warn`/`error`/`exception`, `metric_counter`/`metric_histogram` and `instrument_*` work as in the Logfire SDK.

**Already using the Logfire SDK?** Keep it. Run `openlogfire init` in your app's folder; it saves the project's
credentials in `.logfire/` the way `logfire-cli init` does, so plain `logfire.configure()` sends here.

**Already using OpenTelemetry?** Point your exporter at it: `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318`.

## Optional: a shared viewer for your team

```sh
docker run -d --name openlogfire -p 127.0.0.1:8080:8080 -p 127.0.0.1:4318:4318 -v openlogfire-data:/data krishna26l/openlogfire
```

Open http://127.0.0.1:8080. The same image is on GHCR as `ghcr.io/ladkrish233/openlogfire`. Or `docker compose up` from a checkout. There is no login until you set `OPENLOGFIRE_AUTH=1`, which adds sign-in,
organizations and API keys; do that before opening it to a network ([deploy guide](docs/deploy.md)). Then, in each app's
folder, as with Logfire:

```sh
openlogfire init --url https://logs.example.com     # sign in in the browser, pick or create the project
openlogfire wizard https://logs.example.com         # the same, then Claude Code or Codex adds the tracing for you
```

## Updating

Your data is kept across updates.

```sh
pip install -U openlogfire && openlogfire stop    # the next configure() starts the new viewer
```

With uv: `uvx openlogfire@latest serve` (plain `uvx openlogfire` keeps the cached old version), `uv tool upgrade openlogfire`
for `uv tool install`, or `uv add openlogfire@latest` in a project; then `openlogfire stop`. Check with `openlogfire --version`.

The shared Docker viewer: pull the new image and recreate the container with the same volume.

```sh
docker pull krishna26l/openlogfire
docker rm -f openlogfire
docker run -d --name openlogfire -p 127.0.0.1:8080:8080 -p 127.0.0.1:4318:4318 -v openlogfire-data:/data krishna26l/openlogfire
```

With `docker compose`: `docker compose pull && docker compose up -d`. Pin a version with a tag such as `:0.6.1`; see
[What's new](docs/reference.md#whats-new) before a big jump.

| Services | Agent metrics |
|---|---|
| ![Services](https://raw.githubusercontent.com/ladkrish233/openlogfire/master/docs/images/services.png) | ![Agent metrics](https://raw.githubusercontent.com/ladkrish233/openlogfire/master/docs/images/agents.png) |

## What it does not do

- No hosted AI: AI features use a model you add yourself.
- One process by default (about 7,000 spans per second); for more, add the optional ClickHouse tier ([docs](docs/clickhouse.md)).

## Learn more

- [Reference](docs/reference.md): every option, framework, server mode, scaling and configuration
- [Switch an app from Logfire](docs/switch-from-logfire.md)
- [Deploy](docs/deploy.md) · [Security](docs/security.md) · [LLM gateway](docs/gateway.md) · [Alerts](docs/alerts.md)

## License

MIT, see [LICENSE](LICENSE).
