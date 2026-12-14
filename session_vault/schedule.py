"""One unattended iteration, callable by a user scheduler. Independent operations fail separately."""

import json
import shutil
import time
from pathlib import Path

from .archive import label, now, private_json
from .search import index


def cycle(archive, config, *, before_publish=None):
    host = label(config.get("host", "local"))
    peers = config.get("peers", [])
    names = [label(peer["host"]) for peer in peers] + [host]
    if len(set(names)) != len(names):
        raise ValueError("Each source needs a distinct name")
    minimum = int(config.get("min_free_gib", 4)) * 2**30
    status = {"started": now(), "steps": {}, "finished": None}
    report = archive.state / "schedule.json"

    def step(key, fn, needs_space=False):
        status["steps"][key] = {"started": now()}
        private_json(report, status)
        try:
            if needs_space and shutil.disk_usage(archive.state).free < minimum:
                raise OSError("Local free space below reserve")
            data = fn()
        except Exception as error:
            status["steps"][key].update(ok=False, error=type(error).__name__)
        else:
            status["steps"][key].update(ok=True, result=data)
        status["steps"][key]["finished"] = now()
        private_json(report, status)

    def due(name, hours):
        path = archive.state / (name + ".json")
        return not path.exists() or time.time() - path.stat().st_mtime > hours * 3600

    with archive.lock("cycle"):
        step(
            "local",
            lambda: archive.capture(Path.home(), host, config.get("attachments", False)),
            True,
        )
        if config.get("databases") and due(f"capture-{host}-indexes", 24):

            def sqlite():
                with archive.lock("local"):
                    return archive.capture_db(Path.home().resolve(), host, False)

            step("databases", sqlite, True)
        for peer in peers:
            step(
                peer["host"] + "-pull",
                lambda p=peer: archive.peer(p["alias"], p["host"], p["roots"]),
                True,
            )
        if "remote" in config:

            def publish():
                if before_publish is not None:
                    before_publish(archive, config)
                return archive.publish(config["remote"], config["rclone_config"])

            step("publish", publish)
        if config.get("index"):
            step("index", lambda: [r for r in index(archive) if not r.get("already_indexed")], True)
        if due("full-check", 168):
            step("verify", lambda: archive.check(full=True))
        if status["steps"].get("publish", {}).get("ok") and due("replica-check", 168):
            step("recovery", lambda: archive.probe(config["remote"], config["rclone_config"]))
        status["finished"] = now()
        status["ok"] = all(s.get("ok") for s in status["steps"].values())
        private_json(report, status)
    return status


def read_config(path):
    cfg = json.loads(path.read_bytes())
    allowed = {
        "host",
        "attachments",
        "databases",
        "index",
        "min_free_gib",
        "remote",
        "rclone_config",
        "peers",
    }
    if not isinstance(cfg, dict) or set(cfg) - allowed:
        raise ValueError("Unknown schedule setting")
    if ("remote" in cfg) != ("rclone_config" in cfg):
        raise ValueError("Specify both remote and rclone_config")
    if any(type(cfg.get(k, False)) is not bool for k in ("attachments", "databases", "index")):
        raise ValueError("Expected boolean setting")
    if type(cfg.get("min_free_gib", 4)) is not int or cfg.get("min_free_gib", 4) < 0:
        raise ValueError("Expected a nonnegative free space reserve")
    if not isinstance(cfg.get("peers", []), list):
        raise ValueError("Expected a list of peers")
    for peer in cfg.get("peers", []):
        if not isinstance(peer, dict) or set(peer) != {"host", "alias", "roots"}:
            raise ValueError("Each peer needs a host, alias and roots")
        label(peer["alias"])
        if not isinstance(peer["roots"], list) or not all(
            isinstance(r, str) for r in peer["roots"]
        ):
            raise ValueError("Expected a list of source paths")
    return cfg
