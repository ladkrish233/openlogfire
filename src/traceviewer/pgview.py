"""Read-only Postgres table viewer: lists the tables of the database named by OPENLOGFIRE_PG_DSN
and peeks at their rows. No FastAPI here -- pgview_routes.py wires this up.

Safety, in layers:
- The DSN is read ONLY from the OPENLOGFIRE_PG_DSN environment variable. It is never logged,
  returned or rendered, and driver errors are replaced by a generic message (they can name the host).
- Every connection is short-lived (one per request) and read-only: the server is asked for
  ``default_transaction_read_only=on`` and ``statement_timeout=5000`` via connection options, and
  the session is set read-only as well. No endpoint accepts SQL from the user.
- Schema and table names coming from the URL are first validated against information_schema
  (404 when absent), then quoted with ``psycopg.sql.Identifier`` -- never interpolated into SQL.
- Rows are capped (<= 200) and cells at 500 characters; bytea renders as ``<N bytes>`` and
  unknown types (pgvector, dates, ...) render via ``str()``.
- System schemas (pg_catalog, information_schema, pg_toast) are hidden.
- psycopg (v3) is an OPTIONAL dependency, imported lazily; when missing, DriverMissing is raised
  and the UI asks for ``openlogfire[postgres]``.
"""

from __future__ import annotations

import os

DSN_ENV = "OPENLOGFIRE_PG_DSN"
INSTALL_HINT = "install openlogfire[postgres]"
MAX_ROWS = 200
DEFAULT_LIMIT = 50
MAX_CELL = 500
CONNECT_OPTIONS = "-c default_transaction_read_only=on -c statement_timeout=5000"
HIDDEN_SCHEMAS = frozenset({"pg_catalog", "information_schema", "pg_toast"})

TABLES_SQL = """SELECT t.table_schema, t.table_name, c.reltuples::bigint, pg_total_relation_size(c.oid)
FROM information_schema.tables t
  JOIN pg_namespace n ON n.nspname = t.table_schema
  JOIN pg_class c ON c.relname = t.table_name AND c.relnamespace = n.oid
WHERE t.table_type = 'BASE TABLE' AND t.table_schema NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
ORDER BY t.table_schema, t.table_name"""

EXISTS_SQL = ("SELECT 1 FROM information_schema.tables WHERE table_schema = %s AND table_name = %s "
              "AND table_type = 'BASE TABLE' AND table_schema NOT IN ('pg_catalog', 'information_schema', 'pg_toast')")

COLUMNS_SQL = ("SELECT column_name, data_type, is_nullable FROM information_schema.columns "
               "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position")


class DriverMissing(Exception):
    """psycopg (v3) is not installed -- it is an optional dependency."""


class NotFound(Exception):
    """The schema/table does not exist, or lives in a hidden system schema."""


class PgError(Exception):
    """Any database failure. The message is generic: driver text and the DSN never leak."""


def dsn() -> str:
    """The connection string, from the environment only. Never log, return or render this."""
    return os.environ.get(DSN_ENV, "")


def configured() -> bool:
    """True when a DSN is set (the driver may still be missing)."""
    return bool(dsn().strip())


def _connect(dsn: str):
    """One short-lived, read-only connection. psycopg is optional: imported here, lazily."""
    try:
        import psycopg
    except ImportError:
        raise DriverMissing(INSTALL_HINT) from None
    try:
        conn = psycopg.connect(dsn, options=CONNECT_OPTIONS, autocommit=True)
    except Exception:
        raise PgError("database error") from None  # driver errors can name the host: never surface them
    try:
        conn.execute("SET default_transaction_read_only = on")  # read-only session too, belt and braces
    except Exception:
        conn.close()
        raise PgError("database error") from None
    return conn


def _rows_sql(schema: str, table: str):
    """``SELECT *`` with both identifiers quoted by psycopg -- never interpolated into SQL text."""
    from psycopg import sql  # optional dependency: lazy, like in _connect
    return sql.SQL("SELECT * FROM {}.{} LIMIT %s").format(sql.Identifier(schema), sql.Identifier(table))


def _cell(value, type_name: str):
    """JSON-safe display form of one cell: at most MAX_CELL characters; bytea as ``<N bytes>``;
    everything else (pgvector, dates, numbers, booleans, ...) via ``str()``."""
    if value is None:
        return None
    if type_name == "bytea" or isinstance(value, (bytes, bytearray, memoryview)):
        return f"<{len(value)} bytes>"
    text = str(value)
    return text if len(text) <= MAX_CELL else text[:MAX_CELL - 1] + "\u2026"


def _row(cells, columns: list[dict]) -> list:
    return [_cell(v, columns[i]["type"]) for i, v in enumerate(cells) if i < len(columns)]


def list_tables() -> list[dict]:
    """One dict per user table -- ``{schema, table, rows_estimate, size_bytes}``. System schemas hidden."""
    conn = _connect(dsn())
    try:
        cur = conn.cursor()
        cur.execute(TABLES_SQL)
        return [{"schema": s, "table": t, "rows_estimate": r, "size_bytes": b}
                for s, t, r, b in cur.fetchall() if s not in HIDDEN_SCHEMAS]
    except Exception:
        raise PgError("database error") from None
    finally:
        conn.close()  # short-lived: one connection per request, always closed


def table_data(schema: str, table: str, limit: int = DEFAULT_LIMIT) -> dict:
    """``{columns, rows, limit, truncated}`` for one table. Raises NotFound unless the table is
    listed in information_schema (and is not a system schema); the rows query then quotes the
    validated identifiers with psycopg.sql.Identifier."""
    limit = max(1, min(int(limit), MAX_ROWS))
    conn = _connect(dsn())
    try:
        cur = conn.cursor()
        cur.execute(EXISTS_SQL, (schema, table))  # validate first: unknown or system -> NotFound
        if cur.fetchone() is None:
            raise NotFound()
        cur.execute(COLUMNS_SQL, (schema, table))
        columns = [{"name": n, "type": t, "nullable": yes == "YES"} for n, t, yes in cur.fetchall()]
        cur.execute(_rows_sql(schema, table), (limit + 1,))  # one extra row reveals truncation
        raw = cur.fetchall()
        return {"columns": columns, "rows": [_row(cells, columns) for cells in raw[:limit]],
                "limit": limit, "truncated": len(raw) > limit}
    except NotFound:
        raise
    except Exception:
        raise PgError("database error") from None
    finally:
        conn.close()
