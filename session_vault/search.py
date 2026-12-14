"""Rebuildable, private text index over immutable archives, with evidence locators."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import time
from collections import Counter
from contextlib import closing, nullcontext
from datetime import UTC, datetime
from pathlib import Path

try:
    from compression import zstd
except ImportError:
    import zstandard as zstd

from .archive import snapshot_id


def timestamp(value):
    try:
        if isinstance(value, (int, float)):
            ms = int(value if value > 10**11 else value * 1000)
            return ms if -62135596800000 <= ms < 253402300800000 else 0
        if isinstance(value, str):
            dt = datetime.fromisoformat(value)
            return int((dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp() * 1000)
    except (ValueError, OSError, OverflowError):
        pass
    return 0


def text(content):
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(
        x["text"]
        for x in content
        if isinstance(x, dict)
        and x.get("type") in ("text", "input_text", "output_text")
        and isinstance(x.get("text"), str)
    )


def message(event):
    if not isinstance(event, dict):
        return None
    typ = event.get("type")
    if typ in ("api-request-blob", "progress"):
        return None
    payload = event.get("payload") or {}
    if not isinstance(payload, dict):
        payload = {}
    src = event.get("message")
    if typ == "response_item" and payload.get("type") == "message":
        src = payload
    elif typ in ("user/message", "assistant/message"):
        data = event.get("data")
        if not isinstance(data, dict):
            return None
        src = data if typ == "user/message" else data.get("message")
    elif typ in ("USER_INPUT", "PLANNER_RESPONSE"):
        src = {
            "role": "user" if typ == "USER_INPUT" else "assistant",
            "content": event.get("content"),
        }
    elif "display" in event and "sessionId" in event:
        src = {"role": "user", "content": event.get("display")}
    elif "session_id" in event and "ts" in event:
        src = {"role": "user", "content": event.get("text")}
    if not isinstance(src, dict) or src.get("role") not in ("user", "assistant"):
        return None
    body = text(src.get("content"))
    if not body.strip():
        return None
    t = next((event[k] for k in ("timestamp", "ts", "time", "created_at") if k in event), None)
    return timestamp(t), src["role"], body


def family(path):
    parts = path.parts
    for name in (".codex", ".claude", ".pi", ".omp", ".dsh", ".gemini"):
        if name in parts:
            return "agy" if name == ".gemini" and path.name == "transcript.jsonl" else name[1:]
    return ""


def transcript(path, fp, counts):
    app = family(path)
    kind = "input-log" if path.name == "history.jsonl" else "transcript"
    session = path.name.partition(".jsonl")[0]
    if app == "agy" and "brain" in path.parts:
        session = path.parts[path.parts.index("brain") + 1]
    if app == "dsh":
        session = path.parent.name
    project = model = None
    # The third-party zstandard binary reader only supports block reads.
    compressed = path.suffix in (".zst", ".zstd")
    with io.BufferedReader(zstd.open(fp, "rb")) if compressed else nullcontext(fp) as stream:
        for n, line in enumerate(stream, 1):
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                counts["invalid_json"] += 1
                continue
            if not isinstance(event, dict):
                continue
            payload = event.get("payload")
            if not isinstance(payload, dict):
                payload = {}
            if event.get("type") == "session_meta":
                session = payload.get("id") or session
            if event.get("type") == "session":
                session = event.get("id") or session
            if kind == "transcript":
                context = payload if event.get("type") in ("turn_context", "session_meta") else {}
                msg = event.get("message")
                cwd = event.get("cwd") or context.get("cwd")
                model_id = context.get("model") or event.get("modelId")
                if isinstance(msg, dict) and msg.get("role") == "assistant":
                    model_id = msg.get("model") or model_id
                if isinstance(cwd, str) and cwd:
                    project = cwd.encode(errors="replace").decode()
                if isinstance(model_id, str) and model_id:
                    model = model_id.encode(errors="replace").decode()
            sid = event.get("session_id") or event.get("sessionId") or session
            row = message(event)
            if row:
                try:
                    str(sid).encode()
                    row[2].encode()
                except UnicodeError:
                    counts["invalid_unicode"] += 1
                    continue
                yield app, kind, str(sid), str(n), *row, project, model


def cold_block(blob):
    """Decode Uniflo v2 length-delimited cold blocks without opening the live index."""
    raw = memoryview(zstd.decompress(blob))
    pos = 0

    def uint():
        nonlocal pos
        v = 0
        for i in range(10):
            if pos >= len(raw):
                raise ValueError("Truncated varint")
            b = raw[pos]
            pos += 1
            v |= (b & 127) << (i * 7)
            if b < 128:
                return v
        raise ValueError("Invalid varint")

    def delta():
        x = uint()
        return (x >> 1) ^ -(x & 1)

    def take(n):
        nonlocal pos
        pos += n
        if pos > len(raw):
            raise ValueError("Truncated index block")
        return bytes(raw[pos - n : pos])

    headers = []
    rid = ts = 0
    for _ in range(uint()):
        rid += delta()
        ts += delta()
        if take(1) == b"\x01":
            delta()
        event = take(uint()).decode()
        headers.append((rid, ts, event, uint()))
    for rid, ts, event, size in headers:
        yield rid, ts, event, take(size).decode()
    if pos != len(raw):
        raise ValueError("Unexpected index format")


def database(path, fp, temp, counts):
    with tempfile.NamedTemporaryFile(dir=temp) as f:
        shutil.copyfileobj(fp, f, 1024 * 1024)
        f.flush()
        uri = Path(f.name).as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("pragma trusted_schema=off")
            if path.name == "fts-v2.sqlite":
                # Only salvage old Claude bodies. Search cache rows can be incomplete.
                query = """select s.key,b.bid,d.z from sess s join blk b using(sid)
                           join blk_data d using(bid) where s.key like 'claude:%'"""
                for key, bid, blob in db.execute(query):
                    for rid, ts, event, body in cold_block(blob):
                        counts["cache_rows"] += 1
                        if rid & 7 in (1, 2):
                            role = "user" if rid & 7 == 1 else "assistant"
                            yield (
                                "claude",
                                "cache-fragment",
                                key[7:],
                                f"{bid}:{event}",
                                ts,
                                role,
                                body,
                            )
                query = """select s.key,d.id,d.ts,d.event,d.text from sess s join docs d using(sid)
                           where s.key like 'claude:%'"""
                for key, rid, ts, event, body in db.execute(query):
                    counts["cache_rows"] += 1
                    if rid & 7 in (1, 2):
                        yield (
                            "claude",
                            "cache-fragment",
                            key[7:],
                            str(event),
                            ts,
                            "user" if rid & 7 == 1 else "assistant",
                            body,
                        )
            else:
                query = """select p.session_id,p.id,p.time_created,m.data,p.data from part p
                           join message m on p.message_id=m.id and p.session_id=m.session_id"""
                for sid, pid, ts, meta, value in db.execute(query):
                    row = json.loads(value)
                    role = json.loads(meta).get("role")
                    if (
                        row.get("type") == "text"
                        and role in ("user", "assistant")
                        and row.get("text")
                    ):
                        yield path.stem, "transcript", sid, pid, ts, role, row["text"]


SCHEMA = """
CREATE TABLE IF NOT EXISTS imported(snap TEXT PRIMARY KEY, host TEXT, time TEXT, stats TEXT);
CREATE TABLE IF NOT EXISTS hits(id INTEGER PRIMARY KEY, digest TEXT UNIQUE, snap TEXT, host TEXT,
    path TEXT, app TEXT, evidence TEXT, session TEXT, locator TEXT, ts INTEGER, role TEXT, body TEXT,
    project TEXT, model TEXT);
