"""LLM gateway: an OpenAI-compatible proxy in front of OpenAI-compatible providers, with every call recorded as a trace span.

Modelled on the core of LiteLLM's proxy: a model list (aliases) with several deployments per name, round-robin load balancing,
retries, fallbacks, cooldown of failing deployments, a request-rate limit and a daily budget per project, an opt-in response
cache, streaming, ``/models`` and ``/embeddings``, plus a periodic health check that notifies the project's webhooks.

Providers are called with the server-side key, never the caller's token. Only OpenAI-compatible APIs are spoken: a provider
with another native format needs an OpenAI-compatible endpoint in front of it. All outbound calls go through ``netguard``.

Config: ``OPENLOGFIRE_GATEWAY_CONFIG`` = path to a JSON file, or just ``OPENLOGFIRE_GATEWAY_URL`` (+ ``_KEY``; the judge
variables are the fallback) for one pass-through deployment that forwards any model name::

    {"models": [{"name": "fast", "url": "https://api.openai.com/v1", "key_env": "OPENAI_API_KEY", "model": "gpt-4o-mini",
                 "price": [0.15, 0.60], "fallbacks": ["smart"], "health": true},
                {"name": "smart", "url": "https://other.example/v1", "key_file": "/run/secrets/other"}],
     "retries": 1, "cooldown_s": 60, "rpm": 0, "daily_budget_usd": 0, "cache_ttl_s": 0}

shortcut: counters (cooldowns, rate windows, cache) live in this process; with several workers each has its own.
"""

from __future__ import annotations

import hashlib
import itertools
import json
from urllib.parse import urlparse
import logging
import os
import queue
import re
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterator
from urllib.parse import urlsplit

from . import alerts, netguard
from .gateway_models import project_models
from .models import Span
from .normalizer import _cost, normalize_span
from .store import Store

logger = logging.getLogger(__name__)
RETRYABLE = {408, 429, 500, 502, 503, 504}
MAX_BODY, MAX_REPLY, MAX_TEXT, CACHE_MAX = 4_000_000, 16_000_000, 200_000, 256
DEFAULTS = {"retries": 1, "cooldown_s": 60, "cache_ttl_s": 0, "rpm": 0, "daily_budget_usd": 0, "weekly_budget_usd": 0, "total_budget_usd": 0}
LIMIT_KEYS = ("rpm", "daily_budget_usd", "weekly_budget_usd", "total_budget_usd", "cache_ttl_s")
OPS = {"chat/completions": "chat", "embeddings": "embeddings"}


class GatewayError(Exception):
    def __init__(self, message: str, status: int = 502, retry_after: int | None = None):
        super().__init__(message)
        self.status, self.retry_after = status, retry_after


@dataclass
class Reply:
    status: int
    headers: dict
    body: bytes | None = None
    stream: Iterator[bytes] | None = None
    cost: float | None = None


# -- config -----------------------------------------------------------------------------------------------
def load_config() -> dict:
    path = os.environ.get("OPENLOGFIRE_GATEWAY_CONFIG", "").strip()
    data: dict = {}
    if path:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as e:
            raise GatewayError(f"gateway config cannot be read ({type(e).__name__})", 503) from None
        if not isinstance(data, dict):
            raise GatewayError("gateway config must be a JSON object", 503)
    cfg = dict(DEFAULTS)
    for k in DEFAULTS:
        v = os.environ.get(f"OPENLOGFIRE_GATEWAY_{k.upper()}", "")
        try:
            cfg[k] = float(v) if v.strip() else data.get(k, DEFAULTS[k])
        except ValueError:
            raise GatewayError(f"OPENLOGFIRE_GATEWAY_{k.upper()} must be a number", 503) from None
    models = [dict(m) for m in data.get("models", []) if isinstance(m, dict) and m.get("name") and m.get("url")]
    if not models:
        url = os.environ.get("OPENLOGFIRE_GATEWAY_URL") or os.environ.get("OPENLOGFIRE_JUDGE_URL") or ""
        if url.strip():
            key = os.environ.get("OPENLOGFIRE_GATEWAY_KEY") or os.environ.get("OPENLOGFIRE_JUDGE_KEY") or ""
            models = [{"name": "*", "url": url.strip(), "key": key, "health": bool(os.environ.get("OPENLOGFIRE_GATEWAY_MODEL"))}]
    cfg["models"] = models
    return cfg


