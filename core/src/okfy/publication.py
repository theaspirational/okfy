"""Publish one memory plan by Git refs, and say afterwards what became of it.

`evolution.Operation` mutates and commits in the live worktree, so a crash can
leave files changed without a commit. Here a whole plan of such operations has
been applied by `okfy.plan` in a private clone, and `publish` makes ONE commit of
it: the plan's ID in the only `Okfy-Operation` trailer, a ledger row for every
transition of every step. The live bundle first changes when `main` and an epoch
ref move together; its files and index then only go forward to that commit.

What is reused: `Operation` (before-images, receipts), `review_lock`,
`_atomic_write`; from git: ref transactions, a private index, two-tree read-tree.
What is new, and why git or OKFy does not already do it:

* the epoch, one ref (`refs/okfy/epoch`) to one small blob. A ref transaction is
  conditional but cannot be cancelled: a `git update-ref` that outlives its
  parent could still land. Moving the epoch makes its precondition false for
  good, which is the only way "not published" becomes a fact. It holds the last
  attempt only, is replaced each time and is not a journal;
* git's own `index.lock`, held from before the refs move until the index has followed them (`_index_held`).
  A person's `git commit` in between would commit the old index on top of the new commit, and so
  silently take every published page back. git offers no way to hold it across commands;
* the prefix rule for `meta/memory.jsonl` and `log.md`, whose uncommitted later
  rows must survive a refresh (git would call the file dirty and stop). Pending
  proposal rows are never part of the commit: they follow it in the live file;
* `PlanOperation.verify`, which reads the plan back from its commit alone: the rows in order, as a
  chain from each page's old bytes to its new ones. A caller that has only the intent needs no more;
* `_prove_not_landed`, for an attempt whose commit git has pruned. git can say an object is missing
  but not why, so the answer has to come from the refs and the branch's complete history.

The caller keeps the intent (see `Host`). OKFy stores no copy of it, and it holds
lengths and hashes, never file contents. See docs/evolutionary-memory.md.
"""
import contextlib
import fcntl
import json
import os
import re
import shutil
import subprocess
import stat
import tempfile
import time
import uuid
from dataclasses import dataclass
from typing import Protocol

from okfy import frontmatter, memory, proposals as p
from okfy.actor import utc_now
from okfy.bundle import PROPOSAL_DIR
from okfy.deadlocks import move_dead_locks
from okfy.evolution import (REVIEW_SEQ_TRAILER, Operation, ReceiptConflict, _check_retirement, _rows,
                            active_docs, blob, digest, fragment_problem, git, head, links_to,
                            only_proposals, only_salvaged, pending_rows, refuse, regular_path,
                            salvage_line, salvage_record, write_origin_subject)
from okfy.gitenv import run_git
from okfy.index import index_path
from okfy.validate import checked_direct_policy, ledger_prefix_check

EPOCH = "refs/okfy/epoch"
LOG = "log.md"
CORE = "core/"
UUID_RE = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_SHA256 = re.compile(r"[0-9a-f]{64}")
# Each phase and the only outcome recorded with it.
_PHASES = {"intent": "unknown", "pending": "published", "settled": "published",
           "diverged": "published", "fenced": "not-published"}
# Outstanding: a refresh may still be due. In the other phases every path had left its old version
# or was somebody else's, so an old version seen later was put there on purpose.
_OUTSTANDING = ("intent", "pending")
_FIXED = ("version", "attempt", "operation_id", "request", "ref", "old", "new", "epoch",
          "memory", "log")


class Host(Protocol):
    """What the caller of `publish` supplies. Both are called while OKFy holds the review lock.

    `ready(announcement)`: everything was checked and the commit exists, but nothing names it. Open
    a durable attempt now and return its fresh lowercase UUID; raising stops the publication.
    `record(intent)`: store this JSON object durably under its `attempt`, replacing
    the previous one, BEFORE returning. The first call comes before any ref
    moves; raising there stops the publication. A later call carries the outcome."""

    def ready(self, announcement: dict) -> str: ...

    def record(self, intent: dict) -> None: ...


@dataclass(frozen=True)
class Staged:
    """What `okfy.plan` hands over: the final state of a plan that ran on the commit `old`."""
    id: str
    ref: str
    old: str
    policy: object
    actor: str
    write_origin: dict | None
    steps: list[str]            # operation ids, also of steps that changed nothing
    requests: list[str]         # request digests of the steps that took effect
    bases: dict[str, str]       # every page touched at any step: sha256 at `old`, or absent
    pages: dict[str, bytes | None]      # the same pages at the end
    rows: bytes                 # what the plan adds to `old`'s ledger
    log: bytes
    tree: dict[str, tuple[str, str]]    # path -> (mode, object id) at the end, ledger and log left out
    core_before: dict[str, str]         # path -> sha256 under core/
    core: dict[str, str]


class Held(Exception):
    """The evidence does not settle it. Never turned into a success or a no-effect."""


def _canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()


class PlanOperation(Operation):
    """The one operation a published plan is. Its rows are a chain: the same page may come more than
    once, each time from the bytes the row before left. Consecutive rows with one request are one
    step; a step names its exact bases, so the same request cannot take effect twice in a row."""

    def __init__(self, bundle, policy, plan_id, bases, requests=(), *, probe=True):
        super().__init__(bundle, policy, plan_id, {"bases": bases, "plan": list(requests)}, probe=probe)

    def verify(self, commit):
        """Everything from the commit itself: marker, rows, page bytes and the exact changed paths."""
        b = self.bundle
        parent = git(b, "rev-parse", f"{commit}^").decode().strip()
        marker = git(b, "show", "-s", "--format=%(trailers:key=Okfy-Operation,valueonly)",
                     commit).decode().strip()
        if marker != self.id:
            refuse("operation marker does not identify a unique receipt")
        old, new = (blob(b, rev, memory.MEMORY_FILE) or b"" for rev in (parent, commit))
        if not new.startswith(old):
            refuse("receipt ledger is not append-only")
        requests, bases, versions, seen = [], {}, {}, set()
        for row in _rows(new[len(old):]):
            receipt, cid = row.get("receipt"), row.get("target")
            if not isinstance(receipt, dict) or receipt.get("id") != self.id or not isinstance(cid, str) \
                    or row.get("origin") != "agent-direct" or row["event"] != "accept":
                refuse("the commit has a ledger row that is not this plan's receipt")
            if not requests or receipt.get("request") != requests[-1]:
                requests.append(receipt.get("request"))
                seen = set()
            base = row.get("base_sha256") or p.ABSENT
            if cid in seen or base != (versions[cid] if cid in versions else digest(blob(b, parent, f"{cid}.md"))):
                refuse("receipt does not follow the page's state before it")
            seen.add(cid)
            bases.setdefault(cid, base)
            versions[cid] = receipt.get("sha256")
        if digest(_canonical({"bases": bases, "plan": requests})) != self.request:
            raise ReceiptConflict("E_MEMORY_OPERATION: operation_id already used for a "
                                  "different request — do not reuse IDs")
        self.changed = [cid for cid in bases if bases[cid] != versions[cid]]
        changed = set(os.fsdecode(git(b, "diff", "--no-renames", "--name-only", "-z",
                                      parent, commit)).rstrip("\0").split("\0"))
        if (bases != self.expected or not self.changed
                or changed != {*(f"{cid}.md" for cid in self.changed), LOG, memory.MEMORY_FILE}
                or any(digest(blob(b, commit, f"{cid}.md")) != sha for cid, sha in versions.items())):
            refuse("missing or incomplete committed receipt")
        return {"effect": "committed", "commit": commit, "operation_id": self.id, "steps": len(requests),
                "versions": versions, "bases": bases, "persisted": True, "channel": "direct"}


# --- refs -----------------------------------------------------------------------------------------

def _ref(bundle, ref):
    """The ref's object id, or zeros when it does not exist (a git failure raises).

    A branch name is UTF-8, as in `_branch`; other bytes raise. Only LF ends a line of git's answer:
    `splitlines` would also cut inside a name, at U+0085 or U+2028, and call an existing ref absent."""
    out = git(bundle, "for-each-ref", "--format=%(objectname)%00%(refname)", ref).decode("utf-8")
    for line in out.split("\n"):
        oid, _, name = line.partition("\0")
        if name == ref:
            return oid
    return "0" * len(head(bundle))


