"""Read-only Postgres table viewer (pgview): the logic against a stub driver -- no real Postgres
anywhere -- plus the three routes and every security rule: DSN secrecy, read-only connect options,
information_schema validation, Identifier quoting, row/cell caps, hidden system schemas, read scope,
one short-lived connection per request, and the lazy optional psycopg import."""

import sys
import types
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from traceviewer import pgview, pgview_routes, tenancy
from traceviewer.app import create_app
from traceviewer.config import Config
from traceviewer.store import Store

sys.path.insert(0, str(Path(__file__).parent))
from tenancy_helpers import Server

DSN = "postgresql://viewer:sup3r-s3cret@db.internal:5432/appdb"
HOSTILE = 'x"; drop table users;--'


@pytest.fixture(autouse=True)
def fast_scrypt(monkeypatch):
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv(pgview.DSN_ENV, raising=False)


class FakeCursor:
    """Stands in for a psycopg cursor: records every (sql, params) and answers from the connection's script."""

    def __init__(self, conn):
        self.conn = conn
        self._result = []

    def execute(self, sql, params=None):
        self.conn.queries.append((str(sql), params))
        self._result = self.conn.answer(str(sql), params)

    def fetchone(self):
        return self._result[0] if self._result else None

    def fetchall(self):
        return self._result


class FakeConn:
    """Stands in for a psycopg connection: no server, no sockets -- just the recorded queries."""

    def __init__(self):
        self.queries = []
        self.closed = False
        self.answer = lambda sql, params: []

    def cursor(self):
        return FakeCursor(self)

    def execute(self, sql, params=None):
        self.queries.append((str(sql), params))

    def close(self):
        self.closed = True


class BrokenConn(FakeConn):
    def execute(self, sql, params=None):
        raise RuntimeError("SET failed")


@pytest.fixture
def conn(monkeypatch):
    """pgview._connect stubbed to a FakeConn (fake the connect function): every query pgview sends
    is recorded with its exact SQL and params; nothing touches a database."""
    c = FakeConn()
    monkeypatch.setattr(pgview, "_connect", lambda dsn: c)
    return c


@pytest.fixture
def fake_driver(monkeypatch):
    """A fake psycopg module in sys.modules, so pgview's lazy `import psycopg` finds it without the
    real optional driver. sql.SQL/Identifier mimic psycopg v3's quoting; connect() records its kwargs."""
    mod = types.ModuleType("psycopg")
    sqlmod = types.ModuleType("psycopg.sql")

    class Identifier:
        def __init__(self, name):
            self.name = name

        def __str__(self):
            return '"' + self.name.replace('"', '""') + '"'

    class SQL:
        def __init__(self, query):
            self.query = query

        def format(self, *args):
            out = self.query
            for a in args:
                out = out.replace("{}", str(a), 1)
            return out

    sqlmod.Identifier = Identifier
    sqlmod.SQL = SQL
    mod.sql = sqlmod
    calls, made = [], FakeConn()
    mod.calls, mod.conn = calls, made

    def connect(dsn, **kwargs):
        calls.append((dsn, kwargs))
        return made

    mod.connect = connect
    monkeypatch.setitem(sys.modules, "psycopg", mod)
    return mod


@pytest.fixture
def client(tmp_path):
    # The router is not wired into app.py yet (that happens afterwards); the tests wire it the
    # same way app.py wires the other routers -- under both the tenant prefix and bare.
    store = Store(tmp_path / "t.db")
    app = create_app(Config(db_path=str(tmp_path / "t.db")), store=store)
    for prefix in ("/o/{org}/p/{project}", ""):
        app.include_router(pgview_routes.router, prefix=prefix)
    yield TestClient(app)
    store.close()


# -- pgview logic against the stub ---------------------------------------------------------------

def test_dsn_comes_from_the_environment_only(monkeypatch):
    monkeypatch.setenv(pgview.DSN_ENV, DSN)
    assert pgview.dsn() == DSN and pgview.configured()
    monkeypatch.delenv(pgview.DSN_ENV, raising=False)
    assert pgview.dsn() == "" and not pgview.configured()


def test_list_tables_sends_exactly_one_query(conn):
    conn.answer = lambda sql, params: [("public", "users", 120, 40960), ("app", "logs", -1, 2048),
                                       ("pg_catalog", "pg_class", 900, 100)]
    tables = pgview.list_tables()
    assert conn.queries == [(pgview.TABLES_SQL, None)]  # the exact SQL, no params
    assert tables == [{"schema": "public", "table": "users", "rows_estimate": 120, "size_bytes": 40960},
                      {"schema": "app", "table": "logs", "rows_estimate": -1, "size_bytes": 2048}]
    assert conn.closed  # short-lived: the connection is closed after the call


