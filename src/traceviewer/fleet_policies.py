"""Fleet Collector policies: a named OpenTelemetry Collector pipeline (receivers -> processors -> exporters) built from a
component catalog or a template. Publishing serves the generated config at an unguessable URL on the OTLP port, which a
Collector loads with ``--config https://<ingest>/v1/fleet/config/<token>``; each fetch is counted as a managed Collector.
The published config tags everything it sends with ``openlogfire.policy`` so data volume can be counted per policy."""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import time

from .store import Store

SIGNALS = ("traces", "metrics", "logs")
KINDS = ("host", "kubernetes", "custom")
PLATFORMS = ("", "linux", "macos", "windows")
MAX_CONFIG = 4000
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,79}$")
_COMP = re.compile(r"^[a-z][a-z0-9_]*(/[A-Za-z0-9_.-]+)?$")


def _c(ctype, name, desc, signals, config, platforms=("linux", "macos", "windows"), tags=("contrib",)):
    return {"type": ctype, "name": name, "desc": desc, "signals": signals, "config": config, "platforms": platforms, "tags": tags}


RECEIVERS = [
    _c("otlp", "OTLP", "Receive OTLP telemetry over gRPC or HTTP.", SIGNALS, "protocols:\n  grpc:\n    endpoint: 0.0.0.0:4317\n  http:\n    endpoint: 0.0.0.0:4318", tags=("core", "contrib", "k8s")),
    _c("hostmetrics", "Host metrics", "Collect CPU, memory, disk, filesystem, network and load metrics.", ("metrics",),
       "collection_interval: 30s\nscrapers:\n  cpu: {}\n  memory: {}\n  disk: {}\n  filesystem: {}\n  network: {}\n  load: {}", tags=("core", "contrib", "k8s")),
    _c("filelog", "File logs", "Read application and system log files.", ("logs",), "include: [/var/log/*.log]\nstart_at: end"),
    _c("prometheus", "Prometheus", "Scrape metrics in Prometheus format.", ("metrics",),
       "config:\n  scrape_configs:\n    - job_name: app\n      scrape_interval: 30s\n      static_configs:\n        - targets: [\"localhost:9090\"]", tags=("core", "contrib", "k8s")),
    _c("kubeletstats", "Kubelet stats", "Node, pod, container and volume metrics from each kubelet.", ("metrics",),
       "collection_interval: 30s\nauth_type: serviceAccount\nendpoint: https://${env:K8S_NODE_NAME}:10250\ninsecure_skip_verify: true", ("linux",), ("contrib", "k8s")),
    _c("k8s_cluster", "Kubernetes cluster", "Cluster-level metrics and entity events from the Kubernetes API.", ("metrics", "logs"),
       "collection_interval: 30s\nauth_type: serviceAccount", ("linux",), ("contrib", "k8s")),
    _c("k8sobjects", "Kubernetes objects", "Kubernetes events and objects as logs.", ("logs",), "objects:\n  - name: events\n    mode: watch", ("linux",), ("contrib", "k8s")),
    _c("journald", "journald", "Read systemd journal entries.", ("logs",), "directory: /var/log/journal\nunits: []", ("linux",)),
    _c("windowseventlog", "Windows Event Log", "Read Windows event log channels.", ("logs",), "channel: application", ("windows",)),
    _c("docker_stats", "Docker stats", "Container CPU, memory, network and block I/O from the Docker API.", ("metrics",), "endpoint: unix:///var/run/docker.sock\ncollection_interval: 30s", ("linux", "macos")),
    _c("postgresql", "PostgreSQL", "PostgreSQL connections, throughput, locks, replication and I/O.", ("metrics",),
       "endpoint: localhost:5432\nusername: ${env:POSTGRESQL_USERNAME}\npassword: ${env:POSTGRESQL_PASSWORD}"),
    _c("mysql", "MySQL", "MySQL / InnoDB throughput, buffer pool, locks and threads.", ("metrics",), "endpoint: localhost:3306\nusername: ${env:MYSQL_USERNAME}\npassword: ${env:MYSQL_PASSWORD}"),
    _c("redis", "Redis", "Redis memory, throughput, hit ratio and evictions.", ("metrics",), "endpoint: localhost:6379"),
    _c("mongodb", "MongoDB", "MongoDB operations, connections, cache and locks.", ("metrics",), "hosts:\n  - endpoint: localhost:27017"),
    _c("nginx", "NGINX", "NGINX connections and requests from stub_status.", ("metrics",), "endpoint: http://localhost:80/status"),
    _c("apache", "Apache", "Apache httpd workers and requests from server-status.", ("metrics",), "endpoint: http://localhost:80/server-status?auto"),
    _c("kafkametrics", "Kafka metrics", "Kafka brokers, topics and consumer-group lag.", ("metrics",), "brokers: [\"localhost:9092\"]\nprotocol_version: 2.0.0\nscrapers: [brokers, topics, consumers]"),
    _c("rabbitmq", "RabbitMQ", "RabbitMQ queues, messages and consumers.", ("metrics",), "endpoint: http://localhost:15672\nusername: ${env:RABBITMQ_USERNAME}\npassword: ${env:RABBITMQ_PASSWORD}"),
    _c("elasticsearch", "Elasticsearch", "Elasticsearch cluster and node health.", ("metrics",), "endpoint: http://localhost:9200"),
    _c("jaeger", "Jaeger", "Receive Jaeger spans.", ("traces",), "protocols:\n  grpc:\n    endpoint: 0.0.0.0:14250\n  thrift_http:\n    endpoint: 0.0.0.0:14268"),
    _c("zipkin", "Zipkin", "Receive Zipkin spans.", ("traces",), "endpoint: 0.0.0.0:9411"),
    _c("syslog", "Syslog", "Receive syslog messages over TCP or UDP.", ("logs",), "tcp:\n  listen_address: 0.0.0.0:54526\nprotocol: rfc5424"),
    _c("httpcheck", "HTTP check", "Probe HTTP endpoints for status and latency.", ("metrics",), "targets:\n  - endpoint: https://example.com\n    method: GET\ncollection_interval: 60s"),
    _c("awscloudwatch", "AWS CloudWatch", "CloudWatch Logs through the AWS SDK.", ("logs",), "region: us-east-1\nlogs:\n  poll_interval: 1m"),
]
PROCESSORS = [
    _c("memory_limiter", "Memory limiter", "Refuse data before the Collector runs out of memory. Put it first.", SIGNALS, "check_interval: 1s\nlimit_percentage: 80\nspike_limit_percentage: 20", tags=("core",)),
    _c("batch", "Batch", "Batch telemetry before export to cut requests.", SIGNALS, "send_batch_size: 8192\ntimeout: 5s", tags=("core",)),
    _c("resourcedetection", "Resource detection", "Add host, cloud and container attributes to the resource.", SIGNALS, "detectors: [env, system]\ntimeout: 5s"),
    _c("k8sattributes", "Kubernetes attributes", "Add pod, namespace, deployment and node attributes.", SIGNALS, "auth_type: serviceAccount\nextract:\n  metadata: [k8s.namespace.name, k8s.pod.name, k8s.deployment.name, k8s.node.name]", ("linux",), ("contrib", "k8s")),
    _c("attributes", "Attributes", "Insert, update, hash or delete attributes (e.g. drop PII).", SIGNALS, "actions:\n  - key: http.request.header.authorization\n    action: delete"),
    _c("filter", "Filter", "Drop telemetry that matches OTTL conditions.", SIGNALS, "error_mode: ignore\ntraces:\n  span:\n    - 'attributes[\"http.route\"] == \"/health\"'"),
    _c("probabilistic_sampler", "Probabilistic sampler", "Keep a percentage of traces.", ("traces", "logs"), "sampling_percentage: 25"),
    _c("transform", "Transform", "Change telemetry with OTTL statements.", SIGNALS, "error_mode: ignore\ntrace_statements:\n  - context: span\n    statements:\n      - set(attributes[\"env\"], \"prod\")"),
]
EXPORTERS = [
    _c("otlphttp", "openlogfire (OTLP/HTTP)", "Send to this openlogfire project.", SIGNALS, "endpoint: {endpoint}\nheaders:\n  authorization: \"Bearer ${env:OPENLOGFIRE_TOKEN}\"", tags=("core",)),
    _c("debug", "Debug", "Print telemetry to the Collector's own log (for testing).", SIGNALS, "verbosity: basic", tags=("core",)),
    _c("file", "File", "Write telemetry to a local file.", SIGNALS, "path: /var/lib/otelcol/out.json"),
    _c("otlp", "OTLP/gRPC (other backend)", "Also send to another OTLP backend.", SIGNALS, "endpoint: other-backend:4317\ntls:\n  insecure: false", tags=("core",)),
]
CATALOG = {"receivers": RECEIVERS, "processors": PROCESSORS, "exporters": EXPORTERS}
BY_TYPE = {sec: {c["type"]: c for c in items} for sec, items in CATALOG.items()}
TEMPLATES = {
    "host": {"name": "Host Collector policy", "receivers": ["otlp", "hostmetrics", "filelog"], "processors": ["memory_limiter", "resourcedetection", "batch"], "exporters": ["otlphttp"]},
    "kubernetes": {"name": "Kubernetes Collector policy", "receivers": ["otlp", "kubeletstats", "k8s_cluster", "k8sobjects"],
                   "processors": ["memory_limiter", "k8sattributes", "batch"], "exporters": ["otlphttp"]},
    "custom": {"name": "Custom Collector policy", "receivers": [], "processors": [], "exporters": ["otlphttp"]},
}