def _branch(bundle):
    return git(bundle, "symbolic-ref", "HEAD").decode().strip()


def _epoch_record(intent, outcome):
    # Names the epoch it replaces, so no value ever returns and an old precondition stays false.
    return {"attempt": intent["attempt"], "epoch": intent["epoch"]["old"], "outcome": outcome,
            "commit": intent["new"] if outcome == "published" else None}


def _epoch_oid(bundle, intent, outcome, *, write=False):
    out = run_git(bundle.root, "hash-object", *(["-w"] if write else []), "--stdin",
                  input=_canonical(_epoch_record(intent, outcome)), capture_output=True, check=True)
    return out.stdout.decode("ascii").strip()


def _read_epoch(bundle, oid):
    try:
        record = json.loads(git(bundle, "cat-file", "blob", oid))
        if set(record) == {"attempt", "epoch", "outcome", "commit"}:
            return record
    except (ValueError, TypeError):
        pass
    raise Held(f"{EPOCH} does not hold a readable epoch")


def _mutating_git(bundle, lock, *args, **kw):
    """A git child that can still act after we are killed holds the review lock until it, and any
    hook it started, exits. (fsmonitor is a daemon and would hold it for good.)"""
    return run_git(bundle.root, "-c", "core.fsmonitor=false", *args, capture_output=True,
                   pass_fds=(lock.fileno(),), **kw)


def _transaction(bundle, lock, message, *lines):
    # Explicit start/commit: input cut short by our death aborts instead of applying what was read.
    # The exit status is not the answer; every caller reads the refs again.
    _mutating_git(bundle, lock, "update-ref", "--no-deref", "-m", message, "--stdin",
                  input="\n".join(("start", *lines, "commit", "")).encode())


def _position(bundle, op, intent):
    """What refs and receipt say, unless the host already recorded a different final outcome."""
    position = _observed_position(bundle, op, intent)
    if intent["outcome"] not in ("unknown", position):
        raise Held(f"the intent was recorded as {intent['outcome']}, but the refs now say {position}")
    return position


def _prove_not_landed(bundle, op, intent, main, tip):
    """For an intent whose commit git could not read. That alone proves nothing: raise Held unless
    the object is simply absent and the branch, read completely, never had it. The epoch, which the
    caller looks at next, then says whether the attempt still could land."""
    new, old = intent["new"], intent["old"]
    if main == new:
        raise Held("damaged: branch and epoch say published, but git cannot read the commit"
                   if tip == intent["epoch"]["new"] else
                   "mixed refs: the branch names the intent's commit, which git cannot read, and the "
                   "epoch does not say published")
    # git reports an absent object on stdout only; a corrupt or unreadable one also on stderr.
    probe = run_git(bundle.root, "cat-file", "--batch-check", input=f"{new}\n{old}\n".encode(),
                    capture_output=True)
    said = probe.stdout.decode().splitlines()
    if probe.returncode or probe.stderr or len(said) != 2 or said[0] != f"{new} missing":
        raise Held("damaged: git has the intent's commit, or a part of it, but cannot read it")
    if not said[1].startswith(f"{old} commit "):
        raise Held("missing prerequisite: git cannot read the commit the attempt was based on")
    # Every commit really read: no shortcut, substitute or cut that could hide a gap.
    if any(os.path.lexists(bundle.root / ".git" / rel) for rel in ("shallow", "info/grafts")):
        raise Held("missing prerequisite: the branch's history is cut (shallow or grafted)")
    walk = run_git(bundle.root, "--no-replace-objects", "-c", "core.commitGraph=false", "rev-list",
                   main, capture_output=True)
    history = walk.stdout.decode("ascii").split()
    if walk.returncode or walk.stderr or new in history:
        raise Held("damaged: git cannot read the branch's complete history, which may hold the commit")
    if old not in history:
        raise Held("the branch's history no longer has the commit the attempt was based on")
    log, live = bundle.root / ".git/logs" / intent["ref"], bundle.root / memory.MEMORY_FILE
    traces = ((log, new), (live, op.id))
    if op.id.encode() in (blob(bundle, main, memory.MEMORY_FILE) or b"") or any(
            path.exists() and text.encode() in path.read_bytes() for path, text in traces):
        raise Held("contradictory evidence: the reflog or a ledger names this commit or operation")


def _observed_position(bundle, op, intent):
    """`published`, `not-published` or `unresolved`, from refs and receipt; anything else is Held."""
    if _branch(bundle) != intent["ref"]:
        raise Held("HEAD names another branch than the intent")
    main, tip = _ref(bundle, intent["ref"]), _ref(bundle, EPOCH)
    if op.result:       # set by `_bind` only: the commit could not be read and verified
        _prove_not_landed(bundle, op, intent, main, tip)
    receipts = op.receipts(main)
    landed = intent["new"] in receipts
    if landed and len(receipts) != 1:
        raise Held("ambiguous receipt history")
    if landed:
        op.verify(intent["new"])
        if tip == intent["epoch"]["old"]:
            raise Held("mixed refs: the branch has the commit, the epoch does not")
        if tip == _epoch_oid(bundle, intent, "not-published"):
            raise Held("mixed refs: the branch has a commit whose attempt was fenced")
        return "published"
    if tip == intent["epoch"]["old"]:
        return "unresolved"
    # No receipt proves nothing by itself. Walk the epochs back to see what this attempt's
    # transaction met. A few steps when each attempt is closed before the next one starts.
    fenced = _epoch_oid(bundle, intent, "not-published")
    while tip.strip("0"):
        if tip == intent["epoch"]["new"]:
            raise Held("mixed refs: the epoch says published, the branch's first-parent history "
                       "lacks the commit")
        if tip == fenced:
            return "not-published"
        record = _read_epoch(bundle, tip)
        if record["attempt"] == intent["attempt"]:
            raise Held("contradictory evidence: the epoch names this attempt with another commit")
        tip = record["epoch"]
        if tip == intent["epoch"]["old"]:
            return "not-published"      # another attempt took the epoch this one required
    raise Held("the epoch history does not reach this attempt")


# --- files and index ------------------------------------------------------------------------------

def _paths(op):
    return [*(f"{cid}.md" for cid in op.changed), LOG, memory.MEMORY_FILE]


def _tree_entry(bundle, rev, rel):
    out = git(bundle, "ls-tree", "-z", rev, "--", rel).decode().rstrip("\0")
    if not out:
        return None
    mode, _, oid = out.partition("\t")[0].split(" ")
    return mode, oid


def _index_entry(bundle, rel):
    out = git(bundle, "ls-files", "-s", "-z", "--", rel).decode().rstrip("\0")
    if not out:
        return None
    fields = [entry.partition("\t")[0].split(" ") for entry in out.split("\0")]
    if len(fields) != 1 or fields[0][2] != "0":
        return "unmerged"
    return fields[0][0], fields[0][1]


def _file_plan(bundle, intent, rel, main):
    """(state, bytes to write). `old` is the exact preimage and may go forward; `new` already
    did; `superseded` means later history changed the page; `diverged` belongs to someone else;
    `lost` means a later commit dropped published ledger rows, which no refresh can bring back."""
    target = blob(bundle, main, rel)
    if rel == memory.MEMORY_FILE and not (target or b"").startswith(blob(bundle, intent["new"], rel)):
        return "lost", None
    record = {memory.MEMORY_FILE: "memory", LOG: "log"}.get(rel)
    if record is None and target != blob(bundle, intent["new"], rel):
        return "superseded", None
    try:
        path = regular_path(bundle, bundle.root / rel)
        live = path.read_bytes() if path.exists() else None
    except (ValueError, OSError):
        return "diverged", None
    if live == target:
        return "new", None
    if record is None:
        return ("old", target) if live == blob(bundle, intent["old"], rel) else ("diverged", None)
    live, target, was = live or b"", target or b"", intent[record]
    if live.startswith(target):
        return "new", None
    tail = live[was["length"]:]
    # Part of the published text itself (a cut or edited file) is not somebody's later append.
    if tail and (target.startswith(live) or intent["operation_id"].encode() in tail):
        return "diverged", None
    if len(live) >= was["length"] and digest(live[:was["length"]]) == was["sha256"]:
        return "old", target + tail
    return "diverged", None


