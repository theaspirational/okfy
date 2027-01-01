"""The file calls that POSIX and Windows spell differently, each meaning the same on both.

A lock here is held by an open file and ends with it: when every descriptor of it is closed, in this process and in any
child that was given one, however they end. POSIX has flock for that. Windows' own record locks end with the process that
took them, also while its child goes on, so there the lock is the open file itself, opened so that nobody else can open it
(`share`): Windows holds to that until the last handle of the file is closed.
"""
import contextlib
import os
import shutil
import stat
import subprocess
import time

WINDOWS = os.name == "nt"
if WINDOWS:
    from okfy import winfiles
else:
    import fcntl

# Windows translates line ends in a file that is not opened as binary, and has no word for the others.
_BINARY = getattr(os, "O_BINARY", 0)
_NOFOLLOW, _NONBLOCK = getattr(os, "O_NOFOLLOW", 0), getattr(os, "O_NONBLOCK", 0)
_POLL = 0.02
# An editor, a backup or a virus scanner has a file open for a moment, and Windows then refuses to replace or remove it.
_BUSY = 5.0


def open_fd(path, flags, mode=0o666):
    """os.open of a plain file, bytes as they are; a link at `path` itself is refused."""
    if WINDOWS:
        winfiles.refuse_link(path)
    return os.open(path, flags | _BINARY | _NOFOLLOW | (0 if flags & (os.O_WRONLY | os.O_RDWR) else _NONBLOCK), mode)


def open_lock(path, mode="a", *, shared=False, wait=True):
    """The file to `lock`: "a" makes it when it is not there, "x" makes it and nothing else, "r" takes the one that is there.
    On Windows it comes locked, so `wait` counts here: BlockingIOError when another has it."""
    if WINDOWS:
        return os.fdopen(winfiles.open_unshared(path, mode, shared=shared, wait=wait, poll=_POLL), "rb" if mode == "r" else "r+b")
    if mode == "a":
        return open(path, "ab")
    if mode == "x":
        return open(path, "xb", opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW, 0o600))
    return os.fdopen(open_fd(path, os.O_RDONLY), "rb")


def lock(fh, *, shared=False, wait=True):
    """Take the lock of a file from `open_lock`; BlockingIOError when another has it and `wait` is false."""
    if not WINDOWS:
        fcntl.flock(fh, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | (0 if wait else fcntl.LOCK_NB))


@contextlib.contextmanager
def keeping(fh):
    """Arguments for subprocess.run whose child holds the lock of `fh` too, until it ends."""
    if not WINDOWS:
        yield {"pass_fds": (fh.fileno(),)}
        return
    handle = winfiles.handle_of(fh)
    os.set_handle_inheritable(handle, True)
    try:
        yield {"startupinfo": subprocess.STARTUPINFO(lpAttributeList={"handle_list": [handle]})}
    finally:
        os.set_handle_inheritable(handle, False)


def when_free(call, *args):
    """`call(*args)`; on Windows again, for some seconds, while another program has the file open."""
    until = time.monotonic() + _BUSY
    while True:
        try:
            return call(*args)
        except PermissionError:
            if not WINDOWS or time.monotonic() > until:
                raise
        time.sleep(_POLL)


def replace(source, target):
    when_free(os.replace, source, target)


def unlink(path):
    when_free(os.unlink, path)


def sync(path):
    """fsync of a file or directory. Windows syncs no directory: NTFS keeps names in a journal of its own."""
    if WINDOWS and os.path.isdir(path):
        return
    fd = open_fd(path, os.O_RDWR if WINDOWS else os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def remove_tree(path):
    """Remove what can be removed of it, git's read-only objects too."""
    def writable(call, name, _):
        with contextlib.suppress(OSError):
            os.chmod(name, stat.S_IWRITE)
            call(name)
    if WINDOWS:
        shutil.rmtree(path, onerror=writable)
    else:
        shutil.rmtree(path, ignore_errors=True)


def is_private_directory(path):
    """Whether `path` is a directory, no link, that only this user can enter. On Windows a directory of this user that others
    can enter is closed to them first, as its maker cannot do that there with a mode."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    if WINDOWS:
        return not winfiles.is_link(path) and (winfiles.is_private(path) or winfiles.make_private(path))
    return info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700


def is_mine(info):
    """Whether a file with this stat is this user's. Windows' stat has no owner: there the private directory speaks for it."""
    return WINDOWS or info.st_uid == os.geteuid()