class PolicyError(ValueError):
    status = 422


def template_components(kind: str) -> dict:
    t = TEMPLATES[kind]
    return {sec: [{"type": x, "config": BY_TYPE[sec][x]["config"], "signals": list(BY_TYPE[sec][x]["signals"])} for x in t[sec]] for sec in CATALOG}


def _check_config(text: str, where: str) -> str:
    text = str(text or "").replace("\r\n", "\n").rstrip()
    if len(text) > MAX_CONFIG:
        raise PolicyError(f"{where}: the config is longer than {MAX_CONFIG} characters")
    if "\t" in text:
        raise PolicyError(f"{where}: YAML does not allow tabs; indent with spaces")
    for line in text.split("\n"):
        if line.strip() and not line.lstrip().startswith("#") and ":" not in line and not line.lstrip().startswith("-"):
            raise PolicyError(f"{where}: '{line.strip()[:40]}' is not a 'key: value' or '- item' line")
    return text


def clean_components(raw: dict) -> dict:
    """Validate {receivers|processors|exporters: [{type, config, signals}]}; types must come from the catalog (an optional
    /name suffix allows two of a kind); each receiver and exporter needs at least one signal."""
    out = {}
    for sec in CATALOG:
        seen, items = set(), []
        for x in (raw.get(sec) or [])[:30]:
            t = str(x.get("type") or "")
            base = t.split("/")[0]
            if not _COMP.match(t) or base not in BY_TYPE[sec]:
                raise PolicyError(f"unknown {sec[:-1]} '{t[:40]}'")
            if t in seen:
                raise PolicyError(f"{t} is listed twice; name the second one {base}/2")
            seen.add(t)
            sig = [s for s in (x.get("signals") or BY_TYPE[sec][base]["signals"]) if s in BY_TYPE[sec][base]["signals"]]
            if not sig:
                raise PolicyError(f"{t}: turn on at least one signal")
            items.append({"type": t, "config": _check_config(x.get("config", BY_TYPE[sec][base]["config"]), t), "signals": sig})
        if sec == "processors":  # the order the pipeline runs them: memory_limiter first, batch last
            items.sort(key=lambda x: 0 if x["type"].startswith("memory_limiter") else 2 if x["type"].startswith("batch") else 1)
        out[sec] = items
    if not out["receivers"]:
        raise PolicyError("add a receiver to collect traces, metrics or logs")
    if not out["exporters"]:
        raise PolicyError("add an exporter so the data goes somewhere")
    return out


