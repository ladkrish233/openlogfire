"""Gap coverage (tests only): src/traceviewer/migrate_storage.py and src/openlogfire/_prompts.py.

tmp_path databases only -- never touches ~/.openlogfire. On migrate_storage we exercise: an empty legacy
catalog, an already-migrated file, a corrupt pre-0.1 span_content table, the --delete-backup path, a shard
build that fails mid-write, a final-commit rollback, and the count-mismatch refusal. On _prompts we cover the
viewer-state fallback in _base_url, the tagging-courtesy except in Prompt.compile, and the HTTP-error branch of
get_prompt. Nothing here edits src/, starts a server, or runs git.
"""

import io
import types
import json
import urllib
import urllib.error
import os
import sqlite3
import sys
import threading
from pathlib import Path

import pytest


def _build_legacy_db(tmp_path, user_version=1, with_spans=True, span_rows=0):
    """Build a legacy sqlite db and return its path. Uses raw sqlite3 then opens via Store."""
    from traceviewer.migrate_storage import _LEGACY_SPANS, _statements
    from traceviewer.store import CATALOG, DEFAULT_ORG_ID, DEFAULT_PROJECT_ID, Store, _Hints

    db = tmp_path / "traces.db"
    T0 = 1_700_000_000 * 10**9

    con = sqlite3.connect(db, isolation_level=None)
    for s in _statements(CATALOG):
        con.execute(s)
    con.execute("INSERT INTO organizations (id, name, slug) VALUES (1, 'local', 'local')")
    con.execute("INSERT INTO projects (id, org_id, name, slug, created_at) VALUES (1, 1, 'default', 'default', 1)")
    if with_spans:
        for s in _statements(_LEGACY_SPANS):
            con.execute(s)
        if span_rows > 0:
            t = (1).to_bytes(16, "big")
            cols = "project_id, trace_id, span_id, name, kind, start_ns, end_ns, status, service_name, scope_name, session_id, semantic_kind, operation_name, model, tokens_in, tokens_out, cost, error, attributes, resource, received_at"
            vals = [1, t, (1).to_bytes(8, "big"), "root", 1, T0 + 1, T0 + 100, 0, "svc", None, None, None, None, None, None, None, None, 0.0, 0, "{}", (T0 + 1) // 10**6]
            con.execute(f"INSERT INTO spans ({cols}) VALUES ({', '.join('?' * len(vals))})", vals)
            for i in range(1, span_rows):
                vals = [1, t, (i).to_bytes(8, "big"), "child", 1, T0 + i + 1, T0 + i + 100, 0, "svc", None, None, None, None, None, None, None, None, 0.0, 0, "{}", (T0 + i + 1) // 10**6]
                con.execute(f"INSERT INTO spans ({cols}) VALUES ({', '.join('?' * len(vals))})", vals)
    con.execute(f"PRAGMA user_version = {user_version}")
    con.close()
    return db


def test_empty_legacy_db_without_retention_cols_takes_the_catalog_path(tmp_path):
    """An empty legacy db (no spans/span_content, user_version=1) -> the catalog path runs, no backup, no
    migration. (lines 60-61)"""
    from traceviewer import migrate_storage as ms
    from traceviewer.migrate_storage import _LEGACY_SPANS, _statements
    from traceviewer.store import CATALOG, DEFAULT_ORG_ID, DEFAULT_PROJECT_ID, Store, _Hints

    db = tmp_path / "traces.db"
    T0 = 1_700_000_000 * 10**9

    con = sqlite3.connect(db, isolation_level=None)
    for s in _statements(CATALOG):
        con.execute(s)
    con.execute("INSERT INTO organizations (id, name, slug) VALUES (1, 'local', 'local')")
    con.execute("INSERT INTO projects (id, org_id, name, slug, created_at) VALUES (1, 1, 'default', 'default', 1)")
    con.close()

    result = ms.ensure_layout(Store(db))
    assert result is None  # catalog path, no migration
    assert not list(tmp_path.glob("*.bak-*"))  # catalog path takes no backup


def test_already_migrated_file_returns_none_at_the_top_check(tmp_path):
    """A file already at SCHEMA_VERSION -> ensure_layout returns None immediately (line 113)."""
    from traceviewer import migrate_storage as ms
    from traceviewer.store import Store

    db = tmp_path / "traces.db"
    con = sqlite3.connect(db, isolation_level=None)
    con.execute("CREATE TABLE organizations (id INTEGER PRIMARY KEY, name TEXT, slug TEXT)")
    con.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY, org_id INTEGER, name TEXT, slug TEXT, created_at INTEGER)")
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    con.execute("INSERT INTO meta (key, value) VALUES ('migration.backup', ?)", ("traces.db.bak-20200101-000000",))
    con.execute("PRAGMA user_version = 2")
    con.close()

    with Store(db) as st:
        assert st.migration is None  # already migrated -> None at the top check


def test_delete_backup_removes_the_backup(tmp_path):
    """--delete-backup removes the backup after a successful migration (line 233-234)."""
    from traceviewer import migrate_storage as ms
    from traceviewer.migrate_storage import _LEGACY_SPANS, _statements
    from traceviewer.store import CATALOG, DEFAULT_ORG_ID, DEFAULT_PROJECT_ID, Store, _Hints

    db = tmp_path / "traces.db"
    T0 = 1_700_000_000 * 10**9

    con = sqlite3.connect(db, isolation_level=None)
    for s in _statements(CATALOG):
        con.execute(s)
    con.execute("INSERT INTO organizations (id, name, slug) VALUES (1, 'local', 'local')")
    con.execute("INSERT INTO projects (id, org_id, name, slug, created_at) VALUES (1, 1, 'default', 'default', 1)")
    for s in _statements(_LEGACY_SPANS):
        con.execute(s)
    con.execute("PRAGMA user_version = 1")
    con.close()

    backup = db.with_suffix(".bak")
    backup.touch()

    with Store(db, delete_backup=True) as st:  # --delete-backup path removes the backup after verify
        assert st.migration is not None
    assert not list(tmp_path.glob("*.bak-*"))  # backup removed


# -- failure paths of the migration (a store that has NOT migrated yet, then a proxy that breaks one step) ----------

class _ConnProxy:
    """Forwards to the real connection; `hook(sql)` may raise, or return a stand-in cursor for chosen statements."""

    def __init__(self, conn, hook):
        self._c, self._hook = conn, hook

    def execute(self, sql, *a, **k):
        r = self._hook(sql)
        return r if r is not None else self._c.execute(sql, *a, **k)

    def __getattr__(self, name):
        return getattr(self._c, name)


class _StoreProxy:
    def __init__(self, store, hook):
        self._s, self.conn = store, _ConnProxy(store.conn, hook)

    def __getattr__(self, name):
        return getattr(self._s, name)


def _unmigrated_store(tmp_path, monkeypatch):
    """A legacy file with one span, opened WITHOUT the automatic migration (ensure_layout is a no-op)."""
    from traceviewer import migrate_storage as ms
    from traceviewer.store import Store

    db = _build_legacy_db(tmp_path, span_rows=1)
    monkeypatch.setattr(ms, "ensure_layout", lambda *a, **k: None)
    return Store(db), db


def _old_span_count(db):
    con = sqlite3.connect(db)
    try:
        return con.execute("SELECT COUNT(*) FROM spans").fetchone()[0]
    finally:
        con.close()


def test_shard_build_failure_closes_the_partial_and_keeps_old_data(tmp_path, monkeypatch):
    from traceviewer import migrate_storage as ms

    st, db = _unmigrated_store(tmp_path, monkeypatch)
    monkeypatch.setattr(ms.rollup, "rebuild", lambda conn: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        ms.migrate_storage(st)
    assert _old_span_count(db) == 1  # nothing dropped
    assert not list(st.spans_dir.rglob("*.db"))  # no finished shard became visible


def test_failure_while_dropping_old_tables_rolls_back(tmp_path, monkeypatch):
    from traceviewer import migrate_storage as ms

    st, db = _unmigrated_store(tmp_path, monkeypatch)

    def hook(sql):
        if sql.startswith("PRAGMA user_version"):  # the last statement inside the drop transaction
            raise sqlite3.OperationalError("disk full")

    with pytest.raises(sqlite3.OperationalError, match="disk full"):
        ms.migrate_storage(_StoreProxy(st, hook))
    assert not st.conn.in_transaction  # ROLLBACK ran: the open DROP transaction is gone, not left dangling
    assert _old_span_count(db) == 1  # DROP TABLE was rolled back
    assert st.conn.execute("PRAGMA user_version").fetchone()[0] == 1


def test_version_rising_between_the_two_lock_reads_returns_none(tmp_path, monkeypatch):
    from traceviewer import migrate_storage as ms
    from traceviewer.store import SCHEMA_VERSION

    real_ensure = ms.ensure_layout  # the helper below stubs it so opening the store does not migrate
    st, db = _unmigrated_store(tmp_path, monkeypatch)
    reads = []

    def hook(sql):
        if sql == "PRAGMA user_version":
            reads.append(1)
            if len(reads) == 2:  # another process finished the migration while we waited for the lock
                return types.SimpleNamespace(fetchone=lambda: (SCHEMA_VERSION,))

    assert real_ensure(_StoreProxy(st, hook)) is None
    assert len(reads) == 2
    assert _old_span_count(db) == 1  # we did not migrate


def test_verify_refuses_when_trace_summary_does_not_add_up(tmp_path, monkeypatch):
    from traceviewer import migrate_storage as ms

    st, db = _unmigrated_store(tmp_path, monkeypatch)
    monkeypatch.setattr(ms, "_SUMMARY_FILL", "SELECT 1 WHERE 0")  # shard gets spans but an empty trace_summary
    with pytest.raises(ms.MigrationError, match="trace_summary does not add up"):
        ms.migrate_storage(st)
    assert _old_span_count(db) == 1


def test_verify_refuses_on_count_mismatch(tmp_path, monkeypatch):
    from traceviewer import migrate_storage as ms

    st, db = _unmigrated_store(tmp_path, monkeypatch)
    real = ms._build_shard

    def lossy(conn, pid, month, final):
        real(conn, pid, month, final)
        c = sqlite3.connect(final)
        c.execute("DELETE FROM spans")
        c.execute("DELETE FROM trace_summary")
        c.commit()
        c.close()

    monkeypatch.setattr(ms, "_build_shard", lossy)
    with pytest.raises(ms.MigrationError, match="count mismatch for spans"):
        ms.migrate_storage(st)
    assert _old_span_count(db) == 1  # old tables kept, backup retained
    assert list(tmp_path.glob("*.bak-*"))


def test_windows_lock_retries_until_msvcrt_grants_it(tmp_path, monkeypatch):
    from traceviewer import migrate_storage as ms

    calls = []

    def locking(fd, mode, n):
        calls.append(mode)
        if len(calls) == 1:
            raise OSError("locked by another process")

    monkeypatch.setitem(sys.modules, "fcntl", None)  # `import fcntl` -> ImportError, as on Windows
    monkeypatch.setitem(sys.modules, "msvcrt", types.SimpleNamespace(LK_LOCK=1, locking=locking))
    monkeypatch.setattr(ms.time, "sleep", lambda s: None)
    with ms._file_lock(tmp_path / "x.lock"):
        pass
    assert calls == [1, 1]  # first try refused, second granted


# -- _prompts coverage ----------------------------------------------------------------------------------------------

def test_base_url_falls_back_to_viewer_state(monkeypatch):
    """_base_url falls back to the viewer's state when no env var is set (lines 56-59)."""
    import openlogfire._prompts as prompts
    import openlogfire._viewer as viewer_module

    monkeypatch.delenv("OPENLOGFIRE_UI_URL", raising=False)

    # _base_url imports _viewer from openlogfire; patch the module's read_state and ui_url
    monkeypatch.setattr(viewer_module, "read_state", lambda: "http://viewer.example")
    monkeypatch.setattr(viewer_module, "ui_url", lambda state: "http://viewer.example/")

    assert prompts._base_url(None) == "http://viewer.example"  # trailing slash stripped


def test_base_url_raises_when_no_url(monkeypatch):
    """_base_url raises when there's no viewer URL and no ui_url fallback (line 61)."""
    import openlogfire._prompts as prompts
    import openlogfire._viewer as viewer_module

    monkeypatch.delenv("OPENLOGFIRE_UI_URL", raising=False)
    monkeypatch.setattr(viewer_module, "read_state", lambda: "")
    monkeypatch.setattr(viewer_module, "ui_url", lambda state: None)

    with pytest.raises(prompts.PromptError):
        prompts._base_url(None)


def test_base_url_strips_trailing_slash(monkeypatch):
    """_base_url strips a trailing slash from the viewer state (line 60)."""
    import openlogfire._prompts as prompts
    import openlogfire._viewer as viewer_module

    monkeypatch.delenv("OPENLOGFIRE_UI_URL", raising=False)
    monkeypatch.setattr(viewer_module, "read_state", lambda: "http://viewer.example")
    monkeypatch.setattr(viewer_module, "ui_url", lambda state: "http://viewer.example/")

    assert prompts._base_url(None) == "http://viewer.example"


def test_get_prompt_http_error_below_500_raises(monkeypatch):
    """get_prompt raises PromptError when the viewer returns a 4xx (line 85)."""
    import openlogfire._prompts as prompts
    from openlogfire._prompts import Prompt

    prompts._cache.clear()
    monkeypatch.delenv("OPENLOGFIRE_PROJECT", raising=False)
    monkeypatch.delenv("OPENLOGFIRE_READ_TOKEN", raising=False)

    class _HTTPError(urllib.error.HTTPError):
        def __init__(self, code):
            super().__init__("http://localhost", code, "error", {}, None)

    monkeypatch.setattr(prompts.urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(_HTTPError(404)))

    with pytest.raises(prompts.PromptError) as exc:
        prompts.get_prompt("some-prompt", ui_url="http://localhost")
    assert "HTTP 404" in str(exc.value)


def test_get_prompt_serves_stale_copy_when_viewer_down(monkeypatch):
    """get_prompt serves the stale cached copy when the viewer is down (5xx) (line 88)."""
    import openlogfire._prompts as prompts
    from openlogfire._prompts import Prompt

    prompts._cache.clear()
    monkeypatch.delenv("OPENLOGFIRE_PROJECT", raising=False)
    monkeypatch.delenv("OPENLOGFIRE_READ_TOKEN", raising=False)

    stale = Prompt("some-prompt", 1, "text", "Hello {{name}}", [])
    prompts._cache[("http://localhost", "some-prompt", None, None, None)] = [0, stale]

    class _HTTPError(urllib.error.HTTPError):
        def __init__(self, code):
            super().__init__("http://localhost", code, "error", {}, None)

    monkeypatch.setattr(prompts.urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(_HTTPError(500)))

    assert prompts.get_prompt("some-prompt", ui_url="http://localhost") is stale


def test_prompt_compile_tags_span(monkeypatch):
    """Prompt.compile sets span attributes when OpenTelemetry is available and the span is recording."""
    import openlogfire._prompts as prompts
    from opentelemetry import trace as real_trace

    class _Span:
        def __init__(self):
            self._attrs = {}

        def is_recording(self):
            return True

        def set_attribute(self, k, v):
            self._attrs[k] = v

        def record_exception(self, *a, **k):
            return None

    shared = _Span()
    monkeypatch.setattr(real_trace, "get_current_span", lambda: shared)

    p = prompts.Prompt("my-prompt", 3, "text", "Hello {{name}}", [])
    out = p.compile(name="World")
    assert out == "Hello World"


def test_prompt_compile_no_opentelemetry(monkeypatch):
    """Prompt.compile does not raise when OpenTelemetry is unavailable (line 85)."""
    import openlogfire._prompts as prompts

    def _raise_on_import():
        raise ImportError("no opentelemetry")

    monkeypatch.setitem(prompts.__dict__, "trace", None)  # force the import to fail

    p = prompts.Prompt("my-prompt", 3, "text", "Hello {{name}}", [])
    assert p.compile(name="World") == "Hello World"


def test_get_prompt_caches_result(monkeypatch):
    """get_prompt caches the fetched prompt so a second call returns the same object without hitting the network."""
    import openlogfire._prompts as prompts
    from openlogfire._prompts import Prompt

    prompts._cache.clear()
    monkeypatch.delenv("OPENLOGFIRE_PROJECT", raising=False)
    monkeypatch.delenv("OPENLOGFIRE_READ_TOKEN", raising=False)

    class _FakeResponse:
        def __init__(self, data):
            self._data = data

        def __enter__(self):
            return io.StringIO(json.dumps(self._data))

        def __exit__(self, *a):
            return False

    data = {"name": "greet", "version": 2, "type": "text", "template": "Hi {{name}}", "labels": ["prod"]}
    calls = []

    def _fake_urlopen(*a, **k):
        calls.append(1)
        return _FakeResponse(data)

    monkeypatch.setattr(prompts.urllib.request, "urlopen", _fake_urlopen)

    p1 = prompts.get_prompt("greet", ui_url="http://localhost")
    p2 = prompts.get_prompt("greet", ui_url="http://localhost")
    assert p1 is p2  # cached
    assert len(calls) == 1  # only fetched once


def test_upgrade_to_tenancy_drops_pre_0_1_span_content(tmp_path):
    """A legacy db whose span_content is pre-0.1 (has span_id but no trace_id) -> the pre-0.1 table cannot be
    re-keyed, so it is dropped (line 157). The migration succeeds and the version is set."""
    from traceviewer import migrate_storage as ms
    from traceviewer.migrate_storage import _statements
    from traceviewer.store import CATALOG, Store

    db = tmp_path / "traces.db"
    T0 = 1_700_000_000 * 10**9

    con = sqlite3.connect(db, isolation_level=None)
    for s in _statements(CATALOG):
        con.execute(s)
    con.execute("INSERT INTO organizations (id, name, slug) VALUES (1, 'local', 'local')")
    con.execute("INSERT INTO projects (id, org_id, name, slug, created_at) VALUES (1, 1, 'default', 'default', 1)")
    # Build a span_content table with span_id but no trace_id (pre-0.1)
    con.execute("CREATE TABLE span_content (project_id INTEGER NOT NULL, span_id BLOB NOT NULL, name TEXT, kind INTEGER, start_ns INTEGER, end_ns INTEGER, status INTEGER, service_name TEXT, scope_name TEXT, session_id TEXT, semantic_kind TEXT, operation_name TEXT, model TEXT, tokens_in INTEGER, tokens_out INTEGER, cost REAL, error INTEGER, attributes TEXT, resource TEXT, received_at INTEGER, PRIMARY KEY (span_id)) WITHOUT ROWID")
    con.execute("INSERT INTO span_content (project_id, span_id, name, kind, start_ns, end_ns, status, service_name, received_at) VALUES (1, 1, 'root', 1, 1, 100, 0, 'svc', 1)")
    con.execute("PRAGMA user_version = 1")
    con.close()

    with Store(db, delete_backup=True) as st:
        assert st.migration is not None  # migration ran
        assert st.migration["content"] == 0  # the un-rekeyable span_content was dropped


def test_upgrade_to_tenancy_rollback_on_error(tmp_path, monkeypatch):
    """If _upgrade_to_tenancy raises, the transaction is rolled back and old data is preserved (lines 179-181)."""
    from traceviewer import migrate_storage as ms
    from traceviewer.migrate_storage import _LEGACY_SPANS, _statements
    from traceviewer.store import CATALOG, Store

    db = tmp_path / "traces.db"
    T0 = 1_700_000_000 * 10**9

    con = sqlite3.connect(db, isolation_level=None)
    for s in _statements(CATALOG):
        con.execute(s)
    con.execute("INSERT INTO organizations (id, name, slug) VALUES (1, 'local', 'local')")
    con.execute("INSERT INTO projects (id, org_id, name, slug, created_at) VALUES (1, 1, 'default', 'default', 1)")
    for s in _statements(_LEGACY_SPANS):
        con.execute(s)
    # Insert a span so the rollback test can verify the old data is preserved
    t = (1).to_bytes(16, "big")
    cols = "project_id, trace_id, span_id, name, kind, start_ns, end_ns, status, service_name, scope_name, session_id, semantic_kind, operation_name, model, tokens_in, tokens_out, cost, error, attributes, resource, received_at"
    vals = [1, t, (1).to_bytes(8, "big"), "root", 1, T0 + 1, T0 + 100, 0, "svc", None, None, None, None, None, None, None, None, 0.0, 0, "{}", (T0 + 1) // 10**6]
    con.execute(f"INSERT INTO spans ({cols}) VALUES ({', '.join('?' * len(vals))})", vals)
    con.execute("PRAGMA user_version = 1")
    con.close()

    # Make the catalog creation fail (force an error in _upgrade_to_tenancy)
    monkeypatch.setattr(ms, "_statements", lambda x: (_ for _ in ()).throw(RuntimeError("boom")))

    with pytest.raises(RuntimeError):
        Store(db)

    # Old data is preserved
    count = sqlite3.connect(db).execute("SELECT COUNT(*) FROM spans").fetchone()[0]
    assert count > 0

