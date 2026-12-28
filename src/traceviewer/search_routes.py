"""Search or jump to (Ctrl+K): what a query matches in this project, as Logfire's command palette shows it. Pages come from the
sidebar in the browser; this adds the project's things: services, agents, trace ids, dashboards, alerts, issues, prompts, SLOs,
datasets, settings pages and setup guides."""

from __future__ import annotations

import re
from urllib.parse import quote

from fastapi import APIRouter, Depends

from . import alerts, dashboards, datasets, issues, prompts, slos, sqlquery
from .api import get_store
from .auth import Scope, ui_scope
from .setup_routes import GUIDES
from .store import Store

router = APIRouter()
PER_GROUP = 5
SETTINGS = [("General", "settings/general"), ("Members", "settings/members"), ("Security & access / API keys", "settings/security"),
            ("Add data", "settings/setup"), ("Add data with a coding agent", "settings/setup?setup=agent"), ("I need an API key", "settings/setup?setup=key"),
            ("Public traces", "settings/public"), ("Delivery / Channels", "settings/delivery"), ("Custom panels", "settings/panels"), ("Fleet settings", "fleet?tab=settings")]


def _sql(store: Store, pid: int, sql: str, args_like: str) -> list:
    try:
        return sqlquery.run(store, pid, sql.replace("{q}", args_like), "30d", PER_GROUP, internal=True)["rows"]
    except sqlquery.QueryError:
        return []


@router.get("/api/search")
def search(q: str = "", store: Store = Depends(get_store), scope: Scope = Depends(ui_scope)) -> dict:
    q = q.strip()[:100]
    if len(q) < 2:
        return {"items": []}
    b, tq, low = scope.base, scope.tq, q.lower()
    amp = "&" if tq else "?"
    like = q.replace("'", "''").replace("%", "").replace("_", "\\_")
    out: list[dict] = []

    def add(group: str, label: str, href: str, sub: str = "") -> None:
        out.append({"group": group, "label": label, "href": href, "sub": sub})

    if re.fullmatch(r"[0-9a-fA-F]{6,32}", q):  # a trace id, or its start
        for (tid,) in _sql(store, scope.project_id, "SELECT DISTINCT trace_id FROM records WHERE trace_id LIKE '{q}%' ESCAPE '\\' LIMIT 5", like.lower()):
            add("Traces", tid, f"{b}/traces/{tid}{tq}", "Open trace")
    for (svc,) in _sql(store, scope.project_id, "SELECT DISTINCT service_name FROM records WHERE service_name LIKE '%{q}%' ESCAPE '\\' LIMIT 5", like):
        add("Services", svc, f"{b}/services{tq}{amp}q={quote(svc)}", "Service")
    for (agent,) in _sql(store, scope.project_id, "SELECT DISTINCT coalesce(json_extract(attributes, '$.\"gen_ai.agent.name\"'), replace(span_name, 'invoke_agent ', '')) AS a "
                                                  "FROM records WHERE kind = 'agent' AND a LIKE '%{q}%' ESCAPE '\\' LIMIT 5", like):
        add("Agents", agent, f"{b}/agents/{quote(agent)}{tq}", "Agent")
    groups = [("Dashboards", dashboards.list_all(store, scope.project_id), "name", lambda d: f"{b}/dashboards/{d['id']}{tq}"),
              ("Alerts", alerts.list_rules(store, scope.project_id), "name", lambda d: f"{b}/alerts{tq}"),
              ("Prompts", prompts.list_all(store, scope.project_id), "name", lambda d: f"{b}/prompts/{quote(d['name'])}{tq}"),
              ("SLOs", slos.list_all(store, scope.project_id), "name", lambda d: f"{b}/slos{tq}"),
              ("Datasets", datasets.list_all(store, scope.project_id), "name", lambda d: f"{b}/datasets/{d['id']}{tq}")]
    for group, rows, key, href in groups:
        for d in [r for r in rows if low in str(r.get(key) or "").lower()][:PER_GROUP]:
            add(group, str(d[key]), href(d), group[:-1])
    for it in issues.list_issues(store, scope.project_id, "open", q)[:PER_GROUP]:
        add("Issues", f"{it.get('etype') or 'Error'}: {str(it.get('message') or '')[:80]}", f"{b}/errors/issues/{it['id']}{tq}", it.get("service") or "Issue")
    for label, path in SETTINGS:
        if low in label.lower():
            add("Project settings", label, f"{b}/{path}{tq if '?' not in path else tq.replace('?', '&')}", "Project settings")
    for cat, items in GUIDES.items():
        for key, title, blurb, _ in items:
            if low in (title + " " + blurb).lower():
                add("Setup guides", f"Start sending from {title}", f"{b}/settings/setup{tq}{amp}guide={key}", cat)
    return {"items": out[:60]}
