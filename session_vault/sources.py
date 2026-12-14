"""Allowlisted collectors. No agent credentials, shell startup files or general dotfile trees."""

from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path

LOGS = {
    ".codex/sessions": ("rollout-*.jsonl*",),
    ".codex/archived_sessions": ("rollout-*.jsonl*",),
    ".claude/projects": ("*.jsonl", "*.jsonl.zst", "sessions-index.json"),
    ".pi/agent/sessions": ("*.jsonl*",),
    ".omp/agent/sessions": ("*.jsonl*",),
    ".dsh/sessions": ("*.jsonl*",),
    ".dsh/backups": ("*.jsonl*",),
    ".gemini/antigravity/brain": ("transcript.jsonl",),
    ".gemini/antigravity-cli/brain": ("transcript.jsonl",),
    ".gemini/antigravity/conversations": ("*.pb",),
    ".gemini/antigravity-cli/conversations": ("*.pb",),
    ".gemini/tmp": ("chats/session-*.json", "chats/session-*.jsonl"),
}
ATTACHMENTS = {
    ".codex/attachments": ("*",),
    ".dsh/attachments/v1/objects": ("*",),
    ".claude/paste-cache": ("*",),
    ".claude/file-history": ("*",),
    ".claude/projects": ("tool-results/*",),
}
HISTORY = (".codex/history.jsonl", ".codex/session_index.jsonl", ".claude/history.jsonl")
SQLITE = (
    ".local/share/opencode/opencode.db",
    ".local/share/kilo/kilo.db",
    ".codex/state_5.sqlite",
    ".codex/thread_history_1.sqlite",
    ".gemini/antigravity/conversation_summaries.db",
    ".gemini/antigravity-cli/conversation_summaries.db",
)
PRIVATE = re.compile(
    r"^(?:auth|credentials?|client_secret|tokens?|secrets?)(?:\.|$)|^\.env|[.](?:key|pem|p12)$",
    re.I,
)
SSH_ROOTS = {
    ".codex/sessions": "rollout-*.jsonl*",
    ".codex/archived_sessions": "rollout-*.jsonl*",
    ".dsh/sessions": "*.jsonl*",
    ".dsh/attachments/v1/objects": "*",
    ".claude/projects": "*.jsonl",
    ".pi/agent/sessions": "*.jsonl*",
}


def _raise(exc):
    raise exc


def regular(path: Path) -> bool:
    return path.is_file() and not path.is_symlink() and path.resolve() == path


def collect(home: Path, attachments: bool = False):
    home = home.resolve()
    for rules in (LOGS, ATTACHMENTS if attachments else {}):
        for rel, patterns in rules.items():
            root = home / rel
            if not root.exists() or root.resolve() != root:
                continue
            for here, dirs, files in os.walk(root, followlinks=False, onerror=_raise):
                dirs[:] = [d for d in dirs if d not in ("memory", ".git") and not PRIVATE.search(d)]
                for name in files:
                    path = Path(here, name)
                    if PRIVATE.search(name) or not any(path.match(pattern) for pattern in patterns):
                        continue
                    if regular(path):
                        yield path
    for rel in HISTORY:
        if regular(home / rel):
            yield home / rel


def databases(home: Path, rescue: bool = False):
    for name in SQLITE:
        if regular(home / name):
            yield home / name
    for app in ("antigravity", "antigravity-cli"):
        for f in (home / ".gemini" / app / "conversations").glob("*.db"):
            if regular(f):
                yield f
    if rescue:
        old = home / "Library/Caches/uniflo/fts-v2.sqlite"
        if regular(old):
            yield old


def cache_metadata(home: Path):
    for name in ("index-v1.json", "usage-v1.json"):
        src = home / "Library/Caches/uniflo" / name
        if regular(src):
            yield src


def consistent_copy(source: Path, dest: Path):
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if dest.exists() or dest.is_symlink():
        raise FileExistsError(dest)
    deadline = time.monotonic() + 600

    def progress(_result, _remaining, _total):
        if time.monotonic() > deadline:
            raise TimeoutError("SQLite copy exceeded ten minutes")

    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
        with closing(sqlite3.connect(dest)) as dst:
            src.backup(dst, pages=4096, sleep=0.05, progress=progress)
            if dst.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
                raise ValueError("Invalid SQLite backup")


def pull(alias: str, roots: list[str], dest: Path, *, env=None):
    """Read through a user's existing SSH host alias. Never upload a repository key."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", alias):
        raise ValueError("Expected an SSH host alias")
    if not roots or not set(roots).issubset(SSH_ROOTS):
        raise ValueError("Unsupported SSH source")
    for rel in roots:
        target = dest / rel
        if target.resolve() != target:
            raise ValueError("Unsafe mirror path")
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
        cmd = [
            "rsync",
            "-rtc",
            "--timeout=180",
            "-e",
            "ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=15 -o ServerAliveInterval=20",
            "--exclude=memory/",
            "--exclude=.git/",
            "--exclude=.env*",
            "--exclude=*.pem",
            "--exclude=*.key",
            "--include=*/",
            "--include=" + SSH_ROOTS[rel],
            "--exclude=*",
            alias + ":" + rel + "/",
            str(target) + "/",
        ]
        subprocess.run(cmd, env=env, check=True, timeout=7200, stdin=subprocess.DEVNULL)
    return [
        p
        for p in collect(dest, attachments=".dsh/attachments/v1/objects" in roots)
        if any(p.is_relative_to(dest / r) for r in roots)
    ]
