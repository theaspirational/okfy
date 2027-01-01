"""`okfy.files`: what a lock and a private directory have to do on every system.

    PYTHONPATH=core/src python3 -m unittest core/tests/test_files.py
"""
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from okfy import files

KILL = getattr(signal, "SIGKILL", signal.SIGTERM)
SLEEPS = [sys.executable, "-c", "import sys, time; print('up', flush=True); time.sleep(float(sys.argv[1]))"]

# Takes the lock, says so, and holds it until its input ends. With "child": it starts one that keeps the lock too.
HOLDER = """
import subprocess, sys, time
from okfy import files
path, how = sys.argv[1:3]
with files.open_lock(path, "r" if how == "shared" else "a", shared=how == "shared") as fh:
    files.lock(fh, shared=how == "shared")
    if how == "child":
        with files.keeping(fh) as held:
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, **held)
        print(child.pid, flush=True)
    print("held", flush=True)
    sys.stdin.read()
"""
# Each adds one to a number in a file, many times: any two at once would lose some.
COUNTER = """
import sys
from pathlib import Path
from okfy import files
for _ in range(int(sys.argv[3])):
    with files.open_lock(sys.argv[1]) as fh:
        files.lock(fh)
        number = Path(sys.argv[2])
        number.write_text(str(int(number.read_text()) + 1))
"""


class Files(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        self.lock = self.dir / "review.lock"

    def holder(self, how="alone"):
        proc = subprocess.Popen([sys.executable, "-c", HOLDER, str(self.lock), how], text=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.stdin.close)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        lines = []
        while not lines or lines[-1] != "held":
            lines.append(proc.stdout.readline().strip())
            self.assertTrue(lines[-1])
        return proc, lines[:-1]

    def taken(self, **how):
        """Whether the lock can be had now."""
        try:
            with files.open_lock(self.lock, "r" if how.get("shared") else "a", wait=False, **how) as fh:
                files.lock(fh, wait=False, **how)
                return True
        except BlockingIOError:
            return False

    def test_one_process_at_a_time(self):
        proc, _ = self.holder()
        self.assertFalse(self.taken())
        self.assertFalse(self.taken(shared=True))
        proc.communicate("")
        self.assertTrue(self.taken())

    def test_readers_together_and_no_writer_beside_them(self):
        self.lock.touch()
        proc, _ = self.holder("shared")
        self.assertTrue(self.taken(shared=True))
        self.assertFalse(self.taken())
        proc.communicate("")
        self.assertTrue(self.taken())

    def test_a_killed_owner_leaves_nothing(self):
        proc, _ = self.holder()
        proc.send_signal(KILL)
        proc.wait()
        self.assertTrue(self.taken())

    def test_a_child_keeps_the_lock_of_an_owner_that_was_killed(self):
        proc, (child,) = self.holder("child")
        proc.send_signal(KILL)
        proc.wait()
        time.sleep(0.3)
        self.assertFalse(self.taken())
        os.kill(int(child), KILL)
        for _ in range(100):
            if self.taken():
                return
            time.sleep(0.05)
        self.fail("the lock outlived the child")

    def test_a_process_started_without_it_does_not_keep_it(self):
        with files.open_lock(self.lock) as fh:
            files.lock(fh)
            other = subprocess.Popen([*SLEEPS, "30"], stdout=subprocess.PIPE)
            other.stdout.readline()
        try:
            self.assertTrue(self.taken())
        finally:
            other.kill()
            other.communicate()

    def test_waiting_writers_lose_no_step(self):
        number, each = self.dir / "number", 60
        number.write_text("0")
        procs = [subprocess.Popen([sys.executable, "-c", COUNTER, str(self.lock), str(number), str(each)]) for _ in range(4)]
        self.assertEqual([proc.wait(120) for proc in procs], [0] * 4)
        self.assertEqual(number.read_text(), str(4 * each))

    def test_a_new_lock_file_is_nobody_elses(self):
        with files.open_lock(self.lock, "x", wait=False) as fh:
            files.lock(fh, wait=False)
            fh.write(b"mine")
            fh.flush()
            self.assertFalse(self.taken())
            with self.assertRaises(OSError):
                files.open_lock(self.lock, "x", wait=False)
            os.unlink(self.lock)        # its owner may take the file away while it holds it
            self.assertFalse(self.lock.exists())

    def test_a_link_is_no_lock_file(self):
        (self.dir / "page.md").write_text("Kept.")
        try:
            self.lock.symlink_to(self.dir / "page.md")
        except OSError:
            self.skipTest("this account makes no links")
        with self.assertRaises(OSError):
            files.open_lock(self.lock, "r", wait=False)

    def test_bytes_are_written_as_given(self):
        path = self.dir / "page.md"
        fd = files.open_fd(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        os.write(fd, b"one\ntwo\n")
        os.close(fd)
        files.sync(path)
        files.sync(self.dir)
        self.assertEqual(path.read_bytes(), b"one\ntwo\n")

    def test_a_private_directory(self):
        path = self.dir / "scratch"
        self.assertFalse(files.is_private_directory(path))
        path.mkdir(mode=0o700)
        self.assertTrue(files.is_private_directory(path))
        path.joinpath("file").touch()
        self.assertFalse(files.is_private_directory(path / "file"))
        if os.name == "posix":
            path.chmod(0o755)
            self.assertFalse(files.is_private_directory(path))
            return
        from okfy import winfiles
        # S-1-1-0: everybody.
        subprocess.run(["icacls", str(path), "/grant", "*S-1-1-0:(OI)(CI)R"], check=True, capture_output=True)
        self.assertFalse(winfiles.is_private(path))
        self.assertTrue(files.is_private_directory(path))       # it is ours, so it is closed again
        self.assertTrue(winfiles.is_private(path))
        self.assertNotIn("Everyone", subprocess.run(["icacls", str(path)], capture_output=True, text=True).stdout)

    def test_a_tree_goes_with_its_read_only_files(self):
        tree = self.dir / "clone"
        (tree / "objects").mkdir(parents=True)
        (tree / "objects/one").write_text("x")
        (tree / "objects/one").chmod(0o444)
        files.remove_tree(tree)
        self.assertFalse(tree.exists())

    def test_replace_waits_for_a_reader(self):
        old, new = self.dir / "old", self.dir / "new"
        old.write_text("old")
        new.write_text("new")
        reader = subprocess.Popen([sys.executable, "-c", "import sys, time; f = open(sys.argv[1]); print('up', flush=True); time.sleep(1)",
                                   str(old)], stdout=subprocess.PIPE)
        reader.stdout.readline()
        files.replace(new, old)
        self.assertEqual(old.read_text(), "new")
        reader.communicate()


if __name__ == "__main__":
    unittest.main()
