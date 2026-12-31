# openlogfire

**Logfire's observability, free and on your own machine.** Traces, metrics and logs with the same pages and workflow
as Pydantic Logfire, in one small container on SQLite. No account, no bill, MIT licensed. Takes data from anything
OpenTelemetry-instrumented, including the Logfire SDK. Not affiliated with Pydantic or Logfire.

![Live view with an agent run open](https://raw.githubusercontent.com/ladkrish233/openlogfire/master/docs/images/live.png)

## Run it

```sh
docker run -d --name openlogfire -p 127.0.0.1:8080:8080 -p 127.0.0.1:4318:4318 -v openlogfire-data:/data krishna26l/openlogfire
```

Open http://127.0.0.1:8080. Send OpenTelemetry (OTLP over HTTP) to `http://localhost:4318`.

| Port | What |
|---|---|
| `8080` | the web UI (it also accepts OTLP) |
| `4318` | OTLP over HTTP: `/v1/traces`, `/v1/metrics`, `/v1/logs` |

| Volume | What |
|---|---|
| `/data` | all data (SQLite files). Keep it on a named volume so updates keep your data. |

## Send data

From Python:

```sh
pip install "openlogfire[fastapi,openai]"
```

```python
import openlogfire
openlogfire.configure(endpoint="http://localhost:4318")
openlogfire.instrument_fastapi(app)
openlogfire.instrument_openai()
```

Already on the Logfire SDK? Run `openlogfire init --url http://localhost:8080` in your app's folder and keep
`logfire.configure()`. Any other OpenTelemetry app: `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318`.

## Open it to a team

There is no login until you set `-e OPENLOGFIRE_AUTH=1`, which adds sign-in, organizations, projects and API keys.
Do that, and put it behind HTTPS, before exposing it to a network. See the
[deploy guide](https://github.com/ladkrish233/openlogfire/blob/master/docs/deploy.md).

## Update

```sh
docker pull krishna26l/openlogfire
docker rm -f openlogfire
docker run -d --name openlogfire -p 127.0.0.1:8080:8080 -p 127.0.0.1:4318:4318 -v openlogfire-data:/data krishna26l/openlogfire
```

Tags: `latest`, and each version such as `0.6.1` and `0.6`. Pin a version in production.
[What's new](https://github.com/ladkrish233/openlogfire/blob/master/docs/reference.md#whats-new).

## Links

- Source, issues and full docs: https://github.com/ladkrish233/openlogfire
- Python package: https://pypi.org/project/openlogfire/
- Also on GHCR: `ghcr.io/ladkrish233/openlogfire`
- License: MIT
