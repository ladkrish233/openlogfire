FROM python:3.12.11-slim
LABEL org.opencontainers.image.title="openlogfire" \
      org.opencontainers.image.description="Logfire-style observability, free and self-hosted: traces, metrics and logs on SQLite" \
      org.opencontainers.image.source="https://github.com/ladkrish233/openlogfire" \
      org.opencontainers.image.documentation="https://github.com/ladkrish233/openlogfire#readme" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    OTLP_LISTEN_ADDR=0.0.0.0:4318 \
    UI_LISTEN_ADDR=0.0.0.0:8080 \
    DB_PATH=/data/traces.db \
    MALLOC_ARENA_MAX=2

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Install the package, then drop the build copy of the source (it now lives in site-packages). The user and /data are made
# without a recursive chown, which would copy every file into another layer.
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir --no-deps . \
    && rm -rf /app/src /app/pyproject.toml /app/requirements.txt \
    && useradd --create-home --uid 10001 appuser \
    && mkdir -p /data && chown appuser:appuser /data /app

USER appuser

VOLUME ["/data"]

EXPOSE 4318 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3).status == 200 else 1)"]

CMD ["traceviewer", "serve"]