def _staged_tail(bundle, rel, rev):
    """What is staged of the ledger or the log after their text at `rev`: whole lines somebody added
    (`git add -A` beside pending proposals), b"" when nothing is. None: something else is staged."""
    entry, committed = _index_entry(bundle, rel), _tree_entry(bundle, rev, rel)
    if entry == committed:
        return b""
    if rel not in (LOG, memory.MEMORY_FILE) or not committed or entry in (None, "unmerged") or entry[0] != committed[0]:
        return None
    staged, text = (git(bundle, "cat-file", "blob", oid) for _, oid in (entry, committed))
    return staged[len(text):] if staged.startswith(text) and (not text or text.endswith(b"\n")) and staged.endswith(b"\n") else None


def _index_state(bundle, intent, rel, main):
    new, entry = _tree_entry(bundle, intent["new"], rel), _index_entry(bundle, rel)
    if entry == _tree_entry(bundle, main, rel) or _staged_tail(bundle, rel, main) is not None:
        return "new"
    if _tree_entry(bundle, main, rel) != new:
        return "superseded"
    return "diverged" if _staged_tail(bundle, rel, intent["old"]) is None else "old"


def stale_index(bundle):
    """(epoch record, paths) when the index still has paths as they were before the last
    publication, so that a commit of it would take published pages back; else None.

    For the verbs that commit the index and know no intent. The epoch names the published commit
    and git has both trees, so nothing more is stored. The last epoch is enough: `publish` makes
    this check too, and so never replaces the epoch of a publication that is still pending."""
    if not (bundle.root / ".git").exists():
        return None
    oid = git(bundle, "for-each-ref", "--format=%(objectname)", EPOCH).decode("ascii").strip()
    if not oid:
        return None
    try:
        last = _read_epoch(bundle, oid)
    except Held:
        return None         # recover could not settle it either; `publish` holds on it
    new = last["commit"]
    # Off the branch (reset, perhaps pruned) there is nothing published here to take back.
    if last["outcome"] != "published" or run_git(
            bundle.root, "merge-base", "--is-ancestor", new, "HEAD", capture_output=True).returncode:
        return None
    main, versions = head(bundle), {"old": f"{new}^", "new": new}
    stale = [rel for rel in _changed_paths(bundle, new)
             if _index_state(bundle, versions, rel, main) == "old"]
    return (last, stale) if stale else None


def _changed_paths(bundle, new):
    changed = git(bundle, "diff", "--no-renames", "--name-only", "-z", f"{new}^", new)
    return [os.fsdecode(rel) for rel in changed.rstrip(b"\0").split(b"\0")]


def _settlement(bundle, op, intent):
    main = head(bundle)
    files = {rel: _file_plan(bundle, intent, rel, main)[0] for rel in _paths(op)}
    index = {rel: _index_state(bundle, intent, rel, main) for rel in _paths(op)}
    seen = {*files.values(), *index.values()}
    due = "old" in seen and intent["phase"] in _OUTSTANDING
    return {"settlement": "pending" if due else "diverged" if seen & {"old", "diverged", "lost"}
            else "settled", "files": files, "index": index}


def _forward(bundle, intent, rel):
    """Refresh one file from its exact preimage; True unless it is still the preimage."""
    state, data = _file_plan(bundle, intent, rel, head(bundle))
    if state != "old":
        return True
    path = bundle.root / rel
    try:
        # An editor that saves between the read above and this replace loses that save.
        if data is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            p._atomic_write(path, data)
    except OSError:
        return False
    return True


def _tree_with(bundle, base, entries):
    """The tree of `base` with these paths replaced: (mode, object id), or None to remove one."""
    with tempfile.TemporaryDirectory(dir=index_path(bundle).parent) as tmp:
        def private(*args, **kw):
            return run_git(bundle.root, "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args,
                           env={"GIT_INDEX_FILE": f"{tmp}/index"},
                           capture_output=True, check=True, **kw).stdout
        lines = []
        for rel, entry in entries.items():
            mode, oid = entry or ("0", "0" * len(base))
            lines.append(f"{mode} {oid}\t{rel}\0")
        private("read-tree", base)
        private("update-index", "-z", "--index-info", input="".join(lines).encode())
        return private("write-tree").decode("ascii").strip()


_INDEX_LOCK_TEXT = b"okfy publication\n"
INDEX_LOCK_WAIT = 5.0       # any `git status` holds the lock for a moment


def _own_index_lock(bundle):
    """Whether `index.lock` is OKFy's: git writes an index there, never this text."""
    try:
        return (bundle.root / ".git/index.lock").read_bytes() == _INDEX_LOCK_TEXT
    except OSError:
        return False


def _take_index_lock(bundle, ref):
    lock = bundle.root / ".git/index.lock"
    if _own_index_lock(bundle):
        lock.unlink()
    move_dead_locks(bundle.root / ".git", _lock_names(ref))
    deadline = time.monotonic() + INDEX_LOCK_WAIT
    try:
        with tempfile.TemporaryDirectory(dir=index_path(bundle).parent) as tmp:
            text = f"{tmp}/index.lock"
            _write_lock(text)
            while True:
                try:
                    # Linked, not made in place: a kill or a power cut may leave no lock without the
                    # text, which would pass for a git's and stay for good in a container.
                    os.link(text, lock)
                    return True
                except FileExistsError:
                    pass
                except OSError:             # a file system without hard links
                    if _write_lock(lock):
                        return True
                if time.monotonic() > deadline:
                    return False
                time.sleep(0.05)
    except OSError:
        return False


def _write_lock(path):
    """Whether it was free; raises when it cannot be written, and then leaves nothing."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    except FileExistsError:
        return False
    try:
        os.write(fd, _INDEX_LOCK_TEXT)
        os.fsync(fd)
        return True
    except OSError:                         # a full disk
        os.unlink(path)
        raise
    finally:
        os.close(fd)


@contextlib.contextmanager
def _index_held(bundle, ref):
    """git's `index.lock`, for the holder of the review lock; yields whether it was free in time.
    While it is held no git writes the index or commits it. One that a killed OKFy left is known by
    its text, and its owner is dead or it would hold the review lock: it goes. So do the locks of a
    git that is proven dead (`okfy.deadlocks`), those of the refs too; a living git's stay."""
    held = _take_index_lock(bundle, ref)
    try:
        yield held
    finally:
        # git tells whoever meets the lock to remove it: what is there then is another git's.
        if held and _own_index_lock(bundle):
            (bundle.root / ".git/index.lock").unlink(missing_ok=True)


def _forward_index(bundle, op, intent):
    """For the holder of `index.lock`: the entries that are due, moved in a copy that then replaces
    the index at once. git's own two-tree merge moves an entry only if it still equals the first
    tree and keeps everything else staged; the two trees differ in just the entries that are due."""
    main = head(bundle)
    due = [rel for rel in _paths(op) if _index_state(bundle, intent, rel, main) == "old"]
    if not due:
        return True
    was, target = {}, {}
    for rel in due:
        was[rel], target[rel] = _index_entry(bundle, rel), _tree_entry(bundle, main, rel)
        tail = _staged_tail(bundle, rel, intent["old"])
        text = git(bundle, "cat-file", "blob", target[rel][1]) if tail else b""
        # Somebody's staged rows follow the published ones, as in the file; the log's went along.
        if tail and tail not in text:
            target[rel] = target[rel][0], run_git(bundle.root, "hash-object", "-w", "--stdin", input=text + tail,
                                                  capture_output=True, check=True).stdout.decode("ascii").strip()
    index = bundle.root / ".git/index"
    with tempfile.TemporaryDirectory(dir=index_path(bundle).parent) as tmp:
        if index.exists():
            shutil.copy2(index, f"{tmp}/index")
        moved = run_git(bundle.root, "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "read-tree", "-i", "-m",
                        _tree_with(bundle, intent["old"], was), _tree_with(bundle, intent["old"], target),
                        env={"GIT_INDEX_FILE": f"{tmp}/index"}, capture_output=True)
        if moved.returncode or not _own_index_lock(bundle):
            return False
        os.replace(f"{tmp}/index", index)
    return True


