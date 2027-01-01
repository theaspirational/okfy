"""`okfy_publication_ledger` and `okfy_publication_salvage` through the real `serve` process. Fictional bundles only.

Standard library plus the adapter's own dependencies, so it runs without pytest too:
python3 -m unittest adapters/mcp/tests/test_publication_ledger.py"""
import hashlib
import json
import os
import select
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

KILL = getattr(signal, "SIGKILL", signal.SIGTERM)      # Windows: os.kill ends the process with it, as its exit code
KILLED = -KILL if os.name == "posix" else KILL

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
            (self.base / name).mkdir(mode=0o700)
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
        return {str(p): (p.lstat().st_mtime_ns, p.read_bytes() if p.is_file() and not self.locked(p) else None)
                for p in self.root.rglob("*")}

    @staticmethod
    def locked(path):
        """Windows: nobody reads the file of a lock that somebody holds."""
        return os.name == "nt" and path.name == "review.lock"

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

    def stage(self, server, content, plan=None):
        """A plan with one write of notes/a, and its publish call sent."""
        plan, step = plan or str(uuid.uuid4()), str(uuid.uuid4())
        out = server.call("okfy_plan_begin", plan_id=plan, actor=ACTOR)
        if "error" in out:
            return out
        server.call("okfy_write", concept_id="notes/a", actor=ACTOR, content=content, plan_id=plan, operation_id=step,
                    expect_sha256=evolution.digest((self.root / "notes/a.md").read_bytes()))
        server.send("tools/call", name="okfy_plan_publish", arguments={"plan_id": plan, "steps": [step]})
        return None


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
            self.stage(server, "New.")
            ready = json.loads(server.proc.stdout.readline())
            server.line({"id": ready["id"], "result": {"attempt": str(uuid.uuid4())}})
            asked = json.loads(server.proc.stdout.readline())
            server.line({"id": asked["id"], "result": {"stored": True}})
            self.until((flag / "reached").exists)
            server.proc.send_signal(KILL)
            server.proc.wait()
        with Server(self.base) as server:
            self.expect("unknown", server)          # git, still in the hook, holds the lock
            (flag / "go").touch()
            self.until(lambda: server.call(TOOL)["state"] != "unknown")
            base = self.committed()
            self.assertNotIn(first, base)
            self.assertEqual(self.ledger.read_bytes(), first)
            second = self.propose("Second")
            self.expect("changed", server, committed=extent(base), file=extent(first + second))
            out = server.call("okfy_publication_recover", intent=asked["params"]["intent"])
            self.assertEqual((out["outcome"], out["settlement"]), ("published", "settled"))
            self.expect("valid", server, committed=extent(base), pending=extent(first + second, rows=2))
            self.assertEqual(self.ledger.read_bytes(), base + first + second)

    def until(self, ready):
        end = time.monotonic() + 20
        while not ready():
            self.assertLess(time.monotonic(), end, "timed out")
            time.sleep(0.05)