CREATE INDEX IF NOT EXISTS by_date ON hits(ts);
CREATE INDEX IF NOT EXISTS by_session ON hits(session);
CREATE VIRTUAL TABLE IF NOT EXISTS phrases USING fts5(body,content='hits',content_rowid='id',tokenize='trigram');
CREATE TRIGGER IF NOT EXISTS new_hit AFTER INSERT ON hits BEGIN
    INSERT INTO phrases(rowid,body) VALUES(new.id,new.body);
END;
"""


def reader_for(path):
    if path.name in ("fts-v2.sqlite", "opencode.db", "kilo.db"):
        return "database"
    if family(path) and path.name.endswith((".jsonl", ".jsonl.zst", ".jsonl.zstd")):
        return "transcript"
    return None


def changed(archive, db, meta):
    if len(meta.get("tags", [])) != 1:
        return None
    previous = db.execute(
        "SELECT snap FROM imported WHERE host=? AND time<? AND json_extract(stats,'$.tag')=? ORDER BY time DESC LIMIT 1",
        (meta["hostname"], meta["time"], meta["tags"][0]),
    ).fetchone()
    if not previous:
        return None
    changes = archive.run(
        "diff", "--json", "--no-lock", snapshot_id(previous[0]), snapshot_id(meta["id"])
    )
    targets = set()
    for raw in changes.splitlines():
        row = json.loads(raw)
        if row["message_type"] != "change":
            continue
        name = row["path"]
        if "-" in row["modifier"] or not reader_for(Path(name)):
            continue
        if (
            any(c in name for c in "*?[\\\n\r")
            or ".." in Path(name).parts
            or not name.startswith("/")
        ):
            return None
        targets.add(name)
    return sorted(targets) if len(targets) <= 128 else None


def add_file(db, sid, host, path, fp, counts, kind, temp):
    counts["files"] += 1
    rows = database(path, fp, temp, counts) if kind == "database" else transcript(path, fp, counts)
    for row in rows:
        if kind == "database":
            row = (*row, None, None)
        app, evidence, session, pos, ts, role, body, _project, _model = row
        identity = [host, app, evidence, session, path.name.split(".jsonl")[0], pos, ts, role, body]
        digest = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
        cur = db.execute(
            "INSERT OR IGNORE INTO hits VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (digest, sid, host, str(path), *row),
        )
        counts["messages"] += cur.rowcount


def scan(archive, db, meta):
    sid = snapshot_id(meta["id"])
    host = meta["hostname"]
    counts = Counter()
    if db.execute("SELECT 1 FROM imported WHERE snap=?", (sid,)).fetchone():
        return {"snapshot": sid, "already_indexed": True}
    stats = {"tag": next(iter(meta.get("tags", [])), None)}
    targets = changed(archive, db, meta)
    if targets is not None:
        with tempfile.TemporaryDirectory(dir=archive.state) as tmp, db:
            if targets:
                cmd = [
                    "restore",
                    sid,
                    "--no-lock",
                    "--quiet",
                    "--target",
                    tmp,
                    "--overwrite",
                    "never",
                ]
                for name in targets:
                    cmd += ["--include", name]
                archive.run(*cmd)
                for name in targets:
                    f = Path(tmp) / name.lstrip("/")
                    if f.resolve() != f:
                        raise ValueError("Unexpected symlink in index restore")
                    with f.open("rb") as fp:
                        add_file(
                            db, sid, host, Path(name), fp, counts, reader_for(f), archive.state
                        )
            db.execute(
                "INSERT INTO imported VALUES(?,?,?,?)",
                (sid, host, meta["time"], json.dumps(stats | dict(counts))),
            )
        return dict(counts, snapshot=sid, incremental=True)
    cmd = archive.command("dump", "--no-lock", sid, "/")
    with (
        tempfile.TemporaryFile(dir=archive.state) as err,
        subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=err, env=archive.env, stdin=subprocess.DEVNULL
        ) as proc,
        db,
    ):
        try:
            with tarfile.open(fileobj=proc.stdout, mode="r|", bufsize=1024 * 1024) as tar:
                for member in tar:
                    if not member.isfile() or not member.size:
                        continue
                    path = Path("/") / member.name
                    kind = reader_for(path)
                    if kind is None:
                        continue
                    with tar.extractfile(member) as fp:
                        add_file(db, sid, host, path, fp, counts, kind, archive.state)
            while proc.stdout.read(1024 * 1024):
                pass
            if proc.wait():
                raise RuntimeError("Snapshot stream failed. Index transaction rolled back.")
        except BaseException:
            if proc.poll() is None:
                proc.kill()
            raise
        db.execute(
            "INSERT INTO imported VALUES(?,?,?,?)",
            (sid, host, meta["time"], json.dumps(stats | dict(counts))),
        )
    return dict(counts, snapshot=sid)


def index(archive, selected=None, rebuild=False):
    with archive.lock("search"):
        if selected and rebuild:
            raise ValueError("A rebuild must include all snapshots")
        dest = archive.state / "search.sqlite"
        if dest.is_symlink():
            raise PermissionError("Refusing symlinked index")
        with tempfile.TemporaryDirectory(dir=archive.state) as folder:
            target = Path(folder) / dest.name if rebuild else dest
            with closing(sqlite3.connect(target, timeout=30)) as db:
                os.chmod(target, 0o600)
                db.execute("PRAGMA journal_mode=DELETE" if rebuild else "PRAGMA journal_mode=WAL")
                db.executescript(SCHEMA)
                if db.execute("PRAGMA table_info(hits)").fetchall()[-1][1] != "model":
                    raise ValueError("Old search schema. Run index --rebuild")
                snaps = archive.snapshots()
                if selected:
                    snaps = [s for s in snaps if s["id"].startswith(snapshot_id(selected))]
                    if len(snaps) != 1:
                        raise ValueError("Snapshot ID missing or ambiguous")
                for meta in snaps:
                    yield scan(archive, db, meta)
                if rebuild:
                    if db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
                        raise ValueError("Index validation failed")
                    if dest.exists():
                        # SQLite owns the WAL and the destination transaction. A reader can
                        # finish on its old snapshot without racing a filesystem rename.
                        deadline = time.monotonic() + 60

                        def progress(code, _remaining, _total):
                            if (
                                code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                                and time.monotonic() > deadline
                            ):
                                raise TimeoutError("Search index is busy")

                        with closing(sqlite3.connect(dest, timeout=30)) as live:
                            os.chmod(dest, 0o600)
                            db.backup(live, pages=4096, progress=progress, sleep=0.1)
                    else:
                        target.replace(dest)


FIELDS = "digest AS ref,snap,host,app,evidence,session,path,locator,ts,role,project,model,body"


def reader(archive):
    path = archive.state / "search.sqlite"
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise PermissionError("A private search index is required. Run index first")
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("pragma trusted_schema=off")
    db.execute("pragma query_only=on")
    return db


def display(record):
    row = dict(record)
    stamp = row.pop("ts")
    row["time"] = datetime.fromtimestamp(stamp / 1000, UTC).isoformat() if stamp else None
    return row


def search(
    archive,
    query,
    *,
    host=None,
    app=None,
    project=None,
    model=None,
    role=None,
    evidence=None,
    session=None,
    since=None,
    until=None,
    limit=10,
    oldest=False,
):
    if not query.strip() or "\0" in query or len(query) > 4096 or not 1 <= limit <= 100:
        raise ValueError("Expected a search phrase and a limit between 1 and 100")
    clauses, values = [], []
    if len(query) >= 3:
        clauses.append("id IN (SELECT rowid FROM phrases WHERE phrases MATCH ?)")
        values.append('"' + query.replace('"', '""') + '"')
    else:
        clauses.append("instr(lower(body),lower(?))>0")
        values.append(query)
    for name, value in (
        ("host", host),
        ("app", app),
        ("model", model),
        ("role", role),
        ("session", session),
        ("evidence", evidence),
    ):
        if value:
            clauses.append(name + "=?")
            values.append(value)
    if project:
        clauses.append("instr(project,?)>0")
        values.append(project)
    for op, value in ((">=", since), ("<", until)):
        if value:
            t = datetime.fromisoformat(value)
            if t.tzinfo is None:
                t = t.replace(tzinfo=UTC)
            clauses.append("ts" + op + "?")
            values.append(int(t.timestamp() * 1000))
    with closing(reader(archive)) as db:
        order = "ts,id" if oldest else "ts DESC,id DESC"
        sql = f"SELECT {FIELDS} FROM hits WHERE " + " AND ".join(clauses)
        for record in db.execute(sql + f" ORDER BY {order} LIMIT ?", [*values, limit]):
            row = display(record)
            body = row.pop("body")
            start = max(0, body.casefold().find(query.casefold()) - 80)
            row["excerpt"] = body[start : start + len(query) + 160]
            yield row


def context(archive, ref, *, radius=3, max_chars=2000, offset=0):
    """Resolve a reference inside a single evidence stream, even after a rebuild."""
    if not re.fullmatch(r"[a-f0-9]{64}", ref):
        raise ValueError("Expected a complete message reference")
    if not 0 <= radius <= 20 or not 1 <= max_chars <= 32768 or not 0 <= offset <= 2**31:
        raise ValueError("Invalid context window")
    with closing(reader(archive)) as db:
        db.execute("BEGIN")
        hit = db.execute("SELECT id," + FIELDS + " FROM hits WHERE digest=?", (ref,)).fetchone()
        if not hit:
            raise ValueError("Unknown message reference")
        # Subagents can share a parent session ID. Keep context inside one source file.
        scope = ("host", "app", "evidence", "session", "path")
        where = " AND ".join(f"{key}=?" for key in scope)
        args = [hit[k] for k in scope] + [hit["ts"], hit["id"], radius]
        sql = f"SELECT {FIELDS} FROM hits WHERE {where} AND (ts,id)"
        before = db.execute(sql + "<(?,?) ORDER BY ts DESC,id DESC LIMIT ?", args).fetchall()
        after = db.execute(sql + ">(?,?) ORDER BY ts,id LIMIT ?", args).fetchall()
        for record in [*reversed(before), hit, *after]:
            row = display(record)
            row.pop("id", None)
            body = row.pop("body")
            start = offset if row["ref"] == ref else 0
            row.update(text=body[start : start + max_chars], offset=start, chars=len(body))
            yield row


def coverage(archive):
    """Evidence inventory. Absence of an indexed message is not proof of deletion."""
    with closing(reader(archive)) as db:
        sql = """
            WITH sessions AS (
                SELECT host,app,session,count(*) n,
                       max(evidence='transcript') AS raw,
                       max(evidence='input-log') AS history,
                       max(evidence='cache-fragment') AS cached
                FROM hits GROUP BY host,app,session
            )
            SELECT host,app,sum(n) messages,count(*) session_ids,sum(raw) with_transcript,
                sum(history AND NOT raw) input_without_transcript,
                sum(cached AND NOT raw) cache_without_transcript
            FROM sessions GROUP BY host,app ORDER BY host,app
        """
        for row in db.execute(sql):
            yield dict(row)