def _settle(bundle, op, intent, held):
    """Forward only, for the holder of `index.lock` (`held`; without it the index and the ledger
    wait). The ledger goes last: until it does, its committed prefix is missing from the
    live file, and direct writes and review decisions already refuse on that. Filing a proposal
    does not; its row is a later append and is kept."""
    *pages, log, ledger = _paths(op)
    if all([_forward(bundle, intent, rel) for rel in (*pages, log)]) \
            and held and _forward_index(bundle, op, intent):
        _forward(bundle, intent, ledger)


# --- outcomes -------------------------------------------------------------------------------------

def _lock_names(ref):
    return "index.lock", "HEAD.lock", "packed-refs.lock", f"{ref}.lock", f"{EPOCH}.lock"


def _locks_there(bundle, ref):
    """git's own lock files that exist now: a live git's, or one that is not proven to be a dead one's."""
    return [name for name in _lock_names(ref) if os.path.lexists(bundle.root / ".git" / name)
            and not (name == "index.lock" and _own_index_lock(bundle))]


def _git_locks(bundle, intent):
    found = _locks_there(bundle, intent["ref"])
    return {"locks": found} if found else {}


def _lasting_locks(bundle):
    """The locks a publication would stop at now: a dead git's are moved aside, and a live one gets the
    time `publish` would give it."""
    try:
        ref = _branch(bundle)
    except ValueError:      # no branch is checked out: nothing is published to
        return []
    if _locks_there(bundle, ref):
        move_dead_locks(bundle.root / ".git", _lock_names(ref))
    deadline = time.monotonic() + INDEX_LOCK_WAIT
    while (found := _locks_there(bundle, ref)) and time.monotonic() < deadline:
        time.sleep(0.05)
    return found


def _held(op, intent, reason):
    return {**_git_locks(op.bundle, intent),
            "error": "E_MEMORY_UNCERTAIN", "effect": "uncertain", "operation_id": op.id,
            "message": reason, "outcome": "unknown", "intent": intent,
            "way_out": op.result.get("way_out") or
                       "keep the intent; ask for the status again, then recover. Do not write the "
                       "same change under a new operation_id and do not remove git lock files or "
                       "refs to get past this"}


def _unread(op, intent, exc):
    # Evidence that cannot be read is not evidence of anything.
    return _held(op, intent, str(exc) if isinstance(exc, (Held, ValueError))
                 else f"could not read the publication state ({type(exc).__name__})")


def _outcome(bundle, op, intent, position):
    if position == "published":
        settled = _settlement(bundle, op, intent)
        return {**op.verify(intent["new"]), "outcome": "published", **settled,
                **(_git_locks(bundle, intent) if settled["settlement"] == "pending" else {}),
                "intent": {**intent, "phase": settled["settlement"], "outcome": "published"}}
    if position == "not-published":
        return {"error": "E_PUBLICATION_NOT_PUBLISHED", "effect": "refused", "operation_id": op.id,
                "message": "this attempt did not publish and no longer can; live files were not touched",
                "outcome": "not-published", "receipts": op.receipts(head(bundle)), **_git_locks(bundle, intent),
                "intent": {**intent, "phase": "fenced", "outcome": "not-published"},
                "way_out": "if receipts is empty, the plan may be staged again and published with a new attempt"}
    return _held(op, intent, "the refs have not moved, but nothing yet stops the attempt from "
                             "moving them: recover() settles that")


def _resolve(bundle, lock, op, intent, held):
    """Under the review lock, and `index.lock` when `held`: settle a published attempt that is outstanding, fence an unresolved one, or
    hold. An attempt recorded as closed is only looked at."""
    try:
        main = _ref(bundle, intent["ref"])      # before the decision, so the fence can hold it to that
        position = _position(bundle, op, intent)
        if position == "unresolved":
            fence = _epoch_oid(bundle, intent, "not-published", write=True)
            _transaction(bundle, lock, f"okfy fence {intent['attempt']}",
                         f"update {EPOCH} {fence} {intent['epoch']['old']}",
                         f"verify {intent['ref']} {main}")
            position = _position(bundle, op, intent)
            if position == "unresolved":
                return _held(op, intent, "the attempt could not be fenced; another git process or "
                                         "a leftover ref lock is in the way")
        if position == "published" and intent["phase"] in _OUTSTANDING:
            _settle(bundle, op, intent, held)
        return _outcome(bundle, op, intent, position)
    except Exception as exc:
        return _unread(op, intent, exc)


def _record(host, out):
    """A Host that cannot store the outcome does not change it; it can ask again."""
    try:
        host.record(out["intent"])
        return {**out, "recorded": True}
    except Exception:
        return {**out, "recorded": False}


# --- publish --------------------------------------------------------------------------------------

def _refuse_merge(bundle):
    """git refreshes no unmerged index, so the files could not follow the refs, and the owner's
    merge commit would then put the old pages and ledger back."""
    if git(bundle, "ls-files", "-u", "-z") or os.path.lexists(bundle.root / ".git/MERGE_HEAD"):
        refuse("a merge is in progress; the owner must finish or abort it")


def _epoch_problem(op, epoch):
    """Why nothing may be published on top of this epoch, or None."""
    if epoch.strip("0"):
        try:
            last = _read_epoch(op.bundle, epoch)
        except Held as exc:
            return str(exc)
        if last["outcome"] == "published" and last["commit"] not in git(
                op.bundle, "rev-list", "--first-parent", op.parent).decode("ascii").split():
            return "mixed refs: the epoch names a commit the branch's first-parent history lacks"
    return None


def name_unreadable_ledger(op):
    """When `op` was refused before anything was done: give `op.result` the code
    E_PUBLICATION_LEDGER_UNREADABLE if unreadable uncommitted ledger rows are all that is in the way.
    Any sign of an effect, or a check that fails, leaves E_MEMORY_UNCERTAIN. Changes nothing else."""
    if op.unreadable is None:
        return
    b, ledger = op.bundle, memory.MEMORY_FILE
    try:
        rows = memory._parse_lines(op.unreadable.decode("utf-8", "replace"))[0]
        if op.id.encode() in op.unreadable or not only_proposals(rows):
            return
        p._refuse_if_ledger_rewritten(b, ledger)        # also the index, and a pending publication
        for rel in (LOG, *(f"{cid}.md" for cid in op.expected)):
            path = regular_path(b, b.root / rel)
            live, committed = path.read_bytes() if path.exists() else None, blob(b, op.parent, rel)
            if live != committed and not (rel == LOG and live is not None and only_salvaged(
                    committed, live, op.before[b.root / ledger])):
                return
        if _epoch_problem(op, _ref(b, EPOCH)):
            return
    except Exception:
        return
    op.result = {**op.result, "error": "E_PUBLICATION_LEDGER_UNREADABLE",
                 "way_out": "recover any outstanding intent, then read okfy.publication.ledger_state: "
                            "reconcile moves a torn fragment, the owner settles anything else. "
                            "Then stage the plan again"}


def look(bundle, policy, plan_id, bases, requests=()):
    """The plan's operation on the live bundle, for a caller that holds the review lock. When memory
    cannot be written now, its `result` says why, or this raises."""
    _refuse_merge(bundle)
    op = PlanOperation(bundle, policy, plan_id, bases, requests)
    if op.result:
        name_unreadable_ledger(op)
        return op
    p._refuse_if_ledger_rewritten(bundle, memory.MEMORY_FILE)
    p._refuse_unreadable_ledger(bundle, "a memory mutation")
    if not _branch(bundle).startswith("refs/heads/"):
        refuse("HEAD must name a branch")
    problem = _epoch_problem(op, _ref(bundle, EPOCH))
    if problem:
        op.result = op.uncertain(problem)
    return op


def core_pages(bundle):
    """{path: bytes} of the pages under core/ in this worktree."""
    out = {}
    for base, _, names in os.walk(bundle.root / CORE):
        for name in names:
            if name.endswith(".md"):
                path = regular_path(bundle, bundle.root / os.path.relpath(os.path.join(base, name), bundle.root))
                out[path.relative_to(bundle.root).as_posix()] = path.read_bytes()
    return dict(sorted(out.items()))


