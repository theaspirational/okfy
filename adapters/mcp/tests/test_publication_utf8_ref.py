"""Publishing on a branch whose name is not ASCII, and finishing what a simulated ASCII reader left there.

    PYTHONPATH=core/src python3 -m unittest adapters/mcp/tests/test_publication_utf8_ref.py

Standard library, git and okfy's core only; every bundle and actor is fictional. `_ref` used to read
the branch name as ASCII: the ref transaction landed, the check after it raised, and files and index
stayed old. That is simulated here: this version's plan writer runs as its own process with only the old
reader put back, so its intents have version 2. No older version runs here, and this is no upgrade test:
an open version 1 intent is refused, and the local commit b47ec0f2 is what settles it.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from okfy import evolution, frontmatter, publication
from okfy.bundle import Bundle
from okfy.init import init_bundle
from okfy.plan import Plan

ACTOR, LEDGER, ZEROS = "fixture/1", "meta/memory.jsonl", "0" * 40
NESTED = "тема/größe/記憶"


class FileHost:
    def __init__(self, base, attempt):
        self.attempt, self.scratch = attempt, base / "scratch"
        self.file, self.calls = base / "host" / f"{attempt}.json", 0

    def ready(self, announcement):
        return self.attempt

    def record(self, intent):
        self.calls += 1
        self.file.write_text(json.dumps(intent))


def old_ref(bundle, ref):
    """`publication._ref` as it was before it could read a non-ASCII name."""
    out = evolution.git(bundle, "for-each-ref", "--format=%(objectname)%00%(refname)", ref).decode("ascii")
    for line in out.splitlines():
        oid, _, name = line.partition("\0")
        if name == ref:
            return oid
    return "0" * len(evolution.head(bundle))


def publish(bundle, call, host):
    """`call`, a direct write, as a plan of one step under the call's operation_id."""
    call = dict(call)
    plan, out = Plan.begin(bundle, host.scratch, call.pop("operation_id"), actor=call["actor"])
    if plan is None:
        return out
    try:
        plan.write(None, **call, operation_id=str(uuid.uuid4()))
        return plan.publish(list(plan.steps), host)
    finally:
        plan.close()


def writer(base, call, attempt):
    publication._ref = old_ref
    print(json.dumps(publish(Bundle(base / "bundle"), json.loads(call), FileHost(base, attempt))))


class Case(unittest.TestCase):
    def setUp(self):
        made = tempfile.TemporaryDirectory(prefix="okfy-utf8-ref-")
        self.addCleanup(made.cleanup)
        self.tmp = Path(made.name).resolve()
        env = {"HOME": str(self.tmp), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        for role in ("AUTHOR", "COMMITTER"):
            env[f"GIT_{role}_NAME"], env[f"GIT_{role}_EMAIL"] = "Fixture", "fixture@example.invalid"
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)

    def provision(self, branch):
        self.base = self.tmp / uuid.uuid4().hex
        self.root, self.branch = self.base / "bundle", branch
        for name in ("empty", "scratch", "host"):
            (self.base / name).mkdir(parents=True)
        (self.base / "scratch").chmod(0o700)
        init_bundle(self.root, self.base / "empty")
        self.git("branch", "-M", branch)
        purpose = self.root / "meta/purpose.md"
        meta, body = frontmatter.parse(purpose.read_text())
        meta["direct"] = {"prefixes": ["notes/"], "proposal_only": ["charter"]}
        purpose.write_text(frontmatter.serialize(meta, body))
        page = self.root / "notes/a.md"
        page.parent.mkdir(exist_ok=True)
        page.write_text(frontmatter.serialize(evolution.minimal_metadata("notes/a", "One."), "One."))
        self.git("add", "-A")
        self.git("commit", "-qm", "fictional provisioning")
        self.bundle = Bundle(self.root)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True).stdout

    def rev(self, name="HEAD"):
        return self.git("rev-parse", "--verify", name).decode().strip()

    def update(self, text):
        page = (self.root / "notes/a.md").read_bytes()
        return dict(concept_id="notes/a", actor=ACTOR, expect_sha256=evolution.digest(page), text=text,
                    operation_id=str(uuid.uuid4()))

    def write(self, call):
        host = FileHost(self.base, str(uuid.uuid4()))
        return publish(self.bundle, call, host), host

    def tree(self):
        """(worktree bytes, index entries) of the three paths a write of notes/a touches."""
        paths = ("notes/a.md", "log.md", LEDGER)
        return ([(self.root / p).read_bytes() if (self.root / p).exists() else None for p in paths],
                self.git("ls-files", "-s", "--", *paths))

    def receipts(self, call):
        rows = [json.loads(line) for line in (self.root / LEDGER).read_bytes().splitlines()]
        return [r for r in rows if (r.get("receipt") or {}).get("id") == call["operation_id"]]

    def assert_landed_once(self, call, commit, parent):
        self.assertEqual(self.rev(f"refs/heads/{self.branch}"), commit)
        self.assertEqual(self.rev(f"{commit}^"), parent)
        self.assertEqual(self.git("status", "--porcelain"), b"")
        self.assertIn(call["text"].encode(), (self.root / "notes/a.md").read_bytes())
        self.assertEqual(len(self.receipts(call)), 1)
        self.assertEqual((self.root / "log.md").read_text().count(call["operation_id"]), 1)
        self.assertEqual(self.git("log", "--format=%H", f"--grep={call['operation_id']}").split(),
                         [commit.encode()])


