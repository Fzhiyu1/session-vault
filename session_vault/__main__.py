from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from . import __version__, sources
from .archive import Archive, snapshot_id


def parser():
    home = Path.home()
    app = argparse.ArgumentParser(
        prog="session-vault", description="Capture, verify, search and restore agent sessions"
    )
    app.add_argument("--version", action="version", version=__version__)
    app.add_argument("--state", type=Path, default=home / ".local/state/session-vault")
    app.add_argument("--key", type=Path, default=home / ".config/session-vault/recovery.key")
    cmd = app.add_subparsers(dest="action", required=True)
    cmd.add_parser("init", help="Create a private key and a restic v2 repository")
    for name in ("plan", "capture"):
        c = cmd.add_parser(
            name, help="Preview sources without writing" if name == "plan" else "Capture local logs"
        )
        c.add_argument("--home", type=Path, default=home)
        c.add_argument("--host", default="local", help="Stable, distinct machine label")
        c.add_argument("--attachments", action="store_true")
        c.add_argument("--databases", action="store_true")
        c.add_argument(
            "--rescue", action="store_true", help="Include supported local Uniflo caches"
        )
    peer = cmd.add_parser("pull", help="Copy allowlisted paths via rsync over SSH, then capture")
    peer.add_argument("alias")
    peer.add_argument("--host", required=True)
    peer.add_argument("--root", required=True, action="append", choices=sorted(sources.SSH_ROOTS))
    check = cmd.add_parser("check", help="Verify local repository")
    check.add_argument("--full", action="store_true")
    cmd.add_parser("snapshots", help="Show snapshot IDs, sources, dates and sizes")
    cmd.add_parser("status", help="Show the most recent successful operation of each kind")
    cycle = cmd.add_parser("run", help="Run one scheduled iteration")
    cycle.add_argument("--config", type=Path, required=True)
    listing = cmd.add_parser("files", help="List exact paths inside a snapshot")
    listing.add_argument("snapshot")
    listing.add_argument("--contains", default="")
    remote = cmd.add_parser("publish", help="Make a verified, additive replica via rclone")
    remote.add_argument("remote")
    remote.add_argument("--config", type=Path, required=True)
    probe = cmd.add_parser("probe", help="Compare sample files with uncached remote restores")
    probe.add_argument("remote")
    probe.add_argument("--config", type=Path, required=True)
    restore = cmd.add_parser("restore", help="Verify restored files in a new directory")
    restore.add_argument("snapshot")
    restore.add_argument("destination", type=Path)
    restore.add_argument("--include", action="append", default=[])
    idx = cmd.add_parser(
        "index", help="Build a local plaintext SQLite text index from encrypted snapshots"
    )
    idx.add_argument("--snapshot")
    idx.add_argument("--rebuild", action="store_true")
    find = cmd.add_parser("search", help="Find an exact phrase with evidence pointers")
    find.add_argument("query")
    for field in ("app", "host", "session", "since", "until", "project", "model"):
        find.add_argument("--" + field)
    find.add_argument("--role", choices=("user", "assistant"))
    find.add_argument("--evidence", choices=("input-log", "cache-fragment", "transcript"))
    find.add_argument("--limit", type=int, default=10)
    find.add_argument("--oldest", action="store_true")
    around = cmd.add_parser("context", help="Read messages around a search result")
    around.add_argument("ref")
    around.add_argument("--radius", type=int, default=3)
    around.add_argument("--max-chars", type=int, default=2000)
    around.add_argument("--offset", type=int, default=0)
    cmd.add_parser("coverage", help="Count transcripts and partial evidence by machine and app")
    cmd.add_parser("mcp", help="Start the read-only local MCP server on stdio")
    return app


def out(value):
    print(json.dumps(value, ensure_ascii=False, separators=(",", ":")), flush=True)


def dispatch(args):
    a = Archive(args.state, args.key)
    action = args.action
    if action == "plan":
        root = args.home.expanduser().resolve(strict=True)
        paths = set(sources.collect(root, args.attachments))
        if args.databases or args.rescue:
            paths.update(sources.databases(root, args.rescue))
        if args.rescue:
            paths.update(sources.cache_metadata(root))
        groups = {}
        for p in paths:
            key = p.relative_to(root).parts[0]
            r = groups.setdefault(key, dict(files=0, bytes=0))
            r["files"] += 1
            r["bytes"] += p.stat().st_size
        out(groups)
    elif action == "init":
        out(a.init())
    elif action == "capture":
        out(a.capture(args.home, args.host, args.attachments, args.databases, args.rescue))
    elif action == "pull":
        out(a.peer(args.alias, args.host, args.root))
    elif action == "check":
        out(a.check(args.full))
    elif action == "snapshots":
        for s in a.snapshots():
            stats = s.get("summary") or {}
            out(
                dict(
                    snapshot=s["id"],
                    time=s["time"],
                    host=s["hostname"],
                    tags=s.get("tags", []),
                    files=stats.get("total_files_processed"),
                    bytes=stats.get("total_bytes_processed"),
                )
            )
    elif action == "status":
        for pattern in (
            "capture-*.json",
            "publish.json",
            "*-check.json",
            "cloud-restore.json",
            "schedule.json",
        ):
            for f in sorted(a.state.glob(pattern)):
                out({f.stem: json.loads(f.read_bytes())})
    elif action == "run":
        from .schedule import cycle, read_config

        status = cycle(a, read_config(args.config))
        out(status)
        if not status["ok"]:
            raise RuntimeError("One or more steps failed. Inspect status.")
    elif action == "files":
        for line in a.run("ls", "--json", "--no-lock", snapshot_id(args.snapshot)).splitlines():
            row = json.loads(line)
            if row.get("type") == "file" and args.contains in row["path"]:
                out({"path": row["path"], "bytes": row.get("size", 0), "mtime": row["mtime"]})
    elif action == "restore":
        out(a.restore(args.snapshot, args.destination, args.include))
    elif action == "publish":
        out(a.publish(args.remote, args.config))
    elif action == "probe":
        out(a.probe(args.remote, args.config))
    elif action == "index":
        from .search import index

        for result in index(a, args.snapshot, args.rebuild):
            out(result)
    elif action == "search":
        from .search import search

        keys = (
            "app",
            "host",
            "session",
            "role",
            "evidence",
            "limit",
            "since",
            "until",
            "project",
            "model",
            "oldest",
        )
        for result in search(a, args.query, **{k: getattr(args, k) for k in keys}):
            out(result)
    elif action == "context":
        from .search import context

        for result in context(
            a, args.ref, radius=args.radius, max_chars=args.max_chars, offset=args.offset
        ):
            out(result)
    elif action == "coverage":
        from .search import coverage

        for result in coverage(a):
            out(result)
    elif action == "mcp":
        from .server import build

        build(a).run(transport="stdio")


def main():
    os.umask(0o077)
    args = parser().parse_args()
    try:
        dispatch(args)
    except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f"session-vault: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
