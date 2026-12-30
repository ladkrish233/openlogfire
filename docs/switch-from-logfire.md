# Switch an app from Logfire to openlogfire

Your app keeps the Logfire SDK and its code. Only the destination changes, and `openlogfire init` does that the way
`logfire-cli init` does:

```bash
pip install openlogfire
openlogfire init                                   # the viewer on this machine (no sign-in)
openlogfire init --url https://logs.example.com    # a shared viewer: sign in in the browser, pick or create the project
```

It saves `.logfire/logfire_credentials.json` (the Logfire SDK's own file, with a `.gitignore` so the token is never
committed), so this sends to openlogfire unchanged:

```python
import logfire
logfire.configure()                 # prints the openlogfire project link
logfire.instrument_pydantic_ai()    # unchanged
with logfire.span("greeting"):
    logfire.info("Hello, {name}!", name="world")
```

Without the CLI, the standard OpenTelemetry variables work too (a write token from Project settings > Security & access;
local mode needs none), with `logfire.configure(send_to_logfire=False)`:

```bash
OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318        # or https://your-host:4318 behind TLS
OTEL_EXPORTER_OTLP_HEADERS="authorization=Bearer%20<write token>"   # the space must be %20
```

Or drop the Logfire SDK: the `openlogfire` client has the same calls (`configure`, `span`, `info`/`warn`/`error`,
`metric_counter`, `instrument_*`) and starts the viewer on your machine by itself.

Agents, model calls and tool calls appear under Live, Agents and LLMs; metrics and logs the SDK sends appear under Metrics and Logs. The top bar's **Add data** page has the same steps for other languages and frameworks.

## Attach a saved prompt to a request

Save the prompt on the Prompts page and give a version the `production` label. Then call the gateway:

```json
{"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}],
 "openlogfire_prompt": {"name": "assistant", "label": "production", "variables": {"user": "Krishna"}}}
```

The saved prompt goes in front of `messages`, and the span records `openlogfire.prompt = assistant@v3`.

## Managed variables (`logfire.var`)

Variables made on the Managed variables page are read by the Logfire SDK unchanged. Point it at the viewer's address and
give it an API key (a read token from Project settings > Security & access; any value works in local mode):

```python
import logfire
logfire.configure(send_to_logfire=False, api_key="olf_r_...",
                  advanced=logfire.AdvancedOptions(base_url="http://127.0.0.1:8765"))   # the viewer's UI address
greeting = logfire.var("greeting", type=str, default="Hello")
greeting.get(targeting_key=user_id).value
```

Install `logfire[variables]`. The live version is served as the `production` label; a percentage rollout as a `candidate`
label with that share; override rules (Managed variables > a variable > Overrides) as the SDK's conditional overrides, so
`greeting.get(attributes={"plan": "enterprise"})` gets the version the rule names. Changes reach running apps within about
two seconds over the SDK's live-update stream (it otherwise polls every minute).
