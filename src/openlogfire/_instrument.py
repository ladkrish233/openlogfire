"""instrument_<name>(): lazy wrappers over real OpenTelemetry-contrib / OpenInference instrumentors.

Nothing here is imported until you call it, and none of the instrumentors are base dependencies.
"""

from __future__ import annotations

from importlib import import_module
from importlib.metadata import entry_points
from typing import Any

from openlogfire import _core

# name -> (module, class, extra, kind). kind: otel | oi (takes TraceConfig) | app (has instrument_app) | mw (wrap an app)
_O, _OI, _APP, _MW = "opentelemetry.instrumentation.", "openinference.instrumentation.", "app", "mw"
SPECS: dict[str, tuple[str, str, str, str]] = {
    "fastapi": (_O + "fastapi", "FastAPIInstrumentor", "fastapi", _APP),
    "starlette": (_O + "starlette", "StarletteInstrumentor", "starlette", _APP),
    "flask": (_O + "flask", "FlaskInstrumentor", "flask", _APP),
    "django": (_O + "django", "DjangoInstrumentor", "django", "otel"),
    "asgi": (_O + "asgi", "OpenTelemetryMiddleware", "asgi", _MW),
    "wsgi": (_O + "wsgi", "OpenTelemetryMiddleware", "wsgi", _MW),
    "aiohttp_client": (_O + "aiohttp_client", "AioHttpClientInstrumentor", "aiohttp", "otel"),
    "httpx": (_O + "httpx", "HTTPXClientInstrumentor", "httpx", "otel"),
    "requests": (_O + "requests", "RequestsInstrumentor", "requests", "otel"),
    "urllib3": (_O + "urllib3", "URLLib3Instrumentor", "urllib3", "otel"),
    "sqlalchemy": (_O + "sqlalchemy", "SQLAlchemyInstrumentor", "sqlalchemy", "otel"),
    "asyncpg": (_O + "asyncpg", "AsyncPGInstrumentor", "asyncpg", "otel"),
    "psycopg": (_O + "psycopg", "PsycopgInstrumentor", "psycopg", "otel"),
    "psycopg2": (_O + "psycopg2", "Psycopg2Instrumentor", "psycopg2", "otel"),
    "redis": (_O + "redis", "RedisInstrumentor", "redis", "otel"),
    "pymongo": (_O + "pymongo", "PymongoInstrumentor", "pymongo", "otel"),
    "celery": (_O + "celery", "CeleryInstrumentor", "celery", "otel"),
    "botocore": (_O + "botocore", "BotocoreInstrumentor", "boto3", "otel"),
    "openai": (_OI + "openai", "OpenAIInstrumentor", "openai", "oi"),
    "anthropic": (_OI + "anthropic", "AnthropicInstrumentor", "anthropic", "oi"),
    "google_genai": (_OI + "google_genai", "GoogleGenAIInstrumentor", "google-genai", "oi"),
    "litellm": (_OI + "litellm", "LiteLLMInstrumentor", "litellm", "oi"),
    "langchain": (_OI + "langchain", "LangChainInstrumentor", "langchain", "oi"),
    "llama_index": (_OI + "llama_index", "LlamaIndexInstrumentor", "llamaindex", "oi"),
    "openai_agents": (_OI + "openai_agents", "OpenAIAgentsInstrumentor", "openai-agents", "oi"),
    "crewai": (_OI + "crewai", "CrewAIInstrumentor", "crewai", "oi"),
    "dspy": (_OI + "dspy", "DSPyInstrumentor", "dspy", "oi"),
    "groq": (_OI + "groq", "GroqInstrumentor", "groq", "oi"),
    "mistralai": (_OI + "mistralai", "MistralAIInstrumentor", "mistralai", "oi"),
    "vertexai": (_OI + "vertexai", "VertexAIInstrumentor", "vertexai", "oi"),
    "bedrock": (_OI + "bedrock", "BedrockInstrumentor", "bedrock", "oi"),
    "haystack": (_OI + "haystack", "HaystackInstrumentor", "haystack", "oi"),
    "instructor": (_OI + "instructor", "InstructorInstrumentor", "instructor", "oi"),
    "smolagents": (_OI + "smolagents", "SmolagentsInstrumentor", "smolagents", "oi"),
}
_ALIASES = {"boto3": "botocore", "aiohttp": "aiohttp_client", "llamaindex": "llama_index", "google_genai": "google_genai",
            "genai": "google_genai", "openai_agent": "openai_agents"}
_done: set[str] = set()  # global (no-app) instrumentations already applied; instrumentors are idempotent too


def _trace_config() -> Any:
    from openinference.instrumentation import TraceConfig

    hide = not _core._send_content
    return TraceConfig(hide_inputs=hide, hide_outputs=hide)


def _quiet_asgi(fn: Any, kw: dict) -> dict:
    """No span per ASGI send/receive message (2-3 'http send' rows under every request), as Logfire's instrument_fastapi()
    leaves them out; pass exclude_spans=[] to get them back. Only where this instrumentor version takes the option."""
    import inspect

    try:
        takes = "exclude_spans" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        takes = False
    return {"exclude_spans": ["send", "receive"], **kw} if takes else kw


