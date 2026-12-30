"""`openlogfire auth | init | wizard | serve | status | stop | open` and the server-side admin commands."""

from __future__ import annotations

import argparse
import os
import sys
import webbrowser
from collections.abc import Sequence

from openlogfire import _viewer


def _status() -> tuple[bool, dict | None]:
    state = _viewer.read_state()
    pid = _viewer.healthz_pid(state["ui_port"]) if state else None
    return pid is not None, ({**state, "pid": pid} if state and pid is not None else state)


def _tenancy(cmd: str, args) -> int:
    from traceviewer import admin_cli
    from traceviewer.tenancy import Conflict

    db = os.environ.get("DB_PATH") or str(_viewer._dir() / "traces.db")  # same default as `serve`
    try:
        if cmd == "admin":
            print(admin_cli.admin_create(db, args.email, args.org))
        elif cmd == "project" and args.sub == "retention":
            print(admin_cli.project_retention(db, args.project, args.days, args.error_days, args.max_bytes))
        elif cmd == "project":
            print(admin_cli.project_create(db, args.org, args.name))
        else:
            print(admin_cli.token_create(db, args.project, args.read, args.name))
    except Conflict as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="openlogfire")
    from traceviewer import __version__
    p.add_argument("--version", action="version", version=f"openlogfire {__version__}")
    sub = p.add_subparsers(dest="command", required=True)
    au = sub.add_parser("auth", help="choose the viewer to send to (a server address, or none for the one on this machine)")
    au.add_argument("url", nargs="?", help="e.g. https://logs.example.com")
    it = sub.add_parser("init", help="connect this directory to a project: sign in, pick or create it, save its write token in .logfire/")
    wz = sub.add_parser("wizard", help="auth + init, then hand the code changes to Claude Code or Codex")
    wz.add_argument("url", nargs="?", help="viewer address (default: the one `auth` saved, else this machine)")
    for x in (it, wz):
        x.add_argument("--data-dir", default=".logfire", help="where to save the credentials (default: .logfire, as Logfire)")
    it.add_argument("--url", help="viewer address (default: the one `auth` saved, else this machine)")
    sv = sub.add_parser("serve", help="run the viewer in the foreground (like `traceviewer serve`)")
    sv.add_argument("--auth", action="store_true", help="server mode: login, organizations, projects, tokens (= OPENLOGFIRE_AUTH=1)")
    ad = sub.add_parser("admin", help="server mode accounts").add_subparsers(dest="sub", required=True)
    ac = ad.add_parser("create", help="create a user and a first organization (password prompt, or OPENLOGFIRE_ADMIN_PASSWORD)")
    ac.add_argument("--email", required=True)
    ac.add_argument("--org", help="organization name (default: the email's local part)")
    pj = sub.add_parser("project", help="projects").add_subparsers(dest="sub", required=True)
    pc = pj.add_parser("create", help="create a project in an organization")
    pc.add_argument("name")
    pc.add_argument("--org", default="local", help="organization slug (default: local)")
    pr = pj.add_parser("retention", help="keep a project's data for N days (errors for M days), under a byte cap")
    pr.add_argument("project", help="<org-slug>/<project-slug>")
    pr.add_argument("--days", type=int)
    pr.add_argument("--error-days", type=int, help="keep error traces at least this long (>= --days)")
    pr.add_argument("--max-bytes", type=int, help="cap the project's on-disk size in bytes (oldest shards dropped first)")
    tk = sub.add_parser("token", help="API tokens").add_subparsers(dest="sub", required=True)
    tc = tk.add_parser("create", help="print a new write (default) or read token")
    tc.add_argument("--project", required=True, help="<org-slug>/<project-slug>")
    tc.add_argument("--read", action="store_true", help="read token instead of write token")
    tc.add_argument("--name", default="", help="label shown in the token list")
    mg = sub.add_parser("migrate-storage", help="move a single-file database onto per-project monthly partitions (also automatic on first start)")
    mg.add_argument("--delete-backup", action="store_true", help="remove traces.db.bak-* once counts are verified")
    sub.add_parser("rebuild-rollups", help="recompute the hourly metric rollups from span data")
    sub.add_parser("status", help="show the background viewer")
    sub.add_parser("stop", help="stop the background viewer (the database is kept)")
    sub.add_parser("open", help="open the background viewer in a browser")
    args = p.parse_args(argv)
    cmd = args.command
    if cmd in ("auth", "init", "wizard"):
        from pathlib import Path

        from openlogfire import _setup
        try:
            if cmd == "auth":
                _setup.auth(args.url)
                return 0
            if cmd == "init":
                _setup.init(args.url, Path(args.data_dir))
                return 0
            return _setup.wizard(args.url, Path(args.data_dir))
        except _setup.SetupError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            return 130
    if cmd in ("admin", "project", "token"):
        return _tenancy(cmd, args)

    if cmd in ("migrate-storage", "rebuild-rollups"):
        from traceviewer.__main__ import main as tv

        os.environ.setdefault("DB_PATH", str(_viewer._dir() / "traces.db"))
        return tv([cmd] + (["--delete-backup"] if getattr(args, "delete_backup", False) else []))

    if cmd == "serve":
        from traceviewer.__main__ import main as serve

        if args.auth:
            os.environ["OPENLOGFIRE_AUTH"] = "1"

        # local-friendly defaults; any variable you set still wins
        os.environ.setdefault("OTLP_LISTEN_ADDR", "127.0.0.1:4318")
        os.environ.setdefault("UI_LISTEN_ADDR", f"127.0.0.1:{_viewer.DEFAULT_UI_PORT}")
        os.environ.setdefault("DB_PATH", str(_viewer._dir() / "traces.db"))
        return serve(["serve"])
    if cmd == "stop":
        result = _viewer.stop_viewer()
        print({"stopped": "openlogfire viewer stopped (data kept)", "not-running": "openlogfire viewer is not running"}[result])
        return 0
    running, state = _status()
    if cmd == "open":
        if not (running and state):
            print("openlogfire viewer is not running")
            return 1
        webbrowser.open(_viewer.ui_url(state))
        return 0
    if running and state:
        print(f"openlogfire viewer running: {_viewer.ui_url(state)} (pid {state['pid']}, ingest port "
              f"{state['ingest_port']}, db {state['db_path']})")
        return 0
    print("openlogfire viewer not running" + (f" (data in {state['db_path']})" if state else f" (data dir {_viewer.data_dir()})"))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
