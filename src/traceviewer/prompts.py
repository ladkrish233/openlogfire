"""Prompt management: named prompts, immutable numbered versions, movable labels. Catalog tables (small, project-wide,
must outlive trace retention). Every function takes the caller's ``project_id`` and treats another project's rows as absent.
A version is text or a chat (list of {role, content}); ``{{variable}}`` placeholders are listed with it. ``latest`` always
names the newest version and cannot be assigned."""

from __future__ import annotations

import difflib
import json
import re
import time

from .store import Store

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
LABEL = re.compile(r"[a-z0-9][a-z0-9._-]{0,49}")
VAR = re.compile(r"\{\{\s*([A-Za-z_]\w*)\s*\}\}")
ROLES = ("system", "user", "assistant", "tool")
MAX_TEMPLATE = 100_000
RESERVED = "latest"


class PromptError(ValueError):
    status = 422


def render(template: str, values: dict) -> str:
    """Substitute {{name}}; a missing variable raises KeyError, extra values are ignored, values are not re-expanded."""
    def sub(m):
        if m.group(1) not in values:
            raise KeyError(m.group(1))
        return str(values[m.group(1)])
    return VAR.sub(sub, template)


def variables(kind: str, template) -> list[str]:
    texts = [template] if kind == "text" else [m["content"] for m in template]
    return sorted({v for t in texts for v in VAR.findall(t)})


def _clean(kind: str, template):
    if kind == "text":
        if not isinstance(template, str) or not template.strip():
            raise PromptError("a text prompt needs a non-empty template string")
    elif kind == "chat":
        if not isinstance(template, list) or not template or not all(
                isinstance(m, dict) and m.get("role") in ROLES and isinstance(m.get("content"), str) for m in template):
            raise PromptError(f"a chat prompt is a non-empty list of {{role, content}} with role one of {', '.join(ROLES)}")
        template = [{"role": m["role"], "content": m["content"]} for m in template]
    else:
        raise PromptError("type must be text or chat")
    if len(json.dumps(template)) > MAX_TEMPLATE:
        raise PromptError(f"a template is limited to {MAX_TEMPLATE} characters")
    return template


def _check_label(label) -> str:
    if not isinstance(label, str) or not LABEL.fullmatch(label):
        raise PromptError("a label is 1-50 characters: a-z 0-9 . _ -")
    if label == RESERVED:
        raise PromptError("'latest' is reserved: it always means the newest version")
    return label


def _version(r, labels: list[str], name: str) -> dict:
    t = json.loads(r["template"]) if r["kind"] == "chat" else r["template"]
    return {"name": name, "version": r["version"], "type": r["kind"], "template": t, "variables": variables(r["kind"], t),
            "labels": sorted(labels), "message": r["message"], "author": r["author"], "created_at": r["created_at"]}


def _pid(c, project_id: int, name: str) -> int | None:
    r = c.execute("SELECT id FROM prompts WHERE project_id = ? AND name = ?", (project_id, name)).fetchone()
    return r[0] if r else None


