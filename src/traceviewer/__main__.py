"""Command-line entrypoint: ``serve`` and ``cleanup`` subcommands."""

from __future__ import annotations

import argparse
import logging
import os
import threading
from typing import Sequence

from .app import create_app, create_otlp_app
from .config import Config, load_config
from .ingest import Ingestor
from .jobs import purge_jobs
from .store import Store

logger = logging.getLogger("traceviewer")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="traceviewer")
    subparsers = parser.add_subparsers(dest="command", required=True)
    serve = subparsers.add_parser("serve", help="run the OTLP ingest and UI server")
    serve.add_argument("--auth", action="store_true", help="server mode (same as OPENLOGFIRE_AUTH=1)")
    subparsers.add_parser("cleanup", help="apply retention policy to the store (drops old partitions)")
    mig = subparsers.add_parser("migrate-storage", help="move a single-file database onto per-project monthly partitions")
    mig.add_argument("--delete-backup", action="store_true", help="remove the backup once counts are verified")
    subparsers.add_parser("rebuild-rollups", help="recompute the hourly rollup tables from span data")
    cc = subparsers.add_parser("cold-compact", help="move days older than OPENLOGFIRE_HOT_DAYS to Parquet now (needs the [cold] extra)")
    cc.add_argument("--dry-run", action="store_true", help="only list the days and span counts that would move")
    cr = subparsers.add_parser("cold-restore", help="move cold days back from Parquet into SQLite (the rollback)")
    cr.add_argument("--project", type=int, help="only this project id")
    cr.add_argument("--day", help="only this day, YYYY-MM-DD")
    subparsers.add_parser("cold-setup", help="one-time download of DuckDB's sqlite extension so SQL queries can include cold days")
    subparsers.add_parser("clickhouse-backfill", help="copy the spans already stored to ClickHouse (CLICKHOUSE_URL); new spans are copied as they arrive")
    return parser


CLEANUP_INTERVAL_S = 3600


def run_cleanup(config: Config) -> int:
    with Store(config.db_path) as store:
        n = store.cleanup(config.retention_days, config.max_bytes, retention_error_days=config.retention_error_days)
        purge_jobs(store, config.job_ttl_s)
    logger.info("cleanup: deleted %d spans db=%s", n, config.db_path)
    return n


def start_cleanup_loop(config: Config, stop: threading.Event,
                       interval: float = CLEANUP_INTERVAL_S) -> threading.Thread | None:
    """Background retention: only when a limit is configured. Errors are logged, never fatal."""
    # always runs: per-project retention lives in the catalog and expired export jobs need purging

    def loop() -> None:
        while not stop.is_set():
            try:
                run_cleanup(config)
            except Exception:
                logger.exception("cleanup failed; will retry next interval")
            stop.wait(interval)

    t = threading.Thread(target=loop, name="cleanup", daemon=True)
    t.start()
    return t


class UvicornServer:
    """Runs the UI app and the OTLP ingest app (two ports, one Ingestor) until stopped."""

    def __init__(self) -> None:
        self.servers: list = []

    def should_exit(self) -> None:
        for s in self.servers:
            s.should_exit = True

    def serve(self, config: Config) -> None:
        import uvicorn

        ingest = Ingestor(config.db_path, config.ingest_queue_size)
        ui = uvicorn.Server(uvicorn.Config(create_app(config, ingest=ingest), host=config.ui_host,
                                           port=config.ui_port, log_config=None))
        otlp = uvicorn.Server(uvicorn.Config(create_otlp_app(config, ingest), host=config.otlp_host,
                                             port=config.otlp_port, log_config=None))
        self.servers = [ui, otlp]
        stop = threading.Event()
        start_cleanup_loop(config, stop)
        t = threading.Thread(target=otlp.run, name="otlp-server", daemon=True)
        t.start()
        try:
            ui.run()  # main thread: owns signal handling
        finally:
            otlp.should_exit = True
            stop.set()
            t.join(timeout=10)


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


def main(argv: Sequence[str] | None = None, *, server=None) -> int:
    _configure_logging()
    args = build_parser().parse_args(argv)
    if getattr(args, "auth", False):
        os.environ["OPENLOGFIRE_AUTH"] = "1"
    config = load_config()

    if args.command == "serve":
        if config.auth:
            from .admin_cli import bootstrap

            if msg := bootstrap(config.db_path):
                print(msg)
        (server or UvicornServer()).serve(config)
        return 0

    if args.command == "cleanup":
        run_cleanup(config)
        return 0

    if args.command == "migrate-storage":
        with Store(config.db_path, delete_backup=args.delete_backup) as store:
            print(store.migration or "already on the partitioned layout; nothing to do")
        return 0

    if args.command == "rebuild-rollups":
        with Store(config.db_path) as store:
            print(f"rebuilt {store.rebuild_rollups()} rollup rows")
        return 0

    if args.command == "cold-setup":
        from . import coldquery, coldstore
        if not coldstore.available():
            print('the cold tier needs DuckDB and PyArrow: pip install "openlogfire[cold]"')
            return 1
        coldquery.setup()
        print("ready: SQL queries now include cold days (works offline from here on)")
        return 0

    if args.command == "cold-compact":
        from . import coldstore
        if not coldstore.available():
            print('the cold tier needs DuckDB and PyArrow: pip install "openlogfire[cold]"')
            return 1
        with Store(config.db_path) as store:
            if args.dry_run:
                todo = coldstore.plan(store)
                for pid, day, n in todo:
                    print(f"project {pid}  {day}  {n} spans")
                print(f"{len(todo)} day(s), {sum(n for *_, n in todo)} spans would move (days older than {coldstore.hot_days()}); nothing changed")
                return 0
            print(f"moved {coldstore.compact(store, max_days=10_000)} spans to Parquet (days older than {coldstore.hot_days()})")
        return 0

    if args.command == "clickhouse-backfill":
        from . import chstore
        if not chstore.enabled():
            print("set CLICKHOUSE_URL first, for example http://openlogfire:secret@clickhouse:8123/openlogfire")
            return 1
        with Store(config.db_path) as store:
            print(f"copied {chstore.backfill(store)} spans to ClickHouse")
        return 0

    if args.command == "cold-restore":
        from . import coldstore
        if not coldstore.available():
            print('restoring needs DuckDB and PyArrow: pip install "openlogfire[cold]"')
            return 1
        with Store(config.db_path) as store:
            print(f"restored {coldstore.restore(store, args.project, args.day)} spans into SQLite")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
