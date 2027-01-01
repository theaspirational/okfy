"""Move aside a lock file that a killed git left in `.git`, and no other.

git makes `<name>.lock` with O_EXCL and removes or renames it before it ends. A git that is killed
leaves it, and every later git, and every publication, then stops there until somebody removes it.
The file names no owner, and an open descriptor alone does not find a live one: git closes the file
and renames it later, and `git commit -a` keeps index.lock while its editor is open. So a lock is
moved only when all of this holds, and stays whenever a part of it cannot be read:

* this user made it, on a local file system, and this process sees every process of the machine
  (Linux, in the first pid namespace, /proc not restricted): a live owner would be in /proc;
* every git process of this user, a stopped one included, is proven to work in another repository,
  and no process of this user has the lock open, which is how a program with a git library holds one;
* it is AGE old, and SETTLE later, by a clock that stands still while the machine sleeps, it is the
  same file with the same bytes: a program that was only asleep has had time to go on.

A new git cannot take the lock meanwhile: it is there. Nothing is deleted: the file moves to
`.git/okfy-dead-locks/`. To git that is an owner's `rm`: the killed process's change never happens.
Elsewhere (macOS, a container, a network file system) nothing moves and the lock is reported, as before.

On Windows, which ends every program at once when its user signs out, the proof is another one: the lock is on a disk of
this computer, no program of the name git runs at all, whoever's it is, nor a virtual machine that could have one, and
nobody has the lock open.

Not seen from here: a git on another machine or in a virtual machine that writes to this directory
through a share, and a program with a git library that is stopped between closing a lock and renaming it.
"""
import os
import stat
import time
from pathlib import Path

from okfy import files

if files.WINDOWS:
    from okfy import winfiles

AGE = 600
SETTLE = 1.0
ASIDE = "okfy-dead-locks"
_FIRST_PID_NAMESPACE = "pid:[4026531836]"
_LOCAL = {"ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs", "bcachefs", "zfs", "tmpfs"}
# They run for good and take no lock of a repository.
_DAEMONS = {b"fsmonitor--daemon", b"credential-cache--daemon"}
# Windows: a Linux beside it can have a git that this list of programs does not show.
_VIRTUAL = ("vmmem", "wsl", "docker")


def _on_this_machine(path):
    """Whether every process that can reach `path` is in this process's /proc."""
    if files.WINDOWS:
        return winfiles.is_local(path) and not any(name.startswith(_VIRTUAL) for name in winfiles.programs())
    if os.readlink("/proc/self/ns/pid") != _FIRST_PID_NAMESPACE or not os.path.exists("/proc/1/stat"):
        return False
    found = (0, "")     # the last mount on the longest directory above `path`
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = line.split(" ")
        point = Path(fields[4].encode().decode("unicode_escape").encode("latin-1").decode())
        if path.is_relative_to(point) and len(point.parts) >= found[0]:
            found = len(point.parts), fields[fields.index("-") + 1]
    return found[1] in _LOCAL


def _look(path):
    """(device, inode, size, mtime, ctime, bytes) of the lock; raises when it is not this user's own file."""
    fd = files.open_fd(path, os.O_RDONLY)
    with os.fdopen(fd, "rb") as fh:
        here = os.fstat(fd)
        if not stat.S_ISREG(here.st_mode) or here.st_nlink != 1 or not files.is_mine(here):
            raise ValueError("not a plain file of this user")
        return here.st_dev, here.st_ino, here.st_size, here.st_mtime_ns, here.st_ctime_ns, fh.read()


def _works_elsewhere(git_dir, proc):
    """Whether this git process provably works in another repository. git takes it from --git-dir or
    GIT_DIR, and else from its directory, which it has changed to the one of -C by then."""
    words = (proc / "cmdline").read_bytes().split(b"\0")
    if _DAEMONS.intersection(words):
        return True
    if any(git_dir.glob("worktrees/*")):
        return False        # a linked worktree is anywhere and shares the refs
    if os.readlink(proc / "ns/mnt") != os.readlink("/proc/self/ns/mnt"):
        return False        # a container's: its paths are not ours
    environ = (proc / "environ").read_bytes().split(b"\0")
    if any(word.startswith((b"GIT_COMMON_DIR=", b"GIT_INDEX_FILE=")) for word in environ):
        return False
    cwd = Path(os.readlink(proc / "cwd"))
    named = [word.partition(b"=")[2] for word in environ if word.startswith(b"GIT_DIR=")]
    for at, word in enumerate(words):
        if word.startswith(b"--git-dir"):
            named.append(word.partition(b"=")[2] or b"".join(words[at + 1:at + 2]))
    found = ([cwd / os.fsdecode(name) for name in named]
             or [path / ".git" for path in (cwd, *cwd.parents) if os.path.lexists(path / ".git")][:1])
    return bool(found) and all(_another_repository(git_dir, path) for path in found)


def _another_repository(git_dir, path):
    if path.is_file():      # of a linked worktree or a submodule: it names the directory
        name = path.read_bytes().removeprefix(b"gitdir: ").rstrip(b"\n")
        path = path.parent / os.fsdecode(name)
    path = path.resolve()
    return path.is_dir() and path != git_dir and git_dir not in path.parents


def _has_open(proc, seen):
    for fd in os.listdir(proc / "fd"):
        try:
            here = os.stat(proc / "fd" / fd)
        except FileNotFoundError:
            continue        # closed since
        if (here.st_dev, here.st_ino) == seen[:2]:
            return True
    return False


def _owner_may_live(git_dir, name, seen):
    if files.WINDOWS:
        return any(each.startswith("git") for each in winfiles.programs()) or winfiles.in_use(git_dir / name)
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            status = dict(line.split(":\t", 1) for line in (proc / "status").read_text().splitlines() if ":\t" in line)
            if str(os.getuid()) not in status["Uid"].split():
                continue
            git = "git" in status["Name"].lower()       # also a distribution's wrapper around it
            try:
                if (git and not _works_elsewhere(git_dir, proc)) or _has_open(proc, seen):
                    return True
            except PermissionError:
                if git:     # any other is an agent that keeps secrets and hides what it has open
                    return True
        except (FileNotFoundError, ProcessLookupError):
            continue        # it ended
    return False


def move_dead_locks(git_dir, names):
    """Move aside those of `names`, paths in `git_dir`, that a killed git left. One lock whose owner
    may live keeps them all: one git takes several. The names moved."""
    moved = []
    try:
        git_dir = git_dir.resolve(strict=True)
        looks = {name: _look(git_dir / name) for name in names if os.path.lexists(git_dir / name)}
        if (not looks or any(time.time() - max(seen[3:5]) / 1e9 < AGE for seen in looks.values())
                or not _on_this_machine(git_dir)):
            return moved
        time.sleep(SETTLE)
        if any(_look(git_dir / name) != seen or _owner_may_live(git_dir, name, seen) for name, seen in looks.items()):
            return moved
        for name, seen in looks.items():
            (git_dir / ASIDE).mkdir(mode=0o700, exist_ok=True)
            path, aside = git_dir / name, git_dir / ASIDE / f"{time.time_ns()}-{name.replace('/', '-')}"
            os.rename(path, aside)
            there = _look(aside)
            if (*there[:4], there[5]) != (*seen[:4], seen[5]):
                # Its owner removed the dead one just now, and a new git made its own: that goes back.
                os.link(aside, path)
                aside.unlink()
                break
            moved.append(name)
    except (OSError, ValueError, KeyError, IndexError):
        pass            # what could not be read or moved is reported as a lock that is there
    return moved