def _blocks(lines: list[str]) -> list[tuple[str, list[str]]]:
    """Split YAML lines into (key, body lines de-indented) at the shallowest indent; comments and blanks between keys drop."""
    rows = [ln for ln in lines if ln.strip() and not ln.lstrip().startswith("#")]
    if not rows:
        return []
    ind = min(len(ln) - len(ln.lstrip(" ")) for ln in rows)
    out: list[tuple[str, list[str]]] = []
    for ln in lines:
        if ln.strip() and not ln.lstrip().startswith("#") and len(ln) - len(ln.lstrip(" ")) == ind:
            key, _, rest = ln.strip().partition(":")
            out.append((key.strip().strip("'\""), [rest.strip()] if rest.strip() and rest.strip() != "{}" else []))
        elif out:
            out[-1][1].append(ln)
    return [(k, body if body and not body[0].startswith(" ") and len(body) == 1 and ":" not in body[0] else _dedent(body)) for k, body in out]


def _dedent(body: list[str]) -> list[str]:
    rows = [ln for ln in body if ln.strip()]
    ind = min((len(ln) - len(ln.lstrip(" ")) for ln in rows), default=0)
    return [ln[ind:] for ln in body]


def _names(body: list[str]) -> list[str]:
    """A YAML list of component names, flow ([a, b]) or block (- a)."""
    text = " ".join(ln.strip() for ln in body if ln.strip() and not ln.strip().startswith("#"))
    if text.startswith("["):
        return [x.strip().strip("'\"") for x in text.strip("[] ").split(",") if x.strip()]
    return [ln.strip()[1:].strip().strip("'\"") for ln in body if ln.strip().startswith("-")]