# A writer that is killed at one point of `salvage`: `python -c DIE <bundle> <point>`, expected on stdin.
DIE = """
import json, os, signal, sys
KILL = getattr(signal, "SIGKILL", signal.SIGTERM)
from okfy import proposals, publication
from okfy.bundle import Bundle
real, seen = publication._sync, []
def die(*_):
    os.kill(os.getpid(), KILL)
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
        server = self.server
        stopped = self.stage(server, content)
        if stopped:
            return stopped
        call = server.ids
        while True:
            message = json.loads(server.proc.stdout.readline())
            if message.get("method") in ("okfy/publication-ready", "okfy/publication-record"):
                asked = message["params"]
                self.intent = asked.get("intent")
                server.line({"id": message["id"], "result": {"stored": True} if self.intent else
                             {"attempt": str(uuid.uuid4())}})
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
        self.assertEqual(self.ledger.read_bytes(), self.committed() + rows)
        self.expect("valid", pending=extent(rows, rows=3))
        self.assertEqual((queue(), draft.read_text()), (filed, "My draft."))
        # An independent one, after another tear at another place.
        more, again = self.tear("Fourth", cut=33)
        rows += more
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
        rows = b""
        for point, saved, cut in (("0", 0, False), ("1", 1, False), ("2", 1, False), ("3", 1, True)):
            with self.subTest(point=point):
                more, torn = self.tear("Row" + point)
                rows += more            # none of them is ever part of the publications between
                expected, before = self.look(), len(self.records())
                live = self.ledger.read_bytes()
                died = subprocess.run([sys.executable, "-c", DIE, str(self.root), point],
                                      input=json.dumps(expected), text=True, capture_output=True)
                self.assertEqual(died.returncode, KILLED, died.stderr)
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
        self.assertEqual(self.publish()["settlement"], "settled")       # the very lines the commit takes along
        self.assertEqual(self.log.read_bytes().count(line), 1)
        self.assertEqual(self.git("diff", "HEAD", "--name-only", "--", "log.md"), b"")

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
            self.assertEqual(died.returncode, KILLED, died.stderr)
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


# A process killed after it wrote only `argv[3]` bytes of one ledger append, by `module`'s os.write.
CUT = """
import json, os, signal, sys
KILL = getattr(signal, "SIGKILL", signal.SIGTERM)
from okfy import memory, proposals, publication
from okfy.bundle import Bundle
bundle, verb, size, arg = Bundle(sys.argv[1]), sys.argv[2], int(sys.argv[3]), json.load(sys.stdin)
real = os.write
def cut(fd, data):
    if not os.path.samestat(os.fstat(fd), os.stat(bundle.root / "meta/memory.jsonl")):
        return real(fd, data)
    if size:
        real(fd, bytes(data)[:size])
    os.kill(os.getpid(), KILL)
os.write = cut
if verb == "reconcile":
    publication.reconcile(bundle, arg)
elif verb == "write":
    proposals.write_direct(bundle, "notes/a", actor="fixture/1", text="Lost.", expect_sha256=arg)
elif verb == "accept":
    proposals.accept(bundle, arg)
else:
    proposals.reject(bundle, arg, "lost secret text")
