"""Opt-in memory mutations. All entry points hold proposals.review_lock.

Not a general transaction API: callers plan only concept bytes; ledger, log,
commit and receipt verification are fixed. No repository or path arguments
from the wire reach git except checked ordinary concept ids.
"""
import hashlib
import json
import os
import re
import stat
import subprocess
import uuid
from pathlib import Path

from okfy import frontmatter, memory, proposals as p
from okfy.gitenv import run_git


def refuse(message):
    raise ValueError(f"E_MEMORY_OPERATION: {message} — resolve the precondition before retrying")


def regular_path(bundle, path):
    """Reject aliases, special files and nested repositories (including on create)."""
    rel = path.relative_to(bundle.root)
    here = bundle.root
    for component in rel.parts:
        here = here / component
        try:
            st = here.lstat()
        except FileNotFoundError:
            continue
        if here.name not in os.listdir(here.parent):
            refuse(f"noncanonical path spelling: {rel}")
        if here == path:
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                refuse(f"not an unaliased regular file: {rel}")
        elif not stat.S_ISDIR(st.st_mode) or os.path.lexists(here / ".git"):
            refuse(f"not an ordinary bundle directory: {here.relative_to(bundle.root)}")
    return path


def ordinary_path(bundle, policy, cid):
    p._validate_write_id(bundle, cid, flag="concept-id")
    path = bundle.root / f"{cid}.md"
    if not policy.allows_direct(cid):
        refuse(f"{cid!r} is not a direct-write concept under the configured prefixes")
    return regular_path(bundle, path)


def proposal_targets(bundle, policy, action, target, successor=None):
    """A review must name the real operand, not e.g. a symlink to a protected page. Apply
    at filing AND operator acceptance (queue files and paths can change)."""
    if not isinstance(action, str) or action not in p.ACTIONS:
        raise ValueError(f"{p.E_PROPOSAL_ACTION}: bad action {action!r} — use one of {sorted(p.ACTIONS)}")
    if not target and action not in ("flag", "gap"):
        refuse("memory proposals require an explicit target")
    for cid in (target, successor):
        if cid is not None and not isinstance(cid, str):
            refuse("proposal operands must be concept IDs")
        if cid in policy.proposal_only:
            if action in ("delete", "supersede"):
                refuse(f"{cid} is proposal-only and may not be deleted or structurally replaced")
            regular_path(bundle, bundle.root / f"{cid}.md")
        elif cid:
            ordinary_path(bundle, policy, cid)


def minimal_metadata(cid, body):
    title = cid.rsplit("/", 1)[-1].replace("-", " ")
    summary = next((line.strip() for line in body.splitlines() if line.strip()), "")
    if not summary:
        refuse("empty memory body")
    return {"type": "Memory", "title": title, "description": summary[:160]}


def validate_fields(meta):
    for key in ("type", "title", "description"):
        if not isinstance(meta.get(key), str) or not meta[key].strip():
            # The page's own fault, as the checks of its type are: not a precondition of the operation.
            raise ValueError(f"{p.E_DIRECT_INVALID}: expected nonempty text for {key} — fix the concept and write again")
        meta[key].encode("utf-8")
    if "evidence" in meta:
        p.check_evidence(meta["evidence"])


def digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else p.ABSENT


def git(bundle, *args):
    try:
        return run_git(bundle.root, *args, check=True, capture_output=True).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError(f"E_MEMORY_REPOSITORY: git {args[0]} failed — inspect the "
                         "standalone bundle repository") from exc


def head(bundle):
    return git(bundle, "rev-parse", "--verify", "HEAD").decode("ascii").strip()


def blob(bundle, rev, rel):
    # An absent tree entry and an unreadable git object are NOT the same answer.
    if not git(bundle, "ls-tree", "-z", rev, "--", rel):
        return None
    return git(bundle, "cat-file", "blob", f"{rev}:{rel}")


def _rows(data):
    rows, problems = memory._parse_lines((data or b"").decode("utf-8"))
    if problems:
        refuse(problems[0])
    return rows


class ReceiptConflict(ValueError):
    pass


