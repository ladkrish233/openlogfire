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


def create(store: Store, project_id: int, name, kind, value, description: str = "", author: str | None = None, type_name: str = "") -> dict:
    name = str(name or "").strip()
    if not _NAME.match(name) or name == "types":  # /variables/types is the Types tab
        raise VariableError("a name of 1-100 letters, digits, dot, dash or underscore is required (and not 'types')")
    if kind not in KINDS:
        raise VariableError(f"kind must be one of {', '.join(KINDS)}")
    text, now = _value(kind, value), int(time.time())
    type_name = str(type_name or "").strip() or None
    with store.catalog() as c:
        if _var(c, project_id, name):
            raise VariableError("a variable with that name already exists")
        if type_name:
            _check_type(c, project_id, type_name, text)
        vid = c.execute("INSERT INTO mvars (project_id, name, kind, description, live_version, created_at, type_name) VALUES (?, ?, ?, ?, 1, ?, ?)",
                        (project_id, name, kind, str(description or "")[:500], now, type_name)).lastrowid
        c.execute("INSERT INTO mvar_versions (var_id, version, value, author, created_at) VALUES (?, 1, ?, ?, ?)", (vid, text, author, now))
    return get(store, project_id, name)


def add_version(store: Store, project_id: int, name: str, value, author: str | None = None) -> dict | None:
    with store.catalog() as c:
        v = _var(c, project_id, name)
        if v is None:
            return None
        text = _value(v["kind"], value)
        if v["type_name"]:
            _check_type(c, project_id, v["type_name"], text)
        n = c.execute("SELECT coalesce(max(version), 0) + 1 FROM mvar_versions WHERE var_id = ?", (v["id"],)).fetchone()[0]
        c.execute("INSERT INTO mvar_versions (var_id, version, value, author, created_at) VALUES (?, ?, ?, ?, ?)",
                  (v["id"], n, text, author, int(time.time())))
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


# Override rules, as Logfire's: when every condition on the caller's attributes holds, that version is served instead of
# the rollout. Operators and the Logfire SDK condition kind each maps to.
OPS = {"equals": "value-equals", "not_equals": "value-does-not-equal", "in": "value-is-in", "not_in": "value-is-not-in",
       "matches": "value-matches-regex", "not_matches": "value-does-not-match-regex", "present": "key-is-present", "absent": "key-is-not-present"}
MAX_OVERRIDES, MAX_CONDITIONS = 20, 10
_NESTED_REPEAT = re.compile(r"\((?:[^()\\]|\\.)*[+*}](?:\)|\|[^()]*\))\s*[+*{]")  # a group that repeats and is itself repeated


def _cond_ok(c: dict, attrs: dict) -> bool:
    a, op, val = c["attribute"], c["op"], c.get("value")
    if op == "present":
        return a in attrs
    if op == "absent":
        return a not in attrs
    if a not in attrs:
        return op in ("not_equals", "not_in", "not_matches")
    got = str(attrs[a])
    if op == "equals":
        return got == str(val)
    if op == "not_equals":
        return got != str(val)
    if op in ("in", "not_in"):
        return (got in [str(x) for x in val]) == (op == "in")
    try:
        hit = re.search(str(val), got) is not None
    except re.error:
        return False
    return hit == (op == "matches")


def set_overrides(store: Store, project_id: int, name: str, rules) -> dict | None:
    """Replace a variable's override rules: [{"conditions": [{"attribute", "op", "value"}], "version": N}], first match wins."""
    if not isinstance(rules, list) or len(rules) > MAX_OVERRIDES:
        raise VariableError(f"overrides: a list of up to {MAX_OVERRIDES} rules")
    clean = []
    with store.catalog() as c:
        v = _var(c, project_id, name)
        if v is None:
            return None
        for r in rules:
            conds = r.get("conditions") if isinstance(r, dict) else None
            if not isinstance(conds, list) or not 1 <= len(conds) <= MAX_CONDITIONS:
                raise VariableError(f"each override needs 1-{MAX_CONDITIONS} conditions")
            try:
                version = int(r.get("version"))
            except (TypeError, ValueError):
                raise VariableError("each override needs a version") from None
            if not _has_version(c, v["id"], version):
                raise VariableError(f"there is no version {version}")
            out = []
            for cd in conds:
                a, op, val = str(cd.get("attribute") or "").strip()[:200], cd.get("op"), cd.get("value")
                if not a or op not in OPS:
                    raise VariableError(f"a condition needs an attribute and one of: {', '.join(OPS)}")
                if op in ("in", "not_in"):
                    val = [x.strip() for x in val.split(",") if x.strip()] if isinstance(val, str) else val
                    if not isinstance(val, list) or not val:
                        raise VariableError(f"{op}: give a list of values")
                    val = [str(x)[:200] for x in val][:100]
                elif op in ("matches", "not_matches"):
                    try:
                        re.compile(str(val))
                    except re.error as e:
                        raise VariableError(f"bad pattern: {e}") from None
                    if _NESTED_REPEAT.search(str(val)):  # (a+)+ and friends backtrack for ages on a crafted value
                        raise VariableError("that pattern repeats a repeated group, which can take very long to match; simplify it")
                    val = str(val)[:500]
                elif op in ("present", "absent"):
                    val = None
                else:
                    val = str(val if val is not None else "")[:200]
                out.append({"attribute": a, "op": op, "value": val})
            clean.append({"conditions": out, "version": version})
        c.execute("UPDATE mvars SET overrides = ? WHERE id = ?", (json.dumps(clean), v["id"]))
    return get(store, project_id, name)


