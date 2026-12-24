"""`okfy_publication_ledger` through the real `serve` process. Fictional bundles only.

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


class PublicationLedger(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