def _apply(cls: Any, kind: str, label: str, app: Any, kw: dict, oi: bool | None = None) -> Any:
    """Run one instrumentor class against our provider. Raises ImportError on a dependency conflict."""
    provider = _core._ensure_provider()
    inst = cls()
    conflict = getattr(inst, "_check_dependency_conflicts", lambda: None)()
    if conflict:
        raise ImportError(f"openlogfire.instrument_{label}(): {conflict}")
    if kind == "oi" or oi:
        kw = {"config": _trace_config(), **kw}
    if app is not None and kind == _APP:
        return cls.instrument_app(app, tracer_provider=provider, **_quiet_asgi(cls.instrument_app, kw))
    if label in _done:
        return None
    inst.instrument(tracer_provider=provider, **kw)
    _done.add(label)


def instrument(name: str, app: Any = None, **kw: Any) -> Any:
    """Instrument one library by name, e.g. instrument("httpx"). For asgi/wsgi returns the wrapped app."""
    key = name.lower().replace("-", "_")
    key = _ALIASES.get(key, key)
    if key not in SPECS:
        raise ValueError(f"unknown integration {name!r}; known: {', '.join(sorted(SPECS))}")
    module, clsname, extra, kind = SPECS[key]
    try:
        cls = getattr(import_module(module), clsname)
        if kind == "oi":
            import_module("openinference.instrumentation")
    except ImportError as e:
        raise ImportError(f'openlogfire.instrument_{key}() needs its instrumentor: pip install "openlogfire[{extra}]"') from e
    if kind == _MW:
        if app is None:
            raise TypeError(f"instrument_{key}(app) needs the {key.upper()} app to wrap; it returns the wrapped app")
        return cls(app, tracer_provider=_core._ensure_provider(), **_quiet_asgi(cls.__init__, kw))
    return _apply(cls, kind, key, app, kw)


def _entry_points() -> list[Any]:
    return [ep for g in ("opentelemetry_instrumentor", "openinference_instrumentor") for ep in entry_points(group=g)]


def available() -> list[str]:
    """Names of every instrumentor installed in this environment (OTel and OpenInference entry points)."""
    return sorted({ep.name for ep in _entry_points()})


def instrument_all() -> list[str]:
    """Instrument everything installed. A failing/conflicting one is skipped with a one-line stderr note.

    Returns the names instrumented. Framework apps (FastAPI, Flask, ...) are patched globally, so apps created
    afterwards are covered; for an app that already exists call instrument_fastapi(app) / instrument_flask(app).
    """
    done: list[str] = []
    seen: set[str] = set()
    for ep in sorted(_entry_points(), key=lambda e: e.name):
        if ep.value in seen:
            continue
        seen.add(ep.value)
        try:
            cls = ep.load()
            _apply(cls, "oi" if cls.__module__.startswith("openinference.") else "otel", ep.name, None, {})
            done.append(ep.name)
        except Exception as e:  # one broken instrumentor must not stop the rest
            _core._say(f"openlogfire: skipped {ep.name}: {' '.join(str(e).split())[:200]}")
    return done


def _make(name: str) -> Any:
    def fn(app: Any = None, **kw: Any) -> Any:
        return instrument(name, app, **kw)

    fn.__name__ = fn.__qualname__ = f"instrument_{name}"
    fn.__doc__ = f"Instrument {name} via {SPECS[name][1]}; needs `pip install \"openlogfire[{SPECS[name][2]}]\"`."
    return fn


instrument_fastapi = _make("fastapi")
instrument_starlette = _make("starlette")
instrument_flask = _make("flask")
instrument_django = _make("django")
instrument_asgi = _make("asgi")
instrument_wsgi = _make("wsgi")
instrument_aiohttp_client = _make("aiohttp_client")
instrument_httpx = _make("httpx")
instrument_requests = _make("requests")
instrument_urllib3 = _make("urllib3")
instrument_sqlalchemy = _make("sqlalchemy")
instrument_asyncpg = _make("asyncpg")
instrument_psycopg = _make("psycopg")
instrument_psycopg2 = _make("psycopg2")
instrument_redis = _make("redis")
instrument_pymongo = _make("pymongo")
instrument_celery = _make("celery")
instrument_botocore = _make("botocore")
instrument_openai = _make("openai")
instrument_anthropic = _make("anthropic")
instrument_google_genai = _make("google_genai")
instrument_litellm = _make("litellm")
instrument_langchain = _make("langchain")
instrument_llama_index = _make("llama_index")
instrument_openai_agents = _make("openai_agents")
instrument_crewai = _make("crewai")
instrument_dspy = _make("dspy")
instrument_groq = _make("groq")
instrument_mistralai = _make("mistralai")
instrument_vertexai = _make("vertexai")
instrument_bedrock = _make("bedrock")
instrument_haystack = _make("haystack")
instrument_instructor = _make("instructor")
instrument_smolagents = _make("smolagents")