def _key(d: dict) -> str:
    if d.get("key"):
        return str(d["key"])
    if d.get("key_env"):
        return os.environ.get(str(d["key_env"]), "")
    if d.get("key_file"):
        try:
            with open(d["key_file"], encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return ""
    return ""


def _url(d: dict, path: str) -> str:
    base = str(d["url"]).rstrip("/")
    for suffix in ("/chat/completions", "/embeddings"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    return f"{base}/{path}"


def _id(d: dict) -> tuple:
    return (d["name"], d["url"], d.get("model"))


def _label(d: dict) -> str:
    return f"{d['name']}@{urlsplit(str(d['url'])).hostname or '?'}"


def _headers(d: dict) -> dict:
    h = {"content-type": "application/json", "accept": "application/json, text/event-stream"}
    if k := _key(d):
        h["authorization"] = f"Bearer {k}"
    return h


def _day(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")


def _usage(j) -> tuple[int | None, int | None]:
    u = j.get("usage") if isinstance(j, dict) else None
    if not isinstance(u, dict):
        return None, None
    tin, tout = u.get("prompt_tokens", u.get("input_tokens")), u.get("completion_tokens", u.get("output_tokens"))
    return (tin if isinstance(tin, int) else None), (tout if isinstance(tout, int) else None)


def _traceparent(h: str | None) -> tuple[bytes, bytes] | None:
    parts = (h or "").strip().split("-")
    if len(parts) >= 3 and len(parts[1]) == 32 and len(parts[2]) == 16:
        try:
            t, s = bytes.fromhex(parts[1]), bytes.fromhex(parts[2])
        except ValueError:
            return None
        return (t, s) if any(t) and any(s) else None
    return None


def effective_config(store: Store, project_id: int) -> dict:
    """The server-wide config plus this project's own models; a project model replaces a server one of the same name."""
    problem = None
    try:
        cfg = load_config()
    except GatewayError as e:
        cfg, problem = {**DEFAULTS, "models": []}, e
    mine = project_models(store, project_id)
    names = {d["name"] for d in mine}
    cfg["models"] = mine + [d for d in cfg["models"] if d["name"] not in names]
    if problem and not mine:
        raise problem
    cfg.update(project_limits(store, project_id))
    return cfg


def project_limits(store: Store, project_id: int) -> dict:
    """This project's own limits (only the ones it set); the rest come from the server settings."""
    with store.catalog() as c:
        r = c.execute(f"SELECT {', '.join(LIMIT_KEYS)} FROM gateway_limits WHERE project_id = ?", (project_id,)).fetchone()
    return {k: r[k] for k in LIMIT_KEYS if r is not None and r[k] is not None}


def set_limits(store: Store, project_id: int, body: dict) -> dict:
    """Blank/None = inherit the server setting; 0 = no limit; otherwise a positive number."""
    vals = {}
    for k in LIMIT_KEYS:
        v = body.get(k)
        if v in (None, ""):
            vals[k] = None
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            raise GatewayError(f"{k} must be a number", 422) from None
        if not 0 <= f <= 1_000_000_000:
            raise GatewayError(f"{k} must be 0 (no limit) or a positive number", 422)
        vals[k] = f
    with store.catalog() as c:
        c.execute(f"INSERT INTO gateway_limits (project_id, {', '.join(LIMIT_KEYS)}) VALUES (?, {', '.join('?' * len(LIMIT_KEYS))}) "
                  f"ON CONFLICT (project_id) DO UPDATE SET {', '.join(f'{k} = excluded.{k}' for k in LIMIT_KEYS)}", (project_id, *[vals[k] for k in LIMIT_KEYS]))
    return project_limits(store, project_id)


def usage(store: Store, project_id: int, now: float | None = None) -> dict:
    """What the project has spent: today, the last 7 days, and all time (USD), plus call counts."""
    now = now if now is not None else time.time()
    with store.catalog() as c:
        row = lambda lo: c.execute("SELECT COALESCE(SUM(usd), 0), COALESCE(SUM(calls), 0) FROM gateway_spend WHERE project_id = ?" + (" AND day >= ?" if lo else ""), (project_id, lo) if lo else (project_id,)).fetchone()  # noqa: E731
        d, w, t = row(_day(now)), row(_day(now - 6 * 86400)), row(None)
    return {"today": d[0], "week": w[0], "total": t[0], "calls_today": d[1], "calls_week": w[1], "calls_total": t[1]}


def probe_model(store: Store, project_id: int, model_id: int) -> dict | None:
    """Probe one of the project's models now and record the result in the health history."""
    d = next((m for m in project_models(store, project_id) if m["id"] == model_id), None)
    if d is None:
        return None
    status, ms, err = _probe(d)
    r = {"target": _label(d), "ok": err is None, "http_status": status, "latency_ms": ms, "error": err}
    with store.catalog() as c:
        c.execute("INSERT INTO gateway_health (project_id, target, ok, http_status, latency_ms, error, checked_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                  (project_id, r["target"], int(r["ok"]), status, ms, err, int(time.time())))
    return r


class Gateway:
    def __init__(self, store: Store, ingest=None):
        self.store, self.ingest = store, ingest
        self._lock = threading.Lock()
        self._cool: dict[tuple, float] = {}
        self._rr = itertools.count()
        self._hits: dict[int, deque] = {}
        self._cache: OrderedDict = OrderedDict()

    # -- routing ------------------------------------------------------------------------------------------
    def model_names(self, project_id: int) -> list[str]:
        ds = effective_config(self.store, project_id)["models"]
        names = {d["name"] for d in ds if d["name"] != "*"}
        # a catch-all deployment accepts any name; advertise the one model it is known to serve so pickers (Playground) are not empty
        names |= {m for m in ([d.get("model") for d in ds if d["name"] == "*"] + [os.environ.get("OPENLOGFIRE_GATEWAY_MODEL")] if any(d["name"] == "*" for d in ds) else []) if m}
        return sorted(names)

    def model_providers(self, project_id: int) -> dict[str, str]:
        """{model name: provider}, the provider taken from the deployment's host (api.openai.com -> openai)."""
        out = {}
        for d in effective_config(self.store, project_id)["models"]:
            host = (urlparse(str(d.get("url", ""))).hostname or "").lower()
            parts = [p for p in host.split(".") if p not in ("api", "www", "com", "ai", "io", "net")]
            prov = "local" if host in ("localhost", "127.0.0.1", "::1", "host.docker.internal") else (parts[-1] if parts else host or "other")
            names = [d["name"]] if d["name"] != "*" else [m for m in (d.get("model"), os.environ.get("OPENLOGFIRE_GATEWAY_MODEL")) if m]
            for n in names:
                out.setdefault(n, prov)
        return out

    def _deployments(self, cfg: dict, name: str, now: float) -> list[dict]:
        ds = [d for d in cfg["models"] if d["name"] == name] or [d for d in cfg["models"] if d["name"] == "*"]
        if len(ds) > 1:
            k = next(self._rr) % len(ds)  # round-robin start
            ds = ds[k:] + ds[:k]
        live = [d for d in ds if self._cool.get(_id(d), 0) <= now]
        return live or ds  # all cooling: still try rather than fail closed

    def _send(self, d: dict, name: str, body: dict, path: str, stream: bool):
        """(status | None, data, error). data is bytes, or a response for a successful stream."""
        payload = json.dumps({**body, "model": d.get("model") or name}).encode()
        try:
            if stream:
                status, r = netguard.open_stream(_url(d, path), payload, _headers(d), 120)
                if status < 400:
                    return status, r, None
                try:
                    return status, r.read(MAX_REPLY), None
                finally:
                    r.close()
            status, data = netguard.request(_url(d, path), payload, _headers(d), timeout=120, max_bytes=MAX_REPLY)
            return status, data, None
        except netguard.Blocked as e:
            raise GatewayError(f"upstream URL is not allowed: {e}", 502) from None
        except OSError as e:
            return None, b"", str(e)[:200]

    def _route(self, cfg: dict, name: str, body: dict, path: str, stream: bool):
        """Try the model's deployments, then its fallbacks. Returns (status, data, error, deployment, attempts)."""
        now, attempts, last = time.time(), 0, None
        first = next((d for d in cfg["models"] if d["name"] == name), None) or {}
        for model_name in [name, *[f for f in first.get("fallbacks", []) if isinstance(f, str)]]:
            for d in self._deployments(cfg, model_name, now)[: int(cfg["retries"]) + 1]:
                attempts += 1
                status, data, err = self._send(d, model_name, body, path, stream)
                if status is not None and status not in RETRYABLE:
                    self._cool.pop(_id(d), None)
                    return status, data, err, d, attempts
                self._cool[_id(d)] = time.time() + float(cfg["cooldown_s"])
                last = (status, data, err, d, attempts)
        if last is None:
            raise GatewayError(f"model '{name}' is not configured", 404)
        return last

    # -- limits and cache -----------------------------------------------------------------------------------
    def _limits(self, project_id: int, cfg: dict, now: float) -> None:
        if cfg["rpm"]:
            with self._lock:
                q = self._hits.setdefault(project_id, deque())
                while q and q[0] <= now - 60:
                    q.popleft()
                if len(q) >= cfg["rpm"]:
                    raise GatewayError("rate limit exceeded for this project", 429, int(q[0] + 60 - now) + 1)
                q.append(now)
        for key, label in (("daily_budget_usd", "daily"), ("weekly_budget_usd", "weekly"), ("total_budget_usd", "total")):
            cap = cfg.get(key)
            if cap and usage(self.store, project_id, now)[{"daily": "today", "weekly": "week", "total": "total"}[label]] >= cap:
                raise GatewayError(f"the {label} budget for this project is used up", 429, 3600)

    def _spent(self, project_id: int, now: float) -> float:
        with self.store.catalog() as c:
            r = c.execute("SELECT usd FROM gateway_spend WHERE project_id = ? AND day = ?", (project_id, _day(now))).fetchone()
        return r[0] if r else 0.0

    def _add_spend(self, project_id: int, usd: float, now: float) -> None:
        with self.store.catalog() as c:
            c.execute("INSERT INTO gateway_spend (project_id, day, usd, calls) VALUES (?, ?, ?, 1) "
                      "ON CONFLICT (project_id, day) DO UPDATE SET usd = usd + excluded.usd, calls = calls + 1", (project_id, _day(now), usd))

    # -- entry point ----------------------------------------------------------------------------------------
    def _attach_prompt(self, project_id: int, body: dict) -> str:
        """``"openlogfire_prompt": {"name", "label"|"version", "variables"}``: put the saved prompt in front of ``messages`` and drop the key
        before the provider sees it. Returns ``name@vN`` for the span."""
        from . import prompts
        ref = body.pop("openlogfire_prompt")
        if not isinstance(ref, dict) or not isinstance(ref.get("name"), str) or not isinstance(body.get("messages"), list):
            raise GatewayError("'openlogfire_prompt' needs a name and 'messages' must be a list", 400)
        vals = ref.get("variables") or {}
        if not isinstance(vals, dict):
            raise GatewayError("prompt variables must be an object", 400)
        p = prompts.get(self.store, project_id, ref["name"], ref.get("label"), ref.get("version"))
        if p is None:
            raise GatewayError(f"prompt '{ref['name']}' was not found", 404)
        try:
            head = ([{"role": "system", "content": prompts.render(p["template"], vals)}] if p["type"] == "text"
                    else [{"role": m["role"], "content": prompts.render(m["content"], vals)} for m in p["template"]])
        except KeyError as e:
            raise GatewayError(f"prompt variable {e.args[0]} was not given", 400) from None
        body["messages"] = head + body["messages"]
        return f"{ref['name']}@v{p['version']}"

    def handle(self, project_id: int, path: str, raw: bytes, meta: dict) -> Reply:
        """``meta``: traceparent, user, session. Raises GatewayError."""
        op = OPS.get(path)
        if op is None:
            raise GatewayError("unknown gateway endpoint", 404)
        if len(raw) > MAX_BODY:
            raise GatewayError("request too large", 413)
        try:
            body = json.loads(raw)
        except ValueError:
            raise GatewayError("request body must be JSON", 400) from None
        name = body.get("model") if isinstance(body, dict) else None
        if not isinstance(name, str) or not name:
            raise GatewayError("'model' is required", 400)
        if op == "chat" and "openlogfire_prompt" in body:
            meta = {**meta, "prompt": self._attach_prompt(project_id, body)}
        if op == "chat" and not isinstance(body.get("messages"), list):
            raise GatewayError("'messages' must be a list", 400)
        cfg = effective_config(self.store, project_id)
        if not cfg["models"]:
            raise GatewayError("the gateway is not configured: add a model on the Gateway page, or set OPENLOGFIRE_GATEWAY_URL / OPENLOGFIRE_GATEWAY_CONFIG", 503)
        if not any(d["name"] in (name, "*") for d in cfg["models"]):
            raise GatewayError(f"model '{name}' is not configured", 404)
        now = time.time()
        self._limits(project_id, cfg, now)
        stream = bool(body.get("stream")) and op == "chat"
        ckey = None
        if cfg["cache_ttl_s"] and not stream:
            ckey = hashlib.sha256(json.dumps([project_id, path, body], sort_keys=True).encode()).hexdigest()
            with self._lock:
                hit = self._cache.get(ckey)
                if hit and hit[0] > now:
                    self._cache.move_to_end(ckey)
                else:
                    hit = None
            if hit:
                t = time.time_ns()
                tid, cost = self._record(project_id, op, body, hit[1], hit[2], t, t, None, None, meta, 0, cached=True)
                return Reply(hit[1], {"content-type": "application/json", "x-openlogfire-cache": "hit", **({"x-openlogfire-trace-id": tid} if tid else {})}, hit[2], cost=cost)
        t0 = time.time_ns()
        status, data, err, dep, attempts = self._route(cfg, name, body, path, stream)
        if status is None:
            self._record(project_id, op, body, None, b"", t0, time.time_ns(), dep, err, meta, attempts)
            raise GatewayError("the upstream provider could not be reached", 502)
        if stream and status < 400:
            return Reply(status, {"content-type": "text/event-stream", "cache-control": "no-cache"},
                         stream=self._relay(project_id, body, status, data, t0, dep, meta, attempts))
        tid, cost = self._record(project_id, op, body, status, data, t0, time.time_ns(), dep, err, meta, attempts)
        if ckey and status == 200:
            with self._lock:
                self._cache[ckey] = (now + cfg["cache_ttl_s"], status, data)
                while len(self._cache) > CACHE_MAX:
                    self._cache.popitem(last=False)
        return Reply(status, {"content-type": "application/json", **({"x-openlogfire-trace-id": tid} if tid else {})}, data, cost=cost)

    def _relay(self, project_id: int, body: dict, status: int, resp, t0: int, dep: dict, meta: dict, attempts: int) -> Iterator[bytes]:
        """Pass the provider's event stream through, collecting text and usage for the span."""
        buf, text, usage, err = b"", [], None, None
        try:
            while chunk := resp.read1(8192):
                yield chunk
                buf += chunk
                *lines, buf = buf.split(b"\n")
                for line in lines:
                    if not line.startswith(b"data:") or line.strip() == b"data: [DONE]":
                        continue
                    try:
                        j = json.loads(line[5:])
                    except ValueError:
                        continue
                    if isinstance(j, dict):
                        usage = j.get("usage") or usage
                        for c in j.get("choices") or []:
                            piece = (c.get("delta") or {}).get("content") if isinstance(c, dict) else None
                            if isinstance(piece, str) and sum(map(len, text)) < MAX_TEXT:
                                text.append(piece)
        except OSError as e:
            err = str(e)[:200]
        finally:
            resp.close()
            out = json.dumps({"usage": usage, "choices": [{"message": {"role": "assistant", "content": "".join(text)}}]}).encode()
            self._record(project_id, "chat", body, status, out, t0, time.time_ns(), dep, err, meta, attempts)

    # -- observability --------------------------------------------------------------------------------------
    def _record(self, project_id: int, op: str, req: dict, status: int | None, data: bytes, t0: int, t1: int, dep: dict | None,
                err: str | None, meta: dict, attempts: int, cached: bool = False) -> tuple[str | None, float | None]:
        """Write the call as a span (and its cost to the day's spend); returns the trace id. Never raises: observability must not break the proxy."""
        try:
            try:
                j = json.loads(data) if data else None
            except ValueError:
                j = None
            tin, tout = _usage(j)
            model = req.get("model")
            attrs = {"gen_ai.operation.name": op, "gen_ai.request.model": model, "gen_ai.system": (dep or {}).get("provider") if (dep or {}).get("provider") not in (None, "custom") else "openlogfire.gateway",
                     "openlogfire.gateway.attempts": attempts}
            if dep is not None:
                attrs["openlogfire.gateway.deployment"] = _label(dep)
            if isinstance(j, dict) and isinstance(j.get("model"), str):
                attrs["gen_ai.response.model"] = j["model"]
            if status is not None:
                attrs["http.response.status_code"] = status
            if cached:
                attrs["openlogfire.cache_hit"] = True
            for k, v in (("gen_ai.usage.input_tokens", tin), ("gen_ai.usage.output_tokens", tout), ("user.id", meta.get("user") or req.get("user")),
                         ("session.id", meta.get("session")), ("openlogfire.prompt", meta.get("prompt"))):
                if v is not None:
                    attrs[k] = v
            if op == "chat":
                attrs["gen_ai.input.messages"] = json.dumps(req.get("messages"))
                ch = (j.get("choices") if isinstance(j, dict) else None) or []
                if ch and isinstance(ch[0], dict) and isinstance(ch[0].get("message"), dict):
                    attrs["gen_ai.output.messages"] = json.dumps([ch[0]["message"]])
            failed = err is not None or status is None or status >= 400
            if failed:
                e = j.get("error") if isinstance(j, dict) else None
                attrs["error.message"] = err or (e.get("message") if isinstance(e, dict) else None) or f"HTTP {status}"
            tp = _traceparent(meta.get("traceparent"))
            span = Span(trace_id=tp[0] if tp else os.urandom(16), span_id=os.urandom(8), parent_span_id=tp[1] if tp else None,
                        name=f"{op} {model}", kind=3, start_ns=t0, end_ns=t1, status=2 if failed else 1, service_name="llm-gateway",
                        scope_name="openlogfire.gateway", error=failed, attributes=json.dumps(attrs),
                        resource=json.dumps({"service.name": "llm-gateway"}), received_at=int(time.time() * 1000))
            span = normalize_span(span, None)
            price = (dep or {}).get("price")
            if isinstance(price, (list, tuple)) and len(price) == 2 and (tin or tout):
                span.cost = ((tin or 0) * float(price[0]) + (tout or 0) * float(price[1])) / 1e6
            elif span.cost is None and (tin or tout):
                span.cost = _cost(span.model, tin, tout)
            if cached:
                span.cost = 0.0  # served from the cache: nothing was spent
            if not cached and status is not None and status < 400:
                self._add_spend(project_id, span.cost or 0.0, time.time())
            if self.ingest is not None:
                try:
                    self.ingest.submit_spans([span], project_id, normalize=False)
                except queue.Full:
                    logger.warning("gateway: ingest queue full, span dropped")
            return span.trace_id.hex(), span.cost
        except Exception:
            logger.exception("gateway: recording a call failed")
        return None, None


# -- health check -------------------------------------------------------------------------------------------
def _probe(d: dict) -> tuple[int | None, int | None, str | None]:
    """(http status, latency ms, error) of one tiny request to a deployment."""
    model = d.get("model") or (d["name"] if d["name"] != "*" else os.environ.get("OPENLOGFIRE_GATEWAY_MODEL") or os.environ.get("OPENLOGFIRE_JUDGE_MODEL"))
    if not model:
        return None, None, "no model to probe: set 'model' on the deployment or OPENLOGFIRE_GATEWAY_MODEL"
    embed = d.get("health") == "embeddings"
    body = {"model": model, "input": "ping"} if embed else {"model": model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 1}
    t = time.monotonic()
    try:
        status, data = netguard.request(_url(d, "embeddings" if embed else "chat/completions"), json.dumps(body).encode(), _headers(d), timeout=30, max_bytes=200_000)
    except (netguard.Blocked, OSError) as e:
        return None, int((time.monotonic() - t) * 1000), str(e)[:200]
    ms = int((time.monotonic() - t) * 1000)
    if 200 <= status < 300:
        return status, ms, None
    try:
        m = json.loads(data).get("error", {})
        m = m.get("message") if isinstance(m, dict) else str(m)
    except (ValueError, AttributeError):
        m = None
    return status, ms, (m or f"HTTP {status}")[:200]


def check_health(store: Store, now: float | None = None, notify_projects: list[int] | None = None, project_id: int = 0) -> list[dict]:
    """Probe every deployment of one scope once, record the results and notify webhooks. ``project_id`` 0 is the server-wide config
    (``notify_projects`` None = every project that has used the gateway and has an enabled webhook); otherwise that project's own
    models, notified to that project only."""
    now = now if now is not None else time.time()
    deployments = load_config()["models"] if project_id == 0 else project_models(store, project_id)
    results = []
    for d in deployments:
        if d.get("health") is False or (d["name"] == "*" and d.get("health") is not True):
            continue
        status, ms, err = _probe(d)
        results.append({"target": _label(d), "ok": err is None, "http_status": status, "latency_ms": ms, "error": err})
    if not results:
        return []
    with store.catalog() as c:
        prev = {r[0]: bool(r[1]) for r in c.execute("SELECT target, ok FROM gateway_health WHERE id IN "
                                                    "(SELECT MAX(id) FROM gateway_health WHERE project_id = ? GROUP BY target)", (project_id,))}
        for r in results:
            c.execute("INSERT INTO gateway_health (project_id, target, ok, http_status, latency_ms, error, checked_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                      (project_id, r["target"], int(r["ok"]), r["http_status"], r["latency_ms"], r["error"], int(now)))
        c.execute("DELETE FROM gateway_health WHERE project_id = ? AND checked_at < ?", (project_id, int(now) - 90 * 86400))
        if project_id:
            notify_projects = [project_id]
        elif notify_projects is None:
            notify_projects = [r[0] for r in c.execute("SELECT DISTINCT project_id FROM gateway_spend WHERE project_id IN "
                                                       "(SELECT project_id FROM webhooks WHERE enabled = 1)")]
    bad = [r for r in results if not r["ok"]]
    back = [r for r in results if r["ok"] and prev.get(r["target"]) is False]
    event = ("gateway.unhealthy" if bad else "gateway.recovered" if back
             else "gateway.healthy" if os.environ.get("OPENLOGFIRE_GATEWAY_HEALTH_NOTIFY") == "always" else None)
    if event:
        head = {"gateway.unhealthy": "LLM gateway health check FAILED", "gateway.recovered": "LLM gateway recovered",
                "gateway.healthy": "LLM gateway healthy"}[event]
        lines = [f"{r['target']}: {r['error']}" for r in bad] + [f"{r['target']}: recovered" for r in back]
        for pid in notify_projects:
            org, proj = alerts._where(store, pid)
            text = f"[openlogfire] {head} ({org}/{proj}): " + ("; ".join(lines) or f"{len(results)} target(s) ok")
            alerts._enqueue(store, pid, None, event, {"event": event, "text": text, "checked_at": int(now),
                                                      "project": {"org": org, "slug": proj}, "results": results}, int(now))
    return results


def check_now(store: Store, project_id: int, now: float | None = None) -> list[dict]:
    """An admin's "check now": this project's models, plus the server-wide ones unless they were checked in the last minute."""
    now = now if now is not None else time.time()
    with store.catalog() as c:
        last = c.execute("SELECT MAX(checked_at) FROM gateway_health WHERE project_id = 0").fetchone()[0]
    out = [] if last is not None and now - last < 60 else check_health(store, now, [project_id])
    return out + check_health(store, now, project_id=project_id)


def health_hours(store: Store, project_id: int = 0) -> float:
    """Hours between automatic checks (0 = off): the project's own setting, else OPENLOGFIRE_GATEWAY_HEALTH_HOURS (default 24)."""
    try:
        default = float(os.environ.get("OPENLOGFIRE_GATEWAY_HEALTH_HOURS", "24") or 24)
    except ValueError:
        default = 24.0
    if project_id:
        with store.catalog() as c:
            r = c.execute("SELECT health_hours FROM gateway_settings WHERE project_id = ?", (project_id,)).fetchone()
        if r:
            return r[0]
    return default


def set_health_hours(store: Store, project_id: int, hours) -> float:
    try:
        h = float(hours)
    except (TypeError, ValueError):
        raise GatewayError("hours must be a number", 422) from None
    if h != 0 and not 1 <= h <= 168:
        raise GatewayError("hours must be 0 (off) or between 1 and 168", 422)
    with store.catalog() as c:
        c.execute("INSERT INTO gateway_settings (project_id, health_hours) VALUES (?, ?) ON CONFLICT (project_id) DO UPDATE SET health_hours = excluded.health_hours", (project_id, h))
    return h


def sweep_health(store: Store, now: float | None = None) -> bool:
    """Scheduler hook: run each scope's health check when its last one is older than OPENLOGFIRE_GATEWAY_HEALTH_HOURS (default 24; 0 = off)."""
    now = now if now is not None else time.time()
    try:
        scopes = [0] if load_config()["models"] else []
    except GatewayError:
        scopes = []
    with store.catalog() as c:
        scopes += [r[0] for r in c.execute("SELECT DISTINCT project_id FROM gateway_models WHERE enabled = 1")]
        last = {r[0]: r[1] for r in c.execute("SELECT project_id, MAX(checked_at) FROM gateway_health GROUP BY project_id")}
    ran = False
    for scope in scopes:
        hours = health_hours(store, scope)
        if hours > 0 and (last.get(scope) is None or now - last[scope] >= hours * 3600):
            check_health(store, now, project_id=scope)
            ran = True
    return ran


def health_rows(store: Store, project_id: int | None = None, limit: int = 60) -> list[dict]:
    """Newest first: the server-wide checks, plus this project's own when ``project_id`` is given."""
    with store.catalog() as c:
        return [dict(r) for r in c.execute("SELECT target, ok, http_status, latency_ms, error, checked_at FROM gateway_health "
                                            "WHERE project_id IN (0, ?) ORDER BY id DESC LIMIT ?", (project_id or 0, limit))]
