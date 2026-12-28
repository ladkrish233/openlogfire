"""Saved dashboards: a named list of panels, each a SQL query (run later through the same sandbox as the SQL Workbench)
drawn as a stat, table, bar or line chart. Small and long-lived, so they live in the catalog next to datasets.
Every function takes the caller's ``project_id`` and answers None / False for anything that belongs to another project."""

from __future__ import annotations

import json
import re
import time
from typing import Any

from .store import Store

MAX_NAME, MAX_PANELS, MAX_SQL, MAX_TITLE = 100, 24, 4000, 100
MAX_VARS, MAX_VALUES = 10, 100
_VAR = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,39}$")
KINDS = ("stat", "table", "bar", "line")
SIZES = ("s", "m", "l")  # a third, half or the full width of the dashboard grid
WINDOWS = ("1h", "6h", "24h", "7d", "30d", "90d", "all")


class DashboardError(ValueError):
    status = 422


def _panels(raw: Any) -> list[dict]:
    if not isinstance(raw, list):
        raise DashboardError("panels must be a list")
    if len(raw) > MAX_PANELS:
        raise DashboardError(f"a dashboard is limited to {MAX_PANELS} panels")
    out = []
    for p in raw:
        if not isinstance(p, dict) or not isinstance(p.get("sql"), str) or not p["sql"].strip():
            raise DashboardError("each panel needs a SQL query")
        if len(p["sql"]) > MAX_SQL:
            raise DashboardError(f"a query is limited to {MAX_SQL} characters")
        kind, win = p.get("kind", "table"), p.get("window", "24h")
        if kind not in KINDS or win not in WINDOWS:
            raise DashboardError(f"kind must be one of {', '.join(KINDS)} and window one of {', '.join(WINDOWS)}")
        size = p.get("size") or "m"
        if size not in SIZES:
            raise DashboardError(f"size must be one of {', '.join(SIZES)}")
        out.append({"title": str(p.get("title") or "Untitled")[:MAX_TITLE], "sql": p["sql"].strip(), "kind": kind, "window": win, "size": size})
    return out


def _variables(raw: Any) -> list[dict]:
    """Dashboard variables, as in Logfire: a picker above the panels whose value replaces ``$name`` in panel queries (as a
    quoted SQL string). Options come from a query (its first column) or a fixed list."""
    if not isinstance(raw, list):
        raise DashboardError("variables must be a list")
    if len(raw) > MAX_VARS:
        raise DashboardError(f"a dashboard is limited to {MAX_VARS} variables")
    out, seen = [], set()
    for v in raw:
        if not isinstance(v, dict) or not _VAR.match(str(v.get("name") or "")):
            raise DashboardError("a variable name starts with a letter and has only letters, digits and _ (up to 40)")
        if v["name"] in seen:
            raise DashboardError(f"variable {v['name']} is defined twice")
        seen.add(v["name"])
        sql = str(v.get("sql") or "").strip()
        values = v.get("values") or []
        if isinstance(values, str):
            values = [x.strip() for x in values.split(",") if x.strip()]
        if not isinstance(values, list) or len(values) > MAX_VALUES or not all(isinstance(x, (str, int, float)) for x in values):
            raise DashboardError(f"values: up to {MAX_VALUES} plain values")
        if len(sql) > MAX_SQL:
            raise DashboardError(f"a query is limited to {MAX_SQL} characters")
        if not sql and not values:
            raise DashboardError(f"variable {v['name']} needs an options query or a list of values")
        win = v.get("window", "24h")
        if win not in WINDOWS:
            raise DashboardError(f"window must be one of {', '.join(WINDOWS)}")
        out.append({"name": v["name"], "label": str(v.get("label") or v["name"])[:60], "sql": sql, "values": [str(x)[:200] for x in values],
                    "window": win})
    return out


def _name(name: Any) -> str:
    name = str(name or "").strip()
    if not name or len(name) > MAX_NAME:
        raise DashboardError(f"a name of 1-{MAX_NAME} characters is required")
    return name


def _row(r) -> dict:
    return {"id": r["id"], "name": r["name"], "panels": json.loads(r["panels"]), "variables": json.loads(r["variables"] or "[]") if "variables" in r.keys() else [],
            "created_at": r["created_at"], "updated_at": r["updated_at"]}


def create(store: Store, project_id: int, name: Any, panels: Any = None, variables: Any = None) -> dict:
    name, panels, variables = _name(name), _panels(panels or []), _variables(variables or [])
    now = int(time.time())
    with store.catalog() as c:
        if c.execute("SELECT 1 FROM dashboards WHERE project_id = ? AND name = ?", (project_id, name)).fetchone():
            raise DashboardError("a dashboard with this name already exists")
        cur = c.execute("INSERT INTO dashboards (project_id, name, panels, variables, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (project_id, name, json.dumps(panels), json.dumps(variables), now, now))
        return {"id": cur.lastrowid, "name": name, "panels": panels, "variables": variables, "created_at": now, "updated_at": now}


def list_all(store: Store, project_id: int) -> list[dict]:
    with store.catalog() as c:
        rows = c.execute("SELECT * FROM dashboards WHERE project_id = ? ORDER BY updated_at DESC, id DESC", (project_id,)).fetchall()
    return [_row(r) for r in rows]


def get(store: Store, project_id: int, dash_id: int) -> dict | None:
    with store.catalog() as c:
        r = c.execute("SELECT * FROM dashboards WHERE id = ? AND project_id = ?", (dash_id, project_id)).fetchone()
    return _row(r) if r else None


def update(store: Store, project_id: int, dash_id: int, name: Any = None, panels: Any = None, variables: Any = None) -> dict | None:
    cur = get(store, project_id, dash_id)
    if cur is None:
        return None
    new_name = _name(name) if name is not None else cur["name"]
    new_panels = _panels(panels) if panels is not None else cur["panels"]
    new_vars = _variables(variables) if variables is not None else cur["variables"]
    with store.catalog() as c:
        if c.execute("SELECT 1 FROM dashboards WHERE project_id = ? AND name = ? AND id != ?", (project_id, new_name, dash_id)).fetchone():
            raise DashboardError("a dashboard with this name already exists")
        c.execute("UPDATE dashboards SET name = ?, panels = ?, variables = ?, updated_at = ? WHERE id = ? AND project_id = ?",
                  (new_name, json.dumps(new_panels), json.dumps(new_vars), int(time.time()), dash_id, project_id))
    return get(store, project_id, dash_id)


def delete(store: Store, project_id: int, dash_id: int) -> bool:
    with store.catalog() as c:
        return c.execute("DELETE FROM dashboards WHERE id = ? AND project_id = ?", (dash_id, project_id)).rowcount > 0