class Publishing(Case):
    def test_write_settles_at_once(self):
        for branch in ("main", "topic/ascii/nested", NESTED, "a\u2028b/c\u0085d"):
            with self.subTest(branch=ascii(branch)):
                self.provision(branch)
                for text in ("Two.", "Three."):
                    parent, call = self.rev(), self.update(text)
                    out, host = self.write(call)
                    self.assertEqual((out["effect"], out["outcome"], out["settlement"], out["recorded"]),
                                     ("committed", "published", "settled", True), out)
                    self.assertEqual(host.calls, 2)
                    self.assert_landed_once(call, out["commit"], parent)
                self.assertEqual(self.rev(), publication._ref(self.bundle, f"refs/heads/{branch}"))


class SimulatedAsciiReader(Case):
    def ascii_writer(self, call):
        """This version's writer with `old_ref`, in its own process."""
        attempt = str(uuid.uuid4())
        done = subprocess.run(
            [sys.executable, __file__, "--writer", str(self.base), json.dumps(call), attempt],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout), FileHost(self.base, attempt)

    def test_interrupted_publication_is_finished_forward(self):
        for branch in (NESTED, "a\u2028b/c\u0085d"):
            with self.subTest(branch=ascii(branch)):
                self.provision(branch)
                old, before, call = self.rev(), self.tree(), self.update("Two.")
                out, host = self.ascii_writer(call)
                # The branch and the epoch moved; worktree and index did not.
                intent, new = json.loads(host.file.read_text()), self.rev()
                self.assertEqual((out["effect"], intent["phase"], intent["outcome"]),
                                 ("uncertain", "intent", "unknown"), out)
                self.assertEqual((intent["ref"], intent["old"], intent["new"]),
                                 (f"refs/heads/{branch}", old, new))
                self.assertNotEqual(new, old)
                self.assertEqual(self.rev(publication.EPOCH), intent["epoch"]["new"])
                self.assertEqual(self.tree(), before)

                # The unpatched reader, before recovery: it sees what happened and builds nothing on it.
                seen = publication.status(self.bundle, intent)
                self.assertEqual((seen["outcome"], seen["settlement"]), ("published", "pending"), seen)
                early = {**call, "text": "Early.", "operation_id": str(uuid.uuid4())}
                self.assertEqual(self.write(early)[0]["effect"], "uncertain")
                self.assertEqual((self.rev(), self.tree()), (new, before))

                # Recovery needs the stored intent only, moves forward and may be repeated.
                for _ in range(2):
                    done = publication.recover(self.bundle, json.loads(host.file.read_text()), host=host)
                    self.assertEqual((done["outcome"], done["settlement"], done["commit"], done["recorded"]),
                                     ("published", "settled", new, True), done)
                    self.assert_landed_once(call, new, old)
                self.assertEqual(self.rev(publication.EPOCH), intent["epoch"]["new"])

                # The same plan ID is refused; the next write lands once.
                with self.assertRaisesRegex(ValueError, "already used"):
                    self.write(call)
                self.assert_landed_once(call, new, old)
                following = self.update("Three.")
                out, _ = self.write(following)
                self.assertEqual((out["outcome"], out["settlement"]), ("published", "settled"), out)
                self.assert_landed_once(following, out["commit"], new)
                self.assertEqual(len(self.receipts(call)), 1)
                self.assertEqual(self.git("rev-list", "--count", f"{old}..HEAD").strip(), b"2")

    def test_ascii_branch_never_needed_it(self):
        self.provision("topic/ascii/nested")
        old, call = self.rev(), self.update("Two.")
        out, host = self.ascii_writer(call)
        self.assertEqual((out["outcome"], out["settlement"]), ("published", "settled"), out)
        self.assert_landed_once(call, out["commit"], old)
        tree = self.tree()
        done = publication.recover(self.bundle, json.loads(host.file.read_text()), host=host)
        self.assertEqual((done["settlement"], done["commit"]), ("settled", out["commit"]), done)
        self.assertEqual(self.tree(), tree)


