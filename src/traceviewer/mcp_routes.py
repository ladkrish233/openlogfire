"""MCP: the server endpoint (POST /mcp, Bearer read token) and the setup page with client instructions, a skill file and
the sessions that connected."""

from __future__ import annotations

import json
import secrets

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response

from . import mcp_server
from .api import get_store
from . import security_ext
from .auth import Scope, get_auth, request_token, resolve_scope, ui_scope
from .store import Store
from .tenancy import role_at_least
from .ui import _theme, templates

router = APIRouter()
CLIENTS = ("Claude Code", "Claude Desktop", "Codex", "Cursor", "VS Code", "Windsurf", "Gemini CLI", "Zed", "Cline", "Goose", "Other")


def mcp_scope(request: Request) -> Scope:
    """A read token (or an OAuth token, which is one). Without one, a 401 that points MCP clients at the OAuth metadata so
    they can sign the user in through the browser. The organization can switch MCP off (Security & access > MCP access)."""
    a = get_auth(request)
    if not a.local and not request_token(request):
        meta = str(request.base_url).rstrip("/") + "/.well-known/oauth-protected-resource"
        raise HTTPException(401, "sign in or send a read token", headers={"WWW-Authenticate": f'Bearer resource_metadata="{meta}"'})
    scope = resolve_scope(request)
    if not security_ext.settings(a.accounts, scope.org_id)["mcp_enabled"]:
        raise HTTPException(403, "MCP access is turned off for this organization")
    return scope


@router.post("/mcp")
async def mcp_endpoint(request: Request, store: Store = Depends(get_store), scope: Scope = Depends(mcp_scope)):
    body = await request.body()
    if len(body) > 1_000_000:
        raise HTTPException(413, "request too large")
    try:
        msg = json.loads(body or b"null")
    except ValueError:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}, status_code=400)
    session = request.headers.get("mcp-session-id", "")[:64]
    is_init = isinstance(msg, dict) and msg.get("method") == "initialize"
    if is_init or not session:
        session = session if session and not is_init else secrets.token_hex(16)
    ui_base = str(request.base_url).rstrip("/") + scope.base

    def on_session(kind: str, info: dict) -> None:
        mcp_server.record_session(store, scope.project_id, session, kind, info)

    out = await run_in_threadpool(mcp_server.handle, store, scope.project_id, msg, ui_base, on_session)
    headers = {"Mcp-Session-Id": session}
    if out is None:
        return Response(status_code=202, headers=headers)
    return JSONResponse(out, headers=headers)


@router.get("/mcp")
def mcp_get():
    """No server-initiated stream: this server answers each POST directly."""
    return PlainTextResponse("POST JSON-RPC messages to this URL", status_code=405, headers={"Allow": "POST"})