def parse_collector_yaml(text: str) -> dict:
    """Import an existing Collector config: its receivers, processors and exporters (by catalog type) with their config
    blocks, and the signals each one is used for in service.pipelines. Our own resource/openlogfire tag is skipped.
    shortcut: indentation-based reader for the block YAML Collector configs use (no anchors or multi-document files);
    swap in a YAML library if real configs need more."""
    text = str(text or "").replace("\r\n", "\n").replace("\t", "  ")
    if len(text) > 200_000:
        raise PolicyError("the config is too large")
    top = dict(_blocks(text.split("\n")))
    if not any(sec in top for sec in CATALOG):
        raise PolicyError("no receivers, processors or exporters found; paste a Collector config")
    used: dict[str, set] = {}
    for sig, body in _blocks(dict(_blocks(top.get("service", []))).get("pipelines", [])):
        base_sig = sig.split("/")[0]
        if base_sig not in SIGNALS:
            continue
        for part, names in _blocks(body):
            for n in _names(names):
                used.setdefault(f"{part}:{n}", set()).add(base_sig)
    comp: dict[str, list] = {}
    for sec in CATALOG:
        items, seen = [], set()
        for name, body in _blocks(top.get(sec, [])):
            if name == "resource/openlogfire":
                continue
            base = name.split("/")[0]
            if base not in BY_TYPE[sec]:
                raise PolicyError(f"{sec[:-1]} '{name[:40]}' is not in the catalog yet")
            if base in seen:
                raise PolicyError(f"two {base} {sec}: the editor keeps one of each type; merge them first")
            seen.add(base)
            sig = sorted(used.get(f"{sec}:{name}", set()), key=SIGNALS.index) or list(BY_TYPE[sec][base]["signals"])
            items.append({"type": base, "config": "\n".join(body).rstrip(), "signals": sig})
        comp[sec] = items
    return clean_components(comp)


def pipelines(comp: dict) -> dict:
    """signal -> {receivers, processors, exporters}, for every signal that has both a receiver and an exporter."""
    out = {}
    for s in SIGNALS:
        r = [x["type"] for x in comp["receivers"] if s in x["signals"]]
        e = [x["type"] for x in comp["exporters"] if s in x["signals"]]
        if r and e:
            out[s] = {"receivers": r, "processors": [x["type"] for x in comp["processors"] if s in x["signals"]], "exporters": e}
    return out


def render(policy: dict, endpoint: str) -> str:
    """The Collector config YAML. A resource processor tags the data with the policy name (for volume by policy)."""
    comp = policy["components"]
    lines = [f"# openlogfire Fleet policy: {policy['name']} (generated; edit the policy, not this file)"]
    for sec in ("receivers", "processors", "exporters"):
        items = list(comp[sec])
        if sec == "processors":
            items.append({"type": "resource/openlogfire", "config": f"attributes:\n  - key: openlogfire.policy\n    value: {json.dumps(policy['name'])}\n    action: upsert"})
        lines.append(f"{sec}:")
        for x in items:
            cfg = x["config"].replace("{endpoint}", endpoint)
            if cfg.strip():
                lines.append(f"  {x['type']}:")
                lines += ["    " + ln for ln in cfg.split("\n")]
            else:
                lines.append(f"  {x['type']}: {{}}")
    lines.append("service:\n  pipelines:")
    for s, p in pipelines(comp).items():
        procs = p["processors"]
        # memory_limiter first, our tag before batch, everything else in the order given
        tagged = [x for x in procs if x.startswith("memory_limiter")] + [x for x in procs if not x.startswith(("memory_limiter", "batch"))] + \
                 ["resource/openlogfire"] + [x for x in procs if x.startswith("batch")]
        lines.append(f"    {s}:")
        lines.append(f"      receivers: [{', '.join(p['receivers'])}]")
        lines.append(f"      processors: [{', '.join(tagged)}]")
        lines.append(f"      exporters: [{', '.join(p['exporters'])}]")
    return "\n".join(lines) + "\n"


