# Switch an app from Logfire to openlogfire

Your app keeps the Logfire SDK. Only the destination changes, so no code beyond one line.

```python
import logfire
logfire.configure(send_to_logfire=False, service_name="my-app")   # was: send_to_logfire="if-token-present"
logfire.instrument_pydantic_ai()                                    # unchanged
```

Point the SDK at the viewer with the standard OpenTelemetry variables (the write token comes from Settings > Tokens):

```bash
OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318        # or https://your-host:4318 behind TLS
OTEL_EXPORTER_OTLP_HEADERS="authorization=Bearer%20<write token>"   # the space must be %20
```

Local mode needs no token. Agents, model calls and tool calls appear under Live, Agents and LLMs; metrics and logs the SDK sends appear under Metrics and Logs. The top bar's **Add data** page has the same steps for other languages and frameworks.

## Attach a saved prompt to a request

Save the prompt on the Prompts page and give a version the `production` label. Then call the gateway:

```json
{"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}],
 "openlogfire_prompt": {"name": "assistant", "label": "production", "variables": {"user": "Krishna"}}}
```

The saved prompt goes in front of `messages`, and the span records `openlogfire.prompt = assistant@v3`.

## Watch the stack

- **Infrastructure > API health**: add `http://127.0.0.1:8000/health` as a probe (allow the host with `OPENLOGFIRE_ALLOW_HOSTS=127.0.0.1`). Two failures in a row alert your webhooks.
- **Infrastructure > Containers / Security**: mount the Docker socket read-only (`-v /var/run/docker.sock:/var/run/docker.sock:ro`, better a socket proxy) and set `OPENLOGFIRE_DOCKER_ALERT_PROJECT=<org>/<project>` for alerts.