def _check_live(bundle, staged, first=None):
    """The plan's operation, once the live bundle is what the plan was staged on. A clone has neither
    drafts nor the queue, so what those say about the plan's pages is asked here. `first`: the
    operation of an earlier look; nothing but later proposal rows may have come since."""
    op = look(bundle, staged.policy, staged.id, staged.bases, staged.requests)
    if op.result:
        if first is not None:
            refuse(op.result.get("message", "the operation is already committed"))
        return op
    if op.parent != staged.old or _branch(bundle) != staged.ref:
        refuse("the branch moved")
    if checked_direct_policy(bundle) != staged.policy:
        refuse("the write policy is not the committed one")
    for path, live in op.before.items():
        rel = path.relative_to(bundle.root).as_posix()
        if first is not None and live != first.before[path] and not (
                rel == memory.MEMORY_FILE and (live or b"").startswith(first.before[path] or b"")):
            refuse(f"{rel} changed during the operation")
        # Of the ledger and the log, lines that are pending in the live file too may be staged.
        tail = _staged_tail(bundle, rel, staged.old)
        if tail is None or tail and not (live or b"").startswith((blob(bundle, staged.old, rel) or b"") + tail):
            refuse(f"{rel} has a staged change; the owner must settle it")
    if {rel: digest(data) for rel, data in core_pages(bundle).items()} != staged.core_before:
        refuse(f"a page under {CORE} is not as committed")
    for data in staged.pages.values():
        if data is not None:        # only the live bundle may have a corpus around it
            p._check_proposal_sources(bundle, frontmatter.parse(p._text(data))[0])
    retired = [cid for cid, data in staged.pages.items() if data is None and staged.bases[cid] != p.ABSENT]
    if retired:
        docs = {cid: doc for cid, doc in active_docs(bundle).items() if cid not in staged.pages}
        for source in retired:
            _check_retirement(bundle, docs, source)
            for cid, (_, _, body) in docs.items():
                if links_to(bundle, cid, body, source):
                    refuse(f"{cid} links to {source}, which the plan retires")
    return op


def _tree_entries(bundle, rev):
    """{path: (mode, object id)} of a commit, without the ledger and the log."""
    out = {}
    for line in git(bundle, "ls-tree", "-r", "-z", rev).split(b"\0")[:-1]:
        meta, _, name = line.partition(b"\t")
        mode, _, oid = meta.decode("ascii").split(" ")
        out[os.fsdecode(name)] = mode, oid
    for rel in (LOG, memory.MEMORY_FILE):
        out.pop(rel, None)
    return out


def _commit_plan(op, staged):
    """The plan's one commit on `old`, made from the final bytes alone. No ref names it. The log's
    salvage records go along, as with any direct commit; pending proposal rows do not."""
    b, old = op.bundle, staged.old
    kept = (op.before[b.root / LOG] or b"")[len(blob(b, old, LOG) or b""):]
    gap = b"" if not kept or staged.log.endswith(b"\n") or kept.startswith(b"\n") else b"\n"
    files = {f"{cid}.md": data for cid, data in staged.pages.items() if digest(data) != staged.bases[cid]}
    files[LOG] = staged.log + gap + kept
    files[memory.MEMORY_FILE] = (blob(b, old, memory.MEMORY_FILE) or b"") + staged.rows
    entries = {}
    for rel, data in files.items():
        oid = data if data is None else run_git(
            b.root, "hash-object", "-w", "--stdin", input=data, capture_output=True,
            check=True).stdout.decode("ascii").strip()
        entries[rel] = oid and ((_tree_entry(b, old, rel) or ("100644",))[0], oid)
    done = []       # "write: notes/a", one per step
    for row in _rows(staged.rows):
        receipt = row["receipt"]
        if not done or done[-1][0] != receipt["request"]:
            done.append((receipt["request"], receipt["operation"], []))
        done[-1][2].append(row["target"])
    seq = (staged.write_origin or {}).get("seq")
    message, author = p._attributed(
        f"{write_origin_subject(staged.write_origin)}: "
        + "; ".join(f"{action}: {', '.join(pages)}" for _, action, pages in done)
        + f"\n\nOkfy-Operation: {staged.id}" + (f"\n{REVIEW_SEQ_TRAILER}: {seq[0]}-{seq[1]}" if seq else ""),
        staged.actor, "\n")
    # commit-tree reads user.* itself, but signs only when told to.
    sign = run_git(b.root, "config", "--type=bool", "--get", "commit.gpgsign", capture_output=True)
    new = run_git(b.root, "commit-tree", *(["-S"] if sign.stdout.strip() == b"true" else []),
                  "-p", old, _tree_with(b, old, entries), input=(message + "\n").encode(),
                  env=dict(zip(("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL"), author or ())),
                  capture_output=True, check=True).stdout.decode("ascii").strip()
    if git(b, "rev-parse", f"{new}^@").decode("ascii").split() != [old]:
        refuse("the commit does not follow the verified base")
    if _tree_entries(b, new) != staged.tree:
        refuse("the commit is not the plan's final state")
    return new


def publish(bundle, staged, host, lock):
    """Publish a staged plan, for the caller that holds `review_lock` (`lock` is what it yields).

    Until `host.ready` was asked there is no attempt, and until `host.record` returned nothing can
    move a ref: whatever is wrong up to there, nothing of the plan was or will be published."""
    op = _check_live(bundle, staged)
    if op.result:
        return op.result

    def stopped(code, what, exc, way_out, **more):
        return {"error": code, "effect": "refused", "operation_id": op.id, "message":
                f"{what} ({type(exc).__name__}); no ref was touched", **more, "way_out": way_out}
    epoch = _ref(bundle, EPOCH)
    try:
        new = _commit_plan(op, staged)
    except (OSError, subprocess.CalledProcessError) as exc:
        return stopped("E_PUBLICATION_PREPARE", "the plan's commit could not be made", exc,
                       "inspect the bundle repository, then stage the plan again")
    evidence = op.verify(new)
    try:
        attempt = host.ready({"version": 1, "plan_id": op.id, "ref": staged.ref, "old": staged.old, "new": new,
                              "request": op.request, "steps": list(staged.steps), "core": dict(staged.core)})
        if not isinstance(attempt, str) or not UUID_RE.fullmatch(attempt) or attempt == op.id or (
                epoch.strip("0") and _read_epoch(bundle, epoch)["attempt"] == attempt):
            raise ValueError("not a fresh attempt")
    except Exception as exc:
        return stopped("E_PUBLICATION_READY", "the host opened no attempt", exc,
                       "stage the plan again when the host can store an attempt")
    _check_live(bundle, staged, op)         # ready() may have taken any amount of time
    intent = {"version": 2, "attempt": attempt, "operation_id": op.id, "request": op.request,
              "ref": staged.ref, "old": staged.old, "new": new, "epoch": {"old": epoch},
              # What the refresh replaces. Rows after the committed ledger are not the plan's.
              "memory": _extent(blob(bundle, staged.old, memory.MEMORY_FILE) or b""),
              "log": _extent(op.before[bundle.root / LOG] or b"")}
    intent["epoch"]["new"] = _epoch_oid(bundle, intent, "published", write=True)
    intent.update(plan=_plan(intent, evidence), phase="intent", outcome="unknown")
    try:
        host.record(json.loads(_canonical(intent)))
    except Exception as exc:
        return stopped("E_PUBLICATION_INTENT", "the host did not store the intent", exc,
                       "recover the attempt if it may be stored; then stage the plan again", intent=intent)
    with _index_held(bundle, staged.ref) as held:
        try:
            if not held:
                refuse(".git/index.lock could not be taken: another git works on the index")
            _check_live(bundle, staged, op)     # and so may record()
            # The epoch first: git renames the refs one by one, and a crash in between must be
            # visible from the repository alone (an epoch naming a commit the branch lacks).
            _transaction(bundle, lock, f"okfy publish {attempt}",
                         f"update {EPOCH} {intent['epoch']['new']} {epoch}",
                         f"update {staged.ref} {new} {staged.old}")
        except (ValueError, OSError) as exc:
            blocked = str(exc)
        else:
            blocked = None
        out = _resolve(bundle, lock, op, intent, held)
    out = _record(host, out)
    if blocked and "error" in out:
        out["message"] += f": {blocked}"
    return out