def test_system_schemas_are_hidden(conn):
    # the SQL excludes them, and the Python filter hides them even if a row slips through
    assert "'pg_catalog'" in pgview.TABLES_SQL and "'information_schema'" in pgview.TABLES_SQL and "'pg_toast'" in pgview.TABLES_SQL
    assert "'pg_catalog'" in pgview.EXISTS_SQL
    conn.answer = lambda sql, params: [("pg_catalog", "pg_class", 1, 1), ("information_schema", "tables", 1, 1),
                                       ("pg_toast", "t1", 1, 1), ("public", "users", 1, 1)]
    assert [t["table"] for t in pgview.list_tables()] == ["users"]


def test_table_data_validates_then_quotes(conn, fake_driver):
    cols = [("id", "integer", "NO"), ("name", "text", "YES"), ("blob", "bytea", "YES")]
    rows = [(1, "ada", b"\x00\x01\x02"), (2, "bob", None)]

    def answer(sql, params):
        if sql == pgview.EXISTS_SQL:
            return [(1,)]
        if sql == pgview.COLUMNS_SQL:
            return cols
        return rows

    conn.answer = answer
    d = pgview.table_data("public", "users", 50)
    assert conn.queries[0] == (pgview.EXISTS_SQL, ("public", "users"))  # validated first, via information_schema
    assert conn.queries[1] == (pgview.COLUMNS_SQL, ("public", "users"))
    assert conn.queries[2] == ('SELECT * FROM "public"."users" LIMIT %s', (51,))  # Identifier-quoted, never f-stringed
    assert d["columns"] == [{"name": "id", "type": "integer", "nullable": False},
                            {"name": "name", "type": "text", "nullable": True},
                            {"name": "blob", "type": "bytea", "nullable": True}]
    assert d["rows"] == [["1", "ada", "<3 bytes>"], ["2", "bob", None]]  # bytea -> "<N bytes>", None stays None
    assert d["limit"] == 50 and d["truncated"] is False
    assert conn.closed


def test_truncated_when_there_are_more_rows(conn, fake_driver):
    conn.answer = lambda sql, params: [(1,)] if sql == pgview.EXISTS_SQL else (
        [("id", "integer", "NO")] if sql == pgview.COLUMNS_SQL else [(i,) for i in range(51)])
    d = pgview.table_data("public", "users", 50)
    assert d["truncated"] is True and len(d["rows"]) == 50


def test_limit_is_clamped_to_the_caps(conn, fake_driver):
    conn.answer = lambda sql, params: [(1,)] if sql == pgview.EXISTS_SQL else (
        [("id", "integer", "NO")] if sql == pgview.COLUMNS_SQL else [])
    d = pgview.table_data("public", "users", 10_000)
    assert d["limit"] == pgview.MAX_ROWS == 200
    assert conn.queries[2] == ('SELECT * FROM "public"."users" LIMIT %s', (201,))
    assert pgview.table_data("public", "users", 0)["limit"] == 1


def test_cells_are_capped_and_unknown_types_use_str(conn, fake_driver):
    long = "x" * 600
    conn.answer = lambda sql, params: [(1,)] if sql == pgview.EXISTS_SQL else (
        [("id", "integer", "NO"), ("doc", "text", "YES"), ("emb", "vector", "YES")]
        if sql == pgview.COLUMNS_SQL else [(1, long, "[1.5,2.5]")])
    row = pgview.table_data("public", "users", 50)["rows"][0]
    assert row[0] == "1"
    assert len(row[1]) == pgview.MAX_CELL == 500 and row[1].endswith("\u2026")  # capped at 500 chars
    assert row[2] == "[1.5,2.5]"  # pgvector and other unknown types: str()


def test_hostile_table_name_is_refused_after_the_lookup_only(conn, fake_driver):
    conn.answer = lambda sql, params: []  # information_schema knows nothing about it
    with pytest.raises(pgview.NotFound):
        pgview.table_data("public", HOSTILE, 50)
    assert conn.queries == [(pgview.EXISTS_SQL, ("public", HOSTILE))]  # nothing beyond the lookup
    assert all(HOSTILE not in sql for sql, _ in conn.queries)  # it travels as a param, never as SQL text


