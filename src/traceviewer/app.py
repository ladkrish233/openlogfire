"""FastAPI application factory."""

from __future__ import annotations

import json
import re
import logging
import os
from pathlib import Path
from urllib.parse import urlencode
import queue
import secrets
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.concurrency import run_in_threadpool
from google.protobuf import json_format
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceResponse,
)

from .admin import router as admin_router
from .api import router as api_router
from .api_ext import router as api_ext_router
from .auth import NONCE_COOKIE, SESSION_COOKIE, Auth, AuthRequired, Redirect, Scope, need, resolve_scope
from .config import Config, load_config
from .ingest import DecodeError, Ingestor, TooLarge, decode_request, inflate
from .store import Store
from .tenancy import Conflict
from . import fleet_policies, logs as logs_mod, metrics, replay, rum, security
from .scheduler import Scheduler
from . import audit, crypto, gateway_models
from .experiment_routes import router as experiment_router
from .explore_routes import router as explore_router
from .infra_routes import router as infra_router
from .pgview_routes import router as pg_router
from .share_routes import public as share_public, router as share_router
from .annotate_routes import router as annotate_router
from .variables_routes import router as variables_router
from .mcp_routes import router as mcp_router
from .frontend_routes import router as frontend_router
from .fleet_routes import router as fleet_router
from .sandbox_routes import router as sandbox_router
from .gateway_routes import router as gateway_router
from .sso import router as sso_router
from .security_routes import router as security_router
from .prefs import router as prefs_router
from .setup_routes import router as setup_router
from .project_settings import router as project_settings_router
from .search_routes import router as search_router
from .ui import router as ui_router, static as ui_static
from .ui_ext import router as ui_ext_router

logger = logging.getLogger(__name__)


def _admins_only(scope: Scope = Depends(resolve_scope)) -> None:
    need(scope, "admin")


SSE_CHECK_S = 2.0  # how often the variable-updates stream looks for changes
SSE_MAX_S = 600.0  # a stream ends after this; the SDK reconnects (proxies cut long streams anyway, and a lost disconnect cannot pin it)
OPAMP_PUSH_S = 2.0  # how often a quiet OpAMP WebSocket is checked for a changed policy to push


