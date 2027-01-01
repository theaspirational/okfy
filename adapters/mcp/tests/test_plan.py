"""`okfy.plan`: several steps staged in a private clone and published as one commit, or not at all.

    PYTHONPATH=core/src python3 -m unittest adapters/mcp/tests/test_plan.py

Standard library, git and okfy's core only; every bundle, page and actor is fictional. What a killed
writer leaves behind at every point of git's work is `scripts/publication-harness.py`'s subject; here a
writer is killed with a plan of several steps and pending proposals.
"""
import dataclasses
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from okfy import evolution, files, frontmatter, memory, proposals, publication
from okfy.bundle import Bundle
from okfy.init import init_bundle
from okfy.plan import Plan

KILL = getattr(signal, "SIGKILL", signal.SIGTERM)      # Windows: os.kill ends the process with it, as its exit code
KILLED = -KILL if os.name == "posix" else KILL

ACTOR, LEDGER, SECRET = "fixture/1", "meta/memory.jsonl", "pendingfictionaltext"
A, B, W, C = "notes/a", "notes/b", "notes/w", "core/c"


def ident():
    return str(uuid.uuid4())


class Host:
    """Records what it was asked. `at` maps "ready" or "record" to something to do first."""

    def __init__(self, **at):
        self.at, self.asked, self.intents, self.attempt = at, [], [], ident()

    def ready(self, announcement):
        self.asked.append(announcement)
        return self.at.get("ready", lambda: None)() or self.attempt

    def record(self, intent):
        self.intents.append(intent)
        if len(self.intents) == 1:
            self.at.get("record", lambda: None)()


# A process that stages the usual three steps and is killed at one point:
# python -c DIE <base> <point> <file for the intent>
DIE = """
import json, os, signal, sys
KILL = getattr(signal, "SIGKILL", signal.SIGTERM)
sys.path.insert(0, sys.argv[4])
import test_plan as t
from pathlib import Path
from okfy import proposals, publication
def die(*_):
    os.kill(os.getpid(), KILL)
case, point = t.Case(), sys.argv[2]
case.attach(Path(sys.argv[1]))
def store(intent):
    Path(sys.argv[3]).write_text(json.dumps(intent))
host = t.Host(ready=die if point == "ready" else lambda: None)
real_record, real_replace, count = host.record, os.replace, []
def record(intent):
    store(intent)
    if point == "record" or intent["phase"] != "intent":
        die()
host.record = record
plan, steps = case.three()
if point == "staged":
    die()
if point.isdigit():
    # From the first intent on, die at the n-th file that goes forward.
    def replace(*args):
        if Path(sys.argv[3]).exists():
            if len(count) == int(point):
                die()
            count.append(1)
        real_replace(*args)
    proposals.os.replace = replace
plan.publish(steps, host)
"""


