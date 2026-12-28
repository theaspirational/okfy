"""Apply the steps of one memory plan in a private clone, to be published as one commit.

A `Plan` is a disposable standalone clone of the live bundle's HEAD below the host's private
scratch directory. Every step is the ordinary `proposals.write_direct` or `evolution.reorganize`,
with all their checks, on that clone; its commits never leave it. The live bundle is only read, and
nothing of it but committed objects reaches the clone: no draft, no staged edit, no pending proposal.
`Plan.publish` hands the final state to `okfy.publication`, which looks at the live bundle again
under its review lock. Nothing here is durable: what is not published is gone with the clone.
"""
import contextlib
import fcntl
import json
import os
import re
import shutil
import stat
import uuid
from pathlib import Path

from okfy import evolution, memory, proposals as p, publication
from okfy.actor import check_actor
from okfy.bundle import Bundle
from okfy.evolution import blob, digest, git, head, refuse
from okfy.validate import PathPolicy, _memory_name, checked_direct_policy

_NAME = re.compile(r"okfy-plan-[0-9a-f]{32}")


# --- the private directory ------------------------------------------------------------------------

def check_scratch(path):
    """`path`, when it is a directory only this user can enter."""
    try:
        info = os.lstat(path)
    except OSError:
        info = None
    if info is None or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() \
            or stat.S_IMODE(info.st_mode) != 0o700:
        refuse("the scratch directory must exist, belong to this user and have mode 0700")
    return Path(path)


def _marker(name, bundle):
    return json.dumps({"okfy-plan": 1, "name": name, "bundle": digest(os.fsencode(bundle.root))},
                      sort_keys=True).encode()


def _open_workspace(scratch, bundle):
    """A new directory and the open file whose lock says that its owner lives. No child process
    inherits that file, so the lock ends with this process, however it ends."""
    path = scratch / f"okfy-plan-{uuid.uuid4().hex}"
    path.mkdir(mode=0o700)
    owner = open(path / "owner", "xb", opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW, 0o600))
    fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)       # before there is anything to recognize
    owner.write(_marker(path.name, bundle))
    owner.flush()
    return path, owner


def _remove_workspace(path):
    """The clone first: while any of it is left, the marker still says whose it is."""
    shutil.rmtree(path / "bundle", ignore_errors=True)
    if not os.path.lexists(path / "bundle"):
        with contextlib.suppress(OSError):
            os.unlink(path / "owner")
            os.rmdir(path)


