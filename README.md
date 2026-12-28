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

```sh
pip install openlogfire
```

```python
import openlogfire
openlogfire.configure()                 # like logfire.configure()
openlogfire.instrument_pydantic_ai()    # or instrument_fastapi(app), instrument_openai(), instrument_all() ...
```

Run your app. It prints a link; open it to see your traces:

```
openlogfire viewer URL: http://127.0.0.1:8765
```

The viewer starts in the background on first use and keeps your history. Already using OpenTelemetry? Point your exporter at it:

```sh
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
```

## Optional: a shared viewer for your team

```sh
docker run -p 127.0.0.1:8080:8080 -p 127.0.0.1:4318:4318 -v openlogfire-data:/data ghcr.io/ladkrish233/openlogfire:latest
```

Or `docker compose up` from a checkout. There is no login until you set `OPENLOGFIRE_AUTH=1`, which adds sign-in,
organizations and API keys; do that before opening it to a network ([deploy guide](docs/deploy.md)).

| Services | Agent metrics |
|---|---|
| ![Services](https://raw.githubusercontent.com/ladkrish233/openlogfire/master/docs/images/services.png) | ![Agent metrics](https://raw.githubusercontent.com/ladkrish233/openlogfire/master/docs/images/agents.png) |

## What it does not do

- Runs on one machine (about 7,000 spans per second); no clustering or failover.
- No hosted AI: AI features use a model you add yourself.
- Windows is not tested yet.

## Learn more

- [Reference](docs/reference.md): every option, framework, server mode, scaling and configuration
- [Switch an app from Logfire](docs/switch-from-logfire.md)
- [Deploy](docs/deploy.md) · [Security](docs/security.md) · [LLM gateway](docs/gateway.md) · [Alerts](docs/alerts.md)

## License

MIT, see [LICENSE](LICENSE).