class Case(unittest.TestCase):
    def runTest(self):
        """For the killed process, which only wants the helpers."""

    def setUp(self):
        made = tempfile.TemporaryDirectory(prefix="okfy-plan-test-")
        self.addCleanup(made.cleanup)
        base = Path(made.name).resolve()
        env = {"HOME": str(base), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        for role in ("AUTHOR", "COMMITTER"):
            env[f"GIT_{role}_NAME"], env[f"GIT_{role}_EMAIL"] = "Fixture", "fixture@example.invalid"
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        (base / "scratch").mkdir(mode=0o700)
        (base / "empty").mkdir()
        root = init_bundle(base / "bundle", base / "empty")
        purpose = root / "meta/purpose.md"
        meta, body = frontmatter.parse(purpose.read_text())
        meta["direct"] = {"prefixes": ["core/", "notes/"], "proposal_only": ["charter"]}
        purpose.write_text(frontmatter.serialize(meta, body))
        for cid, text in ((A, "One."), (B, "Look at [one](a.md)."), ("charter", "Provisioned."), (C, "Core.")):
            (root / f"{cid}.md").parent.mkdir(exist_ok=True)
            (root / f"{cid}.md").write_text(frontmatter.serialize(evolution.minimal_metadata(cid, text), text))
        self.attach(base)
        self.git("branch", "-M", "main")
        self.git("add", "-A")
        self.git("commit", "-qm", "fictional provisioning")
        # So that HEAD has a ledger and a log of its own.
        proposals.write_direct(self.bundle, "notes/first", actor=ACTOR, expect_sha256="absent", text="First.")

    def attach(self, base):
        self.base, self.root, self.scratch = base, base / "bundle", base / "scratch"
        self.bundle, self.ledger, self.log = Bundle(self.root), self.root / LEDGER, self.root / "log.md"

    # --- helpers

    def git(self, *args, root=None, check=True):
        return subprocess.run(["git", "-C", str(root or self.root), *args], check=check, capture_output=True).stdout

    def head(self):
        return self.git("rev-parse", "HEAD").decode().strip()

    def sha(self, cid, root=None):
        path = (root or self.root) / f"{cid}.md"
        return evolution.digest(path.read_bytes() if path.exists() else None)

    def show(self, rel, rev="HEAD"):
        return self.git("show", f"{rev}:{rel}")

    def propose(self, target="charter", word="First"):
        before = self.ledger.read_bytes()
        proposals.propose(self.bundle, {**evolution.minimal_metadata(target, word), "title": f"{word} title"},
                          f"{word} {SECRET}.", target, "update", "n", actor=ACTOR)
        return self.ledger.read_bytes()[len(before):]

    def begin(self, plan_id=None, **more):
        plan, answer = Plan.begin(self.bundle, self.scratch, plan_id or ident(), actor=ACTOR,
                                  **{"watch": ["core/"], **more})
        self.assertIsNotNone(plan, answer)
        self.addCleanup(plan.close)
        return plan

    def write(self, plan, cid, text, operation=None, **more):
        """`text` as the whole page after the first time, so that the same bytes can come back."""
        operation = operation or ident()
        out = plan.write(None, cid, actor=ACTOR, expect_sha256=self.sha(cid, plan.bundle.root),
                         operation_id=operation, text=text, **more)
        self.assertEqual((out["persisted"], out["channel"], "commit" in out), (False, "plan", False), out)
        return out

    def reorganize(self, plan, action, source, destination=None, also=()):
        bases = {cid: self.sha(cid, plan.bundle.root) for cid in (
            source, *([destination] if destination and action != "delete" else []), *also)}
        return plan.reorganize(action=action, source=source, destination=destination, bases=bases, actor=ACTOR,
                               operation_id=ident())

    def three(self, plan_id=None):
        """Write a page, move the page others link to, delete the first one: three steps, five pages."""
        plan = self.begin(plan_id)
        self.write(plan, W, "Fictional.\n\nSee [one](a.md).")
        self.reorganize(plan, "move", A, "notes/moved", also=(B, W))
        self.reorganize(plan, "delete", "notes/first")
        return plan, list(plan.steps)

    def state(self):
        """Everything of the live bundle but loose objects, OKFy's own cache and unmoved mtimes."""
        return {path.relative_to(self.root).as_posix(): path.read_bytes() for path in self.root.rglob("*")
                if path.is_file() and path.relative_to(self.root).parts[0] != ".okfy-cache"
                and path.relative_to(self.root).parts[:2] != (".git", "objects")}

    def refused(self, plan, reason, host=None, steps=None, asked=0, effect="refused"):
        """`publish` refuses for this reason, before the host was asked (`asked`), and changes nothing."""
        host, before = host or Host(), self.state()
        try:
            out = plan.publish(steps or list(plan.steps), host)
        except ValueError as exc:
            out = {"effect": "refused", "message": str(exc)}
        self.assertEqual(out["effect"], effect, out)
        self.assertIn(reason, out["message"])
        self.assertEqual((len(host.asked), len(host.intents)), (asked, 0))
        self.assertEqual(self.state(), before)
        self.assertEqual(list(self.scratch.iterdir()), [])

    def rows(self, rev="HEAD"):
        return [json.loads(line) for line in self.show(LEDGER, rev)[len(self.show(LEDGER, f"{rev}^")):].splitlines()]


class Publishing(Case):
    def test_three_steps_are_one_commit(self):
        pending = self.propose() + self.propose(word="Second")
        free = self.root / "notes/draft.md"
        draft = "---\ntype: Memory\ntitle: D\ndescription: D\n---\nMy draft.\n"
        free.write_text(draft)
        (self.root / "charter.md").write_text(draft.replace("My", "Staged"))
        self.git("add", "charter.md")
        staged, old, queue = self.git("ls-files", "-s", "charter.md"), self.head(), list(
            (self.root / "proposals").iterdir())
        before = self.state()
        labels = {"label": "import #3", "span": [4, 9]}
        plan = self.begin(**labels)
        first = self.write(plan, W, "Fictional.\n\nSee [one](a.md).", **labels)
        self.assertEqual((first["effect"], first["step"], first["id"], first["action"]), ("staged", 1, W, "create"))
        moved = self.reorganize(plan, "move", A, "notes/moved", also=(B, W))
        self.assertEqual((moved["effect"], moved["step"], moved["versions"][A]), ("staged", 2, "absent"))
        self.reorganize(plan, "delete", "notes/first")
        self.assertEqual(self.state(), before)              # staged is not live
        steps, requests = list(plan.steps), [request for request, _, _ in plan.steps.values()]
        host = Host()
        out = plan.publish(steps, host)
        self.assertEqual((out["effect"], out["outcome"], out["settlement"], out["steps"]),
                         ("committed", "published", "settled", 3), out)

        self.assertEqual(self.git("rev-list", f"{old}..HEAD").decode().split(), [out["commit"]])
        self.assertEqual(self.git("show", "-s", "--format=%P").decode().strip(), old)
        message = self.git("show", "-s", "--format=%B").decode()
        self.assertEqual(message.count("Okfy-Operation:"), 1)
        self.assertIn(f"\nOkfy-Operation: {plan.id}\nOkfy-Span: 4-9\nOkfy-Actor: {ACTOR}\n", message)
        self.assertTrue(message.startswith("memory(import #3): write: notes/w; move: "), message)
        self.assertEqual(self.git("show", "-s", "--format=%an %ae").decode().strip(), "fixture/1 fixture-1@okfy.invalid")
        rows = self.rows()
        self.assertEqual({row["receipt"]["id"] for row in rows}, {plan.id})
        self.assertEqual({tuple(sorted(row["receipt"])) for row in rows}, {("id", "operation", "request", "sha256")})
        self.assertEqual(sorted(row["target"] for row in rows), sorted([W, A, "notes/moved", B, W, "notes/first"]))
        for step in steps:
            self.assertNotIn(step, self.show(LEDGER).decode() + self.show("log.md").decode() + message)
        self.assertEqual(self.show("log.md").decode().count(plan.id), 3)

        # The binding a host can compute for itself, with nothing of OKFy.
        bases = {W: "absent", A: evolution.digest(self.show(f"{A}.md", old)), "notes/moved": "absent",
                 B: evolution.digest(self.show(f"{B}.md", old)),
                 "notes/first": evolution.digest(self.show("notes/first.md", old))}
        request = evolution.digest(json.dumps({"bases": bases, "plan": requests}, sort_keys=True,
                                              separators=(",", ":")).encode())
        ready, = host.asked
        self.assertEqual(ready, {"version": 1, "plan_id": plan.id, "ref": "refs/heads/main", "old": old,
                                 "new": out["commit"], "request": request, "steps": steps,
                                 "watched": {f"{C}.md": self.sha(C)}})
        self.assertEqual((host.intents[0]["request"], host.intents[0]["attempt"], out["bases"]),
                         (request, host.attempt, bases))
        self.assertEqual([i["phase"] for i in host.intents], ["intent", "settled"])

        # Links follow the move, also the one a step before it wrote.
        for cid in (B, W):
            self.assertIn("(/notes/moved.md)", (self.root / f"{cid}.md").read_text())
        self.assertFalse((self.root / f"{A}.md").exists() or (self.root / "notes/first.md").exists())
        # Pending rows follow the commit once and are not in it; drafts and the queue are untouched.
        self.assertEqual(self.ledger.read_bytes(), self.show(LEDGER) + pending)
        self.assertNotIn(b"propose", self.show(LEDGER))
        self.assertEqual((free.read_text(), self.git("ls-files", "-s", "charter.md")), (draft, staged))
        self.assertTrue(all(path.exists() for path in queue))
        self.assertEqual(self.git("diff", "--name-only").decode().split(), [LEDGER])
        self.assertEqual(self.git("diff", "--cached", "--name-only").decode().split(), ["charter.md"])
        self.assertEqual(list(self.scratch.iterdir()), [])

        # The next writes, in place and as a plan, build on it.
        self.git("reset", "-q", "--", "charter.md")
        proposals.write_direct(self.bundle, W, actor=ACTOR, expect_sha256=self.sha(W), text="Next.")
        plan = self.begin()
        self.write(plan, W, "Next again.")
        self.assertEqual(plan.publish(list(plan.steps), Host())["settlement"], "settled")
        self.assertEqual(self.ledger.read_bytes().count(pending), 1)

    def test_the_same_change_twice_stays_two_steps(self):
        """A -> B -> A -> B: the first and third request are the same, and all three are kept."""
        one = (self.root / f"{A}.md").read_text()
        two = one.replace("One.", "Two.")
        plan = self.begin()
        answers = [self.write(plan, A, text) for text in (two, one, two)]
        self.assertEqual(answers[0]["request"], answers[2]["request"])
        requests = [answer["request"] for answer in answers]
        host = Host()
        out = plan.publish(list(plan.steps), host)
        self.assertEqual((out["steps"], out["settlement"]), (3, "settled"))
        rows = self.rows()
        self.assertEqual([row["receipt"]["request"] for row in rows], requests)
        states = [out["bases"][A], out["versions"][A]] * 2
        self.assertEqual([(row["base_sha256"], row["receipt"]["sha256"]) for row in rows], list(zip(states, states[1:])))
        self.assertEqual(publication.status(self.bundle, host.intents[0])["steps"], 3)

    def test_a_commit_that_leaves_steps_out_is_not_the_plan(self):
        """Rows that go nowhere in sum cannot be dropped, swapped or added unseen."""
        one = (self.root / f"{A}.md").read_text()
        two = one.replace("One.", "Two.")
        real = publication._commit_plan
        changes = {"dropped": lambda rows: rows[:1], "last dropped": lambda rows: rows[:2],
                   "swapped": lambda rows: [rows[1], rows[0], rows[2]], "doubled": lambda rows: rows + rows[1:],
                   "foreign": lambda rows: rows + [rows[0].replace(b'"accept"', b'"propose"')]}
        for name, change in changes.items():
            with self.subTest(name):
                plan = self.begin()
                for text in (two, one, two):
                    self.write(plan, A, text)

                def forged(op, staged):
                    rows = b"".join(change(staged.rows.splitlines(True)))
                    return real(op, dataclasses.replace(staged, rows=rows))
                with mock.patch.object(publication, "_commit_plan", forged):
                    self.refused(plan, "E_MEMORY_OPERATION")

    def test_no_net_change_hides_nothing(self):
        one = (self.root / f"{A}.md").read_text()
        two = one.replace("One.", "Two.")
        head = self.head()
        with self.subTest("nothing at all"):
            plan = self.begin()
            step = self.write(plan, A, one)
            self.assertEqual((step["effect"], step["step"], step["bases"]), ("no-op", 1, {A: self.sha(A)}))
            self.assertRegex(step["request"], "^[0-9a-f]{64}$")
            host, before = Host(), self.state()
            out = plan.publish(list(plan.steps), host)
            self.assertEqual(out, {"effect": "no-op", "persisted": False, "channel": "plan", "steps": 1,
                                   "operation_id": plan.id, "bases": {}, "versions": {}, "replayed": False})
            self.assertEqual((host.asked, self.state()), ([], before))
        with self.subTest("there and back, and a page that came and went"):
            plan = self.begin()
            for text in (two, one):
                self.write(plan, A, text)
            self.write(plan, W, "Passing.")
            self.reorganize(plan, "delete", W)
            out = plan.publish(list(plan.steps), Host())
            self.assertEqual((out["effect"], out["steps"], out["bases"]), ("no-op", 4, out["versions"]))
            self.assertEqual((self.head(), self.state()), (head, before))
        with self.subTest("the same beside one real change"):
            plan = self.begin()
            self.write(plan, A, two)
            self.write(plan, W, "Passing.")
            self.write(plan, B, "Real.")
            self.write(plan, A, one)
            self.reorganize(plan, "delete", W)
            host = Host()
            out = plan.publish(list(plan.steps), host)
            self.assertEqual((out["effect"], out["steps"], out["settlement"]), ("committed", 5, "settled"))
            self.assertEqual({row["target"] for row in self.rows()}, {A, B, W})
            self.assertEqual(set(self.git("diff", "--name-only", "HEAD^", "HEAD").decode().split()),
                             {f"{B}.md", "log.md", LEDGER})
            # A draft on a page that did not change in sum is nobody's business afterwards.
            (self.root / f"{A}.md").write_text("Draft.")
            self.assertEqual(publication.status(self.bundle, host.intents[0])["settlement"], "settled")

    def test_salvage_records_go_along_and_the_next_write_works(self):
        rows = self.propose()
        torn = rows[:40]
        with open(self.ledger, "ab") as fh:
            fh.write(torn)
        plan, answer = Plan.begin(self.bundle, self.scratch, ident(), actor=ACTOR)
        self.assertEqual((plan, answer["error"]), (None, "E_PUBLICATION_LEDGER_UNREADABLE"))
        self.assertEqual(publication.salvage(self.bundle, publication.ledger_state(self.bundle))["effect"], "salvaged")
        record = self.log.read_bytes().splitlines()[-1]
        plan, steps = self.three()
        self.assertNotIn(record, (plan.bundle.root / "log.md").read_bytes())
        self.assertEqual(plan.publish(steps, Host())["settlement"], "settled")
        self.assertEqual(self.show("log.md").splitlines().count(record), 1)
        self.assertEqual((self.log.read_bytes(), self.ledger.read_bytes()), (self.show("log.md"), self.show(LEDGER) + rows))
        plan = self.begin()
        self.write(plan, W, "Next.")
        self.assertEqual(plan.publish(list(plan.steps), Host())["settlement"], "settled")
        proposals.write_direct(self.bundle, W, actor=ACTOR, expect_sha256=self.sha(W), text="In place.")
        self.assertEqual(self.ledger.read_bytes().count(rows), 1)


class Staging(Case):
    def test_the_clone_has_committed_bytes_only(self):
        self.propose()
        staged = self.root / "notes/staged.md"
        staged.write_text(f"Staged {SECRET}.")
        self.git("add", "notes/staged.md")
        (self.root / "notes/draft.md").write_text(f"Draft {SECRET}.")
        oid = self.git("rev-parse", ":notes/staged.md").decode().strip()
        plan, _ = self.three()
        root = plan.bundle.root
        for path in plan.workspace.rglob("*"):
            if os.name == "posix":
                self.assertEqual(path.lstat().st_uid, os.geteuid())
            if path.is_file() and (os.name == "posix" or path.name != "owner"):     # Windows: nobody reads a locked file
                self.assertNotIn(SECRET.encode(), path.read_bytes(), path)
        self.assertEqual(self.git("cat-file", "-e", oid, root=root, check=False), b"")
        self.assertNotIn(oid.encode(), self.git("cat-file", "--batch-all-objects", "--batch-check", root=root))
        self.assertNotIn(str(self.root).encode(), (root / ".git/config").read_bytes())
        self.assertFalse((root / ".git/objects/info/alternates").exists())
        self.assertTrue(files.is_private_directory(plan.workspace))
        if os.name == "posix":
            self.assertEqual(plan.workspace.stat().st_mode & 0o777, 0o700)

    def test_watched_pages_follow_the_steps(self):
        for folders in ("core/", ["core"], ["/core/"], ["../core/"], [".git/"], [7]):
            with self.assertRaisesRegex(ValueError, "watch is a list"):
                Plan.begin(self.bundle, self.scratch, ident(), actor=ACTOR, watch=folders)
        self.assertEqual(self.begin(watch=()).watched(), [])
        plan = self.begin()
        text = (self.root / f"{C}.md").read_text()
        self.assertEqual(plan.watched(), [{"path": f"{C}.md", "sha256": self.sha(C), "content": text}])
        out = self.write(plan, C, "Core, changed.")
        out = self.write(plan, "core/new", "Ünï\u2028code.")
        self.assertEqual([page["path"] for page in out["watched"]], [f"{C}.md", "core/new.md"])
        self.assertNotIn(str(self.scratch), json.dumps(out))
        host = Host()
        plan.publish(list(plan.steps), host)
        live = {rel: evolution.digest(data) for rel, data in publication.pages_in(self.bundle, ["core/"]).items()}
        self.assertEqual({page["path"]: page["sha256"] for page in out["watched"]}, live)
        self.assertEqual(host.asked[0]["watched"], live)
        self.assertEqual((self.root / "core/new.md").read_text(), out["watched"][1]["content"])

    def test_steps_are_named_once_and_all(self):
        plan, steps = self.three()
        operation, words = ident(), "Words."
        done = self.write(plan, B, words, operation)
        with self.assertRaisesRegex(ValueError, "different request"):
            self.write(plan, B, "Other words.", operation)
        again = plan.write(None, B, actor=ACTOR, expect_sha256=done["bases"][B], operation_id=operation, text=words)
        self.assertEqual({**again, "replayed": False}, done)
        for operation, more in ((plan.id, {}), ("x", {}), (None, {}), (same := ident(), {"note": f"see {same}"})):
            with self.assertRaises(ValueError):
                plan.write(None, B, actor=ACTOR, expect_sha256=self.sha(B, plan.bundle.root), operation_id=operation,
                           text="More.", **more)
        for more in ({"actor": "other/1"}, {"label": "nightly"}, {"span": [1, 2]}):
            with self.assertRaisesRegex(ValueError, "one actor, one label and one span"):
                plan.write(None, B, **{"actor": ACTOR, **more}, expect_sha256=self.sha(B, plan.bundle.root),
                           operation_id=ident(), text="More.")
        # An ordinary refusal leaves the plan as it was.
        with self.assertRaisesRegex(ValueError, "E_WRITE_BASE_MOVED"):
            plan.write(None, B, actor=ACTOR, expect_sha256="0" * 64, operation_id=ident(), text="More.")
        self.assertEqual(len(plan.steps), 4)
        self.refused(plan, "not the steps staged", steps=steps)
        with self.assertRaisesRegex(ValueError, "closed"):
            plan.publish(steps, Host())
        for order in (lambda s: s[::-1], lambda s: s + [ident()], lambda s: s[1:]):
            plan, steps = self.three()
            self.refused(plan, "not the steps staged", steps=order(steps))
        self.refused(self.begin(), "not the steps staged")

    def test_a_step_that_fails_in_the_middle_ends_the_plan(self):
        plan, _ = self.three()
        with mock.patch.object(evolution.memory, "record", side_effect=OSError("fictional full disk")):
            out = plan.write(None, B, actor=ACTOR, expect_sha256=self.sha(B, plan.bundle.root),
                             operation_id=ident(), text="More.")
        self.assertEqual((out["error"], out["effect"]), ("E_PUBLICATION_PREPARE", "refused"))
        self.refused(plan, "failed in the middle")

    def test_scratch_must_be_private(self):
        for mode in (0o755, 0o770, 0o500) if os.name == "posix" else ():     # Windows: test_files.py
            self.scratch.chmod(mode)
            with self.assertRaisesRegex(ValueError, "mode 0700"):
                self.begin()
        self.scratch.chmod(0o700)
        link = self.base / "link"
        link.symlink_to(self.scratch)
        inside = self.root / "scratch"
        inside.mkdir(mode=0o700)
        for path in (link, self.base / "none", inside):
            with self.assertRaises(ValueError):
                Plan.begin(self.bundle, path, ident(), actor=ACTOR)


class LiveBundleMoved(Case):
    """What was true at `begin` is asked again under the review lock."""

    def commit(self):
        self.git("commit", "-q", "--allow-empty", "--only", "-m", "owner")

    def test_before_the_host_is_asked(self):
        def page(cid, text):
            path = self.root / f"{cid}.md"
            path.write_text(frontmatter.serialize(evolution.minimal_metadata(cid, text), text))

        def stage():
            path = self.root / f"{B}.md"
            was = path.read_bytes()
            path.write_text("Staged.")
            self.git("add", f"{B}.md")
            path.write_bytes(was)

        def policy():
            purpose = self.root / "meta/purpose.md"
            purpose.write_text(purpose.read_text().replace("- core/\n", ""))
        for name, change, reason, effect in (
                ("another commit", self.commit, "the branch moved", "refused"),
                ("another branch", lambda: self.git("checkout", "-qb", "side"), "the branch moved", "refused"),
                ("a draft of a page", lambda: page(B, "Draft."), "differs from committed bytes", "uncertain"),
                ("a draft where a page will be", lambda: page(W, "Draft."), "differs from committed bytes", "uncertain"),
                ("a staged page", stage, "staged change", "refused"),
                ("a draft in core", lambda: page(C, "Draft."), "core/ is not as committed", "refused"),
                ("a new draft in core", lambda: page("core/new", "Draft."), "core/ is not as committed", "refused"),
                ("a draft that links", lambda: page("notes/d", "[a](a.md)."), "links to notes/a", "refused"),
                ("a draft that supersedes", lambda: (self.root / "notes/d.md").write_text(
                    "---\ntype: Memory\ntitle: D\ndescription: D\nsupersedes: notes/first\n---\nD.\n"),
                 "supersession reference", "refused"),
                ("a proposal for a retired page", lambda: self.propose(A), "open proposal", "refused"),
                ("a policy draft", policy, "write policy", "refused"),
                ("a merge", lambda: (self.root / ".git/MERGE_HEAD").write_text(self.head()), "merge", "refused"),
                ("an unfinished mutation", lambda: memory.record(
                    self.bundle, "accept", actor=ACTOR, proposal=None, target=B, action="update",
                    content_sha256="0" * 64), "uncommitted mutation", "uncertain")):
            with self.subTest(name):
                plan, _ = self.three()
                change()
                self.refused(plan, reason, effect=effect)
                for undo in (("rm", "-q", "--cached", "--ignore-unmatch", "notes/d.md"), ("reset", "-q", "--hard"),
                             ("clean", "-qfd"), ("checkout", "-q", "main")):
                    self.git(*undo)

    def test_while_the_host_is_asked(self):
        """The branch moves, or a page gets a draft, before the attempt or before the refs."""
        def draft():
            with open(self.root / f"{B}.md", "a") as fh:
                fh.write("Draft.\n")
        for change, reason in ((self.commit, "the branch moved"), (draft, "differs from committed bytes")):
            with self.subTest(reason, at="ready"):
                plan, steps = self.three()
                host = Host(ready=change)
                with self.assertRaisesRegex(ValueError, reason):
                    plan.publish(steps, host)
                self.assertEqual((len(host.asked), host.intents), (1, []))
                self.git("checkout", "-q", "--", ".")
            with self.subTest(reason, at="record"):
                plan, steps = self.three()
                host = Host(record=change)
                out = plan.publish(steps, host)
                self.assertEqual((out["error"], out["outcome"]), ("E_PUBLICATION_NOT_PUBLISHED", "not-published"))
                self.assertIn(reason, out["message"])
                self.assertEqual([i["phase"] for i in host.intents], ["intent", "fenced"])
                self.assertFalse((self.root / f"{W}.md").exists())
                self.git("checkout", "-q", "--", ".")

    def test_a_host_that_opens_no_attempt(self):
        plan_id = ident()
        for answer in (None, "", plan_id, ident().upper(), 7):
            plan, steps = self.three(plan_id)
            host = Host()
            host.attempt = answer
            self.refused(plan, "opened no attempt", host, asked=1)
        # The attempt of the last publication is not a fresh one; the same plan ID still is.
        plan, steps = self.three(plan_id)
        host = Host()
        self.assertEqual(plan.publish(steps, host)["settlement"], "settled")
        plan = self.begin()
        self.write(plan, W, "Next.")
        self.refused(plan, "opened no attempt", self.same(host), asked=1)
        with self.assertRaisesRegex(ValueError, "already used"):
            self.begin(plan_id)

    @staticmethod
    def same(host):
        again = Host()
        again.attempt = host.attempt
        return again


class Interrupted(Case):
    def killed(self, point):
        stored = self.base / f"{ident()}.json"
        done = subprocess.run([sys.executable, "-c", DIE, str(self.base), str(point), str(stored),
                               str(Path(__file__).parent)], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, KILLED, done.stderr)
        return json.loads(stored.read_text()) if stored.exists() else None

    def test_all_old_or_all_new(self):
        pending, before, head = self.propose(), self.state(), self.head()
        del before[LEDGER]
        for point in ("staged", "ready"):
            with self.subTest(point):
                self.assertIsNone(self.killed(point))
                self.assertEqual({k: v for k, v in self.state().items() if k != LEDGER}, before)
        with self.subTest("record"):
            intent = self.killed("record")
            seen = publication.status(self.bundle, intent)
            self.assertEqual((seen["effect"], seen["outcome"]), ("uncertain", "unknown"))
            for _ in range(2):
                out = publication.recover(self.bundle, intent)
                self.assertEqual((out["outcome"], self.head()), ("not-published", head))
            self.assertTrue((self.root / f"{A}.md").exists() and not (self.root / f"{W}.md").exists())
        old = self.ledger.read_bytes()
        intent = self.killed(1)             # one page went forward, the others did not
        self.assertNotEqual(self.head(), head)
        self.assertEqual(self.ledger.read_bytes(), old)
        seen = publication.status(self.bundle, intent)
        self.assertEqual((seen["outcome"], seen["settlement"], seen["steps"]), ("published", "pending", 3))
        self.assertEqual({"old", "new"}, set(seen["files"].values()))
        # Nothing is written on top, and nobody's later work is lost.
        plan, answer = Plan.begin(self.bundle, self.scratch, ident(), actor=ACTOR)
        self.assertEqual((plan, answer["effect"]), (None, "uncertain"), answer)
        later = self.propose(word="Later")
        with mock.patch.object(evolution.Operation, "apply", side_effect=AssertionError("replayed")):
            for _ in range(3):
                out = publication.recover(self.bundle, intent)
                self.assertEqual((out["outcome"], out["settlement"]), ("published", "settled"), out)
                self.assertEqual(self.ledger.read_bytes(), self.show(LEDGER) + pending + later)
        self.assertEqual(self.git("diff", "--name-only", "HEAD").decode().split(), [LEDGER])
        plan = self.begin()
        self.write(plan, W, "Next.")
        self.assertEqual(plan.publish(list(plan.steps), Host())["settlement"], "settled")

    def test_an_edit_after_the_refs_is_kept(self):
        intent = self.killed(0)
        page = self.root / f"{B}.md"
        page.write_text("Newer words.")
        out = publication.recover(self.bundle, intent)
        self.assertEqual((out["settlement"], out["files"][f"{B}.md"]), ("diverged", "diverged"))
        self.assertEqual(page.read_text(), "Newer words.")
        self.assertTrue((self.root / "notes/moved.md").exists())

    def test_locks_are_named_and_left(self):
        intent = self.killed("record")
        lock = self.root / ".git/refs/heads/main.lock"
        lock.touch()
        for ask in (publication.status, publication.recover):
            out = ask(self.bundle, intent)
            self.assertEqual((out["effect"], out["locks"]), ("uncertain", ["refs/heads/main.lock"]))
        lock.unlink()
        self.assertEqual(publication.recover(self.bundle, intent)["outcome"], "not-published")
        self.git("clean", "-qfd")
        intent, index = self.killed(0), self.root / ".git/index.lock"
        index.write_bytes(b"")      # another git's, in the place of the one the killed OKFy left
        out = publication.recover(self.bundle, intent)
        self.assertEqual((out["settlement"], out["locks"]), ("pending", ["index.lock"]))
        self.assertTrue(index.exists())
        index.unlink()
        self.assertEqual(publication.recover(self.bundle, intent)["settlement"], "settled")

    def test_only_a_dead_plan_of_this_bundle_is_removed(self):
        self.killed("staged")
        dead, = self.scratch.iterdir()
        marker = (dead / "owner").read_bytes()

        def made(name=None, text=None, mode=0o700):
            path = self.scratch / (name or f"okfy-plan-{uuid.uuid4().hex}")
            path.mkdir(mode=mode)
            path.chmod(mode)
            (path / "bundle").mkdir()
            (path / "bundle/page").write_text("Kept.")
            (path / "owner").write_bytes(json.dumps({**json.loads(marker), "name": path.name, **(text or {})},
                                                    sort_keys=True).encode())
            return path
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "file").write_text("Kept.")
        kept = [made("okfy-plan-short"), made(text={"bundle": "0" * 64}), made(text={"name": "other"})]
        if os.name == "posix":
            kept.append(made(mode=0o755))
        kept.append(made())
        (kept[-1] / "extra").touch()
        kept.append(made())
        (kept[-1] / "owner").unlink()
        kept.append(made())
        os.link(kept[-1] / "owner", self.base / "second-name")
        linked = made()
        (linked / "bundle/page").unlink()
        (linked / "bundle").rmdir()
        (linked / "bundle").symlink_to(outside)
        alias = self.scratch / f"okfy-plan-{uuid.uuid4().hex}"
        alias.symlink_to(outside)
        inner = made()                  # removed itself, but nothing it points to
        (inner / "bundle/out").symlink_to(outside)
        living = self.begin()
        self.assertFalse(dead.exists() or inner.exists())
        self.assertEqual(set(self.scratch.iterdir()), {*kept, linked, alias, living.workspace})
        self.assertEqual((outside / "file").read_text(), "Kept.")
        self.begin().close()            # one that lives is not touched by another
        self.assertTrue((living.workspace / "bundle/notes").is_dir())
        self.write(living, W, "Still there.")


if __name__ == "__main__":
    unittest.main()