def test_driver_errors_become_generic(conn):
    def boom(sql, params):
        raise RuntimeError("connection to postgresql://viewer:sup3r-s3cret@db.internal failed")

    conn.answer = boom
    with pytest.raises(pgview.PgError) as ei:
        pgview.list_tables()
    assert str(ei.value) == "database error" and DSN not in str(ei.value)
    assert conn.closed


def test_table_data_driver_error_is_generic(conn, fake_driver):
    def boom(sql, params):
        if sql == pgview.COLUMNS_SQL:
            raise RuntimeError("column metadata unreadable for postgresql://viewer:sup3r-s3cret@db.internal")
        return [(1,)] if sql == pgview.EXISTS_SQL else []

    conn.answer = boom
    with pytest.raises(pgview.PgError) as ei:
        pgview.table_data("public", "users", 50)
    assert str(ei.value) == "database error" and DSN not in str(ei.value)
    assert conn.closed


def test_connect_requests_read_only_options_and_a_read_only_session(fake_driver):
    pgview._connect(DSN)
    assert fake_driver.calls == [(DSN, {"options": "-c default_transaction_read_only=on -c statement_timeout=5000",
                                        "autocommit": True})]
    assert fake_driver.conn.queries == [("SET default_transaction_read_only = on", None)]


def test_connect_failure_is_generic(fake_driver):
    def bad_connect(dsn, **kwargs):
        raise RuntimeError("could not connect to postgresql://viewer:sup3r-s3cret@db.internal:5432")

    fake_driver.connect = bad_connect
    with pytest.raises(pgview.PgError) as ei:
        pgview._connect(DSN)
    assert str(ei.value) == "database error" and DSN not in str(ei.value)


def test_session_read_only_failure_closes_the_connection(fake_driver):
    made = []

    def connect(dsn, **kwargs):
        c = BrokenConn()
        made.append(c)
        return c

    fake_driver.connect = connect
    with pytest.raises(pgview.PgError):
        pgview._connect(DSN)
    assert made[0].closed  # the half-open connection is closed, not leaked


def test_missing_driver_raises_driver_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg", None)  # `import psycopg` -> ImportError
    monkeypatch.setenv(pgview.DSN_ENV, DSN)
    with pytest.raises(pgview.DriverMissing):
        pgview.list_tables()


# -- the routes ------------------------------------------------------------------------------------

def test_page_without_dsn_explains_the_env_var(client):
    html = client.get("/o/local/p/default/databases").text
    assert "No Postgres database configured" in html and "OPENLOGFIRE_PG_DSN" in html
    assert client.get("/api/databases/tables").status_code == 404
    assert client.get("/api/databases/tables/public/users").status_code == 404


