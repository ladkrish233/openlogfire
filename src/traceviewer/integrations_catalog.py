"""Metrics integrations: each is an OpenTelemetry Collector receiver that scrapes a service and exports to /v1/metrics here.
``prefix`` is how we tell the data has started arriving (metric names start with it)."""

from __future__ import annotations

CATALOG = [
    {"key": "elasticsearch", "name": "Elasticsearch", "group": "Data stores", "tags": ["Database", "Search"], "prefix": "elasticsearch.",
     "desc": "Elasticsearch cluster and node health (shards, JVM, thread pools, indexing and I/O) from the OpenTelemetry Collector.",
     "receiver": "elasticsearch", "config": "    nodes: [\"_local\"]\n    endpoint: http://localhost:9200  # your Elasticsearch URL\n    collection_interval: 60s", "alerts": [("Elasticsearch unassigned shards", "above:elasticsearch.cluster.shards:0:state=unassigned"), ("Elasticsearch JVM heap above 90%", "ratio:jvm.memory.heap.used:jvm.memory.heap.max:0.9")]},
    {"key": "memcached", "name": "Memcached", "group": "Data stores", "tags": ["Cache"], "prefix": "memcached.",
     "desc": "Memcached health (hit ratio, evictions, connections and throughput) from the OpenTelemetry Collector.",
     "receiver": "memcached", "config": "    endpoint: localhost:11211  # your Memcached host:port\n    collection_interval: 60s", "alerts": [("Memcached evictions", "inc:memcached.evictions")]},
    {"key": "mongodb", "name": "MongoDB", "group": "Data stores", "tags": ["Database", "NoSQL"], "prefix": "mongodb.",
     "desc": "MongoDB server health (operations, connections, cache, locks and replication) from the OpenTelemetry Collector.",
     "receiver": "mongodb", "config": "    hosts:\n      - endpoint: localhost:27017  # your MongoDB host:port\n    collection_interval: 60s", "alerts": [("MongoDB connections above 1000", "above:mongodb.connection.count:1000")]},
    {"key": "mysql", "name": "MySQL", "group": "Data stores", "tags": ["Database", "SQL"], "prefix": "mysql.",
     "desc": "MySQL / InnoDB health (throughput, buffer pool, locks, threads and replication) from the OpenTelemetry Collector.",
     "receiver": "mysql", "config": "    endpoint: localhost:3306  # your MySQL host:port\n    username: ${env:MYSQL_USERNAME}\n    password: ${env:MYSQL_PASSWORD}\n    collection_interval: 60s",
     "pre": "CREATE USER 'monitor'@'%' IDENTIFIED BY '<password>';\nGRANT PROCESS, REPLICATION CLIENT ON *.* TO 'monitor'@'%';", "alerts": [("MySQL connection errors", "inc:mysql.connection.errors"), ("MySQL row lock waits", "inc:mysql.row_locks")]},
    {"key": "postgresql", "name": "PostgreSQL", "group": "Data stores", "tags": ["Database", "SQL"], "prefix": "postgresql.",
     "desc": "PostgreSQL server health (connections, throughput, locks, replication and I/O) from the OpenTelemetry Collector.",
     "receiver": "postgresql", "config": "    endpoint: localhost:5432  # your PostgreSQL host:port\n    username: ${env:POSTGRESQL_USERNAME}\n    password: ${env:POSTGRESQL_PASSWORD}\n    databases: []  # empty = all non-template databases\n    collection_interval: 60s\n    tls:\n      insecure: true  # remove if your server uses TLS",
     "pre": "CREATE USER monitor WITH PASSWORD '<password>';\nGRANT pg_monitor TO monitor;", "alerts": [("PostgreSQL deadlocks", "inc:postgresql.deadlocks"), ("PostgreSQL connections above 90% of max", "ratio:postgresql.backends:postgresql.connection.max:0.9")]},
    {"key": "redis", "name": "Redis", "group": "Data stores", "tags": ["Database", "Cache"], "prefix": "redis.",
     "desc": "Server-level Redis health (memory, throughput, hit ratio, evictions, replication) from the OpenTelemetry Collector.",
     "receiver": "redis", "config": "    endpoint: localhost:6379  # your Redis host:port\n    collection_interval: 60s\n    metrics:\n      redis.maxmemory:  # off by default; the memory alert compares used memory with it\n        enabled: true", "alerts": [("Redis evicting keys", "inc:redis.keys.evicted"), ("Redis rejected connections", "inc:redis.connections.rejected"), ("Redis memory above 90% of maxmemory", "ratio:redis.memory.used:redis.maxmemory:0.9")]},
    {"key": "kafka", "name": "Apache Kafka", "group": "Messaging", "tags": ["Queue", "Streaming"], "prefix": "kafka.",
     "desc": "Kafka consumer-group lag, partition replication and broker health, from the OpenTelemetry Collector kafkametrics receiver.",
     "receiver": "kafkametrics", "config": "    brokers: [\"localhost:9092\"]  # your brokers\n    protocol_version: 2.0.0\n    scrapers: [brokers, topics, consumers]\n    collection_interval: 60s", "alerts": [("Kafka consumer lag above 10000", "above:kafka.consumer_group.lag:10000")]},
    {"key": "rabbitmq", "name": "RabbitMQ", "group": "Messaging", "tags": ["Queue"], "prefix": "rabbitmq.",
     "desc": "RabbitMQ node and queue health (message rates, consumers, connections and resource alarms) from the OpenTelemetry Collector.",
     "receiver": "rabbitmq", "config": "    endpoint: http://localhost:15672  # management API\n    username: ${env:RABBITMQ_USERNAME}\n    password: ${env:RABBITMQ_PASSWORD}\n    collection_interval: 60s", "alerts": [("RabbitMQ messages piling up", "above:rabbitmq.message.current:10000")]},
    {"key": "apache", "name": "Apache HTTP Server", "group": "Web & proxies", "tags": ["Web Server"], "prefix": "apache.",
     "desc": "Apache httpd worker, connection and request throughput from the OpenTelemetry Collector apache receiver.",
     "receiver": "apache", "config": "    endpoint: http://localhost:80/server-status?auto  # needs mod_status\n    collection_interval: 60s", "alerts": [("Apache load average above 4", "above:apache.load.1:4")]},
    {"key": "nginx", "name": "NGINX", "group": "Web & proxies", "tags": ["Web Server", "Proxy"], "prefix": "nginx.",
     "desc": "NGINX connections and request throughput from the OpenTelemetry Collector nginx receiver.",
     "receiver": "nginx", "config": "    endpoint: http://localhost:80/status  # needs stub_status\n    collection_interval: 60s", "alerts": [("NGINX active connections above 1000", "above:nginx.connections_current:1000:state=active")]},
    {"key": "cassandra", "name": "Apache Cassandra", "group": "Data stores", "tags": ["Database", "NoSQL", "Java"], "prefix": "cassandra.", "beta": True,
     "desc": "Cassandra client request latency, errors, compaction, storage load and JVM health, gathered over JMX by the OpenTelemetry JMX Metrics Gatherer.",
     "receiver": "jmx", "config": "    jar_path: /opt/opentelemetry-jmx-metrics.jar  # download from opentelemetry-java-contrib releases\n    endpoint: localhost:7199  # Cassandra JMX port\n    target_system: cassandra,jvm\n    collection_interval: 60s",
     "alerts": [("Cassandra client request errors", "inc:cassandra.client.request.error.count"), ("Cassandra pending compactions above 100", "above:cassandra.compaction.tasks.pending:100")]},
    {"key": "activemq", "name": "ActiveMQ", "group": "Messaging", "tags": ["Queue", "Messaging", "Java"], "prefix": "activemq.", "beta": True,
     "desc": "ActiveMQ broker memory and disk usage, pending messages, enqueue/dequeue throughput, connections and JVM health, gathered over JMX by the OpenTelemetry JMX Metrics Gatherer.",
     "receiver": "jmx", "config": "    jar_path: /opt/opentelemetry-jmx-metrics.jar\n    endpoint: localhost:1099  # ActiveMQ JMX port\n    target_system: activemq,jvm\n    collection_interval: 60s",
     "alerts": [("ActiveMQ memory usage above 80%", "above:activemq.memory.usage:80"), ("ActiveMQ disk store above 80%", "above:activemq.disk.store_usage:80")]},
    {"key": "tomcat", "name": "Apache Tomcat", "group": "Web & proxies", "tags": ["Web Server", "Java"], "prefix": "tomcat.", "beta": True,
     "desc": "Tomcat request throughput, errors, processing time, thread-pool saturation, sessions and JVM health, gathered over JMX by the OpenTelemetry JMX Metrics Gatherer.",
     "receiver": "jmx", "config": "    jar_path: /opt/opentelemetry-jmx-metrics.jar\n    endpoint: localhost:9010  # Tomcat JMX port (CATALINA_OPTS -Dcom.sun.management.jmxremote.port)\n    target_system: tomcat,jvm\n    collection_interval: 60s",
     "alerts": [("Tomcat request errors", "inc:tomcat.errors")]},
    {"key": "fastapi", "name": "FastAPI", "group": "Web & proxies", "tags": ["Python", "Web framework", "OpenTelemetry"], "prefix": "http.server.", "beta": True,
     "scope": "opentelemetry.instrumentation.fastapi",
     "desc": "HTTP, exception, validation and latency telemetry from FastAPI applications, through the OpenTelemetry FastAPI instrumentation.",
     "code": "pip install logfire[fastapi]\n\nimport logfire\nfrom fastapi import FastAPI\n\napp = FastAPI()\nlogfire.configure(send_to_logfire=False)  # export with OTEL_EXPORTER_OTLP_ENDPOINT={endpoint}\nlogfire.instrument_fastapi(app)",
     "alerts": [("FastAPI requests slower than 1s", "above:http.server.request.duration:1")]},
    {"key": "haproxy", "name": "HAProxy", "group": "Web & proxies", "tags": ["Proxy", "Load Balancer"], "prefix": "haproxy.", "beta": True,
     "desc": "HAProxy frontend and backend health: request and session throughput, connection rates, errors, queueing and traffic, from the OpenTelemetry Collector haproxy receiver.",
     "receiver": "haproxy", "config": "    endpoint: http://localhost:8404/stats  # the stats page (stats enable)\n    collection_interval: 60s",
     "alerts": [("HAProxy request errors", "inc:haproxy.requests.errors"), ("HAProxy connection errors", "inc:haproxy.connections.errors")]},
    {"key": "flink", "name": "Apache Flink", "group": "Infrastructure", "tags": ["Compute", "Streaming", "Big Data"], "prefix": "flink.", "beta": True,
     "desc": "Apache Flink job, task and JVM health: checkpoints, restarts, record throughput and heap, from the OpenTelemetry Collector flinkmetrics receiver.",
     "receiver": "flinkmetrics", "config": "    endpoint: http://localhost:8081  # the JobManager REST API\n    collection_interval: 60s",
     "alerts": [("Flink job restarts", "inc:flink.job.restart.count")]},
    {"key": "spark", "name": "Apache Spark", "group": "Infrastructure", "tags": ["Compute", "Big Data"], "prefix": "spark.", "beta": True,
     "desc": "Apache Spark driver, executor and stage health: jobs, tasks, garbage collection, shuffle and disk spill from the OpenTelemetry Collector apachespark receiver.",
     "receiver": "apachespark", "config": "    endpoint: http://localhost:4040  # the Spark UI / REST API\n    collection_interval: 60s",
     "alerts": [("Spark disk spill", "inc:spark.stage.disk.spilled")]},
    {"key": "dagster", "name": "Dagster", "group": "Infrastructure", "tags": ["Workflow orchestration", "Data pipelines", "Assets"], "prefix": "dagster_", "beta": True,
     "desc": "Dagster run, daemon, queue, schedule, sensor, asset and code-location health from a Prometheus exporter.",
     "receiver": "prometheus", "config": "    config:\n      scrape_configs:\n        - job_name: dagster\n          scrape_interval: 60s\n          static_configs:\n            - targets: [\"localhost:9000\"]  # your Dagster Prometheus exporter"},
    {"key": "nvidia", "name": "NVIDIA GPUs", "group": "Infrastructure", "tags": ["GPU", "CUDA", "Kubernetes", "Hardware"], "prefix": "DCGM_FI_", "beta": True,
     "desc": "NVIDIA GPU utilization, framebuffer memory, thermals, power and inventory from DCGM Exporter.",
     "receiver": "prometheus", "config": "    config:\n      scrape_configs:\n        - job_name: dcgm\n          scrape_interval: 30s\n          static_configs:\n            - targets: [\"localhost:9400\"]  # dcgm-exporter",
     "alerts": [("GPU temperature above 85C", "above:DCGM_FI_DEV_GPU_TEMP:85"), ("GPU XID errors", "above:DCGM_FI_DEV_XID_ERRORS:0")]},
    {"key": "prefect", "name": "Prefect", "group": "Infrastructure", "tags": ["Workflow orchestration", "Data pipelines", "Python"], "prefix": "prefect_", "beta": True,
     "desc": "Prefect flow runs, failures, deployments, work pools and work queues from the official Prometheus exporter.",
     "receiver": "prometheus", "config": "    config:\n      scrape_configs:\n        - job_name: prefect\n          scrape_interval: 60s\n          static_configs:\n            - targets: [\"localhost:8000\"]  # prometheus-prefect-exporter"},
    {"key": "prometheus", "name": "Prometheus", "group": "Infrastructure", "tags": ["Metrics", "Collector", "Monitoring"], "prefix": "prometheus_", "beta": True,
     "desc": "Prometheus pipeline health from its own self-metrics: sample ingestion, active series, rule and scrape failures, and remote-write backlog.",
     "receiver": "prometheus", "config": "    config:\n      scrape_configs:\n        - job_name: prometheus\n          scrape_interval: 60s\n          static_configs:\n            - targets: [\"localhost:9090\"]  # Prometheus itself",
     "alerts": [("Prometheus rule evaluation failures", "inc:prometheus_rule_evaluation_failures_total"), ("Prometheus remote-write failures", "inc:prometheus_remote_storage_samples_failed_total")]},
    {"key": "ray", "name": "Ray", "group": "Infrastructure", "tags": ["Distributed compute", "Machine learning", "Model serving"], "prefix": "ray_", "beta": True,
     "desc": "Ray cluster, task, actor, object store, Serve, Data and Train metrics from Ray's Prometheus endpoint.",
     "receiver": "prometheus", "config": "    config:\n      scrape_configs:\n        - job_name: ray\n          scrape_interval: 30s\n          static_configs:\n            - targets: [\"localhost:8080\"]  # ray start --metrics-export-port=8080"},
    {"key": "runs_on", "name": "RunsOn", "group": "Infrastructure", "tags": ["CI", "GitHub Actions", "AWS", "Runners"], "prefix": "runs_on_", "beta": True,
     "desc": "GitHub Actions jobs, queueing, cost and runner resources from RunsOn Flex and Fleet.",
     "about": "Track CI reliability and cost across RunsOn Flex and Fleet. Use runner telemetry to find queueing bottlenecks and rightsize CPU, memory, storage and network capacity by workflow.",
     "stale_name": "No RunsOn control-plane telemetry",
     "steps": [
         ("Configure RunsOn with Terraform or OpenTofu", "Use RunsOn v3.5.0 or later. Set the endpoint to the OTLP base URL without /v1/traces, /v1/metrics or /v1/logs. When login is on, use a write token; RunsOn copies it into runner configuration, so keep it in your secret store. Delta export makes counters easy to alert on.",
          'otel_exporter_endpoint    = "{endpoint}"\notel_exporter_headers     = "authorization=Bearer <write token>"\notel_exporter_temporality = "delta"\notel_logs_enabled         = true\notel_traces_enabled       = true'),
         ("Or use CloudFormation for a Flex stack", "For an existing CloudFormation-managed Flex stack, set these parameters instead. Supply the header as a protected stack parameter.",
          'OtelExporterEndpoint: "{endpoint}"\nOtelExporterHeaders: "authorization=Bearer <write token>"\nOtelExporterTemporality: "delta"'),
         ("Enable host telemetry on Flex runners", "Add the otel runner extra to each Flex label or pool runner whose CPU, memory, disk and network you want on the Runner Resources dashboard, or add otel to the module's mandatory_extras. Control-plane metrics do not need it.",
          "jobs:\n  build:\n    runs-on: runs-on=${{ github.run_id }}/runner=2cpu-linux-x64/extras=otel"),
         ("Enable host telemetry on Fleet runners", "Fleet workflows cannot opt in per job. Add otel to the Terraform runner definition so every fleet using that runner exports host telemetry.",
          'runners = {\n  linux-small = {\n    # Keep the rest of the runner definition here.\n    extras = ["otel"]\n  }\n}'),
         ("Verify telemetry", "Run a workflow and let it finish, then look for runs_on_jobs_total and system.cpu.utilization in Metrics. Flex exports workflow step spans; Fleet does not.", ""),
     ],
     "dashboards": [
         ("RunsOn Operations", "Jobs, queueing, provisioning, pools, Spot capacity and cost estimates from the RunsOn Flex and Fleet control planes.", [
             {"title": "Jobs by status", "kind": "bar", "window": "24h", "sql": "SELECT coalesce(json_extract(attributes, '$.status'), 'unknown') AS status, sum(scalar_value) AS jobs FROM metrics WHERE metric_name = 'runs_on_jobs_total' GROUP BY status ORDER BY jobs DESC"},
             {"title": "Jobs in progress", "kind": "stat", "window": "1h", "sql": "SELECT max(scalar_value) AS jobs FROM metrics WHERE metric_name = 'runs_on_jobs_in_progress'"},
             {"title": "Runner instances by state", "kind": "bar", "window": "1h", "sql": "SELECT coalesce(json_extract(attributes, '$.state'), 'unknown') AS state, max(scalar_value) AS instances FROM metrics WHERE metric_name = 'runs_on_runner_instances' GROUP BY state"},
             {"title": "Provisioning failures by stage", "kind": "bar", "window": "24h", "sql": "SELECT coalesce(json_extract(attributes, '$.provisioning_stage'), 'unknown') AS stage, sum(scalar_value) AS failures FROM metrics WHERE metric_name = 'runs_on_provisioning_failures_total' GROUP BY stage ORDER BY failures DESC"},
             {"title": "Pool instances by state", "kind": "table", "window": "1h", "sql": "SELECT json_extract(attributes, '$.pool_name') AS pool, json_extract(attributes, '$.state') AS state, max(scalar_value) AS instances FROM metrics WHERE metric_name = 'runs_on_pool_instances' GROUP BY pool, state ORDER BY pool"},
             {"title": "Spot circuit breaker", "kind": "stat", "window": "1h", "sql": "SELECT max(scalar_value) AS active FROM metrics WHERE metric_name = 'runs_on_spot_circuit_breaker_active'"},
             {"title": "Pool cost per hour (USD)", "kind": "stat", "window": "1h", "sql": "SELECT round(sum(scalar_value), 2) AS usd_per_hour FROM (SELECT max(scalar_value) AS scalar_value FROM metrics WHERE metric_name = 'runs_on_pool_estimated_cost_usd_per_hour' GROUP BY attributes)"},
         ]),
         ("RunsOn Runner Resources", "CPU, memory, filesystem, disk and network of RunsOn runners, from the runner's OpenTelemetry (extras=otel).", [
             {"title": "CPU utilization (peak)", "kind": "stat", "window": "24h", "sql": "SELECT round(max(scalar_value) * 100, 1) AS cpu_pct FROM metrics WHERE metric_name = 'system.cpu.utilization' AND service_name = 'runs-on-agent'"},
             {"title": "Memory utilization (peak)", "kind": "stat", "window": "24h", "sql": "SELECT round(max(scalar_value) * 100, 1) AS mem_pct FROM metrics WHERE metric_name = 'system.memory.utilization' AND service_name = 'runs-on-agent' AND json_extract(attributes, '$.state') = 'used'"},
             {"title": "Filesystem utilization by mount", "kind": "bar", "window": "24h", "sql": "SELECT json_extract(attributes, '$.mountpoint') AS mount, round(max(scalar_value) * 100, 1) AS used_pct FROM metrics WHERE metric_name = 'system.filesystem.utilization' AND service_name = 'runs-on-agent' GROUP BY mount"},
             {"title": "Runner host metrics", "kind": "table", "window": "24h", "sql": "SELECT metric_name, round(avg(scalar_value), 3) AS average, round(max(scalar_value), 3) AS peak, count(*) AS points FROM metrics WHERE service_name = 'runs-on-agent' AND metric_name LIKE 'system.%' GROUP BY metric_name ORDER BY metric_name"},
         ]),
     ],
     "alerts": [("RunsOn Spot circuit breaker active", "above:runs_on_spot_circuit_breaker_active:0", "off"),
                ("RunsOn provisioning failures", "above:runs_on_provisioning_failures_total:0", "off"),
                ("RunsOn pool instances in error state", "above:runs_on_pool_instances:0:state=error", "off"),
                ("RunsOn cost estimate coverage is low", "below:runs_on_job_cost_estimate_coverage:0.9", "off")]},
    {"key": "telegraf", "name": "Telegraf", "group": "Infrastructure", "tags": ["Metrics", "Collector", "Agent"], "prefix": "internal_", "beta": True,
     "desc": "Telegraf agent health from its internal self-metrics: metrics gathered and written, write and gather errors, dropped points and output buffer saturation.",
     "receiver": "prometheus", "config": "    config:\n      scrape_configs:\n        - job_name: telegraf\n          scrape_interval: 60s\n          static_configs:\n            - targets: [\"localhost:9273\"]  # [[inputs.internal]] + [[outputs.prometheus_client]]",
     "alerts": [("Telegraf gather errors", "inc:internal_agent_gather_errors"), ("Telegraf dropped metrics", "inc:internal_write_metrics_dropped")]},
    {"key": "zookeeper", "name": "ZooKeeper", "group": "Infrastructure", "tags": ["Coordination", "Distributed Systems"], "prefix": "zookeeper.", "beta": True,
     "desc": "Apache ZooKeeper ensemble health: connections, request latency, watches and znodes, packet throughput, followers and file descriptors, from the OpenTelemetry Collector zookeeper receiver.",
     "receiver": "zookeeper", "config": "    endpoint: localhost:2181  # needs 4lw.commands.whitelist=mntr\n    collection_interval: 60s",
     "alerts": [("ZooKeeper max latency above 500 ms", "above:zookeeper.latency.max:500")]},
]
GROUPS = ("Data stores", "Messaging", "Web & proxies", "Infrastructure")
CATALOG.sort(key=lambda i: (GROUPS.index(i["group"]), i["name"].lower()))
BY_KEY = {i["key"]: i for i in CATALOG}
_LOGOS = __import__("pathlib").Path(__file__).parent / "static" / "logos"
for _i in CATALOG:  # a brand logo when one ships with openlogfire (static/logos), else the page shows the initial
    _i["logo"] = f"/static/logos/{_i['key']}.svg" if (_LOGOS / f"{_i['key']}.svg").exists() else ""
