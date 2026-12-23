"""Managed variables: named configuration values (string, number, boolean or JSON) with versions, one live version, and an
optional percentage rollout of a newer version. Apps read them over HTTP (GET /api/variables/<name>?key=<user or request id>);
the same key always lands on the same side of a rollout."""

from __future__ import annotations

import json
import re
import time
import zlib

from .store import Store

KINDS = ("string", "number", "boolean", "json")
_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
MAX_VALUE = 100_000


class VariableError(ValueError):
    status = 422


def _value(kind: str, raw) -> str:
    """The value as JSON text, checked against the kind. Form posts arrive as strings."""
    try:
        if kind == "string":
            v = raw if isinstance(raw, str) else json.dumps(raw)
        elif kind == "number":
            v = float(raw)
            v = int(v) if v.is_integer() else v
        elif kind == "boolean":
            s = str(raw).strip().lower()
            if s not in ("true", "false", "1", "0"):
                raise ValueError
            v = s in ("true", "1")
        else:
            v = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        raise VariableError(f"the value is not a valid {kind}") from None
    text = json.dumps(v)
    if len(text) > MAX_VALUE:
        raise VariableError("the value is too large")
    return text


def _var(c, project_id: int, name: str):
    return c.execute("SELECT * FROM mvars WHERE project_id = ? AND name = ?", (project_id, name)).fetchone()


def create(store: Store, project_id: int, name, kind, value, description: str = "", author: str | None = None) -> dict:
    name = str(name or "").strip()
    if not _NAME.match(name):
        raise VariableError("a name of 1-100 letters, digits, dot, dash or underscore is required")
    if kind not in KINDS:
        raise VariableError(f"kind must be one of {', '.join(KINDS)}")
    text, now = _value(kind, value), int(time.time())
    with store.catalog() as c:
        if _var(c, project_id, name):
            raise VariableError("a variable with that name already exists")
        vid = c.execute("INSERT INTO mvars (project_id, name, kind, description, live_version, created_at) VALUES (?, ?, ?, ?, 1, ?)",
                        (project_id, name, kind, str(description or "")[:500], now)).lastrowid
        c.execute("INSERT INTO mvar_versions (var_id, version, value, author, created_at) VALUES (?, 1, ?, ?, ?)", (vid, text, author, now))
    return get(store, project_id, name)


def add_version(store: Store, project_id: int, name: str, value, author: str | None = None) -> dict | None:
    with store.catalog() as c:
        v = _var(c, project_id, name)
        if v is None:
            return None
        n = c.execute("SELECT coalesce(max(version), 0) + 1 FROM mvar_versions WHERE var_id = ?", (v["id"],)).fetchone()[0]
        c.execute("INSERT INTO mvar_versions (var_id, version, value, author, created_at) VALUES (?, ?, ?, ?, ?)",
                  (v["id"], n, _value(v["kind"], value), author, int(time.time())))
    return get(store, project_id, name)


def _has_version(c, var_id: int, version) -> bool:
    return isinstance(version, int) and c.execute("SELECT 1 FROM mvar_versions WHERE var_id = ? AND version = ?", (var_id, version)).fetchone() is not None


def set_live(store: Store, project_id: int, name: str, version: int) -> dict | None:
    with store.catalog() as c:
        v = _var(c, project_id, name)
        if v is None:
            return None
        if not _has_version(c, v["id"], version):
            raise VariableError("no such version")
        c.execute("UPDATE mvars SET live_version = ?, candidate_version = NULL, rollout_pct = 0 WHERE id = ?", (version, v["id"]))
    return get(store, project_id, name)


def set_rollout(store: Store, project_id: int, name: str, version, pct) -> dict | None:
    """Serve ``version`` to ``pct`` percent of keys (0 stops the rollout)."""
    try:
        pct = int(pct)
    except (TypeError, ValueError):
        raise VariableError("the rollout must be a whole percentage") from None
    if not 0 <= pct <= 100:
        raise VariableError("the rollout must be between 0 and 100 percent")
    with store.catalog() as c:
        v = _var(c, project_id, name)
        if v is None:
            return None
        if pct and not _has_version(c, v["id"], version):
            raise VariableError("no such version")
        c.execute("UPDATE mvars SET candidate_version = ?, rollout_pct = ? WHERE id = ?", (version if pct else None, pct, v["id"]))
    return get(store, project_id, name)


def get(store: Store, project_id: int, name: str) -> dict | None:
    with store.catalog() as c:
        v = _var(c, project_id, name)
        if v is None:
            return None
        vs = [dict(r) for r in c.execute("SELECT version, value, author, created_at FROM mvar_versions WHERE var_id = ? ORDER BY version DESC", (v["id"],))]
    return {**dict(v), "versions": vs}


def list_all(store: Store, project_id: int) -> list[dict]:
    with store.catalog() as c:
        rows = c.execute("SELECT m.*, (SELECT value FROM mvar_versions WHERE var_id = m.id AND version = m.live_version) AS live_value, "
                         "(SELECT count(*) FROM mvar_versions WHERE var_id = m.id) AS n_versions FROM mvars m WHERE project_id = ? ORDER BY name", (project_id,))
        return [dict(r) for r in rows]


def delete(store: Store, project_id: int, name: str) -> bool:
    with store.catalog() as c:
        v = _var(c, project_id, name)
        if v is None:
            return False
        c.execute("DELETE FROM mvar_versions WHERE var_id = ?", (v["id"],))
        c.execute("DELETE FROM mvars WHERE id = ?", (v["id"],))
    return True


def bucket(name: str, key: str) -> int:
    return zlib.crc32(f"{name}\0{key}".encode()) % 100


def resolve(store: Store, project_id: int, name: str, key: str = "") -> dict | None:
    """{name, value, version}: the rollout version for keys inside the rollout, else the live one. No key: always live."""
    v = get(store, project_id, name)
    if v is None:
        return None
    use = v["candidate_version"] if v["candidate_version"] and v["rollout_pct"] and key and bucket(name, key) < v["rollout_pct"] else v["live_version"]
    row = next(x for x in v["versions"] if x["version"] == use)
    return {"name": name, "kind": v["kind"], "value": json.loads(row["value"]), "version": use}