def resolve(store: Store, project_id: int, name: str, key: str = "", attrs: dict | None = None) -> dict | None:
    """{name, value, version}: the first override whose conditions all hold for ``attrs``, else the rollout version for keys
    inside the rollout, else the live one. No key: always live (unless an override matches)."""
    v = get(store, project_id, name)
    if v is None:
        return None
    rules = json.loads(v.get("overrides") or "[]") if isinstance(v.get("overrides"), str) else (v.get("overrides") or [])
    hit = next((r for r in rules if attrs is not None and all(_cond_ok(c, attrs) for c in r["conditions"])), None)
    use = hit["version"] if hit else v["candidate_version"] if v["candidate_version"] and v["rollout_pct"] and key and bucket(name, key) < v["rollout_pct"] else v["live_version"]
    row = next(x for x in v["versions"] if x["version"] == use)
    return {"name": name, "kind": v["kind"], "value": json.loads(row["value"]), "version": use}


# -- types: reusable JSON schemas that values are checked against ---------------------------------------
_TYPE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,99}$")
MAX_SCHEMA = 50_000


def _check_type(c, project_id: int, type_name: str, value_text: str) -> None:
    t = c.execute("SELECT schema FROM mvar_types WHERE project_id = ? AND name = ?", (project_id, type_name)).fetchone()
    if t is None:
        raise VariableError(f"no type named {type_name}")
    if t["schema"]:
        errs = validate(json.loads(value_text), json.loads(t["schema"]))
        if errs:
            raise VariableError(f"the value does not match type {type_name}: " + "; ".join(errs[:3]))


def save_type(store: Store, project_id: int, name, description="", schema=None, source: str = "ui", replace: bool = False) -> dict:
    """Create (or, with ``replace``, update: the SDK push) a type. ``schema`` is a JSON Schema as text or a dict, or empty."""
    name = str(name or "").strip()
    if not _TYPE_NAME.match(name):
        raise VariableError("a type name starts with a letter or underscore and has up to 100 letters, digits, dots or underscores")
    if isinstance(schema, str):
        schema = schema.strip()
        try:
            schema = json.loads(schema) if schema else None
        except ValueError:
            raise VariableError("the JSON Schema is not valid JSON") from None
    if schema is not None and not isinstance(schema, dict):
        raise VariableError("a JSON Schema is an object")
    text = json.dumps(schema) if schema is not None else None
    if text and len(text) > MAX_SCHEMA:
        raise VariableError("the JSON Schema is too large")
    now = int(time.time())
    with store.catalog() as c:
        have = c.execute("SELECT id FROM mvar_types WHERE project_id = ? AND name = ?", (project_id, name)).fetchone()
        if have and not replace:
            raise VariableError("a type with that name already exists")
        if have:
            c.execute("UPDATE mvar_types SET description = ?, schema = ?, source = ?, updated_at = ? WHERE id = ?", (str(description or "")[:1000], text, source, now, have["id"]))
        else:
            c.execute("INSERT INTO mvar_types (project_id, name, description, schema, source, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                      (project_id, name, str(description or "")[:1000], text, source, now, now))
    return get_type(store, project_id, name)


def get_type(store: Store, project_id: int, name: str) -> dict | None:
    with store.catalog() as c:
        r = c.execute("SELECT t.*, (SELECT count(*) FROM mvars m WHERE m.project_id = t.project_id AND m.type_name = t.name) AS n_vars "
                      "FROM mvar_types t WHERE project_id = ? AND name = ?", (project_id, name)).fetchone()
    return dict(r) if r else None


def list_types(store: Store, project_id: int) -> list[dict]:
    with store.catalog() as c:
        return [dict(r) for r in c.execute("SELECT t.*, (SELECT count(*) FROM mvars m WHERE m.project_id = t.project_id AND m.type_name = t.name) AS n_vars "
                                           "FROM mvar_types t WHERE project_id = ? ORDER BY name", (project_id,))]


def delete_type(store: Store, project_id: int, name: str) -> bool:
    with store.catalog() as c:
        if c.execute("SELECT 1 FROM mvars WHERE project_id = ? AND type_name = ?", (project_id, name)).fetchone():
            raise VariableError("variables still use this type; delete or change them first")
        return c.execute("DELETE FROM mvar_types WHERE project_id = ? AND name = ?", (project_id, name)).rowcount > 0


_JSON_TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}


def validate(value, schema: dict, path: str = "$") -> list[str]:
    """The common JSON Schema keywords (what Pydantic models emit): type, enum, const, properties, required,
    additionalProperties, items, min/max, minLength/maxLength, pattern, anyOf, $defs/$ref (local).
    shortcut: not a full JSON Schema implementation (no oneOf/allOf/formats); add the jsonschema package if users need them."""
    return _validate(value, schema, path, schema)


