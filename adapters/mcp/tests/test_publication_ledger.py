"""`okfy_publication_ledger` and `okfy_publication_salvage` through the real `serve` process. Fictional bundles only.

Standard library plus the adapter's own dependencies, so it runs without pytest too:
python3 -m unittest adapters/mcp/tests/test_publication_ledger.py"""
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock
from urllib.parse import unquote_to_bytes

from okfy import evolution, frontmatter, proposals, publication
from okfy.bundle import Bundle
from okfy.init import init_bundle

ACTOR, LEDGER = "fixture/1", "meta/memory.jsonl"
TOOL = "okfy_publication_ledger"
KEYS = {"version", "state", "reason", "path", "head", "file", "committed", "pending", "torn"}
IDENTITY = {f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER")
            for key, value in (("NAME", "Fixture"), ("EMAIL", "fixture@example.invalid"))}
HOOK = """#!/bin/sh
[ "$1" = committed ] && grep -q refs/okfy/epoch || exit 0
touch "{flag}/reached"
while [ ! -e "{flag}/go" ]; do sleep 0.02; done
"""


def extent(data, **more):
    return {"length": len(data), "sha256": hashlib.sha256(data).hexdigest(), **more}


class Server:
    """One raw stdio connection; the test reads and answers in order."""

    def __init__(self, base, private=True):
        env = {k: v for k, v in os.environ.items() if k != "OKFY_PUBLICATION_SCRATCH"}
        if private:
            env["OKFY_PUBLICATION_SCRATCH"] = str(base / "scratch")
        self.proc = subprocess.Popen([sys.executable, "-m", "okfy_mcp", "serve", str(base / "memory")],
                                     env=env, text=True, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.ids = 100
        self.ask("initialize", protocolVersion="2025-06-18", capabilities={},
                 clientInfo={"name": "fixture", "version": "1"})
        self.line({"method": "notifications/initialized"})

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.proc.kill()
        self.proc.communicate()

    def line(self, message):
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.proc.stdin.flush()

    def send(self, method, **params):
        self.ids += 1
        self.line({"id": self.ids, "method": method, "params": params})

    def ask(self, method, **params):
        self.send(method, **params)
        while True:
            message = json.loads(self.proc.stdout.readline())
            if message.get("id") == self.ids:
                return message["result"]

    def call(self, name, **arguments):
        result = self.ask("tools/call", name=name, arguments=arguments)
        assert not result.get("isError"), result
        return json.loads(result["content"][0]["text"])


class Fixture(unittest.TestCase):
    def setUp(self):
        made = tempfile.TemporaryDirectory()
        self.addCleanup(made.cleanup)
        self.base = Path(made.name).resolve()
        before = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(before)))
        os.environ.update(IDENTITY)
        for name in ("empty", "scratch"):
            (self.base / name).mkdir()
        self.root = init_bundle(self.base / "memory", self.base / "empty")
        purpose = self.root / "meta/purpose.md"
        meta, body = frontmatter.parse(purpose.read_text())
        meta["direct"] = {"prefixes": ["notes/"], "proposal_only": ["charter"]}
        purpose.write_text(frontmatter.serialize(meta, body))
        (self.root / "notes").mkdir()
        for cid in ("charter", "notes/a"):
            (self.root / f"{cid}.md").write_text(
                frontmatter.serialize(evolution.minimal_metadata(cid, "Old."), "Old."))
        self.git("add", "-A")
        self.git("commit", "-qm", "fictional provisioning")
        self.bundle, self.server = Bundle(self.root), None
        self.ledger = self.root / LEDGER

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                              capture_output=True).stdout

    def propose(self, word):
        """File a real proposal; returns the ledger bytes it appended."""
        old = self.ledger.read_bytes() if self.ledger.exists() else b""
        meta = {**evolution.minimal_metadata("charter", word), "title": word}
        proposals.propose(self.bundle, meta, f"{word} secret text.", "charter", "update",
                          f"{word} secret note", actor=ACTOR)
        return self.ledger.read_bytes()[len(old):]

    def write(self, text="New."):
        out = proposals.write_direct(
            self.bundle, "notes/a", actor=ACTOR, text=text,
            expect_sha256=evolution.digest((self.root / "notes/a.md").read_bytes()))
        self.assertEqual(out["effect"], "committed", out)

    def committed(self):
        return self.git("show", f"HEAD:{LEDGER}")

    def snapshot(self):
        return {str(p): (p.lstat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in self.root.rglob("*")}

    def look(self, server=None):
        """The tool's answer, after checking that it changed and quoted nothing."""
        if server is None:
            if self.server is None:         # one connection for all looks of a test
                self.server = Server(self.base)
                self.addCleanup(self.server.__exit__)
            server = self.server
        before = self.snapshot()
        out = server.call(TOOL)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(set(out), KEYS)
        self.assertEqual((out["version"], out["path"]), (1, LEDGER))
        self.assertEqual(out["reason"] is None, out["state"] == "valid")
        for word in ("secret", "charter", ACTOR, "propose"):
            self.assertNotIn(word, json.dumps(out))
        if out["state"] == "unknown":
            self.assertEqual({out[k] for k in ("head", "file", "committed", "pending", "torn")}, {None})
        else:
            self.assertEqual(out["head"], self.git("rev-parse", "HEAD").decode().strip())
            live = self.ledger.read_bytes() if self.ledger.exists() else b""
            self.assertEqual(out["file"], extent(live))
        return out

    def expect(self, state, server=None, **parts):
        out = self.look(server)
        self.assertEqual(out["state"], state, out)
        for key, value in parts.items():
            self.assertEqual(out[key], value, key)
        return out


class PublicationLedger(Fixture):
    def test_only_on_the_private_connection(self):
        with Server(self.base, private=False) as plain, Server(self.base) as private:
            self.assertNotIn(TOOL, {t["name"] for t in plain.ask("tools/list")["tools"]})
            self.assertTrue(plain.ask("tools/call", name=TOOL, arguments={})["isError"])
            tool, = [t for t in private.ask("tools/list")["tools"] if t["name"] == TOOL]
            self.assertEqual(tool["inputSchema"]["properties"], {})

    def test_clean_one_several_and_superseded(self):
        empty = extent(b"")
        with Server(self.base) as server:
            self.expect("valid", server, committed=empty, pending={**empty, "rows": 0}, torn=None)
            # HEAD has no ledger yet: everything is pending.
            rows = self.propose("First")
            self.expect("valid", server, committed=empty, pending=extent(rows, rows=1))
            self.write()
            base = self.committed()
            self.assertEqual(base, self.ledger.read_bytes())
            self.expect("valid", server, committed=extent(base), pending={**empty, "rows": 0})
            rows = self.propose("Second") + self.propose("Third")
            self.expect("valid", server, committed=extent(base), pending=extent(rows, rows=2))
            old = next((self.root / "proposals").glob("*.md"))
            before = self.ledger.read_bytes()
            proposals.propose(self.bundle, evolution.minimal_metadata("charter", "Fourth"),
                              "Fourth secret text.", "charter", "update", "n", actor=ACTOR,
                              supersedes=self.bundle.concept_id(old))
            rows += self.ledger.read_bytes()[len(before):]
            self.assertIn(b'"event": "superseded"', rows)
            self.expect("valid", server, committed=extent(base), pending=extent(rows, rows=4))

    def test_torn(self):
        self.write()
        base, rows = self.committed(), self.propose("First")
        accept = json.dumps({**json.loads(rows), "event": "accept", "receipt": {"id": "x"}}).encode()
        for torn, kind in ((rows[:40], "fragment"), (rows[:-2], "fragment"), (rows[:-1], "proposal"),
                           (b"\xc3", "fragment"), (b"\0" * 9, "fragment"), (b"  ", "fragment"),
                           (accept, "other"), (b"{}", "other")):
            for whole, count in ((b"", 0), (rows, 1)):
                with self.subTest(torn=torn, count=count):
                    self.ledger.write_bytes(base + whole + torn)
                    self.expect("torn", committed=extent(base), pending=extent(whole, rows=count),
                                torn=extent(torn, kind=kind))

    def test_a_whole_proposal_without_its_line_end_is_not_a_fragment(self):
        """Its proposal is filed, and OKFy's next append completes the row: nothing to discard."""
        self.write()
        base, first = self.committed(), self.propose("First")
        self.ledger.write_bytes(base + first[:-1])
        self.expect("torn", pending=extent(b"", rows=0), torn=extent(first[:-1], kind="proposal"))
        self.propose("Second")
        whole = self.ledger.read_bytes()[len(base):]
        self.assertTrue(whole.startswith(first))
        self.expect("valid", committed=extent(base), pending=extent(whole, rows=2), torn=None)

    def test_invalid_complete_rows(self):
        self.write()
        base, rows = self.committed(), self.propose("First")
        row = json.loads(rows)
        receipt = {"id": str(uuid.uuid4()), "request": "0" * 64, "operation": "write", "sha256": "0" * 64}
        for bad in ({**row, "receipt": receipt}, {**row, "receipt": None}, {**row, "event": "accept"},
                    {**row, "event": "accept", "receipt": receipt, "origin": "agent-direct"},
                    {**row, "event": "reject"}, {**row, "event": "secret"}, {**row, "at": "secret"},
                    {"event": "propose"}, [], rows[:40], b"\xff"):
            line = bad if isinstance(bad, bytes) else json.dumps(bad).encode()
            for tail in (b"", rows, rows[:40]):         # a torn row does not hide a bad one
                with self.subTest(bad=line, tail=len(tail)):
                    self.ledger.write_bytes(base + rows + line + b"\n" + tail)
                    self.expect("invalid", committed=extent(base), pending=None, torn=None)

    def test_changed_committed_rows(self):
        self.write()
        base, rows = self.committed(), self.propose("First")
        self.assertIn(b"fixture/1", base)
        for live in (base.replace(b"fixture/1", b"fixture/2") + rows, rows, base[:-1], base[:30], b"",
                     rows + base, base.replace(b"fixture/1", b"fixture/2") + rows[:40]):
            with self.subTest(live=live[:20], length=len(live)):
                self.ledger.write_bytes(live)
                self.expect("changed", committed=extent(base), pending=None, torn=None)
        self.ledger.unlink()
        self.expect("changed", file=extent(b""), committed=extent(base))
        # Only the index is altered: the next commit would ship that.
        self.ledger.write_bytes(base.replace(b"fixture/1", b"fixture/2"))
        self.git("add", LEDGER)
        self.ledger.write_bytes(base + rows)
        self.assertIn("index", self.expect("changed")["reason"])

    def test_committed_row_without_line_end(self):
        self.write()
        self.ledger.write_bytes(self.ledger.read_bytes()[:-1])
        self.git("commit", "-qam", "owner")
        base = self.committed()
        rows = self.propose("First")
        self.assertTrue(rows.startswith(b"\n"))
        self.expect("valid", committed=extent(base), pending=extent(rows, rows=1))
        self.ledger.write_bytes(base + rows[1:])        # would glue onto the committed row
        self.expect("changed", committed=extent(base))

    def test_unknown(self):
        self.write()
        self.propose("First")
        live = self.ledger.read_bytes()
        with Server(self.base) as server:
            with proposals.review_lock(self.bundle, direct=True):
                self.expect("unknown", server)
            self.ledger.write_bytes(live.replace(b"\n", b"\r\n"))
            self.expect("unknown", server)
            self.ledger.unlink()
            self.ledger.symlink_to(self.base / "elsewhere")
            self.assertEqual(server.call(TOOL)["state"], "unknown")
            self.ledger.unlink()
            self.ledger.write_bytes(live)
            self.expect("valid", server)
            (self.root / ".git/HEAD").write_text("ref: refs/heads/none\n")
            self.assertEqual(server.call(TOOL)["state"], "unknown")

    def test_a_change_while_reading_is_unknown(self):
        self.write()
        self.propose("First")
        real = publication.ledger_prefix_check
        self.addCleanup(setattr, publication, "ledger_prefix_check", real)

        def once(change):
            def check(*args):
                publication.ledger_prefix_check = real
                out = real(*args)
                change()
                return out
            publication.ledger_prefix_check = check
            return publication.ledger_state(self.bundle)

        def append():
            with open(self.ledger, "ab") as fh:
                fh.write(b"{}\n")

        live, lock = self.ledger.read_bytes(), publication.index_path(self.bundle).parent / "review.lock"
        self.assertEqual(once(append)["state"], "unknown")
        self.ledger.write_bytes(live)
        self.assertEqual(once(lambda: self.git("commit", "-q", "--allow-empty", "-m", "x"))["state"],
                         "unknown")
        lock.unlink()
        self.assertEqual(once(lock.touch)["state"], "unknown")
        lock.unlink()
        self.assertEqual(publication.ledger_state(self.bundle)["state"], "valid")
        self.assertFalse(lock.exists())

    def test_proposal_filed_into_an_interrupted_publication(self):
        """Killed after the refs moved and before the files did; then a proposal arrives."""
        first, flag = self.propose("First"), self.base / "flag"
        flag.mkdir()
        hook = self.root / ".git/hooks/reference-transaction"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(HOOK.format(flag=flag))
        hook.chmod(0o755)
        with Server(self.base) as server:
            server.send("tools/call", name="okfy_write", arguments={
                "concept_id": "notes/a", "actor": ACTOR, "content": "New.", "attempt": str(uuid.uuid4()),
                "expect_sha256": evolution.digest((self.root / "notes/a.md").read_bytes())})
            asked = json.loads(server.proc.stdout.readline())
            server.line({"id": asked["id"], "result": {"stored": True}})
            self.until((flag / "reached").exists)
            server.proc.send_signal(signal.SIGKILL)
            server.proc.wait()
        with Server(self.base) as server:
            self.expect("unknown", server)          # git, still in the hook, holds the lock
            (flag / "go").touch()
            self.until(lambda: server.call(TOOL)["state"] != "unknown")
            base = self.committed()
            self.assertTrue(base.startswith(first) and len(base) > len(first))
            self.assertEqual(self.ledger.read_bytes(), first)
            second = self.propose("Second")
            self.expect("changed", server, committed=extent(base), file=extent(first + second))
            out = server.call("okfy_publication_recover", intent=asked["params"]["intent"])
            self.assertEqual((out["outcome"], out["settlement"]), ("published", "settled"))
            self.expect("valid", server, committed=extent(base), pending=extent(second, rows=1))
            self.assertEqual(self.ledger.read_bytes(), base + second)

    def until(self, ready):
        end = time.monotonic() + 20
        while not ready():
            self.assertLess(time.monotonic(), end, "timed out")
            time.sleep(0.05)


# A writer that is killed at one point of `salvage`: `python -c DIE <bundle> <point>`, expected on stdin.
DIE = """
import json, os, signal, sys
from okfy import proposals, publication
from okfy.bundle import Bundle
real, seen = publication._sync, []
def die(*_):
    os.kill(os.getpid(), signal.SIGKILL)
def sync(path):
    seen.append(path)
    if len(seen) == int(sys.argv[2]):
        die()
    real(path)
publication._sync = sync
if sys.argv[2] == "0":
    proposals.os.replace = die
publication.salvage(Bundle(sys.argv[1]), json.load(sys.stdin))
"""


class SalvageFixture(Fixture):
    TOOL = "okfy_publication_salvage"

    def setUp(self):
        super().setUp()
        self.write()
        self.log = self.root / "log.md"
        self.base_log = self.log.read_bytes()

    def tear(self, *words, cut=40):
        """Whole pending proposals, then the start of one more row; returns (rows, fragment)."""
        rows = b"".join(self.propose(word) for word in words)
        torn = (rows or self.committed())[:cut]
        with open(self.ledger, "ab") as fh:
            fh.write(torn)
        return rows, torn

    def salvage(self, expected, server=None):
        self.look(server)               # opens the connection
        out = (server or self.server).call(self.TOOL, expected=expected)
        self.assertLessEqual({"version", "effect", "replayed", "reason", "fragment", "ledger"}, set(out))
        for word in ("secret text", "charter", ACTOR, "ghp_"):
            self.assertNotIn(word, json.dumps(out))
        return out

    def refused(self, expected, reason=""):
        before = self.snapshot()
        out = self.salvage(expected)
        self.assertEqual((out["effect"], out["error"]), ("refused", "E_LEDGER_SALVAGE"), out)
        self.assertIn(reason, out["reason"])
        self.assertEqual((out["fragment"], out["ledger"]), (None, None))
        self.assertEqual(self.snapshot(), before)
        return out

    def salvaged(self, expected, rows, torn, replayed=False):
        out = self.salvage(expected)
        self.assertEqual((out["effect"], out["replayed"], out["reason"]), ("salvaged", replayed, None), out)
        self.assertEqual(out["fragment"], extent(torn))
        self.assertEqual(out["ledger"], self.look())
        self.assertEqual(out["ledger"]["state"], "valid")
        self.assertEqual(self.ledger.read_bytes(), self.committed() + rows)

    def records(self, data=None):
        lines = (self.log.read_bytes() if data is None else data).split(b"\n")
        return [line for line in lines if b" salvage: " in line]

    def publish(self, content="Published."):
        self.look()
        server, attempt = self.server, str(uuid.uuid4())
        server.send("tools/call", name="okfy_write", arguments={
            "concept_id": "notes/a", "actor": ACTOR, "content": content, "attempt": attempt,
            "expect_sha256": evolution.digest((self.root / "notes/a.md").read_bytes())})
        call = server.ids
        while True:
            message = json.loads(server.proc.stdout.readline())
            if message.get("method") == "host/command":
                self.intent = message["params"]["intent"]
                server.line({"id": message["id"], "result": {"stored": True}})
            elif message.get("id") == call:
                return json.loads(message["result"]["content"][0]["text"])


class Salvage(SalvageFixture):
    def test_only_on_the_private_connection(self):
        with Server(self.base, private=False) as plain:
            self.assertNotIn(self.TOOL, {t["name"] for t in plain.ask("tools/list")["tools"]})

    def test_several_proposals_and_the_next_publication(self):
        queue = lambda: {p.name: p.read_bytes() for p in (self.root / "proposals").glob("*")}  # noqa: E731
        rows, torn = self.tear("First", "Second", "Third")
        draft = self.root / "notes/draft.md"
        draft.write_text("My draft.")
        filed, index, refs = queue(), self.git("ls-files", "-s"), self.git("for-each-ref")
        self.assertEqual(self.publish()["effect"], "uncertain")     # what the tear blocks
        self.salvaged(self.look(), rows, torn)
        line, = self.records()
        self.assertEqual(self.log.read_bytes(), self.base_log + line + b"\n")
        self.assertRegex(line.decode(), r"^- \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ salvage: torn last row")
        self.assertIn(hashlib.sha256(torn).hexdigest().encode(), line)
        self.assertEqual(unquote_to_bytes(line.split(b"`")[1]), torn)
        self.assertEqual((queue(), self.git("ls-files", "-s"), self.git("for-each-ref")), (filed, index, refs))

        out = self.publish()
        self.assertEqual((out["effect"], out["outcome"], out["settlement"]), ("committed", "published", "settled"))
        log = self.git("show", "HEAD:log.md")
        self.assertEqual((self.records(log), self.log.read_bytes()), ([line], log))
        self.assertTrue(self.committed().startswith(self.git("show", f"HEAD~:{LEDGER}") + rows))
        self.expect("valid", pending={**extent(b""), "rows": 0})
        self.assertEqual((queue(), draft.read_text()), (filed, "My draft."))
        # An independent one, after another tear at another place.
        rows, again = self.tear("Fourth", cut=33)
        self.salvaged(self.look(), rows, again)
        self.assertEqual(self.publish("Again.")["settlement"], "settled")
        self.assertEqual(len(self.records(self.git("show", "HEAD:log.md"))), 2)
        self.assertEqual(self.publish("Third.")["settlement"], "settled")

    def test_two_cuts_before_one_publication_and_an_in_place_write(self):
        rows, torn = self.tear("First")
        self.salvaged(self.look(), rows, torn)
        self.tear(cut=12)
        self.salvaged(self.look(), rows, self.committed()[:12])
        lines = self.records()
        self.assertEqual(len(lines), 2)
        self.write("In place.")
        self.assertEqual(self.records(self.git("show", "HEAD:log.md")), lines)

    def test_killed_at_every_step(self):
        """0: before the log is replaced; 1: replaced, not synced; 2: before its directory is
        synced; 3: cut, not synced. The same call then finishes, once."""
        for point, saved, cut in (("0", 0, False), ("1", 1, False), ("2", 1, False), ("3", 1, True)):
            with self.subTest(point=point):
                rows, torn = self.tear("Row" + point)
                expected, before = self.look(), len(self.records())
                live = self.ledger.read_bytes()
                died = subprocess.run([sys.executable, "-c", DIE, str(self.root), point],
                                      input=json.dumps(expected), text=True, capture_output=True)
                self.assertEqual(died.returncode, -signal.SIGKILL, died.stderr)
                self.assertEqual(self.ledger.read_bytes(), live[:-len(torn)] if cut else live)
                self.assertEqual(len(self.records()) - before, saved)
                if saved and not cut:
                    self.assertEqual(self.publish()["effect"], "uncertain")
                for replayed in (cut, True):
                    self.salvaged(expected, rows, torn, replayed)
                    self.assertEqual(len(self.records()) - before, 1)
                self.assertEqual(self.publish(f"After {point}.")["settlement"], "settled")
                self.assertEqual(self.records(self.git("show", "HEAD:log.md")), self.records())
                self.refused(expected)

    def test_saved_and_synced_before_the_cut(self):
        rows, torn = self.tear("First")
        expected, size, seen = self.look(), self.ledger.stat().st_size, []
        real = publication._sync

        def sync(path, fail=None):
            seen.append((path, self.ledger.stat().st_size, len(self.records())))
            if path == fail:
                raise OSError("secret text")
            real(path)
        for fail in (self.log, self.root):
            with mock.patch.object(publication, "_sync", lambda path, fail=fail: sync(path, fail)):
                out = publication.salvage(self.bundle, expected)
            self.assertEqual((out["effect"], out["reason"]), ("uncertain", "could not finish (OSError)"))
            self.assertEqual(self.ledger.stat().st_size, size)
        seen.clear()
        with mock.patch.object(publication, "_sync", sync):
            self.assertEqual(publication.salvage(self.bundle, expected)["effect"], "salvaged")
        self.assertEqual(seen, [(self.log, size, 1), (self.root, size, 1), (self.ledger, size - len(torn), 1)])

    def test_a_change_after_the_save_stops_the_cut(self):
        self.tear("First")
        expected, real = self.look(), publication._sync

        def sync(path):
            real(path)
            if path == self.root:
                with open(self.ledger, "ab") as fh:
                    fh.write(b"x")
        with mock.patch.object(publication, "_sync", sync):
            out = publication.salvage(self.bundle, expected)
        self.assertEqual(out["effect"], "uncertain")
        self.assertTrue(self.ledger.read_bytes().endswith(b"x"))
        self.refused(expected)

    def test_similar_text_is_not_the_record(self):
        rows, torn = self.tear("First")
        expected = self.look()
        good = evolution.salvage_line("2026-01-01T00:00:00Z", (len(self.committed() + rows), hashlib.sha256(
            self.committed() + rows).hexdigest()), torn)
        for fake in (b"  " + good, good + b" ", good.replace(b"2026-01-01T", b"2026-01-01 "),
                     good.replace(b"%22", b"%27", 1), good.replace(b"%7B", b"%7b", 1), b"> " + good + b" seen"):
            with self.subTest(fake=fake[:30]):
                self.assertNotEqual(fake, good)
                self.log.write_bytes(self.base_log + fake + b"\n")
                self.salvaged(expected, rows, torn)
                self.assertEqual(len(self.records()), 2)
                self.assertTrue(self.log.read_bytes().startswith(self.base_log + fake + b"\n"))
                self.assertEqual(self.publish()["effect"], "uncertain")
                self.ledger.write_bytes(self.committed() + rows + torn)
        self.log.write_bytes(self.base_log + good + b"\n")
        self.salvaged(expected, rows, torn)
        self.assertEqual(self.records(), [good])

    def test_only_a_fragment_is_cut(self):
        base, row = self.committed(), self.propose("First")
        deep = b'{"a":' + b"[" * 200000
        for tail in (row, row[:-1], b"{}", b"[]", row[:-1] + row[:30], row[:-1] + b"\0\0", b"\0" + row[:-1],
                     row[:-1] + b"\xff", row[:40] + b"\n", row[:40] + b"\n" + row[:40], b"{}\n" + row[:40], deep):
            with self.subTest(tail=tail[-20:], length=len(tail)):
                self.ledger.write_bytes(base + row + tail)
                seen = self.look()
                self.refused(seen)
                if seen["state"] != "unknown":      # nor when the caller calls it a fragment
                    self.refused({**seen, "state": "torn", "pending": extent(row, rows=1),
                                  "torn": extent(tail, kind="fragment")})
        self.ledger.write_bytes(base.replace(b"fixture/1", b"fixture/2") + row + row[:40])
        self.refused(self.look())

    def test_expected_must_be_exact(self):
        rows, torn = self.tear("First")
        good = self.look()
        for bad in ({}, {**good, "version": True}, {**good, "head": "0" * 40}, {**good, "extra": 1},
                    {k: v for k, v in good.items() if k != "reason"}, {**good, "path": "log.md"},
                    {**good, "committed": None}, {**good, "torn": {**good["torn"], "kind": "proposal"}},
                    {**good, "pending": {**good["pending"], "rows": 2}},
                    {**good, "torn": {**good["torn"], "sha256": "0" * 64}}):
            self.refused(bad)
        self.git("commit", "-q", "--allow-empty", "-m", "moved")
        self.refused(good)
        good = self.look()
        with proposals.review_lock(self.bundle, direct=True):
            before = self.snapshot()
            self.assertEqual(self.server.call(self.TOOL, expected=good)["effect"], "refused")
            self.assertEqual(self.snapshot(), before)
        self.git("add", LEDGER)
        self.refused(self.look(), "staged")
        self.git("reset", "-q")
        self.log.unlink()
        self.refused(self.look(), "log.md is missing")
        self.log.symlink_to(self.base / "elsewhere")
        self.assertEqual(self.salvage(good)["effect"], "refused")
        self.log.unlink()
        self.log.write_bytes(self.base_log)
        self.salvaged(self.look(), rows, torn)

    def test_secret(self):
        base, row, key = self.committed(), self.propose("First"), b"ghp_" + b"A1b2" * 9
        for torn in (b'{"action": "update", "note": "' + key, b'{"note": "x\\n' + key + b'", "p',
                     b'{"note": "\\u0067' + key[1:] + b'", "p', b'{"n": "' + key + b'", "p": "\xc3'):
            with self.subTest(torn=torn[:20]):
                self.ledger.write_bytes(base + row + torn)
                self.refused(self.look(), "secret-shaped value (rule github-token)")

    def test_other_log_changes_still_stop_a_publication(self):
        rows, torn = self.tear("First")
        self.salvaged(self.look(), rows, torn)
        line, live = self.records()[0], self.log.read_bytes()
        cut = (len(self.committed() + rows), hashlib.sha256(self.committed() + rows).hexdigest())
        make = lambda kept, data: evolution.salvage_line("2026-01-01T00:00:00Z", kept, data) + b"\n"  # noqa: E731
        refs = self.git("for-each-ref")
        for bad in (live + b"- my note\n", live + b"\n", live[:-1], live + line + b"\n", b"x" + live,
                    self.base_log + b"- my note\n" + line + b"\n", self.base_log[:-1] + line + b"\n",
                    self.base_log + make((cut[0], "0" * 64), torn), self.base_log + make((10 ** 9, cut[1]), torn),
                    self.base_log + make(cut, rows[:-1]), self.base_log + make(cut, b'{"a": "ghp_' + b"A1b2" * 9)):
            with self.subTest(bad=bad[-60:]):
                self.log.write_bytes(bad)
                self.assertEqual(self.publish()["effect"], "uncertain")
                self.assertEqual((self.git("for-each-ref"), self.log.read_bytes()), (refs, bad))
        self.log.write_bytes(live)
        self.git("add", "log.md")
        self.assertNotIn(self.publish().get("effect"), ("committed",))
        self.git("reset", "-q")
        self.assertEqual(self.publish()["settlement"], "settled")

    def test_drafts_and_line_ends(self):
        """A draft in the log stays, and so does a committed last line without its LF."""
        rows, torn = self.tear("First")
        draft = self.base_log + b"my draft \xff\r\nhalf a line"
        self.log.write_bytes(draft)
        self.salvaged(self.look(), rows, torn)
        self.assertEqual(self.log.read_bytes(), draft + b"\n" + self.records()[0] + b"\n")
        self.log.write_bytes(self.base_log[:-1])
        self.git("commit", "-qm", "owner", "--", "log.md")
        self.tear()
        self.salvaged(self.look(), rows, self.committed()[:40])
        self.assertEqual(self.log.read_bytes(), self.base_log[:-1] + b"\n" + self.records()[0] + b"\n")
        self.assertEqual(self.publish()["settlement"], "settled")

    def test_heading_text_in_a_fragment(self):
        """A fragment that quotes today's log heading cannot attract the next log line."""
        today = time.strftime("## %Y-%m-%d").encode()
        torn = b'{"note": "' + today + b" `x` [a](b.md) \r\0 \xc3"
        with open(self.ledger, "ab") as fh:
            fh.write(torn)
        self.salvaged(self.look(), b"", torn)
        line, = self.records()
        self.assertEqual(self.publish()["settlement"], "settled")
        self.assertEqual(self.records(self.git("show", "HEAD:log.md")), [line])

    def test_interrupted_publication_carries_the_record(self):
        """Refs moved, files did not: recovery brings the published log, record included."""
        rows, torn = self.tear("First")
        self.salvaged(self.look(), rows, torn)
        live = {path: path.read_bytes() for path in (self.log, self.ledger, self.root / "notes/a.md")}
        self.assertEqual(self.publish()["settlement"], "settled")
        self.git("read-tree", "HEAD~")
        for path, data in live.items():
            path.write_bytes(data)
        out = self.server.call("okfy_publication_recover",
                               intent={**self.intent, "phase": "intent", "outcome": "unknown"})
        self.assertEqual((out["outcome"], out["settlement"]), ("published", "settled"), out)
        self.assertEqual(self.log.read_bytes(), self.git("show", "HEAD:log.md"))
        self.assertEqual(len(self.records()), 1)


class OwnerDecisions(SalvageFixture):
    """`accept`, `reject`, `dismiss` and `refine` commit the ledger: never a damaged end of it."""

    def setUp(self):
        super().setUp()
        self.pid = lambda word: next(self.bundle.concept_id(p) for p in (self.root / "proposals").glob("*.md")
                                     if word in p.read_text())
        (self.root / "notes/b.md").write_text(
            frontmatter.serialize(evolution.minimal_metadata("notes/b", "Old."), "Old."))
        self.git("add", "notes/b.md")
        self.rejection("Settled")
        self.base_log = self.log.read_bytes()

    def rejection(self, word):
        """A standing one on a page of its own, for `dismiss` to answer."""
        proposals.propose(self.bundle, {**evolution.minimal_metadata("notes/b", word), "title": word},
                          f"{word} text.", "notes/b", "update", word, actor=ACTOR)
        proposals.reject(self.bundle, self.pid(word), "no")

    def decisions(self, word):
        text = (self.root / "notes/a.md").read_text() + f"{word} refined.\n"
        return {"reject": lambda: proposals.reject(self.bundle, self.pid(word), "no"),
                "accept": lambda: proposals.accept(self.bundle, self.pid(word)),
                "dismiss": lambda: proposals.dismiss(self.bundle, "notes/b", "settled"),
                "refine": lambda: proposals.refine(self.bundle, "notes/a", text)}

    def everything(self):
        """Every file with its time, .git included: index, refs, reflogs and objects."""
        return self.snapshot(), self.git("ls-files", "-s"), self.git("for-each-ref")

    def stopped(self, word):
        for name, decide in self.decisions(word).items():
            with self.subTest(decision=name):
                before = self.everything()
                with self.assertRaisesRegex(ValueError, "^E_MEMORY_LINE: ") as caught:
                    decide()
                self.assertEqual(self.everything(), before)
                self.assertIn("okfy.publication.salvage", str(caught.exception))
                self.assertNotIn("secret text", str(caught.exception))

    def test_damaged_ends_stop_every_decision(self):
        rows = self.propose("First")
        whole = self.ledger.read_bytes()
        for tail in (rows[:40], rows[:-2], b"\0" * 9, b"\xc3", b"  ", b"{}", rows[:-1] + b"\0", rows[:-1] + rows[:30],
                     rows[:-1] + rows[:-1], rows[:40] + b"\n", rows[:40] + b"\n" + rows, b"\xff\n",
                     b'{"a":' + b"[" * 200000, b'{"a": ' + b"9" * 5000):
            with self.subTest(tail=tail[-20:], length=len(tail)):
                self.ledger.write_bytes(whole + tail)
                self.stopped("First")

    def test_the_line_is_named_and_the_command_line_refuses_too(self):
        rows, _ = self.tear("First")
        before = self.everything()
        out = subprocess.run([sys.executable, "-m", "okfy.cli", "review", "reject", str(self.root),
                              self.pid("First"), "--reason", "no"], text=True, capture_output=True)
        self.assertNotEqual(out.returncode, 0)
        line = (self.committed() + rows).count(b"\n") + 1
        self.assertIn(f"E_MEMORY_LINE: {LEDGER} line {line}: not JSON", out.stdout + out.stderr)
        self.assertNotIn("Traceback", out.stderr)
        self.assertEqual(self.everything(), before)

    def test_salvage_then_the_decision_then_an_independent_write(self):
        for name in ("reject", "accept", "dismiss", "refine"):
            with self.subTest(decision=name):
                rows, torn = self.tear("Row" + name)
                self.stopped("Row" + name)
                self.salvaged(self.look(), rows, torn)
                old = self.git("rev-parse", "HEAD")
                self.decisions("Row" + name)[name]()
                self.assertEqual(self.git("rev-parse", "HEAD~"), old)
                self.assertEqual(self.committed(), self.ledger.read_bytes())
                self.assertIn(rows, self.committed())
                evolution._rows(self.committed())       # raises on any unreadable row
                self.assertEqual(self.records(self.git("show", "HEAD:log.md")), self.records())
                self.assertEqual(self.publish(f"After {name}.")["settlement"], "settled")
                self.write(f"In place after {name}.")
        self.assertEqual(len(self.records()), 4)

    def test_between_the_saved_record_and_the_cut(self):
        for point in ("1", "2"):
            rows, torn = self.tear("Row" + point)
            expected, live = self.look(), self.ledger.read_bytes()
            died = subprocess.run([sys.executable, "-c", DIE, str(self.root), point],
                                  input=json.dumps(expected), text=True, capture_output=True)
            self.assertEqual(died.returncode, -signal.SIGKILL, died.stderr)
            self.assertEqual((self.ledger.read_bytes(), len(self.records())), (live, int(point)))
            self.stopped("Row" + point)
            self.salvaged(expected, rows, torn)         # HEAD did not move: the same call still finishes
            proposals.reject(self.bundle, self.pid("Row" + point), "no")
            self.assertEqual(self.publish(f"After {point}.")["settlement"], "settled")

    def test_a_whole_proposal_without_its_line_end_passes(self):
        for name in ("dismiss", "refine", "reject", "accept"):
            with self.subTest(decision=name):
                rows = self.propose("Row" + name)
                self.ledger.write_bytes(self.ledger.read_bytes()[:-1])
                self.expect("torn", torn=extent(rows[:-1], kind="proposal"))
                self.decisions("Row" + name)[name]()
                self.assertIn(rows, self.committed())
                evolution._rows(self.committed())
                self.expect("valid", pending={**extent(b""), "rows": 0})
        self.assertEqual(self.publish()["settlement"], "settled")

    def test_what_is_committed_already_does_not_block(self):
        """An unreadable row in HEAD, with or without its LF, and CRLF line ends in the file."""
        for end in (b"\n", b""):
            with self.subTest(end=end):
                self.ledger.write_bytes(self.ledger.read_bytes() + b'{"old": "damage' + end)
                self.git("commit", "-qm", "owner", "--", LEDGER)
                proposals.refine(self.bundle, "notes/a", (self.root / "notes/a.md").read_text() + "More.\n")
                self.assertEqual(self.committed(), self.ledger.read_bytes())
        self.ledger.write_bytes(self.ledger.read_bytes().replace(b"\n", b"\r\n") + b'{"new')
        with self.assertRaisesRegex(ValueError, "E_MEMORY_LINE"):
            proposals.dismiss(self.bundle, "notes/b", "settled")
        self.ledger.write_bytes(self.ledger.read_bytes()[:-5])
        proposals.dismiss(self.bundle, "notes/b", "settled")

    def test_without_a_repository_only_the_last_row_is_judged(self):
        (self.root / ".git").rename(self.base / "elsewhere.git")
        rows = self.ledger.read_bytes()
        text = (self.root / "notes/a.md").read_text()
        self.ledger.write_bytes(rows + b'{"old": "damage\n' + b'{"new')
        with self.assertRaisesRegex(ValueError, "E_MEMORY_LINE"):
            proposals.refine(self.bundle, "notes/a", text + "More.\n")
        self.assertEqual((self.root / "notes/a.md").read_text(), text)
        self.ledger.write_bytes(rows + b'{"old": "damage\n')
        proposals.refine(self.bundle, "notes/a", text + "More.\n")


if __name__ == "__main__":
    unittest.main()