def _row(r) -> dict:
    d = dict(r)
    d["components"] = json.loads(d["components"])
    return d


def create(store: Store, project_id: int, name, kind: str, platform: str = "", description: str = "", components: dict | None = None) -> dict:
    name = str(name or "").strip()
    if not _NAME.match(name):
        raise PolicyError("a policy name of 1-80 letters, digits, spaces, dots, dashes or underscores is required")
    kind = kind if kind in KINDS else "custom"
    comp = clean_components(components if components is not None else template_components(kind))
    now = int(time.time())
    with store.catalog() as c:
        if c.execute("SELECT 1 FROM fleet_policies WHERE project_id = ? AND name = ?", (project_id, name)).fetchone():
            raise PolicyError("a policy with that name already exists")
        pid = c.execute("INSERT INTO fleet_policies (project_id, name, kind, platform, description, components, token, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                        (project_id, name, kind, platform if platform in PLATFORMS else "", str(description or "")[:500], json.dumps(comp),
                         "olf_fleet_" + secrets.token_urlsafe(24), now, now)).lastrowid
    return get(store, project_id, pid)


def update(store: Store, project_id: int, policy_id: int, components: dict, description: str | None = None) -> dict | None:
    comp = clean_components(components)
    with store.catalog() as c:
        n = c.execute("UPDATE fleet_policies SET components = ?, description = coalesce(?, description), updated_at = ? WHERE id = ? AND project_id = ?",
                      (json.dumps(comp), str(description)[:500] if description is not None else None, int(time.time()), policy_id, project_id)).rowcount
    return get(store, project_id, policy_id) if n else None


def set_published(store: Store, project_id: int, policy_id: int, on: bool) -> dict | None:
    with store.catalog() as c:
        n = c.execute("UPDATE fleet_policies SET published_at = ? WHERE id = ? AND project_id = ?", (int(time.time()) if on else None, policy_id, project_id)).rowcount
    return get(store, project_id, policy_id) if n else None


def delete(store: Store, project_id: int, policy_id: int) -> bool:
    with store.catalog() as c:
        c.execute("DELETE FROM fleet_policy_fetches WHERE policy_id IN (SELECT id FROM fleet_policies WHERE id = ? AND project_id = ?)", (policy_id, project_id))
        return c.execute("DELETE FROM fleet_policies WHERE id = ? AND project_id = ?", (policy_id, project_id)).rowcount > 0


def get(store: Store, project_id: int, policy_id: int) -> dict | None:
    with store.catalog() as c:
        r = c.execute("SELECT * FROM fleet_policies WHERE id = ? AND project_id = ?", (policy_id, project_id)).fetchone()
    return _row(r) if r else None


def list_all(store: Store, project_id: int, now: float | None = None) -> list[dict]:
    """Policies with their managed Collectors (distinct clients that fetched the config in the last day)."""
    since = int((now or time.time()) - 86400)
    with store.catalog() as c:
        rows = c.execute("SELECT p.*, (SELECT count(*) FROM fleet_policy_fetches f WHERE f.policy_id = p.id AND f.last_at >= ?) AS managed "
                         "FROM fleet_policies p WHERE project_id = ? ORDER BY name", (since, project_id)).fetchall()
    return [_row(r) for r in rows]


def fetch(db_path: str, token: str, client: str, user_agent: str, endpoint: str) -> str | None:
    """The published config for a Collector (None for an unknown or unpublished token); records the fetch."""
    c = sqlite3.connect(db_path, timeout=10)
    c.row_factory = sqlite3.Row
    try:
        r = c.execute("SELECT * FROM fleet_policies WHERE token = ? AND published_at IS NOT NULL", (token,)).fetchone()
        if r is None:
            return None
        now = int(time.time())
        c.execute("INSERT INTO fleet_policy_fetches (policy_id, client, user_agent, first_at, last_at) VALUES (?,?,?,?,?) "
                  "ON CONFLICT (policy_id, client) DO UPDATE SET last_at = excluded.last_at, user_agent = excluded.user_agent",
                  (r["id"], client[:200], user_agent[:300], now, now))
        c.commit()
        return render(_row(r), endpoint)
    finally:
        c.close()
