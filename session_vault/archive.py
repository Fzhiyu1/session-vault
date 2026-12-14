"""A small control layer over an ordinary restic v2 repository."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from . import replica, sources


def now():
    return datetime.now(UTC).isoformat(timespec="seconds")


def private_json(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(json.dumps(data, ensure_ascii=False, indent=2).encode())
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def label(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", value):
        raise ValueError("Invalid source name")
    return value


def snapshot_id(value):
    if not re.fullmatch("[0-9a-f]{8,64}", value):
        raise ValueError("Specify a snapshot ID (at least eight hex digits)")
    return value


def clean_env():
    return {
        k: v
        for k, v in os.environ.items()
        if k
        in (
            "HOME",
            "PATH",
            "LANG",
            "TMPDIR",
            "SSH_AUTH_SOCK",
            "HTTPS_PROXY",
            "HTTP_PROXY",
            "NO_PROXY",
            "https_proxy",
            "http_proxy",
            "no_proxy",
            "SSL_CERT_FILE",
        )
    } | {"GOMAXPROCS": "3"}


class Archive:
    def __init__(self, state, key):
        self.state = Path(state).expanduser().absolute()
        self.repo = self.state / "repo"
        self.key = Path(key).expanduser().absolute()
        self.env = clean_env()
        if self.key.resolve().is_relative_to(self.repo.resolve()):
            raise ValueError("Keep the recovery key outside the repository")

    def prepare(self):
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.state.is_symlink() or self.state.stat().st_mode & 0o077:
            raise PermissionError("Expected a private state directory (0700)")
        if self.repo.is_symlink():
            raise ValueError("Refusing symlinked repository root")

    def validate_key(self):
        if (
            not self.key.is_file()
            or self.key.is_symlink()
            or self.key.stat().st_mode & 0o077
            or not self.key.stat().st_size
        ):
            raise PermissionError("Expected a nonempty recovery file, mode 0600")

    @contextmanager
    def lock(self, name):
        self.prepare()
        with (self.state / (label(name) + ".lock")).open("a") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def command(self, *args):
        self.validate_key()
        return [
            "restic",
            "--repo",
            str(self.repo),
            "--password-file",
            str(self.key),
            "--cache-dir",
            str(self.state / "cache"),
            "--pack-size",
            "32",
            *map(str, args),
        ]

    def run(self, *args, data=b""):
        proc = subprocess.run(
            self.command(*args),
            env=self.env,
            input=data,
            capture_output=True,
            timeout=14400,
            check=False,
        )
        if proc.returncode:
            # Never log plaintext command output. Backup can contain machine-specific paths.
            with (self.state / "last-restic-error.log").open("wb") as f:
                os.fchmod(f.fileno(), 0o600)
                f.write(proc.stderr[-8192:])
            raise RuntimeError(
                f"restic {args[0]} failed ({proc.returncode}), see private error log"
            )
        return proc.stdout

    def init(self):
        with self.lock("local"):
            if not self.key.exists():
                if self.repo.exists():
                    raise RuntimeError("Cannot replace a missing key for an existing repository")
                self.key.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with os.fdopen(
                    os.open(self.key, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600), "wb"
                ) as f:
                    f.write(secrets.token_hex(32).encode() + b"\n")
                    f.flush()
                    os.fsync(f.fileno())
            if not (self.repo / "config").exists():
                self.run("init", "--repository-version", "2")
            config = json.loads(self.run("cat", "config"))
            return {
                "repository": config["id"],
                "version": config["version"],
                "key_file": str(self.key),
            }

    def track(self, task, **fields):
        status = {"time": now(), **fields}
        private_json(self.state / (label(task) + ".json"), status)
        return status

    def backup(self, host, tag, paths):
        files = sorted(set(paths))
        if not files:
            raise ValueError("Empty selection. Check your source paths.")
        if any(
            not sources.regular(p) or p.samefile(self.key) or p.is_relative_to(self.repo)
            for p in files
        ):
            raise ValueError("Unexpected file in source list")
        # Restic sees the metadata of every parent directory, including busy temp
        # directories. Only skip if every selected source and its parent snapshot match.
        stamp = hashlib.sha256()
        total = 0
        for p in files:
            st = p.stat()
            total += st.st_size
            stamp.update(os.fsencode(p) + b"\0")
            stamp.update(
                repr(
                    (st.st_dev, st.st_ino, st.st_mode, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
                ).encode()
                + b"\0"
            )
        sig = stamp.hexdigest()
        task = f"capture-{label(host)}-{label(tag)}"
        last_file = self.state / (task + ".json")
        if last_file.is_file():
            last = json.loads(last_file.read_bytes())
            if last.get("signature") == sig:
                parents = self.snapshots(host, tag)
                if parents and parents[-1]["id"] == last["snapshot"]:
                    return self.track(
                        task,
                        files=len(files),
                        bytes=total,
                        added=0,
                        snapshot=last["snapshot"],
                        unchanged=True,
                        signature=sig,
                    )
        data = b"".join(os.fsencode(p) + b"\0" for p in files)
        out = self.run(
            "backup",
            "--json",
            "--host",
            label(host),
            "--tag",
            label(tag),
            "--group-by",
            "host,tags",
            "--skip-if-unchanged",
            "--files-from-raw",
            "-",
            data=data,
        )
        summary = json.loads(out.splitlines()[-1])
        if summary["message_type"] != "summary" or summary["total_files_processed"] != len(files):
            raise RuntimeError("Not all selected files were backed up")
        sid = summary.get("snapshot_id")
        if not sid:
            last = self.snapshots(host, tag)
            if not last:
                raise RuntimeError("Unchanged snapshot has no parent")
            sid = last[-1]["id"]
        return self.track(
            task,
            files=len(files),
            bytes=summary["total_bytes_processed"],
            signature=sig,
            added=summary.get("data_added_packed", 0),
            snapshot=sid,
            unchanged=not bool(summary.get("snapshot_id")),
        )

    def capture(self, home, host, attachments=False, include_db=False, rescue=False):
        home = Path(home).expanduser().resolve(strict=True)
        if any(self.state.is_relative_to(home / p) for p in (*sources.LOGS, *sources.ATTACHMENTS)):
            raise ValueError("Keep archive state outside agent storage")
        with self.lock("local"):
            results = {}
            paths = list(sources.collect(home, attachments))
            if paths:
                results["sessions"] = self.backup(host, "sessions", paths)
            if include_db or rescue:
                result = self.capture_db(home, host, rescue)
                if result:
                    results["databases"] = result
            if not results:
                raise ValueError("No supported sources found")
            return results

    def capture_db(self, home, host, rescue):
        stage = self.state / "database-copies"
        if stage.exists() or stage.is_symlink():
            raise RuntimeError("Stale database-copies directory. Inspect before retrying.")
        stage.mkdir(mode=0o700)
        files = []
        try:
            for src in sources.databases(home, rescue):
                target = stage / src.relative_to(home)
                if src.stat().st_size + 512 * 2**20 > shutil.disk_usage(stage).free:
                    raise RuntimeError("Insufficient free space for SQLite snapshot")
                sources.consistent_copy(src, target)
                files.append(target)
            if rescue:
                files.extend(sources.cache_metadata(home))
            if files:
                return self.backup(host, "rescue" if rescue else "indexes", files)
        finally:
            shutil.rmtree(stage)

    def peer(self, alias, host, roots):
        mirror = self.state / "mirrors" / label(host)
        with self.lock("peer-" + host):
            identity = self.state / ("peer-" + host + ".json")
            if identity.exists() and json.loads(identity.read_bytes()).get("alias") != alias:
                raise ValueError("Machine label is already bound to another SSH alias")
            private_json(identity, {"alias": label(alias)})
            files = sources.pull(alias, roots, mirror, env=self.env)
            with self.lock("local"):
                return self.backup(host, "peer", files)

    def snapshots(self, host=None, tag=None):
        args = ["snapshots", "--json", "--no-lock"]
        if host:
            args += ["--host", label(host)]
        if tag:
            args += ["--tag", label(tag)]
        return sorted(json.loads(self.run(*args)), key=lambda s: datetime.fromisoformat(s["time"]))

    def restore(self, sid, dest, includes=()):
        dest = Path(dest).expanduser().absolute()
        sid = snapshot_id(sid)
        if dest.is_symlink() or dest.resolve().is_relative_to(self.state.resolve()):
            raise ValueError("Choose a fresh destination outside the archive")
        dest = dest.resolve()
        if any(
            any(ch in name for ch in "*?[\\")
            or not name.startswith("/")
            or ".." in Path(name).parts
            for name in includes
        ):
            raise ValueError("Only exact absolute paths without glob characters are supported")
        if includes:
            paths = {
                r["path"]
                for r in map(json.loads, self.run("ls", "--json", sid).splitlines())
                if r.get("type") == "file"
            }
            if not set(includes).issubset(paths):
                raise ValueError("Include must be an exact archived file path")
        dest.mkdir(mode=0o700, parents=True, exist_ok=False)
        args = ["restore", sid, "--target", dest, "--verify", "--overwrite", "never"]
        for name in includes:
            args += ["--include", name]
        self.run(*args)
        if any(not (dest / name.lstrip("/")).is_file() for name in includes):
            raise RuntimeError("Restore incomplete")
        return {"snapshot": sid, "destination": str(dest), "verified": True}

    def check(self, full=False):
        with self.lock("local"):
            self.run("check", *(["--read-data"] if full else []))
            return self.track("full-check" if full else "metadata-check", passed=True)

    def probe(self, dest, config):
        """Compare a real, uncached remote read with each host's latest session archive."""
        cfg = Path(config).expanduser().absolute()
        replica.validate(dest, cfg)
        self.validate_key()
        with self.lock("publish"):
            latest = {}
            for meta in self.snapshots():
                host = meta["hostname"]
                if host not in latest or {"sessions", "peer"}.intersection(meta.get("tags") or []):
                    latest[host] = snapshot_id(meta["id"])
            if not latest:
                raise ValueError("No snapshots to sample")
            results = {}
            for host, sid in latest.items():
                rows = map(json.loads, self.run("ls", "--no-lock", "--json", sid).splitlines())
                files = [r for r in rows if r.get("type") == "file" and r.get("size", 0) > 0]
                if not files:
                    raise ValueError("No nonempty file in selected snapshot")
                sample = [r for r in files if r["size"] <= 2**20]
                row = secrets.choice(sample) if sample else min(files, key=lambda r: r["size"])

                # Stream both sides. A repository may contain only very large transcripts.
                def digest(cmd, env):
                    with subprocess.Popen(
                        cmd,
                        env=env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                    ) as p:
                        h = hashlib.file_digest(p.stdout, "sha256").digest()
                        if p.wait():
                            raise RuntimeError("Sample recovery failed")
                        return h

                args = ["dump", "--no-lock", sid, row["path"]]
                local_hash = digest(self.command(*args), self.env)
                remote = [
                    "restic",
                    "--no-cache",
                    "--repo",
                    "rclone:" + dest,
                    "--password-file",
                    str(self.key),
                    *args,
                ]
                if digest(remote, self.env | {"RCLONE_CONFIG": str(cfg)}) != local_hash:
                    raise RuntimeError("Recovered bytes do not match local snapshot")
                results[host] = {"snapshot": sid, "bytes": row["size"]}
            return self.track("replica-check", passed=True, samples=results)

    def publish(self, dest, config):
        with self.lock("publish"):
            self.validate_key()
            # Freeze the names in a hard-linked mirror while capture is excluded.
            with tempfile.TemporaryDirectory(dir=self.state, prefix="publish-") as temp:
                mirror = Path(temp)
                with self.lock("local"):
                    self.run("cat", "config")
                    for name in replica.objects(self.repo):
                        target = mirror / name
                        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                        os.link(self.repo / name, target)
                result = replica.publish(mirror, dest, Path(config).expanduser(), self.env)
                return self.track("publish", **result)