@router.get("/mcp/setup", response_class=HTMLResponse)
def mcp_setup(request: Request, tab: str = "setup", client: str = "Claude Code", mode: str = "browser", theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    tab = tab if tab in ("setup", "skills", "sessions") else "setup"
    client = client if client in CLIENTS else CLIENTS[0]
    url = str(request.base_url).rstrip("/") + "/mcp"
    local = get_auth(request).local
    mode = "none" if local else (mode if mode in ("browser", "key") else "browser")
    return templates.TemplateResponse(request, "mcp.html", {
        "theme": _theme(theme), "tab": tab, "client": client, "clients": CLIENTS, "url": url, "snippet": _snippet(client, url, mode == "key"), "mode": mode, "local": local,
        "tools": mcp_server.TOOLS, "sessions": mcp_server.sessions(store, scope.project_id) if tab == "sessions" else [],
        "can_admin": role_at_least(scope.role, "admin"), "skill": _skill(url)})


@router.get("/mcp/SKILL.md")
def mcp_skill(request: Request, scope: Scope = Depends(ui_scope)):
    return PlainTextResponse(_skill(str(request.base_url).rstrip("/") + "/mcp"), media_type="text/markdown",
                             headers={"Content-Disposition": 'attachment; filename="SKILL.md"'})


def _snippet(client: str, url: str, with_token: bool = True) -> str:
    """The setup for one client. Without a token the client signs the user in through the browser (OAuth), or, in local mode,
    needs nothing."""
    if not with_token:
        return _plain_snippet(client, url)
    hdr = '"Authorization": "Bearer <read token>"'
    server = f'{{\n  "mcpServers": {{\n    "openlogfire": {{\n      "type": "http",\n      "url": "{url}",\n      "headers": {{ {hdr} }}\n    }}\n  }}\n}}'
    return {
        "Claude Code": f'claude mcp add --transport http openlogfire {url} --header "Authorization: Bearer <read token>"',
        "Claude Desktop": "// Settings > Developer > Edit Config (claude_desktop_config.json); needs Node for mcp-remote\n"
                          f'{{\n  "mcpServers": {{\n    "openlogfire": {{\n      "command": "npx",\n      "args": ["mcp-remote", "{url}", "--header", "Authorization: Bearer ${{OLF_TOKEN}}"],\n'
                          '      "env": { "OLF_TOKEN": "<read token>" }\n    }\n  }\n}',
        "Codex": f'# ~/.codex/config.toml\n[mcp_servers.openlogfire]\nurl = "{url}"\nbearer_token_env_var = "OLF_TOKEN"   # export OLF_TOKEN=<read token>',
        "Cursor": f"// .cursor/mcp.json\n{server}",
        "VS Code": f'// .vscode/mcp.json\n{{\n  "servers": {{\n    "openlogfire": {{\n      "type": "http",\n      "url": "{url}",\n      "headers": {{ {hdr} }}\n    }}\n  }}\n}}',
        "Windsurf": f'// ~/.codeium/windsurf/mcp_config.json\n{{\n  "mcpServers": {{\n    "openlogfire": {{\n      "serverUrl": "{url}",\n      "headers": {{ {hdr} }}\n    }}\n  }}\n}}',
        "Gemini CLI": f'// ~/.gemini/settings.json\n{{\n  "mcpServers": {{\n    "openlogfire": {{\n      "httpUrl": "{url}",\n      "headers": {{ {hdr} }}\n    }}\n  }}\n}}',
        "Zed": f'// settings.json\n{{\n  "context_servers": {{\n    "openlogfire": {{\n      "url": "{url}",\n      "headers": {{ {hdr} }}\n    }}\n  }}\n}}',
        "Cline": f"// cline_mcp_settings.json\n{server}",
        "Goose": f"goose configure  # Add Extension > Remote Extension (Streamable HTTP)\n# URL: {url}\n# Header: Authorization: Bearer <read token>",
        "Other": f"Transport: Streamable HTTP (JSON responses)\nURL: {url}\nHeader: Authorization: Bearer <read token>",
    }[client]


def _plain_snippet(client: str, url: str) -> str:
    server = f'{{\n  "mcpServers": {{\n    "openlogfire": {{ "type": "http", "url": "{url}" }}\n  }}\n}}'
    return {
        "Claude Code": f"claude mcp add --transport http openlogfire {url}",
        "Claude Desktop": f'// Settings > Connectors > Add custom connector\nName: openlogfire\nURL: {url}',
        "Codex": f'# ~/.codex/config.toml\n[mcp_servers.openlogfire]\nurl = "{url}"',
        "Cursor": f"// .cursor/mcp.json\n{server}",
        "VS Code": f'// .vscode/mcp.json\n{{\n  "servers": {{\n    "openlogfire": {{ "type": "http", "url": "{url}" }}\n  }}\n}}',
        "Windsurf": f'// ~/.codeium/windsurf/mcp_config.json\n{{\n  "mcpServers": {{\n    "openlogfire": {{ "serverUrl": "{url}" }}\n  }}\n}}',
        "Gemini CLI": f'// ~/.gemini/settings.json\n{{\n  "mcpServers": {{\n    "openlogfire": {{ "httpUrl": "{url}" }}\n  }}\n}}',
        "Zed": f'// settings.json\n{{\n  "context_servers": {{\n    "openlogfire": {{ "url": "{url}" }}\n  }}\n}}',
        "Cline": f"// cline_mcp_settings.json\n{server}",
        "Goose": f"goose configure  # Add Extension > Remote Extension (Streamable HTTP)\n# URL: {url}",
        "Other": f"Transport: Streamable HTTP (JSON responses)\nURL: {url}",
    }[client]


def _skill(url: str) -> str:
    tools = "\n".join(f"- `{t['name']}`: {t['description']}" for t in mcp_server.TOOLS)
    return f"""---
name: openlogfire
description: Debug with production telemetry from openlogfire. Use when the user asks why something failed, is slow, or costs too much, or mentions traces, spans, logs, exceptions or agent runs.
---

# openlogfire telemetry

The `openlogfire` MCP server ({url}) reads one project's traces, logs and metrics. It is read-only.

## Tools
{tools}

## How to work
1. Call `schema` once to learn the columns.
2. For an error: `find_exceptions`, then `get_trace` on its trace id, then read the code the stack points at.
3. For slowness or cost: `query` with GROUP BY over `records` (duration_ms, cost, tokens_in/out), newest window first.
4. Give the user a `trace_link` for anything you cite.
5. Keep queries small: add LIMIT, and pick the shortest window that answers the question.
"""