def test_page_without_driver_asks_to_install(client, monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg", None)
    monkeypatch.setenv(pgview.DSN_ENV, DSN)
    html = client.get("/o/local/p/default/databases").text
    assert "install openlogfire[postgres]" in html and DSN not in html
    r = client.get("/api/databases/tables")
    assert r.status_code == 503 and "install openlogfire[postgres]" in r.json()["detail"] and DSN not in r.text


def test_page_lists_tables_and_never_renders_the_dsn(client, conn, fake_driver, monkeypatch):
    monkeypatch.setenv(pgview.DSN_ENV, DSN)
    conn.answer = lambda sql, params: [("public", "users", 120, 40960), ("app", "logs", -1, 2048)]
    html = client.get("/o/local/p/default/databases").text
    assert "<h1>Databases</h1>" in html
    assert 'data-filter="#rows"' in html  # the existing filter helper
    assert 'data-schema="public"' in html and 'data-table="users"' in html and "40960 B" in html
    assert "?" in html  # rows_estimate -1 renders as '?'
    assert 'id="pgrows"' in html and "/static/databases.js" in html  # the JS loads rows below
    assert DSN not in html and "sup3r-s3cret" not in html


def test_driver_error_over_http_is_generic(client, conn, fake_driver, monkeypatch, caplog):
    monkeypatch.setenv(pgview.DSN_ENV, DSN)

    def boom(sql, params):
        raise RuntimeError("FATAL: password authentication failed for user viewer (postgresql://viewer:sup3r-s3cret@db.internal)")

    conn.answer = boom
    caplog.set_level(0)
    r = client.get("/api/databases/tables")
    assert r.status_code == 500 and r.json()["detail"] == "database error"
    assert DSN not in r.text and "sup3r-s3cret" not in r.text
    html = client.get("/o/local/p/default/databases").text
    assert DSN not in html and "sup3r-s3cret" not in html and "could not be read" in html
    assert not [rec for rec in caplog.records if DSN in rec.getMessage() or "sup3r-s3cret" in rec.getMessage()]


def test_hostile_table_name_over_http_is_404(client, conn, fake_driver, monkeypatch):
    monkeypatch.setenv(pgview.DSN_ENV, DSN)
    conn.answer = lambda sql, params: []
    r = client.get("/api/databases/tables/public/" + quote(HOSTILE, safe=""))
    assert r.status_code == 404 and r.json()["detail"] == "table not found"
    assert conn.queries == [(pgview.EXISTS_SQL, ("public", HOSTILE))]  # no query beyond the lookup


def test_system_schema_table_over_http_is_404(client, conn, fake_driver, monkeypatch):
    monkeypatch.setenv(pgview.DSN_ENV, DSN)
    conn.answer = lambda sql, params: []  # the information_schema lookup excludes system schemas
    assert client.get("/api/databases/tables/pg_catalog/pg_class").status_code == 404
    assert conn.queries == [(pgview.EXISTS_SQL, ("pg_catalog", "pg_class"))]


def test_limit_query_param_is_validated(client, conn, fake_driver, monkeypatch):
    monkeypatch.setenv(pgview.DSN_ENV, DSN)
    conn.answer = lambda sql, params: [(1,)] if sql == pgview.EXISTS_SQL else (
        [("id", "integer", "NO")] if sql == pgview.COLUMNS_SQL else [(1,)])
    assert client.get("/api/databases/tables/public/users?limit=201").status_code == 422
    assert client.get("/api/databases/tables/public/users?limit=0").status_code == 422
    assert client.get("/api/databases/tables/public/users?limit=200").json()["limit"] == 200
    assert client.get("/api/databases/tables/public/users").json()["limit"] == 50  # default


def test_only_admins_browse_the_server_wide_database(tmp_path, conn, fake_driver, monkeypatch):
    s = Server(tmp_path)
    s.user("own@a.test", "acme")  # owner: creates the org
    s.user("vic@a.test", "acme", role="viewer")
    pid = s.project("acme", "alpha")
    _, rtok = s.acc.create_token(pid, "read")
    monkeypatch.setenv(pgview.DSN_ENV, DSN)

    def answer(sql, params):
        if sql == pgview.EXISTS_SQL:
            return [(1,)]
        if sql == pgview.COLUMNS_SQL:
            return [("id", "integer", "NO")]
        return [("public", "users", 1, 1)]  # TABLES_SQL rows

    conn.answer = answer

    # the DSN is server-wide, so a read token (which belongs to one project) must not reach it
    assert s.client().get(f"/api/databases/tables?token={rtok}").status_code == 403
    assert s.client().get(f"/api/databases/tables/public/users?token={rtok}").status_code == 403

    # a viewer-role session is refused, the owner browses the page and the API
    c = s.login("vic@a.test")
    assert c.get("/o/acme/p/alpha/databases").status_code == 403
    assert c.get("/o/acme/p/alpha/api/databases/tables").status_code == 403
    o = s.login("own@a.test")
    assert o.get("/o/acme/p/alpha/databases").status_code == 200
    assert o.get("/o/acme/p/alpha/api/databases/tables").status_code == 200


def test_databases_routes_are_admin_only_when_wired_into_the_app(tmp_path, monkeypatch):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).parent))
    from tenancy_helpers import Server
    from traceviewer import tenancy
    monkeypatch.setattr(tenancy, "SCRYPT_N", 2**10)
    monkeypatch.delenv("OPENLOGFIRE_PG_DSN", raising=False)
    s = Server(tmp_path)
    s.user("a@a.test", "acme"); s.user("v@a.test", "acme", role="viewer"); s.user("m@a.test", "acme", role="member"); s.project("acme", "alpha")
    a, v, m = s.login("a@a.test"), s.login("v@a.test"), s.login("m@a.test")
    base = "/o/acme/p/alpha"
    for path in ("/databases", "/api/databases/tables", "/api/databases/tables/public/users"):
        assert v.get(base + path).status_code == 403 and m.get(base + path).status_code == 403, path
    assert a.get(base + "/databases").status_code == 200 and "OPENLOGFIRE_PG_DSN" in a.get(base + "/databases").text
    assert a.get(base + "/api/databases/tables").status_code == 404  # admin, but no DSN configured
    s.app.state.ingest.stop()