class VersionOne(Case):
    def test_open_intent_is_refused_with_its_reason(self):
        self.provision("main")
        out, host = self.write(self.update("Two."))
        self.assertEqual(out["settlement"], "settled", out)
        intent = json.loads(host.file.read_text())
        head, tree = self.rev(), self.tree()
        for ask in (publication.status, publication.recover):
            for phase, outcome in (("intent", "unknown"), ("pending", "published")):
                with self.subTest(ask=ask.__name__, phase=phase), \
                        self.assertRaisesRegex(ValueError, "version 1.*neither settles nor migrates.*b47ec0f2"):
                    ask(self.bundle, {**intent, "version": 1, "phase": phase, "outcome": outcome})
            # Closed, or not a version 1 at all: no advice to settle anything.
            for other in ({**intent, "version": 1}, {**intent, "version": True, "phase": "intent"},
                          {**intent, "version": 3, "phase": "intent"}, {}, None):
                with self.assertRaisesRegex(ValueError, "not a publication intent this version wrote"):
                    ask(self.bundle, other)
        self.assertEqual((self.rev(), self.tree()), (head, tree))


class ExactRef(Case):
    def test_only_the_exact_name_matches(self):
        self.provision(NESTED)
        self.assertEqual(publication._ref(self.bundle, f"refs/heads/{NESTED}"), self.rev())
        for other in ("тема", "тема/größe", "тема/größe/記", NESTED + "/x", "main"):
            self.assertEqual(publication._ref(self.bundle, f"refs/heads/{other}"), ZEROS, ascii(other))

    @unittest.skipIf(sys.platform == "darwin", "the filesystem folds names or refuses the bytes")
    def test_decomposed_and_invalid_names(self):
        self.provision("gr\u00f6\u00dfe/x")
        self.assertEqual(publication._ref(self.bundle, "refs/heads/gro\u0308\u00dfe/x"), ZEROS)
        name = os.fsdecode(b"gr\xf6\xdfe/x")        # Latin-1
        self.provision(name)
        with self.assertRaises(UnicodeDecodeError):
            publication._ref(self.bundle, f"refs/heads/{name}")
        head, tree = self.rev(), self.tree()
        with self.assertRaises(ValueError):
            self.write(self.update("Two."))
        self.assertEqual((self.rev(), self.tree()), (head, tree))
        self.assertEqual(publication._ref(self.bundle, publication.EPOCH), ZEROS)
        self.assertEqual(list((self.base / "host").iterdir()), [])


if __name__ == "__main__":
    if sys.argv[1:2] == ["--writer"]:
        writer(Path(sys.argv[2]), *sys.argv[3:5])
    else:
        unittest.main()