def remove_orphans(scratch, bundle):
    """Remove the clones of this very bundle that a killed process left in `scratch`. Each one is
    proved by itself: our name, our user, mode 0700, exactly our marker, nothing beside marker and
    clone, and a marker lock that nobody holds. Whatever lacks any of this is left alone."""
    for name in sorted(os.listdir(scratch)):
        path = scratch / name
        if not _NAME.fullmatch(name):
            continue
        with contextlib.suppress(OSError):
            here = path.lstat()
            if not stat.S_ISDIR(here.st_mode) or here.st_uid != os.geteuid() or stat.S_IMODE(here.st_mode) != 0o700:
                continue
            with open(os.open(path / "owner", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as owner:
                info = os.fstat(owner.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1 \
                        or owner.read(1000) != _marker(name, bundle):
                    continue
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)       # BlockingIOError: it lives
                if not os.path.samestat(info, (path / "owner").lstat()) or not os.path.samestat(here, path.lstat()) \
                        or set(os.listdir(path)) - {"owner", "bundle"} \
                        or os.path.lexists(path / "bundle") and not stat.S_ISDIR((path / "bundle").lstat().st_mode):
                    continue
                _remove_workspace(path)


# --- the plan -------------------------------------------------------------------------------------

class Plan:
    """One plan, from `begin` to `publish` or `close`. Not for more than one thread at a time."""

    def __init__(self, bundle, plan_id, actor, labels, watch):
        self.live, self.id, self.actor, self.labels, self.watch = bundle, plan_id, actor, labels, watch
        self.steps = {}         # operation id -> (request digest, whether it took effect, answer)
        self.workspace = self.bundle = self.broken = None

    @classmethod
    def begin(cls, bundle, scratch, plan_id, *, actor, label=None, span=None, watch=()):
        """(plan, answer); the plan is None when memory cannot be written now.

        `watch`: folders of concept IDs (`notes/`) whose pages every answer shows as the plan has them, and
        that must be as committed when it is published."""
        scratch = check_scratch(scratch)
        if scratch.resolve().is_relative_to(bundle.root.resolve()):
            refuse("the scratch directory must be outside the bundle")
        if not isinstance(watch, (list, tuple)) or not all(_memory_name(v, directory=True) for v in watch):
            refuse("watch is a list of folders of concept IDs, each ending in /")
        plan = cls(bundle, plan_id, check_actor(actor), evolution.check_label(label, span), tuple(watch))
        with p.review_lock(bundle, direct=True):
            plan.policy = checked_direct_policy(bundle)
            if not isinstance(plan.policy, PathPolicy):
                refuse("operator must configure direct.prefixes")
            op = publication.look(bundle, plan.policy, plan_id, {})
            if op.result:
                return None, op.result
            plan.ref, plan.old = publication._branch(bundle), op.parent
            try:
                remove_orphans(scratch, bundle)
                plan.workspace, plan._owner = _open_workspace(scratch, bundle)
                plan._clone()
            except BaseException as exc:
                plan.close()
                if isinstance(exc, OSError):
                    refuse(f"the private clone failed ({type(exc).__name__}); nothing was published")
                raise
        return plan, {"version": 1, "effect": "open", "plan_id": plan_id, "ref": plan.ref, "old": plan.old,
                      "watched": plan.watched()}

    def _clone(self):
        root = self.workspace / "bundle"
        # --no-local, not just --no-hardlinks: the latter copies the whole object directory, with the
        # blobs of staged drafts that no commit names. The transport sends only what the branch reaches.
        git(self.live, "clone", "-q", "--no-local", "--no-hardlinks", "--no-tags", "--single-branch",
            "--template=", "--branch", self.ref.removeprefix("refs/heads/"), "-c", "core.hooksPath=/dev/null",
            "-c", "core.fsmonitor=false", "-c", "gc.auto=0", "-c", "commit.gpgsign=false",
            "-c", "user.name=okfy-plan", "-c", "user.email=plan@okfy.invalid", "--", str(self.live.root), str(root))
        self.bundle = Bundle(root.resolve())
        git(self.bundle, "config", "--remove-section", "remote.origin")     # no way back from here
        if head(self.bundle) != self.old:
            refuse("the branch moved while the clone was made")
        if checked_direct_policy(self.bundle) != self.policy:
            refuse("the write policy is not the committed one")
        self.watched_before = {rel: digest(data) for rel, data in publication.pages_in(self.bundle, self.watch).items()}

    def close(self):
        """Remove the clone. Safe to repeat."""
        if self.workspace is not None:
            _remove_workspace(self.workspace)
            self._owner.close()
        self.workspace = self.bundle = None

    def watched(self):
        """The pages of the watched folders as the plan has them now."""
        return [{"path": rel, "sha256": digest(data), "content": data.decode("utf-8")}
                for rel, data in publication.pages_in(self.bundle, self.watch).items()]

    # Same arguments as the function each of them runs; the bundle is the plan's own.

    def write(self, _bundle, concept_id, *, actor, expect_sha256, operation_id, text=None, patch=None, note="",
              observed=None, archetype=None, evidence=None, label=None, span=None):
        request = evolution.write_request(concept_id, base=expect_sha256, actor=actor, text=text, patch=patch,
                                          note=note, evidence=evidence, label=label, span=span)
        return self._step(operation_id, request, lambda: p.write_direct(
            self.bundle, concept_id, actor=actor, expect_sha256=expect_sha256, text=text, patch=patch, note=note,
            observed=observed, archetype=archetype, evidence=evidence, operation_id=operation_id,
            label=label, span=span))

    def reorganize(self, *, action, source, bases, actor, operation_id, destination=None, extract=None,
                   archetype=None):
        request = evolution.reorganize_request(action=action, source=source, destination=destination, bases=bases,
                                               extract=extract, actor=actor)
        return self._step(operation_id, request, lambda: evolution.reorganize(
            self.bundle, action=action, source=source, destination=destination, bases=bases, actor=actor,
            operation_id=operation_id, extract=extract, archetype=archetype))

    def _step(self, operation_id, document, run):
        self._usable()
        if not isinstance(operation_id, str) or not publication.UUID_RE.fullmatch(operation_id) \
                or operation_id == self.id:
            refuse("every step needs an operation_id of its own, a fresh lowercase hyphenated UUID")
        request = digest(publication._canonical(document))
        if operation_id in self.steps:
            was, _, answer = self.steps[operation_id]
            if was != request:
                raise evolution.ReceiptConflict("E_MEMORY_OPERATION: operation_id already used for a "
                                                "different request — do not reuse IDs")
            return {**answer, "replayed": True, "watched": self.watched()}
        if document["actor"] != self.actor or any(k in document and document[k] != self.labels.get(k)
                                                  for k in ("label", "span")):
            refuse("a plan has one actor, one label and one span, those it was begun with")
        # `_seal` puts the plan's ID in the place of this one, which must be found nowhere else.
        if operation_id in json.dumps(document) or any(operation_id.encode() in (blob(
                self.bundle, "HEAD", rel) or b"") for rel in (publication.LOG, memory.MEMORY_FILE)):
            refuse("the operation_id is not fresh")
        before = head(self.bundle)
        try:
            out = run()
        except BaseException as exc:
            if not isinstance(exc, ValueError) or not self._clean(before):
                self.broken = "a step failed in the middle"
            if isinstance(exc, OSError):
                refuse(f"the step failed ({type(exc).__name__}); nothing was published")
            raise
        effective = out.get("effect") == "committed"
        if out.get("effect") not in ("committed", "no-op") or out.get("replayed") \
                or (head(self.bundle) != before) != effective or not self._clean(head(self.bundle)):
            self.broken = "a step failed in the middle"
            return {"error": "E_PUBLICATION_PREPARE", "effect": "refused", "operation_id": operation_id,
                    "message": f"the step did not finish ({out.get('message', 'unexpected answer')}); "
                               "nothing was published", "way_out": "discard the plan and stage it again"}
        out = {k: v for k, v in out.items() if k != "commit"}
        out.update(effect="staged" if effective else "no-op", persisted=False, channel="plan", plan_id=self.id,
                   step=len(self.steps) + 1, operation_id=operation_id, request=request, replayed=False)
        self.steps[operation_id] = request, effective, out
        return {**out, "watched": self.watched()}

    def _clean(self, rev):
        return head(self.bundle) == rev and not git(self.bundle, "status", "--porcelain", "-z", "--untracked-files=all",
                                                    "--", ".", ":!.okfy-cache")

    def _usable(self):
        if self.bundle is None:
            refuse("the plan is closed")
        if self.broken:
            refuse(f"{self.broken}; discard the plan and stage it again")

    def _seal(self):
        """The final state, read from the clone's own commits."""
        log, ledger = (blob(self.bundle, "HEAD", rel) or b"" for rel in (publication.LOG, memory.MEMORY_FILE))
        base = blob(self.bundle, self.old, memory.MEMORY_FILE) or b""
        if not ledger.startswith(base):
            refuse("the plan's ledger does not continue the committed one")
        rows, bases, pages, requests = [], {}, {}, []
        effective = [(ident, request) for ident, (request, done, _) in self.steps.items() if done]
        for row in evolution._rows(ledger[len(base):]):
            receipt = row["receipt"]
            if not requests or receipt["id"] != effective[len(requests) - 1][0]:
                requests.append(receipt["request"])
            if effective[len(requests) - 1:len(requests)] != [(receipt["id"], receipt["request"])]:
                refuse("the plan's receipts are not those of its steps")
            bases.setdefault(row["target"], row.get("base_sha256") or p.ABSENT)
            pages[row["target"]] = blob(self.bundle, "HEAD", f"{row['target']}.md")
            rows.append(json.dumps({**row, "receipt": {**receipt, "id": self.id}}, sort_keys=True,
                                   ensure_ascii=False) + "\n")
        if len(requests) != len(effective):
            refuse("a step of the plan has no receipt")
        for ident, _ in effective:
            if log.count(ident.encode()) != 1:
                refuse("the plan's log lines are not those of its steps")
            log = log.replace(ident.encode(), self.id.encode())
        gap = b"\n" if base and not base.endswith(b"\n") else b""
        return publication.Staged(
            id=self.id, ref=self.ref, old=self.old, policy=self.policy, actor=self.actor,
            labels=self.labels, steps=list(self.steps), requests=requests, bases=bases, pages=pages,
            rows=gap + "".join(rows).encode("utf-8"), log=log,
            tree=publication._tree_entries(self.bundle, "HEAD"), watch=self.watch, watched_before=self.watched_before,
            watched={rel: digest(data) for rel, data in publication.pages_in(self.bundle, self.watch).items()})

    def publish(self, steps, host):
        """Publish the whole plan as one commit, or nothing. `steps`: the operation ids of all its
        steps in order, so that a plan with a missing step is not taken for the whole one. The plan is
        closed afterwards, whatever the answer is."""
        try:
            self._usable()
            if not steps or steps != list(self.steps):
                refuse("the steps named are not the steps staged; nothing was published")
            staged = self._seal()
            if staged.tree == publication._tree_entries(self.bundle, self.old):
                # The whole tree, so no page can be left out of this answer.
                return {"effect": "no-op", "persisted": False, "channel": "plan", "operation_id": self.id,
                        "steps": len(self.steps), "bases": staged.bases, "replayed": False,
                        "versions": {cid: digest(data) for cid, data in staged.pages.items()}}
            with p.review_lock(self.live, direct=True) as lock:
                out = publication.publish(self.live, staged, host, lock)
            return out if "error" in out else {**out, "replayed": False}
        finally:
            self.close()