def create_version(store: Store, project_id: int, name, kind, template, message: str = "", author: str | None = None,
                   labels=()) -> dict:
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise PromptError("name is 1-100 characters: letters, digits . _ -")
    template = _clean(kind, template)
    if not isinstance(message, str) or len(message) > 500:
        raise PromptError("message must be a string of at most 500 characters")
    labels = [_check_label(x) for x in labels]
    with store.catalog() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            pid = _pid(c, project_id, name)
            if pid is None:
                pid = c.execute("INSERT INTO prompts (project_id, name, created_at) VALUES (?, ?, ?)", (project_id, name, int(time.time()))).lastrowid
            n = c.execute("SELECT COALESCE(MAX(version), 0) + 1 FROM prompt_versions WHERE prompt_id = ?", (pid,)).fetchone()[0]
            c.execute("INSERT INTO prompt_versions (prompt_id, version, kind, template, message, author, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                      (pid, n, kind, json.dumps(template) if kind == "chat" else template, message, author, int(time.time())))
            for lab in labels:
                c.execute("INSERT OR REPLACE INTO prompt_labels (prompt_id, label, version) VALUES (?, ?, ?)", (pid, lab, n))
        except BaseException:
            c.execute("ROLLBACK")
            raise
        c.execute("COMMIT")
    return get(store, project_id, name, version=n)


def get(store: Store, project_id: int, name: str, label: str | None = None, version: int | None = None) -> dict | None:
    """The version named by ``version``, else by ``label``, else the newest. None when absent."""
    with store.catalog() as c:
        pid = _pid(c, project_id, name)
        if pid is None:
            return None
        if version is None and label not in (None, RESERVED):
            r = c.execute("SELECT version FROM prompt_labels WHERE prompt_id = ? AND label = ?", (pid, label)).fetchone()
            if r is None:
                return None
            version = r[0]
        r = (c.execute("SELECT * FROM prompt_versions WHERE prompt_id = ? AND version = ?", (pid, version)) if version is not None
             else c.execute("SELECT * FROM prompt_versions WHERE prompt_id = ? ORDER BY version DESC LIMIT 1", (pid,))).fetchone()
        if r is None:
            return None
        labs = [x[0] for x in c.execute("SELECT label FROM prompt_labels WHERE prompt_id = ? AND version = ?", (pid, r["version"]))]
        return _version(r, labs, name)


def versions(store: Store, project_id: int, name: str) -> list[dict] | None:
    with store.catalog() as c:
        pid = _pid(c, project_id, name)
        if pid is None:
            return None
        labs: dict[int, list[str]] = {}
        for lab, v in c.execute("SELECT label, version FROM prompt_labels WHERE prompt_id = ?", (pid,)):
            labs.setdefault(v, []).append(lab)
        return [_version(r, labs.get(r["version"], []), name)
                for r in c.execute("SELECT * FROM prompt_versions WHERE prompt_id = ? ORDER BY version DESC", (pid,))]


def list_all(store: Store, project_id: int) -> list[dict]:
    with store.catalog() as c:
        rows = c.execute("SELECT p.id, p.name, p.created_at, (SELECT MAX(version) FROM prompt_versions v WHERE v.prompt_id = p.id) AS latest, "
                         "(SELECT COUNT(*) FROM prompt_versions v WHERE v.prompt_id = p.id) AS versions, "
                         "(SELECT message FROM prompt_versions v WHERE v.prompt_id = p.id ORDER BY version DESC LIMIT 1) AS description, "
                         "(SELECT MAX(created_at) FROM prompt_versions v WHERE v.prompt_id = p.id) AS updated "
                         "FROM prompts p WHERE p.project_id = ? ORDER BY p.name", (project_id,)).fetchall()
        return [{"name": r["name"], "latest_version": r["latest"], "created_at": r["created_at"], "versions": r["versions"] or 0,
                 "description": r["description"] or "", "updated_at": r["updated"] or r["created_at"],
                 "labels": {lab: v for lab, v in c.execute("SELECT label, version FROM prompt_labels WHERE prompt_id = ?", (r["id"],))}}
                for r in rows]


def set_label(store: Store, project_id: int, name: str, label: str, version) -> dict | None:
    _check_label(label)
    if isinstance(version, bool) or not isinstance(version, int):
        raise PromptError("version must be an integer")
    with store.catalog() as c:
        pid = _pid(c, project_id, name)
        if pid is None:
            return None
        if not c.execute("SELECT 1 FROM prompt_versions WHERE prompt_id = ? AND version = ?", (pid, version)).fetchone():
            raise PromptError(f"{name} has no version {version}")
        c.execute("INSERT OR REPLACE INTO prompt_labels (prompt_id, label, version) VALUES (?, ?, ?)", (pid, label, version))
    return get(store, project_id, name, version=version)


def delete_label(store: Store, project_id: int, name: str, label: str) -> bool:
    with store.catalog() as c:
        pid = _pid(c, project_id, name)
        return pid is not None and c.execute("DELETE FROM prompt_labels WHERE prompt_id = ? AND label = ?", (pid, label)).rowcount > 0


def delete(store: Store, project_id: int, name: str) -> bool:
    with store.catalog() as c:
        pid = _pid(c, project_id, name)
        if pid is None:
            return False
        c.execute("BEGIN IMMEDIATE")
        for t in ("prompt_versions", "prompt_labels"):
            c.execute(f"DELETE FROM {t} WHERE prompt_id = ?", (pid,))
        c.execute("DELETE FROM prompts WHERE id = ?", (pid,))
        c.execute("COMMIT")
    return True


def _lines(v: dict) -> list[str]:
    t = v["template"]
    return t.splitlines() if isinstance(t, str) else [ln for m in t for ln in f"[{m['role']}] {m['content']}".splitlines()]


def diff(store: Store, project_id: int, name: str, a: int, b: int) -> str | None:
    """Unified diff between two versions of a prompt (a chat is compared message by message); None if either is missing."""
    va, vb = get(store, project_id, name, version=a), get(store, project_id, name, version=b)
    if va is None or vb is None:
        return None
    return "\n".join(difflib.unified_diff(_lines(va), _lines(vb), f"v{a}", f"v{b}", lineterm=""))
