"""Frontend page (browser monitoring): applications, and Overview / Web Vitals / Requests / Errors over their events."""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from . import replay, rum
from .api import get_store
from .auth import Scope, need, read_form, ui_scope
from .explore_routes import WINDOW_LABELS, WINDOW_SECS, _ingest_url
from .store import Store
from .tenancy import role_at_least
from .ui import _theme, templates

router = APIRouter()
TABS = ("overview", "vitals", "requests", "errors", "security", "replays")
# the recorded page is untrusted markup: no scripts, an opaque origin (sandbox), and only its own styles, images and fonts
FRAME_CSP = ("frame-ancestors 'self'; sandbox; default-src 'none'; script-src 'none'; style-src 'unsafe-inline' http: https:; "
             "img-src data: http: https:; font-src data: http: https:; media-src 'none'; connect-src 'none'; form-action 'none'; base-uri http: https:")
SHELL_CSP = FRAME_CSP.replace("sandbox;", "sandbox allow-same-origin;")
FRAMEWORKS = ("React + Vite", "Next.js", "Express", "FastAPI", "Django", "Flask", "Rails", "nginx", "Netlify / Cloudflare", "Vercel")


@router.get("/frontend", response_class=HTMLResponse)
def frontend_page(request: Request, tab: str = "overview", app: int = 0, window: str = "7d", theme: str = "", q: str = "", fw: str = "React + Vite",
                  store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    tab = tab if tab in TABS else "overview"
    window = window if window in WINDOW_SECS else "7d"
    apps = rum.list_apps(store, scope.project_id)
    since = int((time.time() - WINDOW_SECS[window]) * 1e9)
    data = rum.summary(store, scope.project_id, app or None, since) if apps and tab in ("overview", "vitals", "requests", "errors") else None
    ctx = {"theme": _theme(theme), "tab": tab, "apps": apps, "app": app, "window": window, "window_labels": {k: v for k, v in WINDOW_LABELS.items() if k in WINDOW_SECS},
           "d": data, "can_admin": role_at_least(scope.role, "admin"), "endpoint": _ingest_url(request) + "/v1/browser",
           "script": str(request.base_url).rstrip("/") + "/static/olf-browser.js", "vitals": rum.VITALS, "q": q}
    if tab == "security":
        tok = next((a["token"] for a in apps if a["id"] == app), apps[0]["token"] if apps else "YOUR_FRONTEND_APP_TOKEN")
        report_url = f"{_ingest_url(request)}/v1/csp?token={tok}"
        fw = fw if fw in FRAMEWORKS else FRAMEWORKS[0]
        ctx.update(csp=rum.csp_summary(store, scope.project_id, app or None, since), report_url=report_url, frameworks=FRAMEWORKS, fw=fw,
                   snippet=_csp_snippet(fw, report_url))
    elif tab == "replays":
        ctx["replays"] = replay.list_sessions(store, scope.project_id, app or None, since, q.strip()[:100])
    return templates.TemplateResponse(request, "frontend.html", ctx)


def _csp_snippet(fw: str, url: str) -> str:
    """The two headers (Content-Security-Policy-Report-Only + Reporting-Endpoints) for one framework."""
    policy = f"default-src 'self'; report-uri {url}; report-to olf-csp"
    ep = f'olf-csp="{url}"'
    return {
        "React + Vite": f"// vite.config.ts (dev and preview servers); set the same headers on your production host\nexport default defineConfig({{\n  server: {{ headers: {{\n"
                        f"    'Content-Security-Policy-Report-Only': \"{policy}\",\n    'Reporting-Endpoints': '{ep}',\n  }} }},\n}})",
        "Next.js": f"// next.config.js\nmodule.exports = {{\n  async headers() {{\n    return [{{ source: '/(.*)', headers: [\n"
                   f"      {{ key: 'Content-Security-Policy-Report-Only', value: \"{policy}\" }},\n      {{ key: 'Reporting-Endpoints', value: '{ep}' }},\n    ] }}]\n  }},\n}}",
        "Express": f"app.use((req, res, next) => {{\n  res.set('Content-Security-Policy-Report-Only', \"{policy}\")\n  res.set('Reporting-Endpoints', '{ep}')\n  next()\n}})",
        "FastAPI": f"@app.middleware('http')\nasync def csp(request, call_next):\n    response = await call_next(request)\n"
                   f"    response.headers['Content-Security-Policy-Report-Only'] = \"{policy}\"\n    response.headers['Reporting-Endpoints'] = '{ep}'\n    return response",
        "Django": f"# a middleware in your app, added to MIDDLEWARE\ndef csp_report_only(get_response):\n    def middleware(request):\n        response = get_response(request)\n"
                  f"        response['Content-Security-Policy-Report-Only'] = \"{policy}\"\n        response['Reporting-Endpoints'] = '{ep}'\n        return response\n    return middleware",
        "Flask": f"@app.after_request\ndef csp(response):\n    response.headers['Content-Security-Policy-Report-Only'] = \"{policy}\"\n    response.headers['Reporting-Endpoints'] = '{ep}'\n    return response",
        "Rails": f"# config/initializers/csp_report_only.rb\nRails.application.config.action_dispatch.default_headers.merge!(\n"
                 f"  'Content-Security-Policy-Report-Only' => \"{policy}\",\n  'Reporting-Endpoints' => '{ep}'\n)",
        "nginx": f"add_header Content-Security-Policy-Report-Only \"{policy}\" always;\nadd_header Reporting-Endpoints '{ep}' always;",
        "Netlify / Cloudflare": f"# _headers\n/*\n  Content-Security-Policy-Report-Only: {policy}\n  Reporting-Endpoints: {ep}",
        "Vercel": f'// vercel.json\n{{ "headers": [{{ "source": "/(.*)", "headers": [\n  {{ "key": "Content-Security-Policy-Report-Only", "value": "{policy}" }},\n'
                  f'  {{ "key": "Reporting-Endpoints", "value": "{ep.replace(chr(34), chr(92) + chr(34))}" }}\n] }}] }}',
    }[fw]


@router.get("/frontend/replays/{session}", response_class=HTMLResponse)
def replay_page(request: Request, session: str, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    r = replay.get_session(store, scope.project_id, session)
    if r is None:
        raise HTTPException(404, "replay not found")
    return templates.TemplateResponse(request, "replay.html", {"theme": _theme(theme), "r": r, "dur_ms": max((e["t"] for e in replay.timeline(store, scope.project_id, session)), default=0)})


@router.get("/frontend/replays/{session}/events.json")
def replay_events(session: str, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)) -> dict:
    if replay.get_session(store, scope.project_id, session) is None:
        raise HTTPException(404, "replay not found")
    return {"events": replay.timeline(store, scope.project_id, session)}


@router.get("/frontend/replays/{session}/frame/{index}", response_class=HTMLResponse)
def replay_frame(session: str, index: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    html = replay.snapshot(store, scope.project_id, session, index)
    if html is None:
        raise HTTPException(404, "snapshot not found")
    return HTMLResponse(html, headers={"Content-Security-Policy": FRAME_CSP, "Cache-Control": "private, max-age=3600"})


@router.get("/frontend/replays/{session}/full/{index}")
def replay_full(session: str, index: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    tree = replay.full_tree(store, scope.project_id, session, index)
    if tree is None:
        raise HTTPException(404, "snapshot not found")
    return JSONResponse({"tree": tree}, headers={"Cache-Control": "private, max-age=3600"})


@router.get("/frontend/replays/{session}/shell", response_class=HTMLResponse)
def replay_shell(session: str, scope: Scope = Depends(ui_scope)):
    """The empty page the player rebuilds a recording into. Same origin so the player can write into it, but the sandbox has
    no allow-scripts and the policy blocks scripts, so nothing recorded can run."""
    return HTMLResponse("<!doctype html><html><head></head><body></body></html>", headers={"Content-Security-Policy": SHELL_CSP, "Cache-Control": "private, max-age=3600"})


@router.post("/frontend/apps")
async def create_app(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    d = await read_form(request)
    try:
        a = rum.create_app(store, scope.project_id, d.get("name"), d.get("origins", ""))
    except rum.RumError as e:
        raise HTTPException(e.status, str(e)) from None
    return RedirectResponse(f"{scope.base}/frontend{scope.tq}{'&' if scope.tq else '?'}app={a['id']}", 303)


@router.post("/frontend/apps/{app_id}/delete")
async def delete_app(request: Request, app_id: int, store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    need(scope, "admin")
    await read_form(request)
    if not rum.delete_app(store, scope.project_id, app_id):
        raise HTTPException(404, "application not found")
    return RedirectResponse(f"{scope.base}/frontend{scope.tq}", 303)
