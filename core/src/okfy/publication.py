"""Publish one memory operation by Git refs, and say afterwards what became of it.

`evolution.Operation` mutates and commits in the live worktree, so a crash can
leave files changed without a commit. Here the same `Operation.apply` runs, once,
in a private clone. The live bundle first changes when `main` and an epoch ref
move together; its files and index then only go forward to that commit.

What is reused: planning, `Operation` (preflight, apply, verify), `review_lock`,
`_atomic_write`; from git: clone, fetch, ref transactions, two-tree read-tree.
What is new, and why git or OKFy does not already do it:

* the epoch, one ref (`refs/okfy/epoch`) to one small blob. A ref transaction is
  conditional but cannot be cancelled: a `git update-ref` that outlives its
  parent could still land. Moving the epoch makes its precondition false for
  good, which is the only way "not published" becomes a fact. It holds the last
  attempt only, is replaced each time and is not a journal;
* the prefix rule for `meta/memory.jsonl` and `log.md`, whose uncommitted later
  appends must survive a refresh (git would call the file dirty and stop).

The caller keeps the intent (see `Host`). OKFy stores no copy of it, and it holds
lengths and hashes, never file contents. See docs/evolutionary-memory.md.
"""
import fcntl
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Protocol

from okfy import memory, proposals as p
from okfy.bundle import Bundle
from okfy.evolution import Operation, _rows, blob, digest, git, head, refuse, regular_path
from okfy.gitenv import run_git
from okfy.index import index_path
from okfy.validate import checked_direct_policy

EPOCH = "refs/okfy/epoch"
LOG = "log.md"
UUID_RE = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_FIXED = ("version", "attempt", "operation_id", "request", "ref", "old", "new", "epoch",
          "memory", "log")


class Host(Protocol):
    """What the caller of a published write supplies. One object per attempt.

    `attempt`: a fresh lowercase UUID, which the Host already stored.
    `scratch`: a private directory on local disk for the clone. Nothing in it is
    needed for recovery.
    `record(intent)`: store this JSON object durably under `attempt`, replacing
    the previous one, BEFORE returning. The first call comes before any ref
    moves; raising there stops the publication. A later call carries the outcome."""
    attempt: str
    scratch: Path

    def record(self, intent: dict) -> None: ...


class Held(Exception):
    """The evidence does not settle it. Never turned into a success or a no-effect."""


def _canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()


# --- refs -----------------------------------------------------------------------------------------

def _ref(bundle, ref):
    """The ref's object id, or zeros when it does not exist (a git failure raises)."""
    out = git(bundle, "for-each-ref", "--format=%(objectname)%00%(refname)", ref).decode("ascii")
    for line in out.splitlines():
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
    """`published`, `not-published` or `unresolved`, from refs and receipt; anything else is Held."""
    if _branch(bundle) != intent["ref"]:
        raise Held("HEAD names another branch than the intent")
    main, tip = _ref(bundle, intent["ref"]), _ref(bundle, EPOCH)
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
        tip = _read_epoch(bundle, tip)["epoch"]
        if tip == intent["epoch"]["old"]:
            return "not-published"      # another attempt took the epoch this one required
    raise Held("the epoch history does not reach this attempt")


# --- files and index ------------------------------------------------------------------------------

def _paths(op):
    return [*(f"{cid}.md" for cid in op.expected), LOG, memory.MEMORY_FILE]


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


def _index_state(bundle, intent, rel, main):
    new, entry = _tree_entry(bundle, intent["new"], rel), _index_entry(bundle, rel)
    if entry == _tree_entry(bundle, main, rel):
        return "new"
    if _tree_entry(bundle, main, rel) != new:
        return "superseded"
    return "old" if entry == _tree_entry(bundle, intent["old"], rel) else "diverged"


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
    changed = git(bundle, "diff", "--no-renames", "--name-only", "-z", f"{new}^", new)
    stale = [rel for rel in map(os.fsdecode, changed.rstrip(b"\0").split(b"\0"))
             if _index_state(bundle, versions, rel, main) == "old"]
    return (last, stale) if stale else None