def _ingest_router(config: Config, ingest: Ingestor, auth: Auth) -> APIRouter:
    router = APIRouter()

    def _decode_submit(body: bytes, enc: str, is_json: bool, project_id: int) -> int:
        if enc == "gzip":
            body = inflate(body, config.max_request_bytes)
        return ingest.submit(decode_request(body, is_json), project_id)

    async def _accept_and_drop(request: Request, keep: str = "") -> Response:
        """Metrics and logs are stored when ``keep`` names them (kept 7 days); anything else is dropped. Answer 200 so the Logfire/OTel SDKs, which send all three signals, do not log export errors."""
        try:
            project_id = await run_in_threadpool(auth.ingest_project, request.headers)
        except Conflict as e:
            return Response(str(e), status_code=400)
        if project_id is None:
            return Response("missing, invalid or revoked write token", status_code=401, headers={"WWW-Authenticate": 'Bearer realm="openlogfire"'})
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > config.max_request_bytes:
            return Response("request too large", status_code=413)
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > config.max_request_bytes:
                return Response("request too large", status_code=413)
        if keep and body:
            is_json = request.headers.get("content-type", "").startswith("application/json")
            try:
                data = inflate(bytes(body), config.max_request_bytes) if request.headers.get("content-encoding", "").strip().lower() == "gzip" else bytes(body)
                if keep == "metrics":
                    await run_in_threadpool(metrics.store_points, ingest.db_path, project_id, metrics.points(metrics.decode(data, is_json)))
                else:
                    req = logs_mod.decode(data, is_json)
                    await run_in_threadpool(logs_mod.store_records, ingest.db_path, project_id, logs_mod.records(req))
                    await run_in_threadpool(ingest.submit, logs_mod.as_spans(req), project_id)  # logs in Live, as in Logfire
            except Exception:  # a bad payload must never break an app's export loop
                logger.warning("could not store %s", keep, exc_info=True)
        if request.headers.get("content-type", "").startswith("application/json"):
            return Response("{}", media_type="application/json")
        return Response(b"", media_type="application/x-protobuf")

    async def _metrics(request: Request) -> Response:
        return await _accept_and_drop(request, "metrics")

    router.add_api_route("/v1/metrics", _metrics, methods=["POST"])

    def _cors(origin: str | None) -> dict:
        return {"Access-Control-Allow-Origin": origin or "*", "Access-Control-Allow-Methods": "POST, OPTIONS",
                "Access-Control-Allow-Headers": "content-type", "Access-Control-Max-Age": "600", "Vary": "Origin"}

    async def _browser(request: Request) -> Response:
        """Events from the Frontend browser script. The token is public and can only write browser events for its app."""
        origin = request.headers.get("origin")
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=_cors(origin))
        app_row = await run_in_threadpool(rum.app_for_token, ingest.db_path, request.query_params.get("token", ""))
        if app_row is None:
            return Response("unknown browser token", status_code=401, headers=_cors(origin))
        if not rum.origin_allowed(app_row, origin):
            return Response("origin not allowed for this application", status_code=403, headers=_cors(origin))
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > 64_000:
                return Response("request too large", status_code=413, headers=_cors(origin))
        try:
            rows = rum.clean(json.loads(bytes(body) or b"[]"))
        except (ValueError, rum.RumError):
            return Response("body must be a JSON list of events", status_code=400, headers=_cors(origin))
        await run_in_threadpool(rum.store_events, ingest.db_path, app_row, rows)
        return Response(status_code=204, headers=_cors(origin))

    router.add_api_route("/v1/browser", _browser, methods=["POST", "OPTIONS"])

    async def _body(request: Request, limit: int) -> bytes | None:
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > limit:
                return None
        return bytes(body)

    async def _csp(request: Request) -> Response:
        """CSP violation reports (report-uri / report-to) for a Frontend application, keyed by its public token."""
        origin = request.headers.get("origin")
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=_cors(origin))
        app_row = await run_in_threadpool(rum.app_for_token, ingest.db_path, request.query_params.get("token", ""))
        if app_row is None:
            return Response("unknown browser token", status_code=401, headers=_cors(origin))
        if origin and not rum.origin_allowed(app_row, origin):
            return Response("origin not allowed for this application", status_code=403, headers=_cors(origin))
        body = await _body(request, 256_000)
        if body is None:
            return Response("request too large", status_code=413, headers=_cors(origin))
        try:
            rows = rum.csp_rows(body)
        except ValueError:
            return Response("body must be a CSP report", status_code=400, headers=_cors(origin))
        await run_in_threadpool(rum.store_events, ingest.db_path, app_row, rows)
        return Response(status_code=204, headers=_cors(origin))

    router.add_api_route("/v1/csp", _csp, methods=["POST", "OPTIONS"])

    async def _replay(request: Request) -> Response:
        """Session replay uploads from the browser script (data-replay). Same token and origin rules as /v1/browser."""
        origin = request.headers.get("origin")
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=_cors(origin))
        app_row = await run_in_threadpool(rum.app_for_token, ingest.db_path, request.query_params.get("token", ""))
        if app_row is None:
            return Response("unknown browser token", status_code=401, headers=_cors(origin))
        if not rum.origin_allowed(app_row, origin):
            return Response("origin not allowed for this application", status_code=403, headers=_cors(origin))
        body = await _body(request, replay.MAX_BODY)
        if body is None:
            return Response("request too large", status_code=413, headers=_cors(origin))
        try:
            session, ua, rows = replay.clean(json.loads(body or b"{}"))
        except (ValueError, replay.ReplayError):
            return Response("body must be {session, events}", status_code=400, headers=_cors(origin))
        await run_in_threadpool(replay.store, ingest.db_path, app_row, session, ua, rows)
        return Response(status_code=204, headers=_cors(origin))

    router.add_api_route("/v1/replay", _replay, methods=["POST", "OPTIONS"])

    async def _fleet_config(request: Request, token: str) -> Response:
        """A published Fleet policy as Collector YAML (otelcol --config https://<ingest>/v1/fleet/config/<token>)."""
        ua = request.headers.get("user-agent", "")
        client = f"{request.client.host if request.client else '?'} {ua[:80]}"
        text = await run_in_threadpool(fleet_policies.fetch, ingest.db_path, token, client, ua, str(request.base_url).rstrip("/"))
        if text is None:
            return Response("unknown or unpublished policy", status_code=404)
        return Response(text, media_type="application/yaml", headers={"Cache-Control": "no-store"})

    router.add_api_route("/v1/fleet/config/{token}", _fleet_config, methods=["GET"])

    def _vars_payload(store, project_id: int) -> tuple[str, str]:
        import hashlib as _h
        import json as _j
        from . import variables as _vars
        body = _j.dumps(_vars.sdk_config(store, project_id), separators=(",", ":"), sort_keys=True)
        return body, '"' + _h.sha256(body.encode()).hexdigest()[:32] + '"'

    async def _sdk_reader(request: Request):
        try:
            project_id = await run_in_threadpool(auth.reader_project, request.headers)
        except Conflict as e:
            return None, Response(str(e), status_code=400)
        if project_id is None:
            return None, Response("missing, invalid or revoked token", status_code=401, headers={"WWW-Authenticate": 'Bearer realm="openlogfire"'})
        return project_id, None

    async def _sdk_variables(request: Request) -> Response:
        """Managed variables for the Logfire SDK: logfire.var(...) polls GET /v1/variables/ with its token. ETag + 304 like Logfire."""
        from .api import get_store_for
        project_id, err = await _sdk_reader(request)
        if err is not None:
            return err
        body, etag = await run_in_threadpool(_vars_payload, get_store_for(request.app), project_id)
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={"ETag": etag})
        return Response(body, media_type="application/json", headers={"ETag": etag, "Cache-Control": "no-store"})

    async def _sdk_variable_updates(request: Request) -> Response:
        """Live updates for the Logfire SDK (server-sent events at /v1/variable-updates/): an "updated" event the moment a
        variable changes, so logfire.var picks it up at once instead of on its next minute poll. Changes made anywhere (the
        page, the API, the command line) are seen: the stream compares the project's variables every two seconds."""
        import asyncio
        from fastapi.responses import StreamingResponse
        from .api import get_store_for
        project_id, err = await _sdk_reader(request)
        if err is not None:
            return err
        store = get_store_for(request.app)

        async def events():
            _, last = await run_in_threadpool(_vars_payload, store, project_id)
            yield ": connected\n\n"
            ticks, until = 0, asyncio.get_running_loop().time() + SSE_MAX_S
            while asyncio.get_running_loop().time() < until and not await request.is_disconnected():
                await asyncio.sleep(SSE_CHECK_S)
                ticks += 1
                _, now = await run_in_threadpool(_vars_payload, store, project_id)
                if now != last:
                    last = now
                    yield 'data: {"event": "updated"}\n\n'
                elif ticks % 10 == 0:
                    yield ": keepalive\n\n"
        return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    async def _opamp(request: Request) -> Response:
        """OpAMP over HTTP for Collectors run by the OpAMP Supervisor: status in, the assigned Fleet policy out."""
        from .api import get_store_for
        from . import opamp
        try:
            project_id = await run_in_threadpool(auth.ingest_project, request.headers)
        except Conflict as e:
            return Response(str(e), status_code=400)
        if project_id is None:
            return Response("missing, invalid or revoked write token", status_code=401, headers={"WWW-Authenticate": 'Bearer realm="openlogfire"'})
        body = await request.body()
        if len(body) > opamp.MAX_BODY:
            return Response("request too large", status_code=413)
        store, endpoint = get_store_for(request.app), str(request.base_url).rstrip("/")

        def render(policy_id: int):
            pol = fleet_policies.get(store, project_id, policy_id)
            return fleet_policies.render(pol, endpoint) if pol else None
        try:
            out = await run_in_threadpool(opamp.handle, ingest.db_path, project_id, body, render)
        except Exception:  # a malformed message must not crash the endpoint
            logger.warning("bad OpAMP message", exc_info=True)
            return Response("could not read the OpAMP message", status_code=400)
        return Response(out, media_type="application/x-protobuf")

    router.add_api_route("/v1/opamp", _opamp, methods=["POST"])

    @router.websocket("/v1/opamp")
    async def _opamp_ws(ws: WebSocket) -> None:
        """OpAMP over WebSocket: the same exchange as HTTP, and while the Collector stays connected the server pushes a
        changed policy within two seconds instead of waiting for its next message."""
        import asyncio
        from urllib.parse import urlsplit
        from .api import get_store_for
        from . import opamp
        origin = ws.headers.get("origin")
        if origin and urlsplit(origin).netloc != ws.headers.get("host", ""):
            # Browsers always send Origin on a WebSocket and the OpAMP Supervisor does not: refuse web pages from other
            # sites, which could otherwise read a Fleet policy from a local-mode viewer (no tokens there)
            await ws.close(code=1008)
            return
        try:
            project_id = await run_in_threadpool(auth.ingest_project, ws.headers)
        except Conflict:
            project_id = None
        if project_id is None:
            await ws.close(code=1008)  # policy violation: missing or bad write token
            return
        await ws.accept()
        store, endpoint = get_store_for(ws.app), "http://" + (ws.headers.get("host") or "127.0.0.1")

        def render(policy_id: int):
            pol = fleet_policies.get(store, project_id, policy_id)
            return fleet_policies.render(pol, endpoint) if pol else None
        uid = None
        try:
            while True:
                try:
                    data = await asyncio.wait_for(ws.receive_bytes(), timeout=OPAMP_PUSH_S)
                except asyncio.TimeoutError:
                    if uid:  # a quiet agent: push its policy if it changed
                        out = await run_in_threadpool(opamp.handle, ingest.db_path, project_id, opamp.poke(uid), render)
                        if opamp.has_remote_config(out):
                            await ws.send_bytes(opamp.ws_frame(out))
                    continue
                if len(data) > opamp.MAX_BODY:
                    await ws.close(code=1009)
                    return
                try:
                    body = opamp.ws_unframe(data)
                    uid = uid or opamp._classes()[0].FromString(body).instance_uid or None
                    out = await run_in_threadpool(opamp.handle, ingest.db_path, project_id, body, render)
                except Exception:
                    logger.warning("bad OpAMP WebSocket message", exc_info=True)
                    await ws.close(code=1003)
                    return
                await ws.send_bytes(opamp.ws_frame(out))
        except WebSocketDisconnect:
            return

    router.add_api_route("/v1/variable-updates/", _sdk_variable_updates, methods=["GET"])
    router.add_api_route("/v1/variable-updates", _sdk_variable_updates, methods=["GET"])
    router.add_api_route("/v1/variables/", _sdk_variables, methods=["GET"])
    router.add_api_route("/v1/variables", _sdk_variables, methods=["GET"])
    def _project_info(project_id: int, base: str) -> dict:
        p = auth.accounts.project_by_id(project_id)
        o = auth.accounts.org_by_id(p["org_id"])
        return {"project_name": p["name"], "project_url": f"{base}/o/{o['slug']}/p/{p['slug']}/"}

    async def _sdk_info(request: Request) -> Response:
        """The Logfire SDK checks its token here at startup and prints the project link (Logfire's GET /v1/info)."""
        project_id, err = await _sdk_reader(request)
        if err is not None:
            return err
        base = auth.config.public_url or str(request.base_url).rstrip("/")
        return JSONResponse(await run_in_threadpool(_project_info, project_id, base))

    router.add_api_route("/v1/info", _sdk_info, methods=["GET"])
    async def _logs(request: Request) -> Response:
        return await _accept_and_drop(request, "logs")

    router.add_api_route("/v1/logs", _logs, methods=["POST"])

    @router.post("/v1/traces")
    async def traces(request: Request) -> Response:
        # Authorize before reading the body: an anonymous caller must not make us buffer 64 MB.
        try:
            project_id = await run_in_threadpool(auth.ingest_project, request.headers)
        except Conflict as e:  # local mode: too many auto-created projects
            return Response(str(e), status_code=400)
        if project_id is None:
            return Response("missing, invalid or revoked write token", status_code=401,
                            headers={"WWW-Authenticate": 'Bearer realm="openlogfire"'})
        limit = config.max_request_bytes
        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype not in ("application/json", "application/x-protobuf"):
            return Response("unsupported content type", status_code=415)
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > limit:
            return Response("request too large", status_code=413)
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > limit:
                return Response("request too large", status_code=413)
        try:
            enc = request.headers.get("content-encoding", "identity").strip().lower()
            if enc not in ("gzip", "identity"):
                raise DecodeError(f"unsupported content-encoding {enc}")
            is_json = ctype == "application/json"
            # inflate/decode/normalize are CPU-bound: keep them off the event loop
            rejected = await run_in_threadpool(_decode_submit, bytes(body), enc, is_json, project_id)
        except TooLarge:
            return Response("request too large", status_code=413)
        except DecodeError as e:
            return Response(str(e), status_code=400)
        except queue.Full:
            return Response("ingest queue full", status_code=429, headers={"Retry-After": "1"})
        resp = ExportTraceServiceResponse()
        if rejected:
            resp.partial_success.rejected_spans = rejected
            resp.partial_success.error_message = "spans with invalid ids or that failed normalization rejected"
        if is_json:
            return Response(json_format.MessageToJson(resp), media_type="application/json")
        return Response(resp.SerializeToString(), media_type="application/x-protobuf")

    return router


