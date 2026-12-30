"""configure() + instrument_*() + session(). Heavy imports stay lazy so `import openlogfire` is cheap."""

from __future__ import annotations

import contextlib
import logging
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

log = logging.getLogger("openlogfire")

DEFAULT_ENDPOINT = "http://127.0.0.1:4318"  # port overridable with OPENLOGFIRE_INGEST_PORT
_SESSION_KEY = "openlogfire.session_id"
_USER_KEY = "openlogfire.user_id"
_EXPORT_TIMEOUT_S = 3  # an unreachable viewer must not stall the app (or its exit flush)

_provider: Any = None
_send_content = True


def resolve_endpoint(endpoint: str | None = None) -> str:
    """arg > OPENLOGFIRE_ENDPOINT > OTEL_EXPORTER_OTLP_ENDPOINT > 127.0.0.1; always ends in /v1/traces.

    "localhost" becomes 127.0.0.1: the viewer listens on IPv4 only, and Windows tries ::1 first and needs ~2 s to give up on
    it, longer than the export timeout, so every batch failed there."""
    default = f"http://127.0.0.1:{os.environ.get('OPENLOGFIRE_INGEST_PORT') or 4318}"
    base = (endpoint or os.environ.get("OPENLOGFIRE_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
            or default).rstrip("/")
    p = urlparse(base)
    if p.hostname == "localhost":
        base = p._replace(netloc=p.netloc.replace("localhost", "127.0.0.1", 1)).geturl()
    return base if base.endswith("/v1/traces") else base + "/v1/traces"


def resolve_service_name(service_name: str | None = None) -> str:
    if name := service_name or os.environ.get("OPENLOGFIRE_SERVICE_NAME") or os.environ.get("OTEL_SERVICE_NAME"):
        return name
    script = Path(sys.argv[0]).stem if sys.argv and sys.argv[0] not in ("", "-c", "-m") else ""
    return script or "python"


class _LogOnce(logging.Filter):
    """Viewer down: the exporter would warn on every batch. Let the first through, drop the rest."""

    seen = False

    def filter(self, record: logging.LogRecord) -> bool:
        first, self.seen = not self.seen, True
        return first


def _session_processor() -> Any:
    from opentelemetry import baggage
    from opentelemetry.sdk.trace import SpanProcessor

    class SessionProcessor(SpanProcessor):
        def on_start(self, span: Any, parent_context: Any = None) -> None:
            sid = baggage.get_baggage(_SESSION_KEY, parent_context)
            if sid:
                span.set_attribute("gen_ai.conversation.id", str(sid))
                span.set_attribute("session.id", str(sid))
            if uid := baggage.get_baggage(_USER_KEY, parent_context):
                span.set_attribute("user.id", str(uid))

    return SessionProcessor()


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _exporter(endpoint: str, headers: dict[str, str] | None = None) -> Any:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    return OTLPSpanExporter(endpoint=endpoint, headers=headers or None, timeout=_EXPORT_TIMEOUT_S)


def _say(line: str, stream: Any = None) -> None:
    try:
        print(line, file=stream or sys.stderr, flush=True)
    except Exception:  # a closed/odd stderr must not matter
        pass


def _link_processor(ui_url: str, stream: Any = None) -> Any:
    """Prints `openlogfire trace URL: <ui>/traces/<id>` once per trace, when its root span ends."""
    from opentelemetry.sdk.trace import SpanProcessor

    seen: set[int] = set()

    class LinkProcessor(SpanProcessor):
        def on_end(self, span: Any) -> None:
            try:
                tid = span.context.trace_id
                if span.parent is None and tid not in seen:
                    seen.add(tid)
                    _say(f"openlogfire trace URL: {ui_url}/traces/{tid:032x}", stream)
            except Exception:
                pass

    return LinkProcessor()


METRIC_EXPORT_MS = 15_000  # how often metrics are sent (OTEL_METRIC_EXPORT_INTERVAL overrides); also flushed at exit


def _setup_metrics(endpoint: str, headers: dict[str, str], tracer_provider: Any) -> None:
    """Metrics go to the same viewer, as with the Logfire SDK: instrumentors (FastAPI, httpx, ...) then record request
    durations and openlogfire.metric_*() work. An app that already set its own MeterProvider keeps it."""
    try:
        from opentelemetry import metrics
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    except ImportError:
        return
    if type(metrics.get_meter_provider()).__name__ not in ("_ProxyMeterProvider", "NoOpMeterProvider"):
        return
    for name in ("opentelemetry.exporter.otlp.proto.http.metric_exporter", "opentelemetry.exporter.otlp.common.http"):  # newer SDKs log here
        logging.getLogger(name).addFilter(_LogOnce())  # viewer down: one line, not one per export
    interval = int(os.environ.get("OTEL_METRIC_EXPORT_INTERVAL") or METRIC_EXPORT_MS)
    reader = PeriodicExportingMetricReader(OTLPMetricExporter(endpoint=endpoint, headers=headers or None, timeout=_EXPORT_TIMEOUT_S),
                                           export_interval_millis=interval)
    resource = getattr(tracer_provider, "resource", None)
    metrics.set_meter_provider(MeterProvider(metric_readers=[reader], **({"resource": resource} if resource is not None else {})))


def configure(endpoint: str | None = None, service_name: str | None = None, send_content: bool = True,
              local_viewer: bool = True, ui_url: str | None = None, quiet: bool = False,
              trace_links: bool = False, tracer_provider: Any = None, token: str | None = None,
              project: str | None = None) -> None:
    """Send OTel traces to an openlogfire viewer. Idempotent (later calls are ignored); never raises.

    For a loopback endpoint it starts (or reuses) a local background viewer and prints its URL on stderr.
    Provider: `tracer_provider` if given, else an existing SDK global provider (we attach, never replace it),
    else our own (set as global). `token` (else OPENLOGFIRE_TOKEN) is sent as `Authorization: Bearer` and `project`
    (else OPENLOGFIRE_PROJECT) as `X-OpenLogfire-Project`; the token is never logged. A non-SDK global is left alone and our own provider is used explicitly.
    """
    global _provider, _send_content
    if _provider is not None:
        log.debug("openlogfire.configure() already called; ignoring")
        return
    try:
        from opentelemetry import trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError as e:
        raise ImportError("openlogfire.configure() needs the OpenTelemetry SDK: pip install openlogfire") from e
    try:
        from openlogfire import _viewer

        quiet = quiet or _flag("OPENLOGFIRE_QUIET")
        creds = None
        if not (endpoint or os.environ.get("OPENLOGFIRE_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")):
            from openlogfire._setup import load_creds
            creds = load_creds()  # saved by `openlogfire init` (Logfire's file, so logfire.configure() reads it too)
        target = resolve_endpoint(creds["logfire_api_url"] if creds else endpoint)
        token = token or os.environ.get("OPENLOGFIRE_TOKEN") or None
        if creds and str(creds.get("token", "")).startswith("olf_w_"):  # a server project: its token, and its page as the link
            token = token or creds["token"]
            ui_url = ui_url or creds.get("project_url")
        project = project or os.environ.get("OPENLOGFIRE_PROJECT") or None
        headers = {**({"Authorization": f"Bearer {token}"} if token else {}),
                   **({"X-OpenLogfire-Project": project} if project else {})}
        ui = ui_url or os.environ.get("OPENLOGFIRE_UI_URL")
        if not ui and local_viewer and os.environ.get("OPENLOGFIRE_LOCAL_VIEWER") != "0":
            try:
                ui = _viewer.ensure_viewer(target)
            except Exception:  # viewer trouble must not cost the user their tracing
                ui = None
            port = urlparse(target).port
            if not ui and not quiet and _viewer.is_local(target) and port and not _viewer.port_open("127.0.0.1", port):
                _say(f"openlogfire: could not start the local viewer (log: {_viewer.data_dir() / 'viewer.log'}); "
                     "spans will not be stored. Try `openlogfire serve`")
        ui = ui.rstrip("/") if ui else None
        logging.getLogger("opentelemetry.exporter.otlp.proto.http.trace_exporter").addFilter(_LogOnce())
        gp = trace.get_tracer_provider()
        if hasattr(tracer_provider, "add_span_processor"):
            provider, set_global = tracer_provider, False
        elif hasattr(gp, "add_span_processor"):
            provider, set_global = gp, False  # keep their Resource and exporters
        else:
            provider = TracerProvider(resource=Resource.create({"service.name": resolve_service_name(service_name)}))
            set_global = type(gp).__name__ in ("ProxyTracerProvider", "NoOpTracerProvider")
            if not set_global and not quiet:
                _say("openlogfire: a non-SDK global TracerProvider is set; using a separate one for "
                     "openlogfire (spans from the global tracer will not reach the viewer)")
        provider.add_span_processor(_session_processor())
        if ui and not quiet and (trace_links or _flag("OPENLOGFIRE_TRACE_LINKS")):
            provider.add_span_processor(_link_processor(ui))
        provider.add_span_processor(BatchSpanProcessor(_exporter(target, headers) if headers else _exporter(target), export_timeout_millis=_EXPORT_TIMEOUT_S * 1000))
        if set_global:
            trace.set_tracer_provider(provider)
        _setup_metrics(target[: -len("/v1/traces")] + "/v1/metrics", headers, provider)
        _provider, _send_content = provider, send_content
        if ui and not quiet:
            _say(f"openlogfire viewer URL: {ui}")
    except Exception as e:  # telemetry must never take the app down
        msg = f"{type(e).__name__}: {e}"
        log.warning("openlogfire.configure() failed; tracing disabled (%s)", msg.replace(token, "<redacted>") if token else msg)


def _ensure_provider() -> Any:
    if _provider is None:
        configure()
    if _provider is None:
        from opentelemetry import trace
        return trace.get_tracer_provider()
    return _provider


def instrument_pydantic_ai() -> None:
    """Turn on pydantic-ai instrumentation for all agents (content per configure(send_content))."""
    try:
        from pydantic_ai import Agent
        from pydantic_ai.models.instrumented import InstrumentationSettings
    except ImportError as e:
        raise ImportError("openlogfire.instrument_pydantic_ai() needs pydantic-ai: pip install pydantic-ai") from e
    Agent.instrument_all(InstrumentationSettings(tracer_provider=_ensure_provider(), include_content=_send_content))


@contextlib.contextmanager
def session(session_id: str) -> Iterator[None]:
    """Spans started inside carry gen_ai.conversation.id and session.id."""
    from opentelemetry import baggage, context

    token = context.attach(baggage.set_baggage(_SESSION_KEY, session_id))
    try:
        yield
    finally:
        context.detach(token)


@contextlib.contextmanager
def user(user_id: str) -> Iterator[None]:
    """Spans started inside carry user.id, which fills the Users page."""
    from opentelemetry import baggage, context

    token = context.attach(baggage.set_baggage(_USER_KEY, user_id))
    try:
        yield
    finally:
        context.detach(token)