"""


class Reconcile(SalvageFixture):
    RECONCILE = "okfy_publication_reconcile"
    ANSWER = {"version", "effect", "replayed", "reason", "completed", "fragment", "ledger", "interrupted", "locks"}
    CLEAN = {"command": None, "missing_proposals": []}

    def filed(self, word, target="charter"):
        """A proposal that HEAD has, file and row; returns its path."""
        seen = set((self.root / "proposals").glob("*.md"))
        proposals.propose(self.bundle, {**evolution.minimal_metadata(target, word), "title": word},
                          f"{word} secret text.", target, "update", f"{word} secret note", actor=ACTOR)
        path, = set((self.root / "proposals").glob("*.md")) - seen
        self.git("add", "proposals", LEDGER)
        self.git("commit", "-qm", "owner files")
        return path.relative_to(self.root).as_posix()

    def killed(self, verb, size, arg):
        died = subprocess.run([sys.executable, "-c", CUT, str(self.root), verb, str(size)],
                              input=json.dumps(arg), text=True, capture_output=True)
        self.assertEqual(died.returncode, KILLED, died.stderr)

    def reconcile(self, expected):
        self.look()
        out = self.server.call(self.RECONCILE, expected=expected)
        self.assertEqual(set(out) - {"error", "way_out"}, self.ANSWER)
        for word in ("secret text", "secret note", ACTOR, "ghp_", "Lost"):
            self.assertNotIn(word, json.dumps(out))
        return out

    def refused_by(self, expected, reason=""):
        before = self.snapshot(), self.git("for-each-ref")
        out = self.reconcile(expected)
        self.assertEqual((out["effect"], out["error"]), ("refused", "E_LEDGER_RECONCILE"), out)
        self.assertIn(reason, out["reason"])
        self.assertEqual([out[k] for k in ("completed", "fragment", "ledger", "interrupted", "locks")], [None] * 5)
        self.assertEqual((self.snapshot(), self.git("for-each-ref")), before)

    def completed(self, expected, size, replayed=False):
        """Completes from HEAD, and changes only the ledger."""
        def rest():
            return {k: v for k, v in self.snapshot().items()
                    if not k.endswith("memory.jsonl") and v[1] is not None}
        before = rest(), self.git("for-each-ref"), self.git("ls-files", "-s")
        out = self.reconcile(expected)
        self.assertEqual((out["effect"], out["replayed"], out["reason"]), ("completed", replayed, None), out)
        base = self.committed()
        self.assertEqual((out["completed"], out["fragment"]), (extent(base[size:]), None))
        self.assertEqual(self.ledger.read_bytes(), base)
        self.assertEqual(out["ledger"], self.expect("valid", pending={**extent(b""), "rows": 0}))
        self.assertEqual((rest(), self.git("for-each-ref"), self.git("ls-files", "-s")), before)
        return out

    def test_only_on_the_private_connection(self):
        with Server(self.base, private=False) as plain:
            self.assertNotIn(self.RECONCILE, {t["name"] for t in plain.ask("tools/list")["tools"]})
            self.assertTrue(plain.ask("tools/call", name=self.RECONCILE, arguments={"expected": {}})["isError"])

    def test_short_ledger_is_completed_and_the_next_writes_work(self):
        self.propose("First")
        self.assertEqual(self.publish()["settlement"], "settled")
        base, (draft, page) = self.committed(), (self.root / "notes/draft.md", self.root / "charter.md")
        draft.write_text("My draft.")
        page.write_text(page.read_text() + "Owner edit.")
        self.log.write_bytes(self.log.read_bytes() + b"- my own line\n")
        last = base[:-1].rfind(b"\n") + 1
        for size in (0, 1, 40, last - 1, last, last + 30, len(base) - 1):
            with self.subTest(size=size):
                self.ledger.write_bytes(base[:size])
                expected = self.expect("changed", file=extent(base[:size]))
                self.assertEqual(self.completed(expected, size)["interrupted"], self.CLEAN)
                self.completed(expected, size, replayed=True)       # the answer was lost
        self.assertEqual(self.records(), [])
        self.assertTrue(self.log.read_bytes().endswith(b"- my own line\n"))
        self.log.write_bytes(self.git("show", "HEAD:log.md"))
        self.assertEqual(self.publish("Again.")["settlement"], "settled")
        self.write("In place.")
        self.assertTrue(self.committed().startswith(base))
        self.assertEqual((draft.read_text(), page.read_text().endswith("Owner edit.")), ("My draft.", True))

    def test_killed_while_completing(self):
        base = self.committed()
        for size, step in ((0, 0), (30, 0), (30, 25), (30, len(base) - 31), (30, len(base) - 30)):
            with self.subTest(size=size, step=step):
                self.ledger.write_bytes(base[:size])
                expected = self.look()
                self.killed("reconcile", step, expected)
                self.assertEqual(self.ledger.read_bytes(), base[:size + step])
                self.completed(expected, size, replayed=size + step == len(base))
                # Or with a new look at what the killed call left.
                if size + step < len(base):
                    self.ledger.write_bytes(base[:size + step])
                    self.completed(self.look(), size + step)

    def test_not_only_short_is_refused(self):
        self.propose("First")
        self.write("Second.")
        base = self.committed()
        for live in (base[:40] + b"x", base[1:50], base[:40] + b"\n", b"\0" * 40, base[:-1] + b" ",
                     base.replace(b"fixture/1", b"fixture/2"), base[:60].replace(b"a", b"b"),
                     base[: base.index(b"\n")] + b"\r\n", base[:40] + b"\0" * (len(base) - 40)):
            with self.subTest(live=live[-20:]):
                self.ledger.write_bytes(live)
                self.refused_by(self.look())
        self.ledger.unlink()
        self.refused_by(self.look(), "missing")
        self.ledger.symlink_to(self.base / "elsewhere")
        self.assertEqual(self.server.call(self.RECONCILE, expected=self.server.call(TOOL))["effect"], "refused")
        self.ledger.unlink()
        self.ledger.write_bytes(base[:40])
        good = self.look()
        for bad in ({}, [], {"state": "changed"}, {**good, "head": "0" * 40}, {**good, "version": True},
                    {**good, "extra": 1}, {**good, "file": extent(b"x" * 39)}, {**good, "file": None},
                    {**good, "file": extent(base[:41])}, {**good, "file": extent(base)},
                    {**good, "file": {**good["file"], "length": 40.0}}, {**good, "committed": extent(base[:41])},
                    {**good, "state": "valid"}, {**good, "state": "unknown"}, {**good, "state": "torn"},
                    {**good, "pending": {**extent(b""), "rows": 0}}):
            with self.subTest(bad=bad):
                if isinstance(bad, dict):
                    self.refused_by(bad)
                else:
                    self.assertEqual(publication.reconcile(self.bundle, bad)["effect"], "refused")
        with proposals.review_lock(self.bundle, direct=True):
            before = self.snapshot()
            self.assertEqual(self.server.call(self.RECONCILE, expected=good)["effect"], "refused")
            self.assertEqual(self.snapshot(), before)
        self.git("commit", "-q", "--allow-empty", "-m", "moved")
        self.refused_by(good)
        self.git("add", LEDGER)
        self.refused_by(self.look(), "staged")
        self.git("reset", "-q")
        (self.root / ".git/MERGE_HEAD").write_bytes(self.git("rev-parse", "HEAD"))
        self.refused_by(self.look(), "merge")
        (self.root / ".git/MERGE_HEAD").unlink()
        self.completed(self.look(), 40)

    def test_a_race_before_or_during_the_append(self):
        base, real = self.committed(), publication._check_settled

        def racing(change):
            calls = []

            def check(bundle):
                real(bundle)
                calls.append(1)
                if len(calls) == 2:         # the look right before the append
                    change()
            self.ledger.write_bytes(base[:40])
            expected = self.look()
            with mock.patch.object(publication, "_check_settled", check):
                return publication.reconcile(self.bundle, expected)

        def append():
            with open(self.ledger, "ab") as fh:
                fh.write(b"mine")

        def swap():
            other = self.root / "other"
            other.write_bytes(base[:40])
            other.replace(self.ledger)
        for change, left in ((append, base[:40] + b"mine"), (swap, base[:40]), (self.ledger.unlink, None if os.name == "posix" else base[:40]),
                             (lambda: self.git("commit", "-q", "--allow-empty", "-m", "x"), base[:40])):
            out = racing(change)
            self.assertEqual(out["effect"], "refused", out)
            self.assertEqual(self.ledger.read_bytes() if self.ledger.exists() else None, left)
        # After that look: HEAD moves, or somebody appends. Nothing is lost, and it is no success.
        write = os.write

        def late(change):
            def second(fd, data):
                change()
                return write(fd, data)
            self.ledger.write_bytes(base[:40])
            expected = self.look()
            with mock.patch.object(publication.os, "write", second):
                return publication.reconcile(self.bundle, expected)
        self.assertEqual(late(lambda: self.git("commit", "-q", "--allow-empty", "-m", "y"))["effect"], "uncertain")
        self.assertEqual(self.ledger.read_bytes(), base)
        self.assertEqual(late(append)["effect"], "uncertain")
        self.assertEqual(self.ledger.read_bytes(), base[:40] + b"mine" + base[40:])

    def test_waits_for_host_recovery(self):
        """A publication stopped before its files, at three points; then only the ledger is left. Pending
        rows stand where the published ones belong, so only `recover`, which knows both, can place them."""
        for point in ("nothing moved", "index reset by hand", "log only", "all but the ledger"):
            with self.subTest(point=point):
                row = self.propose("Row" + point[:3])
                page = self.root / "notes/a.md"
                live = {path: path.read_bytes() for path in (self.log, self.ledger, page)}
                self.assertEqual(self.publish(f"Text {point}.")["settlement"], "settled")
                intent = {**self.intent, "phase": "intent", "outcome": "unknown"}
                after = {path: path.read_bytes() for path in live}
                for path, data in live.items():
                    path.write_bytes(data)
                if point == "nothing moved":
                    self.git("read-tree", "HEAD~")
                elif point != "index reset by hand":
                    page.write_bytes(after[page])
                    if point == "all but the ledger":
                        self.log.write_bytes(after[self.log])
                if point == "nothing moved":
                    self.refused_by(self.look(), "staged change")
                elif point != "all but the ledger":
                    self.refused_by(self.look(), "recover that first")
                else:
                    self.refused_by(self.look(), "not just a shorter")
                out = self.server.call("okfy_publication_recover", intent=intent)
                self.assertEqual((out["outcome"], out["settlement"]), ("published", "settled"), out)
                self.assertEqual({path: path.read_bytes() for path in live}, after)
                self.assertTrue(self.ledger.read_bytes().endswith(row))
                self.assertNotIn(row, self.committed())
                # Settled, and cut short later: `recover` only reports that, `reconcile` completes it.
                self.ledger.write_bytes(self.committed()[:50])
                out = self.server.call("okfy_publication_recover", intent=out["intent"])
                self.assertEqual((out["settlement"], out["files"][LEDGER]), ("diverged", "diverged"))
                self.completed(self.look(), 50)
                self.assertEqual(self.server.call("okfy_publication_recover", intent=out["intent"])["settlement"],
                                 "settled")

    def test_mixed_or_unreadable_epoch(self):
        self.assertEqual(self.publish()["settlement"], "settled")
        epoch = self.git("rev-parse", "refs/okfy/epoch").decode().strip()
        wrong = subprocess.run(["git", "-C", str(self.root), "hash-object", "-w", "--stdin"], input=b"{}",
                               check=True, capture_output=True).stdout.decode().strip()
        self.ledger.write_bytes(self.committed()[:40])
        self.git("update-ref", "refs/okfy/epoch", wrong)
        self.refused_by(self.look(), "epoch")
        self.git("update-ref", "refs/okfy/epoch", epoch)
        self.completed(self.look(), 40)
        self.git("reset", "-q", "--hard", "HEAD~")
        self.ledger.write_bytes(self.committed()[:40])
        self.refused_by(self.look(), "mixed refs")

    def test_a_decision_killed_in_its_row_is_named_and_not_credited(self):
        for verb in ("reject", "accept"):
            for size in (0, 1, 60, 200):
                with self.subTest(verb=verb, size=size):
                    path = self.filed(f"{verb}{size}")
                    gone = {"path": path, "decision": "not-recorded"}
                    head, base = self.git("rev-parse", "HEAD"), self.committed()
                    self.killed(verb, size, path.removesuffix(".md"))
                    self.assertFalse((self.root / path).exists())
                    torn = self.ledger.read_bytes()[len(base):]
                    self.assertEqual(len(torn), size)
                    expected = self.look()
                    out = self.reconcile(expected)
                    self.assertEqual(out["effect"], "salvaged" if size else "unchanged", out)
                    self.assertEqual(out["fragment"], extent(torn) if size else None)
                    self.assertEqual(out["interrupted"], {"command": "not-recorded" if size else None,
                                                          "missing_proposals": [gone]})
                    self.assertEqual(self.reconcile(expected), {**out, "replayed": size > 0})
                    if size:
                        self.assertEqual(unquote_to_bytes(self.records()[-1].split(b"`")[1]), torn)
                    self.assertFalse((self.root / path).exists())
                    self.assertEqual((self.ledger.read_bytes(), self.git("rev-parse", "HEAD")), (base, head))
                    # The accepted page is the owner's to look at; an independent page goes on.
                    self.git("checkout", "-q", "--", "charter.md")
                    self.assertEqual(self.publish(f"After {verb} {size}.")["settlement"], "settled")
                    self.assertNotIn(b'"event": "' + verb.encode() + b'", "proposal": "' + path[:-3].encode(),
                                     self.committed())
                    with self.assertRaises((KeyError, ValueError)):     # repeating it cannot work
                        proposals.reject(self.bundle, path.removesuffix(".md"), "no")
                    self.git("restore", "--source=HEAD", "--", path)    # the owner's own act
                    if verb == "reject":
                        proposals.reject(self.bundle, path.removesuffix(".md"), "no")
                    else:
                        proposals.accept(self.bundle, path.removesuffix(".md"))
                    self.assertEqual(self.reconcile(self.look())["interrupted"], self.CLEAN)

    def test_a_proposal_that_was_never_committed_cannot_be_named(self):
        """The documented limit: HEAD does not have it, so only its pending `propose` row is left."""
        for verb, staged in (("reject", False), ("accept", False), ("reject", True)):
            with self.subTest(verb=verb, staged=staged):
                row = self.propose(f"New{verb}{staged}")
                cid = json.loads(row)["proposal"]
                if staged:
                    self.git("add", f"{cid}.md")
                self.killed(verb, 60, cid)
                self.assertFalse((self.root / f"{cid}.md").exists())
                out = self.reconcile(self.look())
                self.assertEqual((out["effect"], out["interrupted"]),
                                 ("salvaged", {"command": "not-recorded", "missing_proposals": []}))
                self.assertTrue(self.ledger.read_bytes().endswith(row))
                decide = proposals.reject if verb == "reject" else proposals.accept
                with self.assertRaises((KeyError, ValueError)):     # repeating the decision cannot work
                    decide(self.bundle, cid)
                self.git("reset", "-q")
                self.git("checkout", "-q", "--", "charter.md")
                self.assertEqual(self.publish(f"After {verb} {staged}.")["settlement"], "settled")

    def test_a_direct_write_killed_in_its_receipt(self):
        base, page = self.committed(), self.root / "notes/a.md"
        self.killed("write", 200, evolution.digest(page.read_bytes()))
        dirty = page.read_bytes()
        self.assertIn(b"Lost.", dirty)
        out = self.reconcile(self.look())
        self.assertEqual((out["effect"], out["interrupted"]),
                         ("salvaged", {"command": "not-recorded", "missing_proposals": []}))
        self.assertEqual((self.ledger.read_bytes(), page.read_bytes()), (base, dirty))
        self.assertEqual(self.publish("Over it.")["effect"], "refused")     # the page is still unsettled
        self.assertEqual((self.committed(), page.read_bytes()), (base, dirty))
        self.git("checkout", "-q", "--", "notes/a.md")
        self.assertEqual(self.publish("After it.")["settlement"], "settled")

    def test_missing_proposals_of_a_short_ledger(self):
        kept, lost, old = self.filed("Kept"), self.filed("Lost1", "notes/a"), self.filed("Old")
        (self.root / lost).unlink()
        base = self.committed()
        self.ledger.write_bytes(base[:-20])
        out = self.completed(self.look(), len(base) - 20)
        self.assertEqual(out["interrupted"], {"command": None, "missing_proposals": [
            {"path": lost, "decision": "not-recorded"}]})
        # A superseded one is missing too, but its row is there, pending.
        proposals.propose(self.bundle, evolution.minimal_metadata("charter", "Newer"), "Newer secret text.",
                          "charter", "update", "n", actor=ACTOR, supersedes=old.removesuffix(".md"))
        out = self.reconcile(self.look())
        self.assertEqual(out["effect"], "unchanged")
        self.assertEqual(out["interrupted"]["missing_proposals"], sorted(
            [{"path": lost, "decision": "not-recorded"}, {"path": old, "decision": "recorded"}],
            key=lambda one: one["path"]))
        self.assertTrue((self.root / kept).exists())
        self.assertFalse((self.root / lost).exists())

    def test_what_salvage_refuses_is_refused(self):
        base, row, key = self.committed(), self.propose("First"), b"ghp_" + b"A1b2" * 9
        for tail, reason in ((row[:-1], "torn fragment"), (b"{}", "torn fragment"),
                             (row[:-1] + b"\0", "whole JSON value"),
                             (b'{"note": "' + key, "secret-shaped value (rule github-token)")):
            with self.subTest(tail=tail[-12:]):
                self.ledger.write_bytes(base + row + tail)
                self.refused_by(self.look(), reason)


class UnreadableLedger(SalvageFixture):
    CODE, FIELDS = "E_PUBLICATION_LEDGER_UNREADABLE", {"error", "effect", "operation_id", "message", "way_out"}

    def request(self, tool, operation, private=True):
        """(tool, arguments): on the private connection, the plan that would take such a step."""
        if private:
            return "okfy_plan_begin", {"plan_id": operation, "actor": ACTOR}
        sha = evolution.digest((self.root / "notes/a.md").read_bytes())
        args = {"actor": ACTOR, "operation_id": operation}
        if tool == "okfy_write":
            return tool, {**args, "concept_id": "notes/a", "content": "Newer.", "expect_sha256": sha}
        return tool, {**args, "action": "move", "source": "notes/a", "destination": "notes/b",
                      "bases": {"notes/a": sha, "notes/b": "absent"}}

    def stops(self, code, tool="okfy_write", operation=None, private=True):
        """The real tool's refusal: no record request came first, and nothing changed."""
        operation = operation or str(uuid.uuid4())
        with Server(self.base, private=private) as server:
            before, refs = self.snapshot(), self.git("for-each-ref")
            name, arguments = self.request(tool, operation, private)
            server.send("tools/call", name=name, arguments=arguments)
            message = json.loads(server.proc.stdout.readline())
            self.assertEqual(message.get("id"), server.ids, message)
            self.assertEqual((self.snapshot(), self.git("for-each-ref")), (before, refs))
        out = json.loads(message["result"]["content"][0]["text"])
        self.assertEqual((out["error"], out["effect"]), (code, "uncertain"), out)
        self.assertEqual(set(out), self.FIELDS)
        self.assertEqual(out["operation_id"], operation)
        self.assertNotIn("secret", json.dumps(out))
        return out

    def test_unreadable_rows_and_the_ordinary_answer(self):
        base, row = self.committed(), self.propose("First")
        for bad in (row[:40], row + row[:40], row[:40] + b"\n", row + b"[]\n" + row, b"\xff\n", b"\0" * 9):
            self.ledger.write_bytes(base + bad)
            for tool in ("okfy_write", "okfy_reorganize"):
                with self.subTest(bad=bad[-12:], tool=tool):
                    private = self.stops(self.CODE, tool)
                    plain = self.stops("E_MEMORY_UNCERTAIN", tool, private=False)
                    self.assertEqual(private["message"], plain["message"])
                    self.assertIn("do not rebase or use a new ID", plain["way_out"])

    def test_then_salvage_and_the_same_request(self):
        rows, torn = self.tear("First")
        operation = str(uuid.uuid4())
        self.stops(self.CODE, operation=operation)
        self.salvaged(self.look(), rows, torn)
        self.assertEqual(self.publish()["settlement"], "settled")
        self.tear("Second")             # after a settled publication, and with an epoch
        self.stops(self.CODE)

    def test_a_saved_but_uncut_fragment(self):
        self.tear("First")
        died = subprocess.run([sys.executable, "-c", DIE, str(self.root), "0"],
                              input=json.dumps(self.look()), text=True, capture_output=True)
        self.assertEqual(died.returncode, KILLED, died.stderr)
        self.stops(self.CODE)

    def test_other_uncertainty_keeps_its_code(self):
        base, row, operation = self.committed(), self.propose("First"), str(uuid.uuid4())
        accept = json.dumps({**json.loads(row), "event": "accept"}).encode() + b"\n"
        altered = base.replace(b"fixture/1", b"fixture/2")
        for name, live in (("mutation", accept), ("mixed", accept + row[:40]), ("mixed", row[:40] + b"\n" + accept),
                           ("own id", b'{"receipt": {"id": "' + operation.encode())):
            with self.subTest(name):
                self.ledger.write_bytes(base + live)
                self.stops("E_MEMORY_UNCERTAIN", operation=operation)
        for live in (altered + row[:40], base[:40], b""):
            with self.subTest("prefix", live=live[:20], size=len(live)):
                self.ledger.write_bytes(live)
                self.stops("E_MEMORY_UNCERTAIN")
        with self.subTest("index prefix"):
            self.ledger.write_bytes(altered)
            self.git("add", LEDGER)
            self.ledger.write_bytes(base + row[:40])
            self.stops("E_MEMORY_UNCERTAIN")
            self.git("reset", "-q")
        with self.subTest("dirty"):     # a page is the plan's only once a step names it
            was = self.log.read_bytes()
            self.log.write_bytes(was + b"More.\n")
            self.stops("E_MEMORY_UNCERTAIN")
            self.log.write_bytes(was)
        self.stops(self.CODE)

    def test_epoch_and_pending_publication(self):
        self.assertEqual(self.publish()["settlement"], "settled")
        new = self.git("rev-parse", "HEAD").decode().strip()
        epoch = self.git("rev-parse", "refs/okfy/epoch").decode().strip()
        torn = b'{"event": "prop'
        self.git("read-tree", "HEAD~")          # as if the index had not followed the refs
        self.git("update-index", "--add", "--cacheinfo",
                 "100644," + self.git("rev-parse", f"HEAD:{LEDGER}").decode().strip() + "," + LEDGER)
        self.ledger.write_bytes(self.committed() + torn)
        self.stops("E_MEMORY_UNCERTAIN")
        self.git("read-tree", "HEAD")
        self.stops(self.CODE)
        wrong = subprocess.run(["git", "-C", str(self.root), "hash-object", "-w", "--stdin"], input=b"{}",
                               check=True, capture_output=True).stdout.decode().strip()
        self.git("update-ref", "refs/okfy/epoch", wrong)
        self.stops("E_MEMORY_UNCERTAIN")
        self.git("update-ref", "refs/okfy/epoch", epoch)
        self.git("reset", "-q", "--hard", "HEAD~")
        self.assertNotEqual(self.git("rev-parse", "HEAD").decode().strip(), new)
        self.ledger.write_bytes(self.committed() + torn)
        self.stops("E_MEMORY_UNCERTAIN")

    def test_committed_operation_and_after_the_intent(self):
        done = self.publish()
        row = self.committed().splitlines(True)[-1]
        self.assertIn(done["operation_id"].encode(), row)
        self.ledger.write_bytes(self.committed() + row[:40])
        # Committed: the receipt answers (here for another request), not the ledger's end.
        with Server(self.base) as server:
            name, arguments = self.request("okfy_write", done["operation_id"])
            out = server.call(name, **arguments)
        self.assertEqual((out["error"], out["effect"]), ("E_MEMORY_OPERATION", "refused"), out)
        self.ledger.write_bytes(self.committed())
        # Torn while the host stores the intent: fenced, as before.
        with Server(self.base) as server:
            self.stage(server, "Newer.")
            call = server.ids
            while (message := json.loads(server.proc.stdout.readline())).get("id") != call \
                    or "method" in message:
                if "ready" in message["params"]:
                    answer = {"attempt": str(uuid.uuid4())}
                else:
                    self.ledger.write_bytes(self.committed() + row[:40])
                    answer = {"stored": True}
                server.line({"id": message["id"], "result": answer})
        out = json.loads(message["result"]["content"][0]["text"])
        self.assertEqual(out["error"], "E_PUBLICATION_NOT_PUBLISHED", out)

    def test_a_held_lock_is_waited_for(self):
        self.tear("First")
        with Server(self.base) as server:
            with proposals.review_lock(self.bundle, direct=True):
                name, arguments = self.request("okfy_write", str(uuid.uuid4()))
                server.send("tools/call", name=name, arguments=arguments)
                self.assertFalse(select.select([server.proc.stdout], [], [], 1)[0])
            out = json.loads(json.loads(server.proc.stdout.readline())["result"]["content"][0]["text"])
        self.assertEqual(out["error"], self.CODE)


if __name__ == "__main__":
    unittest.main()
