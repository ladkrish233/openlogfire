"""Metrics integrations: each is an OpenTelemetry Collector receiver that scrapes a service and exports to /v1/metrics here.
``prefix`` is how we tell the data has started arriving (metric names start with it)."""

from __future__ import annotations

CATALOG = [
    {"key": "elasticsearch", "name": "Elasticsearch", "group": "Data stores", "tags": ["Database", "Search"], "prefix": "elasticsearch.",
     "desc": "Elasticsearch cluster and node health (shards, JVM, thread pools, indexing and I/O) from the OpenTelemetry Collector.",
     "receiver": "elasticsearch", "config": "    nodes: [\"_local\"]\n    endpoint: http://localhost:9200  # your Elasticsearch URL\n    collection_interval: 60s"},
    {"key": "memcached", "name": "Memcached", "group": "Data stores", "tags": ["Cache"], "prefix": "memcached.",
     "desc": "Memcached health (hit ratio, evictions, connections and throughput) from the OpenTelemetry Collector.",
     "receiver": "memcached", "config": "    endpoint: localhost:11211  # your Memcached host:port\n    collection_interval: 60s"},
    {"key": "mongodb", "name": "MongoDB", "group": "Data stores", "tags": ["Database", "NoSQL"], "prefix": "mongodb.",
     "desc": "MongoDB server health (operations, connections, cache, locks and replication) from the OpenTelemetry Collector.",
     "receiver": "mongodb", "config": "    hosts:\n      - endpoint: localhost:27017  # your MongoDB host:port\n    collection_interval: 60s"},
    {"key": "mysql", "name": "MySQL", "group": "Data stores", "tags": ["Database", "SQL"], "prefix": "mysql.",
     "desc": "MySQL / InnoDB health (throughput, buffer pool, locks, threads and replication) from the OpenTelemetry Collector.",
     "receiver": "mysql", "config": "    endpoint: localhost:3306  # your MySQL host:port\n    username: ${env:MYSQL_USERNAME}\n    password: ${env:MYSQL_PASSWORD}\n    collection_interval: 60s",
     "pre": "CREATE USER 'monitor'@'%' IDENTIFIED BY '<password>';\nGRANT PROCESS, REPLICATION CLIENT ON *.* TO 'monitor'@'%';"},
    {"key": "postgresql", "name": "PostgreSQL", "group": "Data stores", "tags": ["Database", "SQL"], "prefix": "postgresql.",
     "desc": "PostgreSQL server health (connections, throughput, locks, replication and I/O) from the OpenTelemetry Collector.",
     "receiver": "postgresql", "config": "    endpoint: localhost:5432  # your PostgreSQL host:port\n    username: ${env:POSTGRESQL_USERNAME}\n    password: ${env:POSTGRESQL_PASSWORD}\n    databases: []  # empty = all non-template databases\n    collection_interval: 60s\n    tls:\n      insecure: true  # remove if your server uses TLS",
     "pre": "CREATE USER monitor WITH PASSWORD '<password>';\nGRANT pg_monitor TO monitor;"},
    {"key": "redis", "name": "Redis", "group": "Data stores", "tags": ["Database", "Cache"], "prefix": "redis.",
     "desc": "Server-level Redis health (memory, throughput, hit ratio, evictions, replication) from the OpenTelemetry Collector.",
     "receiver": "redis", "config": "    endpoint: localhost:6379  # your Redis host:port\n    collection_interval: 60s"},
    {"key": "kafka", "name": "Apache Kafka", "group": "Messaging", "tags": ["Queue", "Streaming"], "prefix": "kafka.",
     "desc": "Kafka consumer-group lag, partition replication and broker health, from the OpenTelemetry Collector kafkametrics receiver.",
     "receiver": "kafkametrics", "config": "    brokers: [\"localhost:9092\"]  # your brokers\n    protocol_version: 2.0.0\n    scrapers: [brokers, topics, consumers]\n    collection_interval: 60s"},
    {"key": "rabbitmq", "name": "RabbitMQ", "group": "Messaging", "tags": ["Queue"], "prefix": "rabbitmq.",
     "desc": "RabbitMQ node and queue health (message rates, consumers, connections and resource alarms) from the OpenTelemetry Collector.",
     "receiver": "rabbitmq", "config": "    endpoint: http://localhost:15672  # management API\n    username: ${env:RABBITMQ_USERNAME}\n    password: ${env:RABBITMQ_PASSWORD}\n    collection_interval: 60s"},
    {"key": "apache", "name": "Apache HTTP Server", "group": "Web & proxies", "tags": ["Web Server"], "prefix": "apache.",
     "desc": "Apache httpd worker, connection and request throughput from the OpenTelemetry Collector apache receiver.",
     "receiver": "apache", "config": "    endpoint: http://localhost:80/server-status?auto  # needs mod_status\n    collection_interval: 60s"},
    {"key": "nginx", "name": "NGINX", "group": "Web & proxies", "tags": ["Web Server", "Proxy"], "prefix": "nginx.",
     "desc": "NGINX connections and request throughput from the OpenTelemetry Collector nginx receiver.",
     "receiver": "nginx", "config": "    endpoint: http://localhost:80/status  # needs stub_status\n    collection_interval: 60s"},
]
BY_KEY = {i["key"]: i for i in CATALOG}
TAGS = sorted({t for i in CATALOG for t in i["tags"]})


def collector_config(item: dict, endpoint: str) -> str:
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


def dashboard_panels(item: dict) -> list[dict]:
    """The panels Install creates: every metric of this integration (latest, average, peak) and a chart of their averages."""
    like = f"metric_name LIKE '{item['prefix']}%'"
    return [
        {"title": f"{item['name']} metrics reporting", "kind": "stat", "window": "24h", "sql": f"SELECT count(DISTINCT metric_name) AS metrics FROM metrics WHERE {like}"},
        {"title": "Average per metric", "kind": "bar", "window": "24h", "sql": f"SELECT metric_name, round(avg(scalar_value), 3) AS average FROM metrics WHERE {like} GROUP BY metric_name ORDER BY average DESC LIMIT 20"},
        {"title": "All metrics", "kind": "table", "window": "24h", "sql": f"SELECT metric_name, service_name, round(avg(scalar_value), 3) AS average, round(max(scalar_value), 3) AS peak, count(*) AS points FROM metrics WHERE {like} GROUP BY metric_name, service_name ORDER BY metric_name"},
    ]