TAGS = sorted({t for i in CATALOG for t in i["tags"]}, key=str.lower)


def collector_config(item: dict, endpoint: str) -> str:
    if "receiver" not in item:  # an SDK integration (FastAPI): its "code" is shown instead
        return ""
    return f"""receivers:
  {item['receiver']}:
{item['config']}

exporters:
  otlphttp/openlogfire:
    endpoint: {endpoint}
    # headers:
    #   authorization: "Bearer ${{env:OPENLOGFIRE_TOKEN}}"  # needed once login is on; use a write token

service:
  pipelines:
    metrics:
      receivers: [{item['receiver']}]
      exporters: [otlphttp/openlogfire]
"""


def alert_rules(item: dict) -> list[dict]:
    """The alerts Install creates: "stopped reporting" plus the item's own. A rule fires when its query returns rows.
    Specs: ``inc:<metric>`` (a counter went up), ``above:<metric>:<limit>[:k=v]`` (peak over a limit, optionally for one
    attribute value), ``below:<metric>:<limit>`` (low under a limit), ``ratio:<a>:<b>:<limit>`` (a / b over a limit). A third tuple item "off"
    installs the rule switched off (Logfire's "Off by default": useful while chasing a problem, noisy otherwise)."""
    p = item["prefix"].replace("'", "''")
    rules = [{"name": item.get("stale_name") or f"{item['name']} stopped reporting", "sql_window": "1h",
              "desc": f"No {item['name']} metrics arrived in the last hour: the collector stopped, its export is misconfigured, or {item['name']} is down.",
              "sql": f"SELECT 'no {item['name']} metrics in the last hour' AS problem WHERE NOT EXISTS (SELECT 1 FROM metrics WHERE metric_name LIKE '{p}%')", "off": False}]
    for name, spec, *flags in item.get("alerts", []):
        kind, _, rest = spec.partition(":")
        parts = rest.split(":")
        m = parts[0].replace("'", "''")
        if kind == "inc":
            desc = f"{m} went up during the last hour."
            sql = (f"SELECT service_name, max(scalar_value) - min(scalar_value) AS increase FROM metrics WHERE metric_name = '{m}' "
                   "GROUP BY service_name HAVING increase > 0")
        elif kind == "above":
            cond = ""
            if len(parts) > 2:
                k, _, v = parts[2].partition("=")
                cond = f" AND json_extract(attributes, '$.\"{k}\"') = '{v}'"
            sql = f"SELECT service_name, max(scalar_value) AS peak FROM metrics WHERE metric_name = '{m}'{cond} GROUP BY service_name HAVING peak > {float(parts[1])}"
            desc = f"{m}{' (' + parts[2] + ')' if len(parts) > 2 else ''} went above {parts[1]} during the last hour."
        elif kind == "below":
            desc = f"{m} dropped below {parts[1]} during the last hour."
            sql = f"SELECT service_name, min(scalar_value) AS low FROM metrics WHERE metric_name = '{m}' GROUP BY service_name HAVING low < {float(parts[1])}"
        else:  # ratio
            b = parts[1].replace("'", "''")
            desc = f"{m} is above {float(parts[2]) * 100:g}% of {parts[1]}."
            sql = (f"SELECT service_name, max(CASE WHEN metric_name = '{m}' THEN scalar_value END) / max(CASE WHEN metric_name = '{b}' THEN scalar_value END) AS ratio "
                   f"FROM metrics WHERE metric_name IN ('{m}', '{b}') GROUP BY service_name HAVING ratio > {float(parts[2])}")
        rules.append({"name": name, "sql_window": "1h", "sql": sql, "off": "off" in flags, "desc": desc})
    return rules