class Operation:
    def __init__(self, bundle, policy, operation_id, request):
        self.policy = policy
        self.bundle = bundle
        self.id = str(uuid.uuid4()) if operation_id is None else operation_id
        if not isinstance(self.id, str) or not re.fullmatch(
                r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", self.id):
            refuse("operation_id must be a lowercase hyphenated UUID")
        self.request = digest(json.dumps(request, ensure_ascii=True, sort_keys=True,
                                         separators=(",", ":")).encode())
        self.expected = request["bases"] if "bases" in request else {request["write"]: request["base"]}
        marker = bundle.root / ".git"
        if marker.is_symlink() or not marker.is_dir() or (
                Path(os.fsdecode(git(bundle, "rev-parse", "--show-toplevel").removesuffix(b"\n")))
                != bundle.root):
            refuse("a standalone committed bundle repository is required")
        self.parent = head(bundle)
        candidates = git(bundle, "log", "--first-parent", "--format=%H",
                         f"--grep=^Okfy-Operation: {self.id}$", self.parent).splitlines()
        self.prior = False
        self.result = {}
        if candidates:
            self.prior = True
            try:
                if len(candidates) != 1:
                    refuse("ambiguous receipt history")
                self.result = self.verify(candidates[0].decode())
            except ReceiptConflict:
                raise
            except (KeyError, TypeError, ValueError, OSError):
                self.result = self.uncertain()
        else:
            # No committed receipt. Detect interrupted writes BEFORE checking
            # caller bases, document shape, or structural source existence.
            self.before = {}
            reason = self._capture_before_images()
            if reason:
                self.result = self.uncertain(reason)

    def _capture_before_images(self):
        """Return an inspection reason, or keep the checked baseline for apply."""
        b = self.bundle
        for rel in (memory.MEMORY_FILE, "log.md", *(f"{cid}.md" for cid in self.expected)):
            path = regular_path(b, b.root / rel)
            actual = self.before[path] = path.read_bytes() if path.exists() else None
            committed = blob(b, self.parent, rel)
            if rel != memory.MEMORY_FILE:
                # A crash may replace or retire a concept before even the
                # first receipt row. Don't attribute dirty bytes to HEAD.
                if actual != committed:
                    return f"{rel} differs from committed bytes"
                continue
            # Only pending proposal rows may ride alongside a direct receipt.
            # Even a torn/unreadable append could be an interrupted mutation.
            baseline, live = committed or b"", actual or b""
            if not live.startswith(baseline):
                return "unsettled ledger: committed prefix is missing"
            try:
                if self.id.encode() in baseline and any(
                        isinstance(r.get("receipt"), dict) and r["receipt"].get("id") == self.id
                        for r in _rows(baseline)):
                    return "receipt row without a verifiable operation commit"
                rows = _rows(live[len(baseline):])
            except ValueError:
                return "unsettled ledger: unreadable rows"
            if any(r["event"] not in ("propose", "superseded") or "receipt" in r for r in rows):
                return "unsettled ledger: uncommitted mutation"
        return None

    def uncertain(self, reason="could not confirm commit or rollback"):
        return {"error": "E_MEMORY_UNCERTAIN", "effect": "uncertain",
                "operation_id": self.id, "message": reason,
                "way_out": "stop writes; have the owner inspect the worktree, index, ledger "
                           "and commit history before retrying; do not rebase or use a new ID"}

    def verify(self, commit):
        """Proof is the new ledger receipt AND its concept transitions in one commit."""
        b = self.bundle
        parent = git(b, "rev-parse", f"{commit}^").decode().strip()
        marker = git(b, "show", "-s", "--format=%(trailers:key=Okfy-Operation,valueonly)",
                     commit).decode().strip()
        if marker != self.id:
            refuse("operation marker does not identify a unique receipt")
        old = blob(b, parent, memory.MEMORY_FILE) or b""
        new = blob(b, commit, memory.MEMORY_FILE) or b""
        if not new.startswith(old):
            refuse("receipt ledger is not append-only")
        versions = {}
        bases = {}
        for row in _rows(new[len(old):]):
            receipt = row.get("receipt", {})
            if not isinstance(receipt, dict):
                refuse("malformed receipt")
            if receipt.get("id") != self.id:
                continue
            if receipt["request"] != self.request:
                raise ReceiptConflict("E_MEMORY_OPERATION: operation_id already used for a "
                                      "different request — do not reuse IDs")
            cid = row["target"]
            if cid not in self.expected or row.get("origin") != "agent-direct" or row["event"] != "accept":
                refuse("unexpected receipt target or origin")
            rel = f"{cid}.md"
            base = row.get("base_sha256") or p.ABSENT
            if (cid in versions or digest(blob(b, parent, rel)) != base
                    or digest(blob(b, commit, rel)) != receipt["sha256"]):
                refuse("receipt does not match committed concept transitions")
            versions[cid], bases[cid] = receipt["sha256"], base
        changed = set(os.fsdecode(git(b, "diff", "--no-renames", "--name-only", "-z",
                                      parent, commit)).rstrip("\0").split("\0"))
        expected_paths = {f"{cid}.md" for cid in self.expected} | {"log.md", memory.MEMORY_FILE}
        if bases != self.expected or changed != expected_paths:
            refuse("missing or incomplete committed receipt")
        return {"effect": "committed", "commit": commit, "operation_id": self.id,
                "versions": versions, "bases": bases, "persisted": True, "channel": "direct"}

    def write_result(self, cid):
        if "error" in self.result:
            return self.result
        return {**self.result, "replayed": self.prior, "id": cid,
                "action": "create" if self.result["bases"][cid] == p.ABSENT else "update",
                "sha256": self.result["versions"][cid], "origin": "agent-direct"}

    def apply(self, action, actor, changes, note="", observed=None):
        """Preflight all before-images, then apply once. Rollback only at unchanged HEAD."""
        b = self.bundle
        p._refuse_if_ledger_rewritten(b, memory.MEMORY_FILE)
        p._refuse_unreadable_ledger(b, "a memory mutation")
        if git(b, "diff", "--cached", "--name-only", "-z"):
            refuse("index not clean; owner must settle staged changes")
        before = self.before
        dirs = set()
        for cid, (old, new) in changes.items():
            path = ordinary_path(b, self.policy, cid)
            if before[path] != old:
                self.result = self.uncertain(f"{cid} changed during planning")
                return self.result
            dirs.update(d for d in path.parents if d.is_relative_to(b.root) and not d.exists())
        # Preserve the final preflight at the mutation boundary, including
        # proposal appends: never roll back to an image we didn't start from.
        for path, data in before.items():
            regular_path(b, path)
            if (path.read_bytes() if path.exists() else None) != data:
                self.result = self.uncertain(f"{path.relative_to(b.root)} changed during planning")
                return self.result
        versions = {cid: digest(new) for cid, (_, new) in changes.items()}
        bases = {cid: digest(old) for cid, (old, _) in changes.items()}
        if all(old == new for old, new in changes.values()):
            self.result = {"effect": "no-op", "persisted": False, "channel": "direct",
                           "operation_id": self.id, "versions": versions, "bases": bases}
            return self.result
        modes = {path: stat.S_IMODE(path.stat().st_mode) for path in before if path.exists()}
        paths = [path.relative_to(b.root).as_posix() for path in before]
        description = f"{action}: " + ", ".join(changes)
        try:
            for cid, (old, new) in changes.items():
                path = b.root / f"{cid}.md"
                if new is None:
                    path.unlink()
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    p._atomic_write(path, new)
                data = old if new is None else new
                body = frontmatter.parse(p._text(data))[1]
                p_action = "delete" if new is None else "create" if old is None else "update"
                memory.record(b, "accept", actor=actor, proposal=None, target=cid,
                              action=p_action, origin="agent-direct", channel="direct",
                              content_sha256=p.content_sha256(body),
                              base_sha256=None if old is None else bases[cid],
                              observed={k: observed[k] for k in
                                        ("by", "queries", "target_shown", "base_shown")
                                        if k in observed} if observed else None,
                              receipt={"id": self.id, "request": self.request,
                                       "operation": action, "sha256": versions[cid]})
            p.append_log(b, f"direct: {description} by {actor} ({self.id})"
                         + (f" — {' '.join(note.split())}" if note else ""))
            p._commit(b, paths, f"memory: {description}\n\nOkfy-Operation: {self.id}",
                      actor=actor, scoped=True)
            commit = head(b)
            self.result = self.verify(commit)
            if self.result["versions"] != versions or self.result["bases"] != bases:
                raise ValueError("unexpected committed receipt")
            return self.result
        except Exception:
            # A failed acknowledgement is not proof the commit failed. Never
            # move HEAD backwards. Return uncertain even on a post-commit error;
            # replay with the SAME request can verify the receipt independently.
            try:
                if head(b) == self.parent:
                    git(b, "reset", "-q", self.parent, "--", *paths)
                    for path, data in before.items():
                        if data is None:
                            path.unlink(missing_ok=True)
                        else:
                            p._atomic_write(path, data)
                            path.chmod(modes[path])
                    for d in sorted(dirs, key=lambda d: -len(d.parts)):
                        if d.exists():
                            d.rmdir()
                    self.result = {"error": "E_MEMORY_ROLLBACK", "effect": "refused",
                                   "operation_id": self.id, "message": "failed; restored before-images",
                                   "way_out": "inspect the bundle repository before retrying"}
                    return self.result
            except Exception:
                pass
            self.result = self.uncertain()
            return self.result