# --- after the fact -------------------------------------------------------------------------------

def _plan(intent, evidence):
    return digest(_canonical({**{k: intent[k] for k in _FIXED},
                              "bases": evidence["bases"], "versions": evidence["versions"]}))


def _receipt_bases(bundle, intent):
    """The pages and first bases the intent's commit claims for its plan. Only a claim: `verify`
    compares it with the blobs and changed paths, and `plan` with what the host stored."""
    new, bases = intent["new"], {}
    old = blob(bundle, f"{new}^", memory.MEMORY_FILE) or b""
    for row in _rows((blob(bundle, new, memory.MEMORY_FILE) or b"")[len(old):]):
        if not isinstance(row.get("target"), str):
            refuse("malformed receipt")
        bases.setdefault(row["target"], row.get("base_sha256") or p.ABSENT)
    return bases


def _bind(bundle, intent):
    """The plan this intent describes, after checking it against its commit. When git cannot read
    that commit, `result` holds what to say unless
    `_prove_not_landed` finds more; nothing may then be taken from the commit or its operands."""
    try:
        oids = [intent["old"], intent["new"], *intent["epoch"].values()]
        ok = (type(intent["version"]) is int and intent["version"] == 2
              and set(intent) == {*_FIXED, "plan", "phase", "outcome"}
              and set(intent["epoch"]) == {"old", "new"} and all(_OID.fullmatch(o) for o in oids)
              and UUID_RE.fullmatch(intent["attempt"]) and UUID_RE.fullmatch(intent["operation_id"])
              and _SHA256.fullmatch(intent["request"])
              and _PHASES.get(intent["phase"]) == intent["outcome"] and intent["ref"].startswith("refs/heads/"))
    except (KeyError, TypeError, AttributeError):
        ok = False
    if not ok:
        if (isinstance(intent, dict) and type(intent.get("version")) is int and intent["version"] == 1
                and intent.get("phase") in _OUTSTANDING):
            refuse("this open intent has version 1, from the unreleased per-operation experiment. This OKFy "
                   "neither settles nor migrates it, and changed nothing. Keep the intent and recover it with "
                   "the local OKFy commit b47ec0f2, which reads version 1 and is the tested one for a "
                   "publication left open on a branch whose name is not ASCII. The OKFy that wrote it may "
                   "fail there again")
        refuse("not a publication intent this version wrote")
    op = PlanOperation(bundle, checked_direct_policy(bundle), intent["operation_id"], {}, probe=False)
    op.request = intent["request"]      # `verify` holds the rows to it
    if _epoch_oid(bundle, intent, "published") != intent["epoch"]["new"]:
        refuse("the intent does not match its commit")
    try:
        op.expected = _receipt_bases(bundle, intent)
        evidence = op.verify(intent["new"])
    except ValueError as exc:
        if not isinstance(exc.__cause__, (OSError, subprocess.CalledProcessError)):
            raise           # read, and it says something else
        # No ref names an unpublished commit, so git may prune it.
        op.result = {"way_out": "keep the intent. The same steps may be staged again under the SAME "
                                "plan_id and published with a new attempt: at most one of them "
                                "publishes. Do not rebuild a plan from the intent"}
        return op
    if _plan(intent, evidence) != intent["plan"]:
        refuse("the intent does not match its commit")
    return op