def create_otlp_app(config: Config, ingest: Ingestor, auth: Auth | None = None) -> FastAPI:
    """Ingest-only app for the OTLP port; shares the UI app's Ingestor."""
    app = FastAPI(title="traceviewer-otlp")
    app.include_router(_ingest_router(config, ingest, auth or Auth(config, ingest.db_path)))
    security.install(app, config, browser=False)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


def create_app(config: Config | None = None, store: Store | None = None,
               ingest: Ingestor | None = None) -> FastAPI:
    config = config or load_config()
    ingest = ingest or Ingestor(config.db_path, config.ingest_queue_size)
    auth = Auth(config, store.db_path if store else config.db_path)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        sched = None
        if config.scheduler_interval_s > 0:
            from .api import get_jobs_for, get_store_for

            sched = Scheduler(get_store_for(app), lambda: get_jobs_for(app), config.scheduler_interval_s)
            sched.start()
        yield
        if sched:
            sched.stop()
        ingest.stop()
        if getattr(app.state, "jobs", None) is not None:
            app.state.jobs.shutdown()
        auth.close()

    app = FastAPI(title="traceviewer", lifespan=lifespan)
    security.warn_insecure(config)
    gateway_models.configure_secret(lambda: crypto.master_key(config.db_path, config.secret_key))
    security.install(app, config)
    audit.install(app)
    app.state.ingest = ingest
    app.state.config, app.state.store, app.state.auth = config, store, auth
    app.include_router(_ingest_router(config, ingest, auth))  # kept on the UI port for compatibility
    app.include_router(admin_router)
    app.include_router(sso_router)
    app.include_router(security_router)
    app.include_router(prefs_router)
    app.include_router(share_public)
    # Same read routes twice: /o/<org>/p/<project>/... (canonical) and bare legacy paths, which
    # redirect into a project (local mode) or resolve it from a read token / ?org=&project=.
    for prefix in ("/o/{org}/p/{project}", ""):
        app.include_router(api_router, prefix=prefix)
        app.include_router(api_ext_router, prefix=prefix)
        app.include_router(gateway_router, prefix=prefix)
        app.include_router(explore_router, prefix=prefix)
        app.include_router(experiment_router, prefix=prefix)
    for prefix in ("/o/{org}/p/{project}", ""):
        app.include_router(ui_router, prefix=prefix)
        app.include_router(ui_ext_router, prefix=prefix)
        app.include_router(infra_router, prefix=prefix)
        app.include_router(share_router, prefix=prefix)
        app.include_router(annotate_router, prefix=prefix)
        app.include_router(variables_router, prefix=prefix)
        app.include_router(frontend_router, prefix=prefix)
        app.include_router(fleet_router, prefix=prefix)
        app.include_router(mcp_router, prefix=prefix)
        app.include_router(setup_router, prefix=prefix)
        app.include_router(project_settings_router, prefix=prefix)
        app.include_router(search_router, prefix=prefix)
        app.include_router(sandbox_router, prefix=prefix)
        app.include_router(pg_router, prefix=prefix, dependencies=[Depends(_admins_only)])  # one server-wide DSN: never for plain viewers or read tokens
    app.mount("/static", ui_static, name="static")

    from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
    from fastapi.exceptions import RequestValidationError
    from starlette.exceptions import HTTPException as StarletteHTTPException

    def _browser_page(request: Request) -> bool:
        """A page the browser itself opened (a link or a plain form), not fetch() from our scripts or an API client: those
        keep the JSON error, a person gets a page."""
        path = request.url.path
        return "text/html" in request.headers.get("accept", "") and "/api/" not in path and not path.startswith(("/v1/", "/static/"))

    def _error_page(request: Request, status: int, message: str):
        from .ui import templates
        titles = {500: "Something broke", 400: "That did not work", 401: "Please sign in", 403: "Not allowed", 404: "Not found", 409: "Something is missing first",
                  413: "Too large", 422: "That did not work", 429: "Too many requests", 502: "Another service failed", 503: "Not available right now"}
        m = re.match(r"(/o/[^/]+/p/[^/]+)", request.url.path)
        fix = {"href": m.group(1) + "/gateway", "label": "Open the Gateway page"} if m and "Gateway page" in message else None
        ref = request.headers.get("referer", "")
        same = ref.startswith(f"{request.url.scheme}://{request.url.netloc}/")  # never send people back to another site
        back = ref if same and ref.split("?")[0] != str(request.url).split("?")[0] else (m.group(1) + "/" if m else "/")
        msg = message[:1].upper() + message[1:] if message else "Something went wrong."
        return templates.TemplateResponse(request, "http_error.html", {"status": status, "title": titles.get(status, "Something went wrong"),
                                                                        "message": msg if msg.endswith((".", "?", "!")) else msg + ".", "fix": fix, "back": back},
                                          status_code=status)

    @app.exception_handler(AuthRequired)
    async def _auth_required(request: Request, _: AuthRequired):
        if request.method != "GET" and _browser_page(request):  # a form sent after the session expired: sign in, then back to that page
            ref = request.headers.get("referer", "")
            same = ref.startswith(f"{request.url.scheme}://{request.url.netloc}/")
            nxt = ref.split(request.url.netloc, 1)[1] if same else "/"
            return RedirectResponse("/login?" + urlencode({"next": nxt}), status_code=303)
        if "/api" in request.url.path or request.method != "GET":
            return JSONResponse({"detail": "authentication required"}, status_code=401)
        nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse("/login?" + urlencode({"next": nxt}), status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, e: StarletteHTTPException):
        if _browser_page(request) and e.status_code >= 400:
            return _error_page(request, e.status_code, str(e.detail) if isinstance(e.detail, str) else "")
        return await http_exception_handler(request, e)

    @app.exception_handler(Exception)
    async def _crash(request: Request, e: Exception):  # the traceback is still logged by the server
        logger.exception("unhandled error on %s %s", request.method, request.url.path)
        if _browser_page(request):
            return _error_page(request, 500, "something broke on our side; it has been logged. Try again, and if it keeps happening, report it")
        return JSONResponse({"detail": "internal error"}, status_code=500)

    @app.exception_handler(RequestValidationError)
    async def _bad_params(request: Request, e: RequestValidationError):
        if _browser_page(request):
            return _error_page(request, 422, "some of the values in that link or form are not valid")
        return await request_validation_exception_handler(request, e)

    @app.exception_handler(Redirect)
    async def _redirect(_: Request, r: Redirect):
        return RedirectResponse(r.url, status_code=r.status)

    @app.middleware("http")
    async def _logfire_range(request: Request, call_next):
        # Logfire links say ?last=30d; our pages call the range ?window=
        q = request.query_params
        if request.method == "GET" and "last" in q and "window" not in q:
            rest = [(k, v) for k, v in q.multi_items() if k != "last"] + [("window", q["last"])]
            return RedirectResponse(request.url.path + "?" + urlencode(rest), status_code=307)
        return await call_next(request)

    @app.middleware("http")
    async def _environment(request: Request, call_next):
        # The sidebar's Environment picker; token clients (API, MCP) send no cookie and see every environment.
        from . import sqlquery
        from urllib.parse import unquote
        from . import timefmt
        env = unquote(request.cookies.get("olf_env", ""))[:100]
        tok = sqlquery.ENV.set(env if env.isprintable() else "")
        ttok = timefmt.TZ.set(timefmt.valid(unquote(request.cookies.get("olf_tz", ""))))  # times shown in the viewer's zone, as Logfire does
        try:
            return await call_next(request)
        finally:
            sqlquery.ENV.reset(tok)
            timefmt.TZ.reset(ttok)

    @app.middleware("http")
    async def _nonce_cookie(request: Request, call_next):
        # Anonymous visitors get a random nonce that binds their CSRF token (login form, local mode).
        p = request.url.path
        need = (request.method == "GET" and SESSION_COOKIE not in request.cookies and NONCE_COOKIE not in request.cookies
                and not p.startswith(("/static", "/healthz", "/v1")) and "/api" not in p)
        if need:
            request.state.nonce = secrets.token_hex(16)
        resp = await call_next(request)
        if need:
            resp.set_cookie(NONCE_COOKIE, request.state.nonce, httponly=True, samesite="lax", secure=config.cookie_secure)
        return resp

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():  # browsers ask for this on their own (JSON pages, bookmarks); PNG content is accepted here
        from fastapi.responses import FileResponse
        return FileResponse(Path(__file__).parent / "static" / "favicon-32.png", media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/healthz")
    def healthz() -> dict[str, str | int]:
        # service+pid let `openlogfire stop/status` confirm a pid is really this viewer
        return {"status": "ok", "service": "traceviewer", "pid": os.getpid()}

    logger.info("traceviewer UI configured for %s", config.ui_listen_addr)
    return app
