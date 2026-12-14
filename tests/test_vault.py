import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from session_vault import replica, sources
from session_vault.archive import Archive, snapshot_id
from session_vault.schedule import cycle, read_config
from session_vault.search import cold_block, context, coverage, index, message, reader, search, zstd


class Sandbox(unittest.TestCase):
    def setUp(self):
        sand = tempfile.TemporaryDirectory()
        self.addCleanup(sand.cleanup)
        self.root = Path(sand.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.v = Archive(self.root / "state", self.root / "key")
        self.v.env["HOME"] = str(self.home)

    def make(self, rel, body):
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body if isinstance(body, bytes) else body.encode())
        return path

    def user(self, body, app="claude"):
        msg = {"role": "user", "content": body}
        e = {
            "type": "user",
            "message": msg,
            "sessionId": "example",
            "timestamp": "2026-01-20T12:00:00Z",
        }
        if app == "codex":
            e = {
                "type": "response_item",
                "payload": dict(msg, type="message"),
                "timestamp": e["timestamp"],
            }
        return json.dumps(e, ensure_ascii=False) + "\n"

    def find(self, q, **kwargs):
        return list(search(self.v, q, **kwargs))


class Sources(Sandbox):
    def test_allowlist(self):
        keep = self.make(".claude/projects/test/session.jsonl", self.user("hello"))
        self.make(".claude/projects/test/memory/s.jsonl", "private")
        self.make(".claude/projects/test/.env.jsonl", "private")
        self.make(".claude/projects/test/token.jsonl", "private")
        self.make(".codex/auth.json", "private")
        self.make(".codex/settings.toml", "private")
        other = self.make(".ssh/private", "private")
        (keep.parent / "linked.jsonl").symlink_to(other)
        (keep.parent / "linked").symlink_to(other.parent)
        attachment = self.make(".dsh/attachments/v1/objects/ab/abc", "attachment")
        self.assertEqual(set(sources.collect(self.home)), {keep})
        self.assertEqual(set(sources.collect(self.home, True)), {keep, attachment})

    def test_untrusted_alias_or_root(self):
        for alias, roots in [
            ("-oX", [".dsh/sessions"]),
            ("demo", [".ssh"]),
            ("a:b", [".codex/sessions"]),
        ]:
            with self.assertRaises(ValueError):
                sources.pull(alias, roots, self.root / "mirror")
        with self.assertRaises(ValueError):
            snapshot_id("--help")

    def test_message_sources(self):
        self.assertEqual(
            message({"type": "user/message", "data": {"role": "user", "content": "go"}}),
            (0, "user", "go"),
        )
        self.assertEqual(
            message({"type": "PLANNER_RESPONSE", "content": "done"}), (0, "assistant", "done")
        )
        self.assertIsNone(
            message({"type": "api-request-blob", "message": {"role": "user", "content": "no"}})
        )
        self.assertIsNone(
            message({"type": "message", "message": {"role": "tool", "content": "no"}})
        )
        self.assertIsNone(
            message({"type": "response_item", "payload": {"type": "reasoning", "text": "no"}})
        )
        self.assertIsNone(
            message({"type": "user", "message": {"role": "user", "content": [{"type": "image"}]}})
        )

    def test_uniflo_cold_codec(self):
        block = zstd.compress(bytes([1, 2, 0, 0, 1, 97, 3]) + b"abc")
        self.assertEqual(list(cold_block(block)), [(1, 0, "a", "abc")])
        with self.assertRaises(ValueError):
            list(cold_block(zstd.compress(bytes([1, 2]))))

    def test_no_ambiguous_replica(self):
        same = {"Path": "data/a", "Size": 10, "Hashes": {"SHA-256": "f" * 64}}
        with self.assertRaises(ValueError):
            replica.remote_paths([same, same])
        for dest in ("old:", ":local:", "remote:../other", "-q:bad", "remote:/"):
            with self.assertRaises(ValueError):
                replica.publish(self.root, dest, self.root / "invalid", {})

    def test_sqlite_wal(self):
        db = self.home / "example.db"
        dest = self.root / "copy"
        with closing(sqlite3.connect(db)) as w:
            w.execute("pragma journal_mode=wal")
            w.execute("create table test(n int)")
            w.execute("insert into test values(7)")
            w.commit()
            sources.consistent_copy(db, dest)
        with closing(sqlite3.connect(dest)) as copy:
            self.assertEqual(copy.execute("select n from test").fetchone()[0], 7)

    def test_peer_roots_are_isolated(self):
        mirror = self.root / "mirror"
        mirror.mkdir()
        pick = mirror / ".dsh/sessions/abc/log.jsonl"
        other = mirror / ".codex/sessions/rollout-1.jsonl"
        for p in [pick, other]:
            p.parent.mkdir(parents=True)
            p.write_text("{}")
        with mock.patch("session_vault.sources.subprocess.run") as cmd:
            self.assertEqual(sources.pull("desk", [".dsh/sessions"], mirror), [pick])
            self.assertNotIn("--delete", cmd.call_args.args[0])

    def test_schedule_keeps_local_data_when_offline(self):
        opts = {
            "host": "desk",
            "remote": "cloud:example",
            "rclone_config": "secret.conf",
            "min_free_gib": 0,
            "index": True,
            "peers": [{"host": n, "alias": n, "roots": [".dsh/sessions"]} for n in ("a", "b")],
        }
        config = self.make("schedule.json", json.dumps(opts))

        def no_network(*args):
            raise ConnectionError("sensitive details")

        with (
            mock.patch.object(self.v, "capture", return_value={"ok": True}),
            mock.patch.object(self.v, "peer", side_effect=[TimeoutError(), {"files": 2}]),
            mock.patch.object(self.v, "check", return_value={"passed": True}),
            mock.patch.object(self.v, "publish") as publish,
            mock.patch("session_vault.schedule.index", return_value=[]) as build,
        ):
            status = cycle(self.v, read_config(config), before_publish=no_network)
        self.assertFalse(status["ok"])
        self.assertTrue(status["steps"]["local"]["ok"])
        self.assertTrue(status["steps"]["b-pull"]["ok"])
        self.assertFalse(status["steps"]["a-pull"]["ok"])
        self.assertFalse(status["steps"]["publish"]["ok"])
        publish.assert_not_called()
        build.assert_called_once()
        self.assertNotIn("sensitive details", (self.v.state / "schedule.json").read_text())
        for bad in ({"peers": "peer"}, {"index": "yes"}, {"min_free_gib": -1}, {"remote": "x:r"}):
            config.write_text(json.dumps(bad))
            with self.assertRaises(ValueError):
                read_config(config)

    def test_unsafe_permissions(self):
        self.v.key.write_text("dummy")
        self.v.key.chmod(0o644)
        with self.assertRaises(PermissionError):
            self.v.validate_key()
        self.v.state.mkdir()
        self.v.state.chmod(0o755)
        with self.assertRaises(PermissionError):
            self.v.prepare()

    def test_search_lock(self):
        with self.v.lock("search"), self.assertRaises(BlockingIOError):
            list(index(self.v))


