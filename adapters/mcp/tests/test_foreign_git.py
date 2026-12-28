"""Other authors at work in the bundle's repository while a plan is published: a person with staged
changes, a `git commit` at the worst moment, an editor left open, a second writer. Real git, real
processes, a fictional bundle in a temporary directory."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import test_plan
from okfy import publication
from test_plan import A, B, LEDGER, W, Host

# Publishes one page as soon as the file `go` is there: python -c SECOND <base> <page> <answer>
SECOND = """
import json, sys, time
sys.path.insert(0, sys.argv[4])
import test_plan as t
from pathlib import Path
case = t.Case()
case.attach(Path(sys.argv[1]))
plan, answer = t.Plan.begin(case.bundle, case.scratch, t.ident(), actor=t.ACTOR)
case.write(plan, sys.argv[2], "By " + sys.argv[2])
Path(sys.argv[3] + ".ready").touch()
while not (case.base / "go").exists():
    time.sleep(0.01)
try:
    out = plan.publish(list(plan.steps), t.Host())
except ValueError as exc:
    out = {"effect": "refused", "message": str(exc)}
Path(sys.argv[3]).write_text(json.dumps({k: out.get(k) for k in ("effect", "settlement", "message")}))
"""


class ForeignGit(test_plan.Case):
    def setUp(self):
        super().setUp()
        self.lock = self.root / ".git/index.lock"

    def publish(self, cid=B, text="New words.", host=None):
        plan = self.begin()
        self.write(plan, cid, text)
        return plan.publish(list(plan.steps), host or Host())

    def foreign(self, *args, **more):
        return subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, text=True, **more)

    def stage(self, rel):
        (self.root / rel).write_text("---\ntype: Memory\ntitle: M\ndescription: M\n---\nMine.\n")
        self.git("add", rel)

    def staged(self):
        return self.git("diff", "--cached", "--name-status", "--no-renames").decode().split("\n")[:-1]

    def test_every_kind_of_staged_change_stays_staged_and_is_not_committed(self):
        self.stage("notes/new.md")
        self.stage("run.sh")
        self.git("update-index", "--chmod=+x", "run.sh")
        self.git("rm", "-q", "--cached", "charter.md")
        self.git("mv", f"{A}.md", "notes/renamed.md")
        (self.root / "notes/later.md").write_text("Later.")
        self.git("add", "-N", "notes/later.md")
        entries, staged = set(self.git("ls-files", "-s").splitlines()), self.staged()
        out = self.publish(W)
        self.assertEqual(out["settlement"], "settled", out)
        self.assertEqual(set(self.git("show", "--format=", "--name-only", "HEAD").decode().split()),
                         {f"{W}.md", "log.md", LEDGER})
        self.assertEqual(self.staged(), staged)
        left = {line.split(b"\t")[1] for line in entries - set(self.git("ls-files", "-s").splitlines())}
        self.assertEqual(left, {b"log.md", LEDGER.encode()})
        self.assertFalse(self.lock.exists())

    def test_proposals_staged_by_git_add_all_stop_no_publication_and_stay_staged(self):
        first = self.propose()
        self.git("add", "-A")
        second = self.propose(word="Second")        # filed after the `git add`
        for text in ("One.", "Two."):
            out = self.publish(text=text)
            self.assertEqual((out["outcome"], out["settlement"]), ("published", "settled"), out)
            committed = self.show(LEDGER)
            self.assertNotIn(b"propose", committed)
            self.assertEqual(self.git("show", f":{LEDGER}"), committed + first)
            self.assertEqual(self.ledger.read_bytes(), committed + first + second)
        self.git("commit", "-qm", "owner")
        self.assertEqual((self.show(LEDGER), self.staged()), (committed + first, []))
        self.assertIn(b"Two.", self.show(f"{B}.md"))
        self.assertEqual(self.publish(W)["settlement"], "settled")

    def test_other_text_staged_in_the_ledger_or_the_log_is_still_refused(self):
        for rel, text in ((LEDGER, b'{"event": "accept"}\n'), ("log.md", b"Mine.\n"), (LEDGER, None)):
            with self.subTest(rel, text=text):
                live = (self.root / rel).read_bytes()
                (self.root / rel).write_bytes(live + text if text else live[:-20])
                self.git("add", rel)
                (self.root / rel).write_bytes(live)
                with self.assertRaisesRegex(ValueError, "staged change|LEDGER_REWRITTEN"):
                    self.publish()
                self.git("reset", "-q", "--", rel)

    def test_a_commit_between_the_refs_and_the_index_cannot_take_the_pages_back(self):
        self.stage("notes/new.md")
        done, real = [], publication._resolve

        def meanwhile(*args):
            done.append(self.foreign("commit", "-m", "mine"))
            return real(*args)
        with mock.patch.object(publication, "_resolve", meanwhile):
            out = self.publish()
        self.assertEqual((out["settlement"], done[0].returncode), ("settled", 128), (out, done))
        self.assertIn("index.lock", done[0].stderr)
        self.assertEqual(self.staged(), ["A\tnotes/new.md"])
        self.assertEqual(self.foreign("commit", "-m", "mine").returncode, 0)
        self.assertEqual(self.git("show", "--format=", "--name-only", "HEAD").decode().split(), ["notes/new.md"])
        self.assertIn(b"New words.", self.show(f"{B}.md"))
        self.assertEqual(self.git("status", "--porcelain"), b"")

    def test_a_commit_left_open_in_an_editor_is_waited_for_and_then_nothing_is_published(self):
        editor = self.base / "editor"
        editor.write_text(f'#!/bin/sh\ntouch {self.base}/open\nwhile [ ! -e {self.base}/close ]; do sleep 0.05; done\n'
                          'echo mine > "$1"\n')
        editor.chmod(0o755)
        self.stage("notes/new.md")
        person = subprocess.Popen(["git", "-C", str(self.root), "commit", "-qa"], stderr=subprocess.DEVNULL,
                                  env={**os.environ, "GIT_EDITOR": str(editor)})
        self.addCleanup(lambda: ((self.base / "close").touch(), person.wait()))
        while not (self.base / "open").exists():
            time.sleep(0.05)
        head, host = self.head(), Host()
        with mock.patch.object(publication, "INDEX_LOCK_WAIT", 0.2):
            out = self.publish(host=host)
        self.assertEqual((out["outcome"], self.head()), ("not-published", head))
        self.assertIn("index.lock", out["message"])
        self.assertEqual([i["phase"] for i in host.intents], ["intent", "fenced"])
        self.assertTrue(self.lock.exists())
        (self.base / "close").touch()
        self.assertEqual(person.wait(), 0)
        self.assertEqual(self.publish()["settlement"], "settled")

    def test_a_moment_of_git_status_only_delays(self):
        self.lock.touch()
        real = time.sleep

        def free(seconds):
            self.lock.unlink(missing_ok=True)
            real(seconds)
        with mock.patch.object(publication.time, "sleep", free):
            self.assertEqual(self.publish()["settlement"], "settled")

    def test_a_killed_writers_own_lock_keeps_others_out_and_goes_with_the_recovery(self):
        self.stage("notes/new.md")
        for point in ("record", 0):
            with self.subTest(point):
                intent = test_plan.Interrupted.killed(self, point)
                self.assertEqual(self.lock.exists(), point == 0)
                if point == 0:
                    self.assertEqual(self.foreign("commit", "-m", "mine").returncode, 128)
                    self.assertNotIn("locks", publication.status(self.bundle, intent))
                out = publication.recover(self.bundle, intent)
                self.assertEqual(out["outcome"], "published" if point == 0 else "not-published")
                self.assertFalse(self.lock.exists())
        self.assertEqual((out["settlement"], self.staged()), ("settled", ["A\tnotes/new.md"]))
        # Killed before the refs moved, or right after a recovery took it: the next one clears it too.
        self.lock.write_bytes(publication._INDEX_LOCK_TEXT)
        self.assertEqual(self.publish()["settlement"], "settled")

    def test_a_lock_that_somebody_removed_and_another_git_took_is_not_touched(self):
        real = publication._transaction

        def taken(*args):       # as git's own message says to: rm .git/index.lock
            real(*args)
            self.lock.unlink()
            self.lock.touch()
        index = (self.root / ".git/index").read_bytes()
        with mock.patch.object(publication, "_transaction", taken):
            out = self.publish()
        self.assertEqual((out["outcome"], out["settlement"]), ("published", "pending"))
        self.assertTrue(self.lock.exists())
        self.assertEqual((self.root / ".git/index").read_bytes(), index)
        self.lock.unlink()
        self.assertEqual(publication.recover(self.bundle, out["intent"])["settlement"], "settled")

    def test_a_writer_killed_while_it_makes_the_lock_leaves_none_that_passes_for_a_gits(self):
        class Killed(BaseException):
            pass
        cut = mock.patch.object(publication.os, "write", side_effect=Killed)
        with mock.patch.object(publication, "INDEX_LOCK_WAIT", 0.2):
            with cut, self.assertRaises(Killed):
                publication._take_index_lock(self.bundle, "refs/heads/main")
            self.assertEqual(self.publish()["settlement"], "settled")

    def test_a_file_system_without_hard_links_has_the_same_lock(self):
        with mock.patch.object(publication.os, "link", side_effect=PermissionError), \
                mock.patch.object(publication, "INDEX_LOCK_WAIT", 0.2):
            self.assertEqual(self.publish()["settlement"], "settled")
            self.lock.touch()
            self.assertEqual(self.publish(text="Later.")["outcome"], "not-published")

    def test_two_writers_at_once_publish_one_after_the_other_or_not_at_all(self):
        """The second plan was staged on a commit that is not the branch's any more: it is refused
        whole, and staged again it lands. Nothing of the first or of a person is lost."""
        self.stage("notes/new.md")
        pages, answers = ("notes/p", "notes/q", "notes/r"), {}
        children = [subprocess.Popen([sys.executable, "-c", SECOND, str(self.base), cid, str(self.base / f"{i}.json"),
                                      str(Path(__file__).parent)]) for i, cid in enumerate(pages)]
        self.addCleanup(lambda: [child.kill() for child in children])
        while not all((self.base / f"{i}.json.ready").exists() for i in range(3)):
            time.sleep(0.05)
        (self.base / "go").touch()
        for i, (child, cid) in enumerate(zip(children, pages)):
            self.assertEqual(child.wait(), 0)
            answers[cid] = json.loads((self.base / f"{i}.json").read_text())
        landed = [cid for cid, out in answers.items() if out["effect"] == "committed"]
        self.assertEqual(len(landed), 1, answers)
        self.assertTrue(all("the branch moved" in out["message"] for cid, out in answers.items() if cid not in landed), answers)
        for cid in set(pages) - set(landed):
            self.assertEqual(self.publish(cid, f"By {cid}")["settlement"], "settled")
        for cid in pages:
            self.assertIn(f"By {cid}".encode(), self.show(f"{cid}.md"))
        self.assertEqual(self.staged(), ["A\tnotes/new.md"])
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_a_person_who_stages_and_commits_all_the_time_loses_nothing_and_takes_nothing_back(self):
        """Every second publication meets a `git commit`: one of the two is refused, and both states stay whole."""
        script = ('i=0; while [ ! -e "$1/stop" ]; do i=$((i+1)); echo $i > "$2/notes/n$i.md"; git -C "$2" add "notes/n$i.md"; '
                  'git -C "$2" status --porcelain >/dev/null; if rm "$1/commit"; then git -C "$2" commit -qm "n$i"; fi; sleep 0.1; done 2>/dev/null')
        person = subprocess.Popen(["/bin/sh", "-c", script, "sh", str(self.base), str(self.root)])
        self.addCleanup(person.kill)
        published = []
        try:
            for i in range(6):
                try:
                    plan = self.begin()
                    self.write(plan, f"notes/p{i}", f"Page {i}.")
                    if i % 2:
                        (self.base / "commit").touch()
                    out = plan.publish(list(plan.steps), Host())
                except ValueError as exc:
                    self.assertIn("the branch moved", str(exc))
                    continue
                if out["effect"] == "committed":
                    self.assertEqual(out["settlement"], "settled", out)
                    published.append(i)
        finally:
            (self.base / "stop").touch()
            person.wait()
        self.assertTrue(published)
        self.git("add", "notes")
        self.foreign("commit", "-qm", "rest")
        self.assertEqual(self.git("status", "--porcelain"), b"")
        for i in published:
            self.assertIn(f"Page {i}.".encode(), self.show(f"notes/p{i}.md"))
        self.git("fsck", "--strict")