def _settlement(bundle, op, intent):
    main = head(bundle)
    files = {rel: _file_plan(bundle, intent, rel, main)[0] for rel in _paths(op)}
    index = {rel: _index_state(bundle, intent, rel, main) for rel in _paths(op)}
    seen = {*files.values(), *index.values()}
    return {"settlement": "pending" if "old" in seen else "diverged" if seen & {"diverged", "lost"}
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


def _forward_index(bundle, lock, op, intent):
    """git's own two-tree merge moves an entry only if it still equals the first tree, under
    index.lock, and keeps everything else staged. Both trees are `old`, the second with just the
    entries that are due, so nobody else's staged path can be in the difference."""
    main = head(bundle)
    due = [rel for rel in _paths(op) if _index_state(bundle, intent, rel, main) == "old"]
    if not due:
        return True
    with tempfile.TemporaryDirectory(dir=index_path(bundle).parent) as tmp:
        def private(*args, **kw):
            return run_git(bundle.root, "-c", "core.hooksPath=/dev/null", *args,
                           env={"GIT_INDEX_FILE": f"{tmp}/index"},
                           capture_output=True, check=True, **kw).stdout
        lines = []
        for rel in due:
            mode, oid = _tree_entry(bundle, main, rel) or ("0", "0" * len(main))
            lines.append(f"{mode} {oid}\t{rel}\0")
        private("read-tree", intent["old"])
        private("update-index", "-z", "--index-info", input="".join(lines).encode())
        tree = private("write-tree").decode("ascii").strip()
    return _mutating_git(bundle, lock, "read-tree", "-i", "-m", intent["old"], tree).returncode == 0


def _settle(bundle, lock, op, intent):
    """Forward only. The ledger goes last: until it does, its committed prefix is missing from the
    live file, and direct writes and review decisions already refuse on that. Filing a proposal
    does not; its row is a later append and is kept."""
    *pages, log, ledger = _paths(op)
    if all([_forward(bundle, intent, rel) for rel in (*pages, log)]) \
            and _forward_index(bundle, lock, op, intent):
        _forward(bundle, intent, ledger)


# --- outcomes -------------------------------------------------------------------------------------

def _held(op, intent, reason):
    return {"error": "E_MEMORY_UNCERTAIN", "effect": "uncertain", "operation_id": op.id,
            "message": reason, "outcome": "unknown", "intent": intent,
            "way_out": "keep the intent; ask for the status again, then recover. Do not write the "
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
                "intent": {**intent, "phase": settled["settlement"], "outcome": "published"}}
    if position == "not-published":
        return {"error": "E_PUBLICATION_NOT_PUBLISHED", "effect": "refused", "operation_id": op.id,
                "message": "this attempt did not publish and no longer can; live files were not touched",
                "outcome": "not-published", "receipts": op.receipts(head(bundle)),
                "intent": {**intent, "phase": "fenced", "outcome": "not-published"},
                "way_out": "if receipts is empty, the same request may be tried again with a new attempt"}
    return _held(op, intent, "the refs have not moved, but nothing yet stops the attempt from "
                             "moving them: recover() settles that")


def _resolve(bundle, lock, op, intent):
    """Under the lock: settle a published attempt, fence an unresolved one, or hold."""
    try:
        position = _position(bundle, op, intent)
        if position == "unresolved":
            fence = _epoch_oid(bundle, intent, "not-published", write=True)
            _transaction(bundle, lock, f"okfy fence {intent['attempt']}",
                         f"update {EPOCH} {fence} {intent['epoch']['old']}",
                         f"verify {intent['ref']} {_ref(bundle, intent['ref'])}")
            position = _position(bundle, op, intent)
            if position == "unresolved":
                return _held(op, intent, "the attempt could not be fenced; another git process or "
                                         "a leftover ref lock is in the way")
        if position == "published":
            _settle(bundle, lock, op, intent)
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

def _apply_isolated(op, scratch, ref, action, actor, changes, note, observed):
    """The one `Operation.apply`, in a clone with its own objects; returns its result. On a
    commit the objects are fetched into the live repository, where no ref names them yet."""
    b = op.bundle
    identity = []
    for item in run_git(b.root, "config", "--local", "-z", "--get-regexp",
                        r"^(user|author|committer|commit|gpg)\.", capture_output=True).stdout.split(b"\0"):
        key, _, value = item.decode().partition("\n")
        if key:
            identity += ["-c", f"{key}={value}"]
    with tempfile.TemporaryDirectory(prefix="okfy-publish-", dir=scratch) as tmp:
        root = Path(tmp).resolve() / "bundle"
        git(b, "clone", "-q", "--no-local", "--no-hardlinks", "--no-tags", "--single-branch",
            "--branch", ref.removeprefix("refs/heads/"), "-c", "core.hooksPath=/dev/null",
            *identity, "--", str(b.root), str(root))
        clone = Bundle(root)
        if head(clone) != op.parent:
            refuse("the branch moved while the clone was made")
        # Pending proposal rows ride along with a direct commit (as in place). The clone's
        # Operation checks that they are only that.
        pending = op.before[b.root / memory.MEMORY_FILE]
        if pending is not None:
            (root / memory.MEMORY_FILE).write_bytes(pending)
        isolated = Operation(clone, op.policy, op.id, op.document)
        if isolated.result:
            return isolated.result
        result = isolated.apply(action, actor, changes, note, observed)
        if result.get("effect") == "committed":
            git(b, "fetch", "-q", "--no-tags", "--no-write-fetch-head", "--no-auto-gc",
                "--no-recurse-submodules", "--", str(root), ref)
        return result


def _refuse_merge(bundle):
    """git refreshes no unmerged index, so the files could not follow the refs, and the owner's
    merge commit would then put the old pages and ledger back."""
    if git(bundle, "ls-files", "-u", "-z") or os.path.lexists(bundle.root / ".git/MERGE_HEAD"):
        refuse("a merge is in progress; the owner must finish or abort it")


def _check_live(op, ref, new):
    """The last look before the refs: the commit carries the live bytes it was made from, and the
    live operands, their index entries and the ledger are still those (or have later proposals)."""
    b, ledger = op.bundle, memory.MEMORY_FILE
    _refuse_merge(b)
    p._refuse_if_ledger_rewritten(b, ledger)
    now = Operation(b, op.policy, op.id, op.document)
    if now.result:
        refuse(now.result.get("message", "the operation is already committed"))
    if now.parent != op.parent or _branch(b) != ref:
        refuse("the branch moved")
    for path, was in op.before.items():
        rel, live = path.relative_to(b.root).as_posix(), now.before[path]
        if live != was and not (rel == ledger and (live or b"").startswith(was or b"")):
            refuse(f"{rel} changed during the operation")
        if _index_entry(b, rel) != _tree_entry(b, op.parent, rel):
            refuse(f"{rel} has a staged change; the owner must settle it")
    was, committed = op.before[b.root / ledger] or b"", blob(b, new, ledger)
    if not committed.startswith(was):
        refuse("the commit does not carry the exact live ledger")
    if [r.get("receipt", {}).get("id") for r in _rows(committed[len(was):])] != [op.id] * len(op.expected):
        refuse("the commit adds more than its own receipts to the live ledger")


def publish(op, host, lock, action, actor, changes, note="", observed=None):
    """In place of `op.apply`, for the callers that hold `review_lock` (`lock` is what it yields)."""
    b, attempt = op.bundle, host.attempt
    if not isinstance(attempt, str) or not UUID_RE.fullmatch(attempt):
        refuse("host.attempt must be a lowercase hyphenated UUID")
    _refuse_merge(b)
    p._refuse_if_ledger_rewritten(b, memory.MEMORY_FILE)
    p._refuse_unreadable_ledger(b, "a memory mutation")
    ref, epoch = _branch(b), _ref(b, EPOCH)
    if not ref.startswith("refs/heads/"):
        refuse("HEAD must name a branch")
    if epoch.strip("0"):
        try:
            last = _read_epoch(b, epoch)
        except Held as exc:
            op.result = op.uncertain(str(exc))
            return op.result
        if last["outcome"] == "published" and last["commit"] not in git(
                b, "rev-list", "--first-parent", op.parent).decode("ascii").split():
            op.result = op.uncertain("mixed refs: the epoch names a commit the branch's first-parent "
                                     "history lacks")
            return op.result
    try:
        result = _apply_isolated(op, host.scratch, ref, action, actor, changes, note, observed)
    except OSError as exc:
        refuse(f"the isolated clone failed ({type(exc).__name__}); nothing was published")
    if result.get("effect") != "committed":
        # Whatever happened in the clone, the live bundle is untouched and nothing was announced.
        op.result = result if "error" not in result else {
            "error": "E_PUBLICATION_PREPARE", "effect": "refused", "operation_id": op.id,
            "message": f"the isolated apply did not commit ({result['message']}); nothing was published",
            "way_out": "inspect the precondition named here before retrying"}
        return op.result
    new = result["commit"]
    evidence = op.verify(new)           # again, from the live repository's own objects
    if git(b, "rev-parse", f"{new}^").decode("ascii").strip() != op.parent:
        refuse("the commit does not follow the verified base")
    intent = {"version": 1, "attempt": attempt, "operation_id": op.id, "request": op.request,
              "ref": ref, "old": op.parent, "new": new, "epoch": {"old": epoch}}
    for key, rel in (("memory", memory.MEMORY_FILE), ("log", LOG)):
        data = op.before[b.root / rel] or b""
        intent[key] = {"length": len(data), "sha256": digest(data)}
    intent["epoch"]["new"] = _epoch_oid(b, intent, "published", write=True)
    intent.update(plan=_plan(intent, evidence), phase="intent", outcome="unknown")
    _check_live(op, ref, new)
    try:
        host.record(json.loads(_canonical(intent)))
    except Exception as exc:
        op.result = {"error": "E_PUBLICATION_INTENT", "effect": "refused", "operation_id": op.id,
                     "message": f"the host did not store the intent ({type(exc).__name__}); "
                                "no ref was touched", "intent": intent,
                     "way_out": "restore the host's storage, then retry with a new attempt"}
        return op.result
    try:
        _check_live(op, ref, new)       # record() may have taken any amount of time
        # The epoch first: git renames the refs one by one, and a crash in between must be
        # visible from the repository alone (an epoch naming a commit the branch lacks).
        _transaction(b, lock, f"okfy publish {attempt}",
                     f"update {EPOCH} {intent['epoch']['new']} {epoch}",
                     f"update {ref} {new} {op.parent}")
    except (ValueError, OSError) as exc:
        blocked = str(exc)
    else:
        blocked = None
    op.result = _record(host, _resolve(b, lock, op, intent))
    if blocked and "error" in op.result:
        op.result["message"] += f": {blocked}"
    return op.result


# --- after the fact -------------------------------------------------------------------------------

def _plan(intent, evidence):
    return digest(_canonical({**{k: intent[k] for k in _FIXED},
                              "bases": evidence["bases"], "versions": evidence["versions"]}))


def _bind(bundle, intent, request):
    """The operation this intent and request describe, after checking that they agree. Its `result`
    is the held answer when git can no longer read the commit that check needs."""
    try:
        oids = [intent["old"], intent["new"], *intent["epoch"].values()]
        ok = (intent["version"] == 1 and set(intent) == {*_FIXED, "plan", "phase", "outcome"}
              and set(intent["epoch"]) == {"old", "new"} and all(_OID.fullmatch(o) for o in oids)
              and UUID_RE.fullmatch(intent["attempt"]) and intent["ref"].startswith("refs/heads/"))
    except (KeyError, TypeError, AttributeError):
        ok = False
    if not ok:
        refuse("not a publication intent this version wrote")
    op = Operation(bundle, checked_direct_policy(bundle), intent["operation_id"], request, probe=False)
    if op.request != intent["request"]:
        refuse("the request is not the one this intent was made for")
    if _epoch_oid(bundle, intent, "published") != intent["epoch"]["new"]:
        refuse("the intent does not match its commit")
    try:
        evidence = op.verify(intent["new"])
    except ValueError as exc:
        if not isinstance(exc.__cause__, (OSError, subprocess.CalledProcessError)):
            raise           # read, and it says something else
        # No ref names an unpublished commit, so git may prune it.
        op.result = {**_held(op, intent, "git cannot read the intent's commit (pruned?), so the "
                                         "intent cannot be checked"),
                     "way_out": "keep the intent. The same request may be sent again with the SAME "
                                "operation_id and a new attempt: at most one of them publishes"}
        return op
    if _plan(intent, evidence) != intent["plan"]:
        refuse("the intent does not match its commit")
    return op


def status(bundle, intent, request):
    """What became of an attempt, without changing anything: no lock file, index refresh or ref.

    `effect` is `committed` (with `settlement`, `files` and `index`), `refused` (proven not
    published) or `uncertain`. `request` is what `evolution.write_request` or
    `reorganize_request` returns for the original arguments."""
    op = _bind(bundle, intent, request)
    if op.result:
        return op.result
    try:
        fd = os.open(index_path(bundle).parent / "review.lock", os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        fd = None
    try:
        if fd is not None:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return _outcome(bundle, op, intent, _position(bundle, op, intent))
    except BlockingIOError:
        return _held(op, intent, "a writer, or a git child that outlived one, still holds the review lock")
    except Exception as exc:
        return _unread(op, intent, exc)
    finally:
        if fd is not None:
            os.close(fd)


def operation_status(bundle, operation_id, request):
    """For a caller that has no intent: the committed receipt, or `uncertain`. Never "no effect":
    a missing receipt alone does not say that."""
    op = Operation(bundle, checked_direct_policy(bundle), operation_id, request)
    return op.result or op.uncertain("no committed receipt; that alone does not prove no effect")


def recover(bundle, intent, request, host=None):
    """Finish what `status` found: settle a published attempt forward, or fence one that never
    moved the refs so that it cannot any more. Safe to repeat; never applies the operation."""
    op = _bind(bundle, intent, request)
    try:
        with p.review_lock(bundle, direct=True, wait=False) as lock:
            out = op.result or _resolve(bundle, lock, op, intent)
    except BlockingIOError:
        out = _held(op, intent, "a writer, or a git child that outlived one, still holds the review lock")
    return _record(host, out) if host is not None else out