@contextlib.contextmanager
def _reading(bundle):
    """The review lock, shared, for a caller that changes nothing: a missing lock file is not
    created (yields None). Raises BlockingIOError while a writer, or a git child of one, has it."""
    try:
        fd = os.open(index_path(bundle).parent / "review.lock", os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        yield None
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def status(bundle, intent):
    """What became of an attempt, without changing anything: no lock file, index refresh or ref.

    `effect` is `committed` (with `settlement`, `files` and `index`), `refused` (proven not
    published) or `uncertain`, then with `locks` when git's own lock files are there. `intent` is what
    the Host stored and is trusted as that. The pages are read from the intent's commit and must
    match the intent's request digest and `plan` exactly."""
    op = _bind(bundle, intent)
    try:
        with _reading(bundle):
            return _outcome(bundle, op, intent, _position(bundle, op, intent))
    except BlockingIOError:
        return _held(op, intent, "a writer, or a git child that outlived one, still holds the review lock")
    except Exception as exc:
        return _unread(op, intent, exc)


def _extent(data):
    return {"length": len(data), "sha256": digest(data)}


def _last_row(data):
    """What a last row without its LF is. No kind says that the bytes may be discarded."""
    if pending_rows(data)[0]:
        return "proposal"       # whole: only the LF is missing
    try:
        json.loads(data.decode("utf-8"))
    except ValueError:
        return "fragment"
    return "other"              # whole JSON, but not a row that filing a proposal appends


def _read_ledger(bundle):
    """One look at HEAD and `meta/memory.jsonl`: (state, reason, the measured parts)."""
    main = Operation(bundle, None, None, {"bases": {}}, probe=False).parent     # checks the repository
    path = regular_path(bundle, bundle.root / memory.MEMORY_FILE)
    live = path.read_bytes() if path.exists() else b""
    committed = blob(bundle, main, memory.MEMORY_FILE) or b""
    seen = {"head": main, "file": _extent(live), "committed": _extent(committed)}
    rest = live[len(committed):]
    whole = live.startswith(committed)
    if ledger_prefix_check(bundle, memory.MEMORY_FILE).outcome == "rewritten":
        return "changed", ("the index" if whole else "the file") + " lacks the committed rows", seen
    if not whole:       # equal to that check only after it folds line endings: no byte offset holds
        return "unknown", "the file has other line endings than the committed rows", {}
    if rest and committed and not committed.endswith(b"\n") and not rest.startswith((b"\n", b"\r\n")):
        return "changed", "the last committed row was extended", seen
    cut = rest.rfind(b"\n") + 1
    rows, reason = pending_rows(rest[:cut])
    if reason:
        return "invalid", reason, seen
    seen["pending"] = {**_extent(rest[:cut]), "rows": len(rows)}
    if rest[cut:]:
        seen["torn"] = {**_extent(rest[cut:]), "kind": _last_row(rest[cut:])}
        return "torn", "the last row has no line end", seen
    return "valid", None, seen


def ledger_state(bundle):
    """What `meta/memory.jsonl` holds beyond HEAD's version of it, as lengths and SHA256 only, for
    a host that must decide whether its pending proposals are intact. Changes nothing and proposes
    no repair. Always answers with every key; docs/evolutionary-memory.md has the table.

    `valid`: the committed bytes, then only complete proposal rows, perhaps none. `torn`: the same
    and then a last row without its LF; `torn.kind` says whether that is a whole proposal row, a
    fragment or something else, and never that it may be discarded. `invalid`: a
    complete uncommitted row is unreadable or not a proposal's. `changed`: the committed rows are
    not there as committed. `unknown`: not read, or not twice the same; nothing is measured then."""
    try:
        with _reading(bundle) as lock:
            first = _read_ledger(bundle)
            # The lock binds OKFy's own writers only. Without a lock file it bound nobody.
            if _read_ledger(bundle) != first or (
                    lock is None and os.path.lexists(index_path(bundle).parent / "review.lock")):
                first = "unknown", "HEAD or the file changed while it was read", {}
    except BlockingIOError:
        first = "unknown", "a writer, or a git child that outlived one, still holds the review lock", {}
    except Exception as exc:        # its text may quote the bundle
        first = "unknown", f"could not read the ledger ({type(exc).__name__})", {}
    return _ledger_answer(*first)


def _ledger_answer(state, reason, seen):
    return {"version": 1, "state": state, "reason": reason, "path": memory.MEMORY_FILE,
            **dict.fromkeys(("head", "file", "committed", "pending", "torn")), **seen}


# --- salvage --------------------------------------------------------------------------------------

def _sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _same_ledger(answer, expected):
    """Exactly, types included (`True` is not 1). `reason` is prose and no evidence."""
    return _canonical({**answer, "reason": None}) == _canonical({**expected, "reason": None})


def _expected_parts(expected):
    """(kept length, torn) of a complete `ledger_state` answer that reports a fragment."""
    try:
        file, committed, pending, torn = (expected[k] for k in ("file", "committed", "pending", "torn"))
        parts = (file, committed, pending, torn)
        ok = (set(expected) == set(_ledger_answer(None, None, {})) and expected["state"] == "torn"
              and torn["kind"] == "fragment" and all(type(part["length"]) is int and part["length"] >= 0
                                                     and _SHA256.fullmatch(part["sha256"]) for part in parts)
              and file["length"] == sum(part["length"] for part in parts[1:]) and torn["length"] > 0)
    except (KeyError, TypeError, AttributeError):
        ok = False
    if not ok:
        raise Held("expected is not a complete ledger answer that reports a torn fragment")
    return committed["length"] + pending["length"], torn


def _check_index(bundle):
    try:
        _refuse_merge(bundle)
    except ValueError:
        raise Held("a merge is in progress, or git cannot read the index") from None
    ledger = memory.MEMORY_FILE
    if _staged_tail(bundle, ledger, head(bundle)) is None:
        raise Held("the ledger has a staged change")
    if stale_index(bundle):
        raise Held("the index is older than the last publication; recover that first")


def _salvage(bundle, expected, begun):
    kept, torn = _expected_parts(expected)
    _check_index(bundle)
    answer = _ledger_answer(*_read_ledger(bundle))
    path, log = (regular_path(bundle, bundle.root / rel) for rel in (memory.MEMORY_FILE, LOG))
    live = path.read_bytes() if path.exists() else b""
    saved = log.read_bytes() if log.exists() else None
    prefix = (kept, digest(live[:kept]))

    def fragments(data):
        """What the log's verified records say was cut at this very place."""
        found = map(salvage_record, (data or b"").split(b"\n"))
        return [r[1] for r in found if r and r[0] == prefix]

    if _same_ledger(answer, expected) and _extent(live) == expected["file"]:
        replayed, fragment = False, live[kept:]
        problem = fragment_problem(fragment)
        if problem:
            raise Held(problem)
    else:
        # Cut by an earlier call whose answer was lost? The record must give back expected's bytes.
        replayed = True
        fragment = next((f for f in fragments(saved) if _extent(live + f) == expected["file"]
                         and {**_extent(f), "kind": "fragment"} == torn), None)
        if fragment is None or not _same_ledger(
                answer, {**expected, "state": "valid", "torn": None, "file": _extent(live)}):
            raise Held("HEAD or the ledger is not what expected says")
    if saved is None and blob(bundle, expected["head"], LOG) is not None:
        raise Held("log.md is missing")

    begun.append(True)
    if fragment not in fragments(saved):
        # At the end: a refresh after a publication keeps what follows the published text.
        gap = b"\n" if saved and not saved.endswith(b"\n") else b""
        added = gap + salvage_line(utc_now(), prefix, fragment) + b"\n"
        # An editor that saves between the read above and this replace loses that save.
        p._atomic_write(log, (saved or b"") + added)
    # Also for a record found there: the call that wrote it may have died before this.
    _sync(log)
    _sync(bundle.root)
    if fragment not in fragments(log.read_bytes()):
        raise Held("log.md changed while the fragment was saved")
    if not replayed:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
        with os.fdopen(fd, "r+b") as fh:
            _check_index(bundle)
            again = _ledger_answer(*_read_ledger(bundle))
            here = os.fstat(fd)
            # Compared through the descriptor that is cut, and last.
            if not (stat.S_ISREG(here.st_mode) and os.path.samestat(here, path.lstat())
                    and _same_ledger(again, expected) and fh.read() == live):
                raise Held("HEAD, the index or the ledger changed before the cut")
            fh.truncate(kept)
    _sync(path)
    after = _ledger_answer(*_read_ledger(bundle))
    if not _same_ledger(after, {**expected, "state": "valid", "torn": None,
                                "file": {"length": kept, "sha256": prefix[1]}}):
        raise Held("HEAD or the ledger changed after the cut")
    return {"version": 1, "effect": "salvaged", "replayed": replayed, "reason": None,
            "fragment": _extent(fragment), "ledger": after}


def salvage(bundle, expected):
    """Move a torn last fragment of `meta/memory.jsonl` into `log.md`, so that memory can be written
    again. `expected` is the complete `ledger_state` answer that reported it (`torn`, kind
    `fragment`); HEAD, the index and every ledger byte must still be exactly that.

    First one dated line at the end of `log.md` holds the fragment, reversibly escaped, and is
    synced with its directory; only then is the ledger cut back to its last line end. No commit,
    ref or index entry changes: the next memory commit takes the line along (`only_salvaged`).
    Never raises. `refused`: this call changed neither file. `uncertain`: it failed after it began;
    the fragment is still in the ledger, in the log or in both, and the same call may be repeated.
    No answer quotes the bundle."""
    return _attempt(bundle, _salvage, expected, "E_LEDGER_SALVAGE", ("fragment", "ledger"))


def _attempt(bundle, work, expected, code, empty):
    """`work(bundle, expected, begun)` under the exclusive lock, or an answer that quotes nothing:
    `refused` with `code` until `work` marks in `begun` that it starts to write, then `uncertain`."""
    begun = []
    try:
        with p.review_lock(bundle, direct=True, wait=False):
            return work(bundle, expected, begun)
    except Held as exc:
        reason = str(exc)
    except Exception as exc:        # its text may quote the bundle
        reason = ("a writer, or a git child that outlived one, still holds the review lock"
                  if isinstance(exc, BlockingIOError) and not begun
                  else f"could not finish ({type(exc).__name__})")
    code, effect, way_out = (
        ("E_MEMORY_UNCERTAIN", "uncertain", "repeat with the same expected; if that is refused, read "
                                            "the ledger state again")
        if begun else (code, "refused", "read the ledger state again; what is still torn "
                                        "and refused is the owner's to settle"
                       if code == "E_LEDGER_SALVAGE" else
                       "recover an outstanding publication first, then read the ledger state again; "
                       "what is refused after that is the owner's to settle"))
    return {"version": 1, "error": code, "effect": effect, "replayed": False, "reason": reason,
            **dict.fromkeys(empty), "way_out": way_out}


# --- reconcile ------------------------------------------------------------------------------------

def _check_settled(bundle):
    """Raise Held while a file is still as it was before the last publication: the short ledger is
    then that publication's own mark that `recover` is due, and it goes last. An earlier publication
    needs no look: the next one cannot start before the ledger is whole."""
    tip = _ref(bundle, EPOCH)
    if not tip.strip("0"):
        return
    last = _read_epoch(bundle, tip)
    if last["outcome"] != "published":
        return
    main, new = head(bundle), last["commit"]
    if new not in git(bundle, "rev-list", "--first-parent", main).decode("ascii").split():
        raise Held("mixed refs: the epoch names a commit the branch's first-parent history lacks")
    for rel in _changed_paths(bundle, new):
        if rel == memory.MEMORY_FILE:
            continue
        path = regular_path(bundle, bundle.root / rel)
        live = path.read_bytes() if path.exists() else None
        was, target = blob(bundle, f"{new}^", rel), blob(bundle, main, rel)
        if rel == LOG:              # may have later lines, before and after the refresh
            due = not (live or b"").startswith(target or b"") and (live or b"").startswith(was or b"")
        else:
            due = live == was and target == blob(bundle, new, rel)
        if due:
            raise Held("a file is older than the last publication; recover that first")


def _complete(bundle, expected, begun):
    """Give a ledger that is only a first part of HEAD's version the rest of it."""
    _check_index(bundle)
    _check_settled(bundle)
    main = _read_ledger(bundle)[2].get("head")
    if main is None:
        raise Held("the ledger could not be compared with HEAD")
    path, data = bundle.root / memory.MEMORY_FILE, blob(bundle, main, memory.MEMORY_FILE) or b""
    if not path.exists():
        raise Held("the ledger is missing, not short")
    live = path.read_bytes()
    try:
        size = expected["file"]["length"]
        ok = type(size) is int and 0 <= size < len(data)
    except (KeyError, TypeError):
        ok = False
    # `live` may already be longer than `expected` says: an earlier call was cut off, or its answer was.
    if not ok or not data.startswith(live) or len(live) < size or not _same_ledger(
            _ledger_answer("changed", None, {"head": main, "file": _extent(live[:size]),
                                             "committed": _extent(data)}), expected):
        raise Held("HEAD or the ledger is not what expected says, or the ledger is not just a shorter "
                   "first part of HEAD's version")
    replayed = live == data
    if not replayed:
        # Appended through the descriptor that was compared: nobody else's bytes can be replaced.
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW)
        with os.fdopen(fd, "r+b", buffering=0) as fh:
            _check_index(bundle)
            _check_settled(bundle)
            here = os.fstat(fd)
            if not (stat.S_ISREG(here.st_mode) and os.path.samestat(here, path.lstat())
                    and head(bundle) == main and fh.read() == live):
                raise Held("HEAD, the index or the ledger changed before the completion")
            begun.append(True)
            rest = memoryview(data)[len(live):]
            while rest:
                rest = rest[os.write(fd, rest):]
    begun.append(True)
    _sync(path)
    after = _ledger_answer(*_read_ledger(bundle))
    if not _same_ledger(after, {**expected, "state": "valid", "file": expected["committed"],
                                "pending": {**_extent(b""), "rows": 0}}):
        raise Held("HEAD or the ledger changed during the completion")
    return replayed, _extent(data[size:]), after


