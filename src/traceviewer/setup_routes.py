"""Add data (as in Logfire's "Add data to Logfire"): set up with a coding agent, set it up yourself from a guide per language,
agent framework or infrastructure, or just get a write token. "Stuck? Ask AI" answers with a Gateway model."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from . import sqlai
from .api import get_store, json_body
from .auth import Scope, get_auth, ui_scope
from .explore_routes import _ingest_url
from .gateway import GatewayError
from .gateway_routes import get_gateway
from .store import Store
from .ui import _theme, templates

router = APIRouter()

ENV = "OTEL_EXPORTER_OTLP_ENDPOINT={endpoint}{headers}"
PY_LOGFIRE = 'pip install logfire\n\nimport logfire\nlogfire.configure(send_to_logfire=False, service_name="my-app")  # sends to OTEL_EXPORTER_OTLP_ENDPOINT\n'
# Logfire's "Send your first trace", step for step: install, connect the project ({init}), configure, a span with a log in it
PY_OLF = ('pip install "openlogfire[fastapi,openai]"   # extras: the libraries you instrument\n{init}\n\n'
          "import logging\nimport openlogfire\n\nopenlogfire.configure()\n"
          "openlogfire.instrument_fastapi(app)   # every request (or instrument_flask, instrument_django, ...)\n"
          "openlogfire.instrument_openai()       # every model call: messages, tokens, cost\n"
          "logging.basicConfig(level=logging.INFO, handlers=[openlogfire.LoggingHandler()])   # your logs\n\n"
          "with openlogfire.span('greeting'):\n    openlogfire.info('Hello, {{name}}!', name='world')")
PY_SDK = ("pip install logfire openlogfire\nopenlogfire init{init_url}   # saves .logfire/logfire_credentials.json, which logfire.configure() reads\n\n"
          "import logfire\n\nlogfire.configure()\nlogfire.instrument_fastapi(app)\n\n"
          "with logfire.span('greeting'):\n    logfire.info('Hello, {{name}}!', name='world')")
# (key, title, blurb, code). {endpoint} and {headers} are filled in per project.
GUIDES = {
    "Languages": [
        ("python-olf", "Python", "The openlogfire client: Logfire's API (span, info, instrument_*), and it starts the viewer on your machine.", PY_OLF),
        ("python", "Python (Logfire SDK)", "Keep the Logfire SDK: `openlogfire init` connects the folder and logfire.configure() sends here.", PY_SDK),
        ("typescript", "TypeScript / Node.js", "OpenTelemetry Node SDK with the OTLP/HTTP exporter.",
         "npm i @opentelemetry/sdk-node @opentelemetry/auto-instrumentations-node @opentelemetry/exporter-trace-otlp-proto\n\n"
         "import { NodeSDK } from '@opentelemetry/sdk-node';\nimport { OTLPTraceExporter } from '@opentelemetry/exporter-trace-otlp-proto';\n"
         "import { getNodeAutoInstrumentations } from '@opentelemetry/auto-instrumentations-node';\n\n"
         "new NodeSDK({ serviceName: 'my-app', traceExporter: new OTLPTraceExporter(), instrumentations: [getNodeAutoInstrumentations()] }).start();\n\n# environment\n" + ENV),
        ("go", "Go", "otlptracehttp reads the same environment variables.",
         'go get go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp go.opentelemetry.io/otel/sdk/trace\n\n'
         'exp, _ := otlptracehttp.New(ctx)\ntp := sdktrace.NewTracerProvider(sdktrace.WithBatcher(exp))\notel.SetTracerProvider(tp)\ndefer tp.Shutdown(ctx)\n\n# environment\n' + ENV),
        ("java", "Java", "The OpenTelemetry Java agent, no code changes.",
         "java -javaagent:opentelemetry-javaagent.jar \\\n  -Dotel.service.name=my-app \\\n  -Dotel.exporter.otlp.protocol=http/protobuf \\\n  -Dotel.exporter.otlp.endpoint={endpoint} \\\n  -jar app.jar"),
        ("dotnet", ".NET", "OpenTelemetry .NET with the OTLP exporter over HTTP.",
         "dotnet add package OpenTelemetry.Extensions.Hosting OpenTelemetry.Exporter.OpenTelemetryProtocol\n\n"
         "builder.Services.AddOpenTelemetry().WithTracing(t => t.AddAspNetCoreInstrumentation()\n  .AddOtlpExporter(o => { o.Protocol = OtlpExportProtocol.HttpProtobuf; o.Endpoint = new Uri(\"{endpoint}/v1/traces\"); }));"),
        ("rust", "Rust", "opentelemetry-otlp with the HTTP transport.",
         'cargo add opentelemetry opentelemetry_sdk opentelemetry-otlp --features opentelemetry-otlp/http-proto\n\n'
         'let exporter = opentelemetry_otlp::SpanExporter::builder().with_http().build()?;\n\n# environment\n' + ENV),
        ("other", "Any other language", "Every OpenTelemetry SDK reads these variables. Use OTLP over HTTP (protobuf or JSON).", ENV + "\nOTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf"),
    ],
    "Agent frameworks": [
        ("pydantic-ai", "Pydantic AI", "Agent runs, model calls and tool calls.", PY_LOGFIRE + "logfire.instrument_pydantic_ai()\n\n# environment\n" + ENV),
        ("langchain", "LangChain / LangGraph", "Chains, graphs, model and tool calls.", "pip install openlogfire\n\nimport openlogfire\nopenlogfire.configure()\nopenlogfire.instrument_langchain()"),
        ("openai", "OpenAI SDK", "Every chat and responses call.", "pip install openlogfire\n\nimport openlogfire\nopenlogfire.configure()\nopenlogfire.instrument_openai()"),
        ("openai-agents", "OpenAI Agents SDK", "Agent runs, handoffs and tool calls.", PY_LOGFIRE + "logfire.instrument_openai_agents()\n\n# environment\n" + ENV),
        ("crewai", "CrewAI, smolagents, Agno, AutoGen", "Through their OpenInference instrumentors (shown for CrewAI; swap the package for the others).",
         "pip install openinference-instrumentation-crewai opentelemetry-sdk opentelemetry-exporter-otlp-proto-http\n\n"
         "from opentelemetry import trace\nfrom opentelemetry.sdk.trace import TracerProvider\nfrom opentelemetry.sdk.trace.export import BatchSpanProcessor\n"
         "from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter\nfrom openinference.instrumentation.crewai import CrewAIInstrumentor\n\n"
         "tp = TracerProvider(); tp.add_span_processor(BatchSpanProcessor(OTLPSpanExporter())); trace.set_tracer_provider(tp)\nCrewAIInstrumentor().instrument()\n\n# environment\n" + ENV),
        ("gateway", "Any model through the Gateway", "Point an OpenAI-compatible client at the project's Gateway: every call is traced with tokens and cost.",
         "from openai import OpenAI\nclient = OpenAI(base_url=\"{ui}/gateway/v1\", api_key=\"<read or write token, or anything locally>\")"),
    ],
    "Infrastructure": [
        ("collector", "OpenTelemetry Collector", "Forward traces, metrics and logs from an existing Collector.",
         "exporters:\n  otlphttp/openlogfire:\n    endpoint: {endpoint}{collector_headers}\n\nservice:\n  pipelines:\n    traces:  {{ receivers: [otlp], exporters: [otlphttp/openlogfire] }}\n"
         "    metrics: {{ receivers: [otlp], exporters: [otlphttp/openlogfire] }}\n    logs:    {{ receivers: [otlp], exporters: [otlphttp/openlogfire] }}"),
        ("kubernetes", "Kubernetes and hosts", "Fleet management builds and serves a Collector config for hosts or clusters.", "Fleet management > Policies > Add host / Add Kubernetes cluster > Publish\n\notelcol-contrib --config <the policy's private link>"),
        ("docker", "Docker", "Containers, health and logs from the Docker socket (read-only).", "# run the viewer in Docker with the socket (Linux); then open Docker in the sidebar\n"
         "docker run -d --name openlogfire -p 127.0.0.1:8765:8080 -p 127.0.0.1:4318:4318 -v openlogfire-data:/data "
         "-v /var/run/docker.sock:/var/run/docker.sock:ro --group-add $(stat -c %g /var/run/docker.sock) krishna26l/openlogfire\n"
         "# Docker Desktop (Windows, Mac): the same command with --group-add 0"),
        ("services", "Databases, queues, proxies", "25 integrations with prebuilt dashboards and alerts.", "Integrations > pick one > Set up"),
        ("browser", "Browser (Frontend)", "Web Vitals, errors and session replays.", "Frontend > Add app > copy the script tag"),
    ],
}
BY_KEY = {g[0]: (cat, g) for cat, gs in GUIDES.items() for g in gs}
LINKS = {"kubernetes": "/fleet?tab=policies", "docker": "/infrastructure", "services": "/integrations", "browser": "/frontend"}


def _fill(code: str, endpoint: str, ui: str, local: bool) -> str:
    headers = "" if local else '\nOTEL_EXPORTER_OTLP_HEADERS="authorization=Bearer%20<write token>"'
    ch = "" if local else '\n    headers:\n      authorization: "Bearer ${env:OPENLOGFIRE_TOKEN}"'
    init = ("# on this machine there is nothing to connect: configure() starts the viewer" if local else
            f"openlogfire init --url {ui}   # sign in, pick the project; saves its token in .logfire/ (like logfire-cli init)")
    code = code.replace("{init_url}", "" if local else f" --url {ui}").replace("{init}", init)
    return code.replace("{endpoint}", endpoint).replace("{headers}", headers).replace("{ui}", ui).replace("{collector_headers}", ch).replace("{{", "{").replace("}}", "}")


def agent_prompt(endpoint: str, ui: str, local: bool) -> str:
    auth = "No token is needed (local mode)." if local else "Send the header `authorization: Bearer <write token>` (OTEL_EXPORTER_OTLP_HEADERS); I will give you the token."
    return (f"Add OpenTelemetry tracing to this app so it reports to openlogfire.\n\n"
            f"- Use the official OpenTelemetry SDK for this language (for Python apps prefer `logfire.configure(send_to_logfire=False)` and its "
            f"instrument_* helpers; for AI agents also instrument the agent framework and the model client).\n"
            f"- Export over OTLP/HTTP to {endpoint} (set OTEL_EXPORTER_OTLP_ENDPOINT; the SDK appends /v1/traces, /v1/metrics, /v1/logs). {auth}\n"
            f"- Set a clear service.name.\n- Run the app once, then check that spans arrived with the openlogfire MCP server's `query` tool "
            f"(SELECT service_name, count(*) FROM records GROUP BY 1). Open {ui} to see them.")


@router.get("/settings/setup")
def setup_page(request: Request, setup: str = "", guide: str = "", theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    a = get_auth(request)
    endpoint, ui = _ingest_url(request), str(request.base_url).rstrip("/") + scope.base
    g = BY_KEY.get(guide)
    has_data = bool(store.list_traces(scope.project_id, None, 1))
    return templates.TemplateResponse(request, "setup.html", {
        "theme": _theme(theme), "setup": setup if setup in ("agent", "manual", "key") else "", "guides": GUIDES, "local": a.local,
        "guide": {"cat": g[0], "key": g[1][0], "title": g[1][1], "blurb": g[1][2], "code": _fill(g[1][3], endpoint, ui, a.local), "link": LINKS.get(g[1][0])} if g else None,
        "endpoint": endpoint, "mcp": str(request.base_url).rstrip("/") + "/mcp", "prompt": agent_prompt(endpoint, ui, a.local), "has_data": has_data})


@router.post("/api/setup/ask")
async def setup_ask(request: Request, scope: Scope = Depends(ui_scope)):
    """Stuck? Ask AI: a Gateway model answers setup questions with this project's endpoint in mind."""
    b = await json_body(request)
    q = str(b.get("question") or "").strip()[:2000]
    if not q:
        raise HTTPException(400, "ask a question first")
    gw = get_gateway(request)
    endpoint, local = _ingest_url(request), get_auth(request).local
    msgs = [{"role": "system", "content": "You help a developer send OpenTelemetry traces, metrics and logs to openlogfire, a self-hosted Logfire-style viewer. "
                                          f"OTLP/HTTP endpoint: {endpoint} (SDKs append /v1/traces etc.). " + ("No token needed (local mode). " if local else
                                          "Auth: header authorization: Bearer <write token> from Settings > Security & access > API keys. ") +
                                          "Python apps can keep the Logfire SDK with logfire.configure(send_to_logfire=False). Answer briefly with exact code or config."},
            {"role": "user", "content": q}]
    try:
        model = sqlai.default_model(gw, scope.project_id)
        text = await run_in_threadpool(sqlai._complete, gw, scope.project_id, model, msgs, 700)
    except sqlai.SqlAiError as e:
        raise HTTPException(e.status, str(e)) from None
    except GatewayError as e:
        raise HTTPException(502, str(e)) from None
    return {"answer": text, "model": model}