def dashboards(item: dict) -> list[tuple[str, str, list[dict]]]:
    """(name, description, panels) of each dashboard Install adds; the first one marks the integration as installed."""
    return item.get("dashboards") or [(f"{item['name']} health", f"Every {item['name']} metric: how many report, their averages and peaks.", dashboard_panels(item))]


def dashboard_panels(item: dict) -> list[dict]:
    """The panels Install creates: every metric of this integration (latest, average, peak) and a chart of their averages."""
    like = f"metric_name LIKE '{item['prefix']}%'"
    return [
        {"title": f"{item['name']} metrics reporting", "kind": "stat", "window": "24h", "sql": f"SELECT count(DISTINCT metric_name) AS metrics FROM metrics WHERE {like}"},
        {"title": "Average per metric", "kind": "bar", "window": "24h", "sql": f"SELECT metric_name, round(avg(scalar_value), 3) AS average FROM metrics WHERE {like} GROUP BY metric_name ORDER BY average DESC LIMIT 20"},
        {"title": "All metrics", "kind": "table", "window": "24h", "sql": f"SELECT metric_name, service_name, round(avg(scalar_value), 3) AS average, round(max(scalar_value), 3) AS peak, count(*) AS points FROM metrics WHERE {like} GROUP BY metric_name, service_name ORDER BY metric_name"},
    ]