@unittest.skipUnless(shutil.which("restic"), "restic required for integration tests")
class Integration(Sandbox):
    def test_live_reader_and_stable_context(self):
        self.v.init()
        header = json.dumps(
            {"type": "session_meta", "payload": {"id": "demo", "cwd": "/work/sample"}}
        )
        turn = json.dumps({"type": "turn_context", "payload": {"model": "example"}})
        log = (
            "\n".join([header, turn, ""]) + self.user("alpha", "codex") + self.user("beta", "codex")
        )
        log += '{"message":{"role":"user","content":"\\ud800"}}\n'
        p = self.make(".codex/sessions/rollout-1.jsonl", log)
        self.v.capture(self.home, "laptop")
        self.assertEqual(list(index(self.v))[0]["invalid_unicode"], 1)
        ref = self.find("alpha", project="sample", model="example")[0]["ref"]
        self.assertFalse(self.find("beta", project="missing"))
        self.assertEqual(list(coverage(self.v))[0]["with_transcript"], 1)
        with self.assertRaises(ValueError):
            list(context(self.v, "../outside"))
        with self.assertRaises(ValueError):
            self.find("ab\0c")
        with p.open("a") as f:
            f.write(self.user("charlie", "codex"))
        self.v.capture(self.home, "laptop")
        with closing(reader(self.v)) as db:
            db.execute("BEGIN")
            self.assertEqual(db.execute("select count(*) from hits").fetchone()[0], 2)
            list(index(self.v, rebuild=True))
            self.assertEqual(db.execute("select count(*) from hits").fetchone()[0], 2)
            self.assertEqual(self.find("alpha")[0]["ref"], ref)
            self.assertEqual(
                [x["text"] for x in context(self.v, ref)], ["alpha", "beta", "charlie"]
            )
            self.assertEqual(
                list(context(self.v, ref, radius=0, offset=2, max_chars=2))[0]["text"], "ph"
            )
        with mock.patch("session_vault.search.scan", side_effect=RuntimeError("bad stream")):
            with self.assertRaises(RuntimeError):
                list(index(self.v, rebuild=True))
        self.assertEqual(self.find("alpha")[0]["ref"], ref)

    def test_removed_original_and_late_append(self):
        p = self.make(".claude/projects/one/chat.jsonl", self.user("长按遥控器"))
        self.make(
            ".claude/history.jsonl",
            json.dumps({"sessionId": "old", "display": "long gone", "timestamp": 1720000000000})
            + "\n",
        )
        self.v.init()
        first = self.v.capture(self.home, "laptop")["sessions"]
        self.assertTrue(self.v.capture(self.home, "laptop")["sessions"]["unchanged"])
        list(index(self.v))
        with p.open("a") as f:
            f.write(self.user("second turn"))
        second = self.v.capture(self.home, "laptop")["sessions"]
        self.assertNotEqual(first["snapshot"], second["snapshot"])
        p.unlink()
        self.v.capture(self.home, "laptop")
        records = list(index(self.v))
        self.assertTrue(records[1]["incremental"])
        self.assertEqual(len(self.find("长按")), 1)
        self.assertEqual(self.find("遥控器")[0]["locator"], "1")
        self.assertEqual(self.find("second turn", role="user")[0]["locator"], "2")
        self.assertEqual(self.find("gone")[0]["evidence"], "input-log")
        self.assertFalse(self.find("gone", host="other"))
        self.assertFalse(self.find("gone", since="2026-01-01"))
        self.assertFalse(self.find("gone", evidence="transcript"))
        self.assertFalse(self.find("gone", role="assistant"))
        list(index(self.v, rebuild=True))
        self.assertEqual(self.find("second turn")[0]["snap"], second["snapshot"])
        target = self.root / "recovered"
        self.v.restore(first["snapshot"], target, [str(p)])
        self.assertEqual((target / str(p).lstrip("/")).read_text(), self.user("长按遥控器"))
        self.assertFalse(p.exists())
        with self.assertRaises(FileExistsError):
            self.v.restore(first["snapshot"], target)
        with self.assertRaises(ValueError):
            self.v.restore(first["snapshot"], self.root / "glob", ["/*"])
        self.assertTrue(self.v.check(full=True)["passed"])

    def test_zstd_and_bad_line(self):
        self.v.init()
        line = self.user('archived "quote" text', "codex").encode()
        self.make(".codex/archived_sessions/rollout-1.jsonl.zst", zstd.compress(line + b"{"))
        self.v.capture(self.home, "desk")
        self.assertEqual(list(index(self.v))[0]["invalid_json"], 1)
        self.assertEqual(len(self.find('"quote"', app="codex")), 1)

    def test_key_may_not_be_replaced(self):
        self.v.init()
        self.assertEqual(self.v.key.stat().st_mode & 0o777, 0o600)
        self.v.key.unlink()
        with self.assertRaises(RuntimeError):
            self.v.init()
        self.assertFalse(self.v.key.exists())

    def test_key_alias(self):
        self.v.init()
        p = self.home / ".claude/history.jsonl"
        p.parent.mkdir()
        os.link(self.v.key, p)
        with self.assertRaises(ValueError):
            self.v.capture(self.home, "local")

    def test_no_success_on_bad_archive(self):
        self.v.init()
        self.make(".codex/sessions/rollout-1.jsonl.zst", b"not zstd")
        self.v.capture(self.home, "local")
        with self.assertRaises(Exception):
            list(index(self.v))
        with closing(sqlite3.connect(self.v.state / "search.sqlite")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM imported").fetchone(), (0,))

    def test_source_label_is_stable(self):
        with mock.patch("session_vault.sources.pull", return_value=[]):
            with self.assertRaises(ValueError):
                self.v.peer("node-1", "server", [".codex/sessions"])
            with self.assertRaisesRegex(ValueError, "already bound"):
                self.v.peer("node-2", "server", [".codex/sessions"])

    @unittest.skipUnless(shutil.which("rclone"), "rclone required")
    def test_additive_replica(self):
        self.v.init()
        self.make(".pi/agent/sessions/x/log.jsonl", self.user("replica"))
        self.v.capture(self.home, "local")
        conf = self.root / "remote.conf"
        conf.write_text("[test]\ntype = local\n")
        conf.chmod(0o600)
        previous = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        dest = "test:replica"
        original = replica.remote_paths

        def disconnect(rows):
            parsed = original(rows)
            if any(k.startswith("data/") for k in parsed):
                raise OSError("interrupted after data pass")
            return parsed

        with mock.patch("session_vault.replica.remote_paths", side_effect=disconnect):
            with self.assertRaises(OSError):
                self.v.publish(dest, conf)
        self.assertFalse((self.root / "replica/snapshots").exists())
        self.assertEqual(self.v.publish(dest, conf)["snapshots"], 1)
        self.assertEqual(self.v.publish(dest, conf)["snapshots"], 1)
        self.assertTrue(self.v.probe(dest, conf)["passed"])
        obj = next((self.root / "replica/data").glob("*/*"))
        obj.chmod(0o600)
        obj.write_bytes(b"changed externally")
        with self.assertRaises(RuntimeError):
            self.v.publish(dest, conf)
        self.assertEqual(obj.read_bytes(), b"changed externally")