def _validate(value, schema, path, root) -> list[str]:
    if not isinstance(schema, dict):
        return []
    if "$ref" in schema:
        ref = schema["$ref"]
        if not ref.startswith("#/"):
            return []
        target = root
        for part in ref[2:].split("/"):
            target = target.get(part, {}) if isinstance(target, dict) else {}
        return _validate(value, target, path, root)
    if "anyOf" in schema:
        if all(_validate(value, s, path, root) for s in schema["anyOf"]):
            return [f"{path} matches none of the allowed shapes"]
    errs: list[str] = []
    t = schema.get("type")
    if t:
        types = t if isinstance(t, list) else [t]
        ok = any((isinstance(value, (int, float)) and not isinstance(value, bool)) if x == "number" else
                 (isinstance(value, int) and not isinstance(value, bool)) if x == "integer" else
                 isinstance(value, _JSON_TYPES.get(x, object)) for x in types)
        if not ok:
            return [f"{path} should be {' or '.join(types)}"]
    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{path} should be one of {schema['enum']}")
    if "const" in schema and value != schema["const"]:
        errs.append(f"{path} should be {schema['const']!r}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errs.append(f"{path} should be at least {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errs.append(f"{path} should be at most {schema['maximum']}")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errs.append(f"{path} should have at least {schema['minLength']} characters")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errs.append(f"{path} should have at most {schema['maxLength']} characters")
        if "pattern" in schema:
            try:
                if not re.search(schema["pattern"], value):
                    errs.append(f"{path} should match {schema['pattern']}")
            except re.error:
                pass
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        for k in schema.get("required") or []:
            if k not in value:
                errs.append(f"{path}.{k} is required")
        for k, v in value.items():
            if k in props:
                errs += _validate(v, props[k], f"{path}.{k}", root)
            elif schema.get("additionalProperties") is False:
                errs.append(f"{path}.{k} is not allowed")
            elif isinstance(schema.get("additionalProperties"), dict):
                errs += _validate(v, schema["additionalProperties"], f"{path}.{k}", root)
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, v in enumerate(value):
            errs += _validate(v, schema["items"], f"{path}[{i}]", root)
    return errs


def sdk_config(store: Store, project_id: int) -> dict:
    """The project's variables in the Logfire SDK's ``VariablesConfig`` shape (what ``logfire.var(...)`` polls from
    GET /v1/variables/). The live version is the ``production`` label; a rollout adds a ``candidate`` label holding its
    share, so ``rollout.labels`` adds up to 1 and the SDK never falls back to the code default for a set variable."""
    out: dict[str, dict] = {}
    with store.catalog() as c:
        types = {r["name"]: r["schema"] for r in c.execute("SELECT name, schema FROM mvar_types WHERE project_id = ?", (project_id,))}
        for v in c.execute("SELECT * FROM mvars WHERE project_id = ? ORDER BY name", (project_id,)).fetchall():
            vers = {r["version"]: r["value"] for r in c.execute("SELECT version, value FROM mvar_versions WHERE var_id = ?", (v["id"],))}
            if v["live_version"] not in vers:
                continue
            labels = {"production": {"version": v["live_version"], "serialized_value": vers[v["live_version"]]}}
            share = {"production": 1.0}
            cand, pct = v["candidate_version"], v["rollout_pct"] or 0
            if cand and cand in vers and cand != v["live_version"] and pct > 0:
                labels["candidate"] = {"version": cand, "serialized_value": vers[cand]}
                share = {"production": round(1 - pct / 100, 4), "candidate": round(pct / 100, 4)}
            latest = max(vers)
            type_name = v["type_name"] if "type_name" in v.keys() else ""
            schema = json.loads(types[type_name]) if type_name and types.get(type_name) else None
            overrides = []
            for r in json.loads(v["overrides"] or "[]") if "overrides" in v.keys() else []:
                if r["version"] not in vers:
                    continue
                lab = f"v{r['version']}"
                labels.setdefault(lab, {"version": r["version"], "serialized_value": vers[r["version"]]})
                conds = []
                for c in r["conditions"]:
                    kind = OPS[c["op"]]
                    if c["op"] in ("in", "not_in"):
                        conds.append({"kind": kind, "attribute": c["attribute"], "values": c["value"]})
                    elif c["op"] in ("matches", "not_matches"):
                        conds.append({"kind": kind, "attribute": c["attribute"], "pattern": c["value"]})
                    elif c["op"] in ("present", "absent"):
                        conds.append({"kind": kind, "attribute": c["attribute"]})
                    else:
                        conds.append({"kind": kind, "attribute": c["attribute"], "value": c["value"]})
                overrides.append({"conditions": conds, "rollout": {"labels": {lab: 1.0}}})
            out[v["name"]] = {"name": v["name"], "description": v["description"] or None, "labels": labels, "rollout": {"labels": share},
                              "overrides": overrides, "latest_version": {"version": latest, "serialized_value": vers[latest]},
                              "json_schema": schema, "type_name": type_name or None}
    return {"variables": out}
