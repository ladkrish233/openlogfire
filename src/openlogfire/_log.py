"""Logfire's manual API: span(), info()/warn()/error()/..., a logging handler and metric_*().

Records carry the attributes the Logfire SDK sends (logfire.msg_template, logfire.msg, logfire.span_type, logfire.level_num),
so the viewer shows them exactly as it shows the Logfire SDK's: spans with their message, logs as log rows with a level.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sys
from collections.abc import Iterator
from typing import Any

from openlogfire import _core

LEVELS = {"trace": 1, "debug": 5, "info": 9, "notice": 10, "warn": 13, "error": 17, "fatal": 21}
_SCOPE = "openlogfire"


def _value(v: Any) -> Any:
    """OTel attributes take str/bool/int/float (or lists of one type); anything else goes as JSON text, as Logfire does."""
    if isinstance(v, (str, bool, int, float)):
        return v
    try:
        return json.dumps(v, default=str)
    except (TypeError, ValueError):
        return str(v)


def _format(template: str, attrs: dict[str, Any]) -> str:
    try:
        return template.format(**attrs)
    except (KeyError, IndexError, ValueError, AttributeError):  # a template whose fields were not all given stays as written
        return template


def _attributes(template: str, msg: str, attrs: dict[str, Any], kind: str) -> dict[str, Any]:
    return {**{k: _value(v) for k, v in attrs.items()}, "logfire.msg_template": template, "logfire.msg": msg, "logfire.span_type": kind}


def _tracer() -> Any:
    return _core._ensure_provider().get_tracer(_SCOPE)


@contextlib.contextmanager
def span(msg_template: str, /, **attributes: Any) -> Iterator[Any]:
    """`with openlogfire.span("charge {user}", user=uid):` - a span named by the formatted message; an exception inside is recorded."""
    msg = _format(msg_template, attributes)
    with _tracer().start_as_current_span(msg, attributes=_attributes(msg_template, msg, attributes, "span")) as s:
        yield s


def log(level: str, msg_template: str, attributes: dict[str, Any] | None = None, exc_info: Any = None) -> None:
    """One log record (a zero-length span, as the Logfire SDK sends it) inside the current span. Never raises."""
    try:
        attributes = attributes or {}
        msg = _format(msg_template, attributes)
        attrs = {**_attributes(msg_template, msg, attributes, "log"), "logfire.level_num": LEVELS.get(level, 9)}
        s = _tracer().start_span(msg, attributes=attrs)
        if exc_info:
            exc = exc_info if isinstance(exc_info, BaseException) else sys.exc_info()[1]
            if exc is not None:  # a failed span, so Error tracking and is_exception count it, as with the Logfire SDK
                from opentelemetry.trace import Status, StatusCode

                s.record_exception(exc)
                s.set_status(Status(StatusCode.ERROR, f"{type(exc).__name__}: {exc}"))
        s.end(end_time=getattr(s, "start_time", None))
    except Exception:  # telemetry must never take the app down
        _core.log.debug("openlogfire.log failed", exc_info=True)


def trace(msg_template: str, /, **attributes: Any) -> None:
    log("trace", msg_template, attributes)


def debug(msg_template: str, /, **attributes: Any) -> None:
    log("debug", msg_template, attributes)


def info(msg_template: str, /, **attributes: Any) -> None:
    log("info", msg_template, attributes)


def notice(msg_template: str, /, **attributes: Any) -> None:
    log("notice", msg_template, attributes)


def warn(msg_template: str, /, **attributes: Any) -> None:
    log("warn", msg_template, attributes)


def error(msg_template: str, /, **attributes: Any) -> None:
    log("error", msg_template, attributes)


def fatal(msg_template: str, /, **attributes: Any) -> None:
    log("fatal", msg_template, attributes)


def exception(msg_template: str, /, **attributes: Any) -> None:
    """An error log with the exception being handled (call it inside `except`)."""
    log("error", msg_template, attributes, exc_info=True)


def _level(levelno: int) -> str:
    return "fatal" if levelno >= 50 else "error" if levelno >= 40 else "warn" if levelno >= 30 else "info" if levelno >= 20 else "debug"


class LoggingHandler(logging.Handler):
    """Send standard `logging` records to the viewer: `logging.basicConfig(handlers=[openlogfire.LoggingHandler()])`."""

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith(("opentelemetry", "openlogfire", "urllib3")):  # the exporter's own logs would loop
            return
        try:
            msg = record.getMessage()
        except Exception:
            msg = str(record.msg)
        attrs = {"logger.name": record.name, "code.filepath": record.pathname, "code.lineno": record.lineno, "code.function": record.funcName}
        log(_level(record.levelno), msg.replace("{", "{{").replace("}", "}}"), attrs,
            exc_info=record.exc_info[1] if record.exc_info and record.exc_info[1] else None)


LogfireLoggingHandler = LoggingHandler  # the Logfire SDK's name, so `logging.basicConfig(handlers=[...])` lines carry over


def _meter() -> Any:
    from opentelemetry import metrics

    _core._ensure_provider()  # configure() sets up the meter provider
    return metrics.get_meter(_SCOPE)


def metric_counter(name: str, *, unit: str = "", description: str = "") -> Any:
    """A counter: `.add(1, {"plan": "pro"})`. Shown on the Metrics page."""
    return _meter().create_counter(name, unit=unit, description=description)


def metric_histogram(name: str, *, unit: str = "", description: str = "") -> Any:
    """A histogram: `.record(0.42)`."""
    return _meter().create_histogram(name, unit=unit, description=description)


def metric_gauge(name: str, *, unit: str = "", description: str = "") -> Any:
    """A gauge: `.set(17)`."""
    return _meter().create_gauge(name, unit=unit, description=description)


def metric_up_down_counter(name: str, *, unit: str = "", description: str = "") -> Any:
    """A counter that can go down: `.add(-1)`."""
    return _meter().create_up_down_counter(name, unit=unit, description=description)
