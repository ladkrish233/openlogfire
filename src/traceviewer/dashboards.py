"""Saved dashboards: a named list of panels, each a SQL query (run later through the same sandbox as the SQL Workbench)
drawn as a stat, table, bar or line chart. Small and long-lived, so they live in the catalog next to datasets.
Every function takes the caller's ``project_id`` and answers None / False for anything that belongs to another project."""

from __future__ import annotations

import json
import time
from typing import Any

from .store import Store

MAX_NAME, MAX_PANELS, MAX_SQL, MAX_TITLE = 100, 24, 4000, 100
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


def _name(name: Any) -> str:
    name = str(name or "").strip()
    if not name or len(name) > MAX_NAME:
        raise DashboardError(f"a name of 1-{MAX_NAME} characters is required")
    return name


def _row(r) -> dict:
    return {"id": r["id"], "name": r["name"], "panels": json.loads(r["panels"]), "created_at": r["created_at"], "updated_at": r["updated_at"]}


def create(store: Store, project_id: int, name: Any, panels: Any = None) -> dict:
    name, panels = _name(name), _panels(panels or [])
    now = int(time.time())
    with store.catalog() as c:
        if c.execute("SELECT 1 FROM dashboards WHERE project_id = ? AND name = ?", (project_id, name)).fetchone():
            raise DashboardError("a dashboard with this name already exists")
        cur = c.execute("INSERT INTO dashboards (project_id, name, panels, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                        (project_id, name, json.dumps(panels), now, now))
        return {"id": cur.lastrowid, "name": name, "panels": panels, "created_at": now, "updated_at": now}


def list_all(store: Store, project_id: int) -> list[dict]:
    with store.catalog() as c:
        rows = c.execute("SELECT * FROM dashboards WHERE project_id = ? ORDER BY updated_at DESC, id DESC", (project_id,)).fetchall()
    return [_row(r) for r in rows]


def get(store: Store, project_id: int, dash_id: int) -> dict | None:
    with store.catalog() as c:
        r = c.execute("SELECT * FROM dashboards WHERE id = ? AND project_id = ?", (dash_id, project_id)).fetchone()
    return _row(r) if r else None


def update(store: Store, project_id: int, dash_id: int, name: Any = None, panels: Any = None) -> dict | None:
    cur = get(store, project_id, dash_id)
    if cur is None:
        return None
    new_name = _name(name) if name is not None else cur["name"]
    new_panels = _panels(panels) if panels is not None else cur["panels"]
    with store.catalog() as c:
        if c.execute("SELECT 1 FROM dashboards WHERE project_id = ? AND name = ? AND id != ?", (project_id, new_name, dash_id)).fetchone():
            raise DashboardError("a dashboard with this name already exists")
        c.execute("UPDATE dashboards SET name = ?, panels = ?, updated_at = ? WHERE id = ? AND project_id = ?",
                  (new_name, json.dumps(new_panels), int(time.time()), dash_id, project_id))
    return get(store, project_id, dash_id)


def delete(store: Store, project_id: int, dash_id: int) -> bool:
    with store.catalog() as c:
        return c.execute("DELETE FROM dashboards WHERE id = ? AND project_id = ?", (dash_id, project_id)).rowcount > 0