def _missing_proposals(bundle):
    """HEAD's proposal files that the worktree lacks, each with what the ledger's last row about it
    says. A review decision removes the file before it writes its row."""
    names = git(bundle, "ls-tree", "-z", "--name-only", "HEAD", "--", f"{PROPOSAL_DIR}/").split(b"\0")
    missing = [name for name in names if name.endswith(b".md")
               and not os.path.lexists(os.path.join(os.fsencode(bundle.root), name))]
    if not missing:
        return []
    try:
        rows = _rows((bundle.root / memory.MEMORY_FILE).read_bytes())
        last = {row["proposal"]: row["event"] for row in rows if isinstance(row["proposal"], str)}
    except FileNotFoundError:
        last = {}
    except ValueError:
        last = None
    out = []
    for name in missing:
        path = name.decode("utf-8", "backslashreplace")
        out.append({"path": path, "decision": "unknown" if last is None else "not-recorded"
                    if last.get(path.removesuffix(".md"), "propose") == "propose" else "recorded"})
    return out


def _reconcile(bundle, expected, begun):
    state = expected.get("state") if isinstance(expected, dict) else None
    effect, replayed, completed, fragment = "unchanged", False, None, None
    if state == "torn":
        out = _salvage(bundle, expected, begun)
        effect, replayed, fragment, after = (out[k] for k in ("effect", "replayed", "fragment", "ledger"))
    elif state == "changed":
        replayed, completed, after = _complete(bundle, expected, begun)
        effect = "completed"
    elif state == "valid":
        after = _ledger_answer(*_read_ledger(bundle))
        if not _same_ledger(after, expected):
            raise Held("HEAD or the ledger is not what expected says")
    else:
        raise Held("expected is not a ledger answer that can be reconciled")
    return {"version": 1, "effect": effect, "replayed": replayed, "reason": None,
            "completed": completed, "fragment": fragment, "ledger": after,
            "interrupted": {"command": "not-recorded" if fragment else None,
                            "missing_proposals": _missing_proposals(bundle)},
            "locks": _lasting_locks(bundle)}


def reconcile(bundle, expected):
    """Make the end of `meta/memory.jsonl` usable again after an interruption, and say what was not
    recorded. `expected` is the complete `ledger_state` answer; call `recover` with an outstanding
    intent before asking for it.

    `changed`, because the file is only a shorter first part of HEAD's version: the missing bytes
    are appended from that same HEAD (`completed`). Nothing goes to `log.md`; nothing was lost.
    `torn` with a fragment: exactly `salvage` (`salvaged`). `valid`: nothing is written
    (`unchanged`). Anything else is `refused`, as is a file that is missing or altered, a staged
    ledger, a merge, and a last publication whose files or index are still the old ones.

    `interrupted.command` is `not-recorded` when a fragment was cut: some command died while it
    wrote its row, and no part of it counts as done. `interrupted.missing_proposals` names proposal
    files that HEAD has and the worktree lacks, with `decision` `not-recorded`, `recorded` (the
    ledger has the row that retired it) or `unknown`. They are not restored, and a decision about one
    cannot simply be repeated: its file is gone. A proposal HEAD never had is not named.
    `locks` names git's own lock files that stop a publication now, after a dead git's were moved aside
    and a live one was given five seconds: publish nothing while there is one.
    Never raises, may be repeated with the same `expected`, and quotes no content."""
    return _attempt(bundle, _reconcile, expected, "E_LEDGER_RECONCILE",
                    ("completed", "fragment", "ledger", "interrupted", "locks"))


def operation_status(bundle, operation_id, request):
    """For a caller that has no intent: the committed receipt, or `uncertain`. Never "no effect":
    a missing receipt alone does not say that."""
    op = Operation(bundle, checked_direct_policy(bundle), operation_id, request)
    return op.result or op.uncertain("no committed receipt; that alone does not prove no effect")


def recover(bundle, intent, host=None):
    """Finish what `status` found: settle a published attempt forward, or fence one that never
    moved the refs so that it cannot any more. Safe to repeat; never applies a step.

    Only for an outstanding attempt (recorded phase `intent` or `pending`). Any other is answered
    like `status`: an old version it finds is a later act of the owner, and stays. So pass the
    latest intent the Host stored."""
    op = _bind(bundle, intent)
    try:
        with p.review_lock(bundle, direct=True, wait=False) as lock:
            due = _index_held(bundle, intent["ref"]) if intent["phase"] in _OUTSTANDING else contextlib.nullcontext(False)
            with due as held:
                out = _resolve(bundle, lock, op, intent, held)
    except BlockingIOError:
        out = _held(op, intent, "a writer, or a git child that outlived one, still holds the review lock")
    return _record(host, out) if host is not None else out


# --- rebase ---------------------------------------------------------------------------------------

def rebase(bundle, epoch, main):
    """After somebody rewrote the branch below the last publication, or put an older one in its place:
    let it be published to again. Until then the epoch names a commit the branch lacks, and that looks
    the same as a publication cut off between its two refs. Only the host can tell them apart, so it
    calls this when no attempt is outstanding, and names what it saw: the epoch's object ID and HEAD.

    One new epoch over that one, `not-published`, with an attempt nobody has. No commit, branch, file or
    index entry changes. Never raises; `refused`: nothing was changed. After a lost or `uncertain`
    answer look at the epoch again. No answer quotes the bundle."""
    def answer(effect, **more):
        return {"version": 1, "effect": effect, "reason": None, **more}

    begun = False
    try:
        with p.review_lock(bundle, direct=True, wait=False) as lock:
            ref, last = _branch(bundle), _read_epoch(bundle, _ref(bundle, EPOCH))
            if _ref(bundle, EPOCH) != epoch or not ref.startswith("refs/heads/") or _ref(bundle, ref) != main:
                raise Held("the epoch or the branch is not what the host saw")
            if last["outcome"] != "published" or last["commit"] in git(
                    bundle, "rev-list", "--first-parent", main).decode("ascii").split():
                raise Held("the epoch names no commit that the branch lacks")
            record = {"attempt": str(uuid.uuid4()), "epoch": epoch, "outcome": "not-published", "commit": None}
            new = run_git(bundle.root, "hash-object", "-w", "--stdin", input=_canonical(record),
                          capture_output=True, check=True).stdout.decode("ascii").strip()
            begun = True
            # No attempt is open whose recover() would do it, and the epoch refuses every new plan.
            move_dead_locks(bundle.root / ".git", _lock_names(ref))
            _transaction(bundle, lock, "okfy rebase", f"update {EPOCH} {new} {epoch}", f"verify {ref} {main}")
            if _ref(bundle, EPOCH) == new:
                return answer("rebased")
            raise Held("another git process or a leftover ref lock is in the way")
    except Held as exc:
        reason = str(exc)
    except Exception as exc:        # its text may quote the bundle
        reason = f"could not finish ({type(exc).__name__})"
    return answer("uncertain" if begun else "refused", error="E_PUBLICATION_REBASE", reason=reason,
                  way_out="read the epoch and the branch again")
