# Deploying openlogfire

One container, SQLite on a volume. No Postgres, Redis, ClickHouse or S3.

## Docker Compose (shared server, like a Langfuse quick start)

```sh
git clone https://github.com/ladkrish233/openlogfire && cd openlogfire
cp .env.example .env          # set OPENLOGFIRE_SECRET_KEY and the OPENLOGFIRE_INIT_* owner
docker compose up -d
```

Open http://127.0.0.1:8080 and sign in with `OPENLOGFIRE_INIT_EMAIL` / `_PASSWORD`. The first start
creates that owner, an organization and a project when the database has no users; later starts
change nothing. Then mint a write token in **Settings > Tokens** (or `docker compose exec traceviewer
openlogfire token create --project <org>/<project>`) and point your apps at it:

```sh
export OPENLOGFIRE_ENDPOINT=http://<host>:4318 OPENLOGFIRE_TOKEN=olf_w_...
```

`docker compose up` refuses to start without `OPENLOGFIRE_SECRET_KEY`. Ports bind to 127.0.0.1 until
you set `BIND_ADDRESS`; publish on other interfaces only behind TLS.

### HTTPS

`docker compose --profile proxy up -d` adds Caddy with automatic certificates. Set in `.env`:
`SITE_ADDRESS=traces.example.com`, `OPENLOGFIRE_PUBLIC_URL=https://traces.example.com`,
`OPENLOGFIRE_COOKIE_SECURE=1`. Ingest (`/v1/traces`) is served on the UI port, so clients use
`https://traces.example.com` as the endpoint. Any other reverse proxy works the same way (forward
`Host`; the viewer checks `Origin` against `OPENLOGFIRE_PUBLIC_URL`).

### Single container, no auth (laptop or one team)

```sh
docker run -d -p 127.0.0.1:8080:8080 -p 127.0.0.1:4318:4318 -v olf-data:/data ghcr.io/ladkrish233/openlogfire:latest
```

## Cloud

Any host that runs one container and keeps a persistent disk works (a VM with compose, Fly.io,
Render, Railway with a volume, ECS with EFS or EBS). Requirements: a volume mounted at `/data`, TLS in
front, one replica. SQLite has one writer, so do not run two instances on the same volume. Cloud Run
without a volume is not suitable (the disk would be lost).

## Backups

The data is `/data/traces.db` (accounts, settings) plus `/data/spans/<project>/<month>.db`. Copy the whole
`/data` volume while the viewer is stopped, or snapshot the disk. A running copy is safe per file with
`sqlite3 <file> ".backup <dest>"`. Continuous replication with Litestream works per database file; we have not
tested it against the shard layout. Test a restore before you rely on it.

## Upgrades

`docker compose pull && docker compose up -d`. A plain `docker run` container: `docker pull` the image, `docker rm -f`
the container and run it again with the same `-v` volume. Storage migrations run on start and back up the old file
first (`traces.db.bak-<time>`). Pin an exact tag (`OPENLOGFIRE_IMAGE=ghcr.io/ladkrish233/openlogfire:0.6.0`) for
production, and read [What's new](reference.md#whats-new) before you move it.

Without Docker: `pip install -U openlogfire`, then restart `openlogfire serve` (or `openlogfire stop` for the background
viewer that `configure()` starts; the next run starts the new version).

## Docker monitoring

The Docker page reads containers, health and logs from the Docker socket, so the viewer has to run in Docker with the
socket mounted. The image does not run as root, so also add the socket's group:

```sh
docker run -d --name openlogfire -p 127.0.0.1:8765:8080 -p 127.0.0.1:4318:4318 -v openlogfire-data:/data \
  -v /var/run/docker.sock:/var/run/docker.sock:ro --group-add $(stat -c %g /var/run/docker.sock) krishna26l/openlogfire
```

On Docker Desktop (Windows, Mac) use `--group-add 0`. Mounting the socket lets the container control Docker (`:ro` does
not limit the API), so keep the ports on `127.0.0.1`, or point `OPENLOGFIRE_DOCKER_SOCKET` at a read-only socket proxy.

## Alongside an existing OpenTelemetry setup

Send to openlogfire and keep your current backend with a Collector fan-out:

```yaml
exporters:
  otlphttp/openlogfire:
    endpoint: https://traces.example.com
    headers: { Authorization: "Bearer olf_w_..." }
service:
  pipelines:
    traces:
      exporters: [otlphttp/existing, otlphttp/openlogfire]
```

## Limits

One node, one writer: measured to about 7,000 spans/s sustained and 5M spans (21 GB) per project with
millisecond list latency on a desktop CPU (`docs/perf/results.md`). Beyond tens of millions of spans or
many writers, add the optional ClickHouse tier (`docs/clickhouse.md`): it keeps a full copy and answers the heavy queries.
