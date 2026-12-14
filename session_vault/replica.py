"""Publish immutable restic objects to a dedicated rclone prefix, snapshots last."""

import hashlib
import json
import re
import subprocess
from pathlib import Path


def objects(repo: Path):
    result = {}
    for component in ("config", "data", "index", "keys", "snapshots"):
        source = repo / component
        if not source.exists() or source.resolve() != source:
            raise ValueError("Missing or unsafe repository component")
        for path in [source] if component == "config" else source.rglob("*"):
            if path.is_symlink():
                raise ValueError("Unexpected symlink in repository")
            if not path.is_file():
                continue
            rel = path.relative_to(repo).as_posix()
            if not re.fullmatch(
                r"config|(?:keys|snapshots|index)/[0-9a-f]{64}|data/[0-9a-f]{2}/[0-9a-f]{64}", rel
            ):
                raise ValueError("Unexpected repository file")
            if component != "config":
                result[rel] = (path.stat().st_size, path.name)
            else:
                result[rel] = (path.stat().st_size, hashlib.sha256(path.read_bytes()).hexdigest())
    if not any(k.startswith("snapshots/") for k in result):
        raise ValueError("No snapshots to publish")
    return result


def remote_paths(raw):
    result = {}
    for row in raw:
        name = row["Path"]
        if name in result:
            raise ValueError("Duplicate remote path, refusing ambiguous restore")
        hashes = {k.lower().replace("-", ""): v for k, v in row.get("Hashes", {}).items()}
        result[name] = (row["Size"], hashes.get("sha256") or hashes.get("md5"))
    return result


def matches(path, expected, actual):
    if not actual or not actual[1] or expected[0] != actual[0]:
        return False
    if len(actual[1]) == 64:
        return actual[1] == expected[1]
    if len(actual[1]) != 32:
        return False
    with path.open("rb") as f:
        return (
            hashlib.file_digest(f, lambda: hashlib.md5(usedforsecurity=False)).hexdigest()
            == actual[1]
        )


def validate(dest, config):
    if (
        not re.fullmatch(r"[\w.-]+:[\w.-]+(?:/[\w.-]+)*", dest)
        or any(p in ("..", ".") for p in dest.split(":", 1)[1].split("/"))
        or dest.startswith("-")
    ):
        raise ValueError("Use remote:dedicated-prefix")
    if not config.is_file() or config.is_symlink() or config.stat().st_mode & 0o077:
        raise PermissionError("Expected a private rclone configuration")


def publish(repo, dest, config, env, progress=lambda *a: None):
    validate(dest, config)
    want = objects(repo)

    def run(*args, data=None):
        cmd = [
            "rclone",
            "--config",
            str(config),
            "--ask-password=false",
            "--retries",
            "4",
            "--low-level-retries",
            "6",
            "--retries-sleep",
            "10s",
            *args,
        ]
        return subprocess.run(
            cmd, env=env, input=data, stdout=subprocess.PIPE, timeout=14400, check=True
        ).stdout

    def read():
        return remote_paths(
            json.loads(run("lsjson", dest, "--files-only", "-R", "--fast-list", "--hash"))
        )

    run("mkdir", dest)
    seen = read()
    if seen and "config" not in seen:
        raise ValueError("Nonempty prefix without repository identity")
    if "config" in seen and not matches(repo / "config", want["config"], seen["config"]):
        raise ValueError("Remote belongs to another repository")
    if not seen:
        run("copyto", str(repo / "config"), dest + "/config", "--immutable", "--checksum")
        seen = read()
        if not matches(repo / "config", want["config"], seen.get("config")):
            raise RuntimeError("Could not verify repository identity")
    # Freeze the manifest before uploading. A concurrent capture cannot publish
    # its new snapshot through this pass. This repository must never be pruned in place.
    for snapshots in (False, True):
        group = {
            name: entry
            for name, entry in want.items()
            if name.startswith("snapshots/") == snapshots
        }
        missing = []
        for name, entry in group.items():
            if name not in seen:
                missing.append(name)
            elif not matches(repo / name, entry, seen[name]):
                raise RuntimeError("Existing remote object differs")
        progress("snapshots" if snapshots else "objects", len(group), len(missing))
        if missing:
            run(
                "copy",
                str(repo),
                dest,
                "--immutable",
                "--checksum",
                "--files-from-raw",
                "-",
                "--fast-list",
                "--transfers",
                "8",
                "--checkers",
                "12",
                "--drive-chunk-size",
                "16Mi",
                "--stats",
                "120s",
                "--stats-one-line",
                "--stats-log-level",
                "NOTICE",
                data="".join(f"{name}\n" for name in missing).encode(),
            )
            seen = read()
            if any(not matches(repo / k, group[k], seen.get(k)) for k in missing):
                raise RuntimeError("Cannot confirm all uploaded objects")
    return {
        "objects": len(want),
        "bytes": sum(item[0] for item in want.values()),
        "snapshots": sum(k.startswith("snapshots/") for k in want),
    }
