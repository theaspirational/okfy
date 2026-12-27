"""The lock files of a killed git go by themselves, and nobody else's do. Real git, killed with SIGKILL."""
import os
import signal
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import test_plan
from okfy import deadlocks, publication
from test_plan import W, Host

SEEN = deadlocks._on_this_machine(Path(tempfile.gettempdir()).resolve())
NAMES = ["HEAD.lock", "refs/heads/main.lock"]


@unittest.skipUnless(SEEN, "needs a local Linux")
class DeadLocks(test_plan.Case):
    def setUp(self):
        super().setUp()
        self.git_dir = self.root / ".git"
        self.lock, self.aside = self.git_dir / NAMES[1], self.git_dir / deadlocks.ASIDE
        patch = mock.patch.multiple(deadlocks, AGE=0, SETTLE=0.05)
        patch.start()
        self.addCleanup(patch.stop)

    def foreign(self):
        """A real git that has taken HEAD.lock and main.lock and goes no further, as one whose hook hangs."""
        child = subprocess.Popen(["git", "-C", str(self.root), "update-ref", "--stdin"], bufsize=0,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(lambda: (child.kill(), child.wait(), child.stdin.close(), child.stdout.close()))
        child.stdin.write(f"start\nupdate refs/heads/main {self.git('rev-parse', 'HEAD^').decode().strip()}\nprepare\n".encode())
        self.assertEqual([child.stdout.readline(), child.stdout.readline()], [b"start: ok\n", b"prepare: ok\n"])
        self.assertTrue(self.lock.exists())
        return child

    def dead(self):
        child = self.foreign()
        child.kill()
        child.wait()

    def moved(self):
        return deadlocks.move_dead_locks(self.git_dir, NAMES)

    def quiet(self):
        """As if no git but this test's ran: on a busy machine one that cannot be placed only delays the move."""
        patch = mock.patch.object(deadlocks, "_works_elsewhere", lambda git_dir, proc: str(self.root) not in (
            (proc / "cmdline").read_bytes().decode(errors="replace")))
        patch.start()
        self.addCleanup(patch.stop)

    def publish(self):
        plan = self.begin()
        self.write(plan, W, "Next.")
        return plan.publish(list(plan.steps), Host())

    def test_a_living_gits_locks_stay_and_a_killed_ones_are_moved_aside(self):
        self.quiet()
        head, child = self.head(), self.foreign()
        text = self.lock.read_bytes()

        def stay():
            self.assertEqual((self.moved(), self.lock.read_bytes(), self.aside.exists()), ([], text, False))
        # It runs, though it has the file no longer open; and stopped it is as alive.
        self.assertNotIn(str(self.lock), [os.path.realpath(fd.path) for fd in os.scandir(f"/proc/{child.pid}/fd")])
        stay()
        os.kill(child.pid, signal.SIGSTOP)
        stay()
        child.kill()
        child.wait()
        for what, seen in (("another machine", mock.patch.object(deadlocks, "_on_this_machine", return_value=False)),
                           ("too young", mock.patch.object(deadlocks, "AGE", 60)),
                           ("changed meanwhile", mock.patch.object(deadlocks.time, "sleep", lambda _: os.utime(self.lock)))):
            with self.subTest(what), seen:
                stay()
        with self.subTest("open in a program without git's name"), self.lock.open("rb"):
            stay()
        self.assertEqual((self.moved(), self.lock.exists(), self.head()), (NAMES, False, head))
        kept = {path.name.partition("-")[2]: path.read_bytes() for path in self.aside.iterdir()}
        self.assertEqual((set(kept), kept["refs-heads-main.lock"]), ({"HEAD.lock", "refs-heads-main.lock"}, text))
        self.git("fsck", "--strict")

    def test_a_plan_that_meets_the_locks_of_a_killed_git_is_published(self):
        self.quiet()
        self.dead()
        (self.git_dir / "index.lock").touch()
        self.assertEqual(self.publish()["settlement"], "settled")
        self.assertEqual(len(list(self.aside.iterdir())), 3)

    def test_reconcile_names_the_locks_that_stay_and_moves_a_dead_gits_so_that_no_plan_is_made_for_nothing(self):
        self.quiet()
        child = self.foreign()
        with mock.patch.object(publication, "INDEX_LOCK_WAIT", 0.1):
            def locks():
                out = publication.reconcile(self.bundle, publication.ledger_state(self.bundle))
                self.assertEqual(out["effect"], "unchanged", out)
                return out["locks"]
            self.assertEqual(locks(), NAMES)
            child.kill()
            child.wait()
            self.assertEqual((locks(), self.lock.exists()), ([], False))
            # In a container nothing says that its git is dead.
            (self.git_dir / "index.lock").touch()
            with mock.patch.object(deadlocks, "_on_this_machine", return_value=False):
                self.assertEqual(locks(), ["index.lock"])
                out = self.publish()
                self.assertEqual((out["outcome"], out["locks"]), ("not-published", ["index.lock"]))
                self.assertIn(".git/index.lock could not be taken", out["message"])
            # A killed OKFy's own goes with the next publication.
            (self.git_dir / "index.lock").write_bytes(publication._INDEX_LOCK_TEXT)
            self.assertEqual(locks(), [])

    def test_a_lock_that_a_living_git_holds_for_a_moment_is_not_named(self):
        lock = self.git_dir / "index.lock"
        lock.touch()
        timer = threading.Timer(0.3, lock.unlink)
        timer.start()
        self.addCleanup(timer.join)
        with mock.patch.object(deadlocks, "AGE", 60):
            self.assertEqual(publication.reconcile(self.bundle, publication.ledger_state(self.bundle))["locks"], [])

    def test_reconcile_answers_where_no_branch_is_checked_out(self):
        self.git("checkout", "-q", "--detach")
        out = publication.reconcile(self.bundle, publication.ledger_state(self.bundle))
        self.assertEqual((out["effect"], out["locks"]), ("unchanged", []))

    def test_a_rebase_moves_the_locks_of_a_killed_git(self):
        self.quiet()
        before = self.head()
        self.assertEqual(self.publish()["settlement"], "settled")
        self.git("reset", "-q", "--hard", "HEAD^")
        self.assertEqual(self.head(), before)
        self.lock.touch()
        epoch = self.git("rev-parse", publication.EPOCH).decode().strip()
        self.assertEqual(publication.rebase(self.bundle, epoch, self.git("rev-parse", "HEAD").decode().strip())["effect"], "rebased")
        self.assertEqual(self.publish()["settlement"], "settled")

    def test_an_attempt_that_a_living_git_held_up_is_closed_once_that_git_is_dead(self):
        self.quiet()
        intent, child = test_plan.Interrupted.killed(self, "record"), self.foreign()
        with mock.patch.object(publication, "INDEX_LOCK_WAIT", 0.1):
            out = publication.recover(self.bundle, intent)
            self.assertEqual((out["effect"], out["locks"]), ("uncertain", NAMES))
            child.kill()
            child.wait()
            self.assertEqual(publication.recover(self.bundle, intent)["outcome"], "not-published")
        self.assertEqual(self.publish()["settlement"], "settled")

    def test_a_lock_that_took_the_dead_ones_place_goes_back(self):
        lock, real = self.git_dir / "index.lock", os.rename
        lock.write_bytes(b"dead")

        def raced(source, target):
            lock.unlink()
            lock.write_bytes(b"alive")
            real(source, target)
        self.quiet()
        with mock.patch.object(deadlocks.os, "rename", raced):
            self.assertEqual(deadlocks.move_dead_locks(self.git_dir, ["index.lock", "HEAD.lock"]), [])
        self.assertEqual((lock.read_bytes(), list(self.aside.iterdir())), (b"alive", []))

    def test_only_a_git_proven_to_work_in_another_repository_does_not_count(self):
        elsewhere, git_dir = self.base / "elsewhere", self.git_dir.resolve()
        self.git("init", "-q", str(elsewhere))

        def counts(cwd, *args, run=("git",), **env):
            child = subprocess.Popen([*run, *args, "cat-file", "--batch"], cwd=cwd, env={**os.environ, **env},
                                     bufsize=0, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            try:
                child.stdin.write(b"HEAD\n")
                child.stdout.readline()     # it is at work, so in its directory
                return not deadlocks._works_elsewhere(git_dir, Path(f"/proc/{child.pid}"))
            finally:
                child.stdin.close(), child.stdout.close(), child.wait()
        self.assertFalse(counts(elsewhere))
        self.assertFalse(counts(self.root, "-C", str(elsewhere)))
        self.assertFalse(counts(self.root, GIT_DIR=str(elsewhere / ".git")))
        self.assertTrue(counts(self.root / "notes"))
        self.assertTrue(counts(elsewhere, "-C", str(self.root)))
        self.assertTrue(counts(elsewhere, "--git-dir=../bundle/.git"))
        self.assertTrue(counts(elsewhere, "--git-dir", str(git_dir)))
        self.assertTrue(counts(elsewhere, GIT_DIR="../bundle/.git"))
        self.assertTrue(counts(elsewhere, GIT_INDEX_FILE=str(git_dir / "index")))
        (self.base / "third").mkdir()
        (self.base / "third/.git").write_text(f"gitdir: {elsewhere / '.git'}\n")
        self.assertFalse(counts(self.base / "third"))
        # A worktree whose `.git` only names the repository, as a file or as a link.
        for name, make in (("file", lambda path: path.write_text(f"gitdir: {git_dir}\n")),
                           ("link", lambda path: path.symlink_to(git_dir))):
            with self.subTest(name):
                (self.base / name).mkdir()
                make(self.base / name / ".git")
                self.assertTrue(counts(self.base / name))
        with self.subTest("a container's paths are not ours"):
            if subprocess.run(["unshare", "-m", "true"], capture_output=True).returncode:
                self.skipTest("no mount namespace")
            self.assertTrue(counts(elsewhere, run=("unshare", "-m", "git")))
        with self.subTest("a git under a wrapper's name"):
            wrapped = self.base / ".git-wrapped"
            wrapped.write_bytes(Path(subprocess.check_output(["which", "git"], text=True).strip()).read_bytes())
            wrapped.chmod(0o755)
            self.assertTrue(counts(self.root, run=(str(wrapped),)))
        self.git("worktree", "add", "-q", "--detach", str(self.base / "linked"))
        self.assertTrue(counts(self.base / "linked"))

