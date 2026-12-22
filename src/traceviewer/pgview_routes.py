"""Databases: the read-only Postgres table viewer -- the page (``/databases``) and its JSON API.
Read scope only (same as ``/api/query``); no endpoint accepts SQL from the user: schema and table
come from the URL, are validated against information_schema and quoted server-side (see pgview).
The DSN (OPENLOGFIRE_PG_DSN) is never rendered, returned or logged -- errors are generic."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from . import pgview
from .api import get_store
from .auth import Scope, resolve_scope, ui_scope
from .store import Store
from .ui import _theme, templates

router = APIRouter()

_NO_DB = "no database configured"
_DB_ERROR = "database error"
_DRIVER = f"postgres driver not installed: {pgview.INSTALL_HINT}"


@router.get("/databases", response_class=HTMLResponse)
def databases_page(request: Request, theme: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)):
    tables, driver_missing, error = [], False, ""
    if pgview.configured():
        try:
            tables = pgview.list_tables()
        except pgview.DriverMissing:
            driver_missing = True
        except pgview.PgError:
            error = "The database could not be reached, or the query timed out. Check OPENLOGFIRE_PG_DSN and the server."
    return templates.TemplateResponse(request, "databases.html", {
        "theme": _theme(theme), "dsn_configured": pgview.configured(), "driver_missing": driver_missing,
        "tables": tables, "error": error})


@router.get("/api/databases/tables")
def api_tables(scope: Scope = Depends(resolve_scope)) -> list[dict]:
    """``[{schema, table, rows_estimate, size_bytes}]`` for every user table of the configured database."""
    if not pgview.configured():
        raise HTTPException(404, _NO_DB)
    try:
        return pgview.list_tables()
    except pgview.DriverMissing:
        raise HTTPException(503, _DRIVER) from None
    except pgview.PgError:
        raise HTTPException(500, _DB_ERROR) from None


@router.get("/api/databases/tables/{schema}/{table}")
def api_table_rows(schema: str, table: str, limit: int = Query(pgview.DEFAULT_LIMIT, ge=1, le=pgview.MAX_ROWS),
                   scope: Scope = Depends(resolve_scope)) -> dict:
    """``{columns, rows, limit, truncated}``; at most 200 rows, cells at most 500 characters."""
    if not pgview.configured():
        raise HTTPException(404, _NO_DB)
    try:
        return pgview.table_data(schema, table, limit)
    except pgview.NotFound:
        raise HTTPException(404, "table not found") from None
    except pgview.DriverMissing:
        raise HTTPException(503, _DRIVER) from None
    except pgview.PgError:
        raise HTTPException(500, _DB_ERROR) from None
