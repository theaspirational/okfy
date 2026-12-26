#!/usr/bin/env python3
"""Interrupt real published memory plans and check what status and recover make of them.

    python3 scripts/publication-harness.py [scratch-dir]

Standard library and git only (plus okfy's own PyYAML); needs no install and no network. Every
bundle, page and actor is fictional and built below the scratch directory. Writers run as separate
processes through the core functions (`plan.Plan`, `publication.*`), mostly with a plan of one step, and are
stopped with SIGKILL while a real git hook holds the git child at a known point. Nothing is
patched (one check adds an owner's commit and one a kill at a point no hook reaches), and no check removes a lock, ref or file to make a recovery succeed. The mixed-refs case
needs strace to stop git between two renames; without it, it is reported as SKIP.
"""
import argparse
import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve()
CORE = HERE.parents[1] / "core/src"
ACTOR = "fixture/1"
A, B, C = "notes/a", "notes/b", "core/deep/c"
LEDGER = "meta/memory.jsonl"


def clean_env(scratch):
    """An allowlist: nothing of the caller's environment or git configuration reaches a check."""
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(scratch), "TMPDIR": str(scratch),
           "LC_ALL": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "OKFY_HARNESS": "1"}
    if CORE.is_dir():
        env["PYTHONPATH"] = str(CORE)
    for role in ("AUTHOR", "COMMITTER"):
        env[f"GIT_{role}_NAME"], env[f"GIT_{role}_EMAIL"] = "Fixture", "fixture@example.invalid"
    return env


if os.environ.get("OKFY_HARNESS") != "1":
    base = Path(sys.argv[1] if len(sys.argv) > 1 else tempfile.gettempdir()).resolve()
    with tempfile.TemporaryDirectory(prefix="okfy-publication-", dir=base) as made:
        sys.exit(subprocess.run([sys.executable, str(HERE), made], env=clean_env(made)).returncode)

from okfy import (dissent, evaluation, evolution, frontmatter, ledger, memory, proposals,  # noqa: E402
                  publication)
from okfy.plan import Plan  # noqa: E402
from okfy.bundle import Bundle  # noqa: E402
from okfy.commands.bundle import cmd_migrate  # noqa: E402
from okfy.init import init_bundle  # noqa: E402


class FileHost:
    """The Host of docs/evolutionary-memory.md: one JSON file per attempt, durable before return."""

    def __init__(self, base, attempt, mode=""):
        self.attempt, self.scratch, self.mode = attempt, base / "scratch", mode
        self.file = base / "host" / f"{attempt}.json"

    def ready(self, announcement):
        return self.attempt

    def record(self, intent):
        if self.mode == "refuse":
            raise OSError("fictional full disk")
        tmp = self.file.with_suffix(".tmp")
        with open(tmp, "w") as fh:
            json.dump(intent, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.file)
        page, ledger = self.scratch.parent / f"bundle/{A}.md", self.scratch.parent / f"bundle/{LEDGER}"
        if self.mode == "edit" and intent["phase"] == "intent":
            page.write_bytes(page.read_bytes() + b"\nEditor draft.\n")
        if self.mode == "file" and intent["phase"] == "intent":
            memory.record(Bundle(self.scratch.parent / "bundle"), "propose", actor=ACTOR, proposal="late",
                          target="charter", action="update", content_sha256="0" * 64)
        if self.mode == "merge" and intent["phase"] == "intent":
            subprocess.run(["git", "-C", str(self.scratch.parent / "bundle"), "merge", "-q", "side"],
                           capture_output=True)
        if self.mode == "die":
            os.kill(os.getpid(), signal.SIGKILL)


def writer(base, call, attempt, mode):
    """The writer process. Reports its result and where each Operation.apply ran."""
    base, call = Path(base), json.loads(call)
    real, applied = evolution.Operation.apply, []

    def counted(self, *args, **kw):
        applied.append(str(self.bundle.root))
        return real(self, *args, **kw)
    evolution.Operation.apply = counted     # observes only
    if mode == "die-at-ledger":
        forward = publication._forward
        publication._forward = lambda bundle, intent, rel: (
            os.kill(os.getpid(), signal.SIGKILL) if rel == LEDGER else forward(bundle, intent, rel))
    host, plan = FileHost(base, attempt, mode), None
    try:
        plan, out = Plan.begin(Bundle(base / "bundle"), host.scratch, call.pop("operation_id"), actor=call["actor"])
        if plan:
            step = str(uuid.uuid4())
            plan.write(None, **call, operation_id=step) if "concept_id" in call else \
                plan.reorganize(**call, operation_id=step)
            out = plan.publish([step], host)
    except ValueError as exc:
        out = {"effect": "refused", "raised": str(exc)}
    finally:
        if plan:
            plan.close()
    print(json.dumps({**out, "applied": applied}))


def cold(verb, base, attempt):
    """The restarted host: no arguments of the write, only its record. It must not apply anything."""
    def never(*args, **kw):
        raise AssertionError("replayed")
    evolution.Operation.apply = publication.publish = Plan.begin = never
    base, host = Path(base), FileHost(Path(base), attempt)
    bundle, intent = Bundle(base / "bundle"), json.loads(host.file.read_text())
    print(json.dumps(publication.status(bundle, intent) if verb == "status"
                     else publication.recover(bundle, intent, host=host)))


HOOK = """#!/bin/sh
# Hold git at one point ({point}) until the check says go.
{when}
echo $PPID > "{flag}/reached"
while [ ! -e "{flag}/go" ]; do sleep 0.02; done
"""


class Case:
    def __init__(self, base):
        self.base, self.root = base, base / "bundle"
        for name in ("empty", "scratch", "host"):
            (base / name).mkdir(parents=True)
        (base / "scratch").chmod(0o700)
        init_bundle(self.root, base / "empty")
        self.git("branch", "-M", "main")
        purpose = self.root / "meta/purpose.md"
        meta, body = frontmatter.parse(purpose.read_text())
        meta["direct"] = {"prefixes": ["core/", "notes/"], "proposal_only": ["charter"]}
        purpose.write_text(frontmatter.serialize(meta, body))
        for cid, text in ((A, "One.\n\nTwo [other](b.md)."), (B, "Look at [one](a.md)."),
                          ("charter", "Provisioned."), ("notes/free", "Unrelated.")):
            path = self.root / f"{cid}.md"
            path.parent.mkdir(exist_ok=True)
            path.write_text(frontmatter.serialize(evolution.minimal_metadata(cid, text), text))
        self.git("add", "-A")
        self.git("commit", "-qm", "fictional provisioning")
        self.bundle = Bundle(self.root)
        self.propose("First")

    def git(self, *args, check=True, **kw):
        return subprocess.run(["git", "-C", str(self.root), *args], check=check,
                              capture_output=True, **kw).stdout

    def rev(self, name="HEAD"):
        return self.git("rev-parse", "-q", "--verify", name, check=False).decode().strip()

    def refs(self):
        return self.rev("refs/heads/main"), self.rev(publication.EPOCH)

    def read(self, rel):
        path = self.root / rel
        return path.read_bytes() if path.exists() else None

    def sha(self, cid):
        return evolution.digest(self.read(f"{cid}.md"))

    def propose(self, word):
        """A real pending proposal: a queue file and an uncommitted ledger row."""
        meta = {**evolution.minimal_metadata("charter", word), "title": f"{word} charter"}
        return proposals.propose(self.bundle, meta, f"{word} fictional charter text.", "charter",
                                 "update", f"{word} note", actor=ACTOR)

    def split(self):
        return dict(action="split", source=A, destination=C, extract="One.", actor=ACTOR,
                    bases={A: self.sha(A), C: "absent"}, operation_id=str(uuid.uuid4()))

    def move(self):
        return dict(action="move", source=A, destination=C, actor=ACTOR,
                    bases={A: self.sha(A), B: self.sha(B), C: "absent"},
                    operation_id=str(uuid.uuid4()))

    def start(self, call, mode="", wrap=()):
        attempt = str(uuid.uuid4())
        child = subprocess.Popen([*wrap, sys.executable, str(HERE), "--writer", str(self.base),
                                  json.dumps(call), attempt, mode], stdout=subprocess.PIPE)
        return child, attempt

    def run(self, call, mode="", wrap=()):
        child, attempt = self.start(call, mode, wrap)
        out = child.communicate(timeout=60)[0]
        return (json.loads(out) if out else None), attempt

    def intent(self, attempt):
        return json.loads((self.base / "host" / f"{attempt}.json").read_text())

    def snapshot(self):
        """Without the index.lock of a killed OKFy, which every recover clears."""
        return {str(path): (path.lstat().st_mtime_ns, path.read_bytes())
                for path in self.root.rglob("*") if path.is_file() and not (
                    path == self.lock and path.read_bytes() == publication._INDEX_LOCK_TEXT)}

    @property
    def lock(self):
        return self.root / ".git/index.lock"

    def owner_unlocks(self):
        """The killed writer's index.lock keeps every git from committing the old index. An owner who
        does not wait for recover removes it by hand, as git says."""
        done = subprocess.run(["git", "-C", str(self.root), "commit", "-qam", "owner"], capture_output=True)
        assert done.returncode == 128 and b"index.lock" in done.stderr, done
        self.lock.unlink()

    def status(self, attempt):
        before = self.snapshot()
        out = publication.status(self.bundle, self.intent(attempt))
        assert self.snapshot() == before, "status changed the bundle"
        return out

    def recover(self, attempt):
        return publication.recover(self.bundle, self.intent(attempt),
                                   FileHost(self.base, attempt))

    def cold(self, verb, attempt):
        """A new process that gets the bundle and the stored intent and nothing else."""
        before = self.snapshot()
        done = subprocess.run([sys.executable, str(HERE), "--cold", verb, str(self.base), attempt],
                              capture_output=True, text=True, timeout=60, check=True)
        if verb == "status":
            assert self.snapshot() == before, "status changed the bundle"
        return json.loads(done.stdout)

    @contextlib.contextmanager
    def held_at(self, hook, when, call):
        """A writer whose git child is stopped inside `hook`. Yields (writer, attempt, git pid)."""
        flag = self.base / f"flag-{uuid.uuid4()}"
        flag.mkdir()
        path = self.root / ".git/hooks" / hook
        path.parent.mkdir(exist_ok=True)
        path.write_text(HOOK.format(point=hook, when=when, flag=flag))
        path.chmod(0o755)
        child, attempt = self.start(call)
        try:
            wait(lambda: (flag / "reached").exists() and (flag / "reached").read_text().strip()
                 or child.poll() is not None)
            assert child.poll() is None, "the writer ended before the hook"
            self.release = (flag / "go").touch
            yield child, attempt, int((flag / "reached").read_text())
        finally:
            (flag / "go").touch()
            child.kill()
            child.wait()
            path.unlink()


def wait(ready):
    end = time.monotonic() + 30
    while not ready():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.02)


def on_refs(state):
    return f'[ "$1" = {state} ] && grep -q refs/okfy/epoch || exit 0'


def kill(child):
    child.send_signal(signal.SIGKILL)
    child.wait()


def quiet(case, attempt):
    """Wait until no process holds the review lock (the late git child has ended)."""
    wait(lambda: "review lock" not in publication.status(
        case.bundle, case.intent(attempt)).get("message", ""))


# --- checks ---------------------------------------------------------------------------------------

def published_with_drafts_and_proposals(case):
    """Multi-page change; pending proposals, a staged edit and drafts come through byte for byte."""
    case.propose("Second")
    free = case.root / "notes/free.md"
    free.write_text(free.read_text() + "\nStaged draft.\n")
    case.git("add", "notes/free.md")
    free.write_text(free.read_text() + "\nUnstaged draft.\n")
    (case.root / "notes/new-draft.md").write_text(
        "---\ntype: Memory\ntitle: Draft\ndescription: Untracked\n---\nUntracked.\n")
    kept = {p: p.read_bytes() for p in [free, case.root / "notes/new-draft.md",
                                        *(case.root / "proposals").iterdir()]}
    staged, ledger, log, old = case.git("diff", "--cached"), case.read(LEDGER), case.read("log.md"), case.rev()
    call = case.move()
    out, attempt = case.run(call)
    assert (out["effect"], out["outcome"], out["settlement"]) == ("committed", "published", "settled"), out
    assert out["applied"] and len(out["applied"]) == 1 and not out["applied"][0].startswith(str(case.root))
    assert not any((case.base / "scratch").iterdir())
    main, epoch = case.refs()
    assert main == out["commit"] and case.rev("HEAD^") == old
    assert json.loads(case.git("cat-file", "blob", epoch))["commit"] == main
    intent = case.intent(attempt)
    assert (intent["phase"], intent["outcome"]) == ("settled", "published")
    # Proposals were pending on a ledger HEAD did not have: none of that is the plan's to replace.
    assert intent["memory"] == {"length": 0, "sha256": evolution.digest(b"")}
    assert intent["log"] == {"length": len(log), "sha256": evolution.digest(log)}
    assert len(json.dumps(intent)) < 1500 and "Two" not in json.dumps(intent)
    committed = case.git("show", f"HEAD:{LEDGER}")
    assert committed.count(b"\n") == 3 == committed.count(call["operation_id"].encode())
    assert ledger.count(b"\n") == 2 and case.read(LEDGER) == committed + ledger     # after it, once
    assert all(p.read_bytes() == data for p, data in kept.items())
    assert case.git("diff", "--cached") == staged
    assert case.read(f"{A}.md") is None and b"/core/deep/c.md" in case.read(f"{B}.md")
    assert case.status(attempt)["settlement"] == "settled"
    again, _ = case.run(call)       # the same plan ID never publishes twice
    assert "already used" in again["raised"] and not again["applied"] and case.refs() == (main, epoch)
    # The next publication, a merge, and an ordinary one in place still work on top.
    merge = dict(action="merge", source=C, destination=B, actor=ACTOR,
                 bases={C: case.sha(C), B: case.sha(B)}, operation_id=str(uuid.uuid4()))
    # (B links to C, so its link follows the text into B itself.)
    out, _ = case.run(merge)
    assert out["effect"] == "committed" and out["settlement"] == "settled", out
    assert case.status(attempt)["files"][f"{B}.md"] == "superseded"
    assert case.status(attempt)["effect"] == "committed"


def single_write_and_noop(case):
    call = dict(concept_id="notes/w", expect_sha256="absent", text="Fictional.", actor=ACTOR,
                operation_id=str(uuid.uuid4()))
    out, attempt = case.run(call)
    assert out["effect"] == "committed" and not out["replayed"]
    assert out["versions"] == {"notes/w": case.sha("notes/w")}
    assert case.status(attempt)["outcome"] == "published"
    refs = case.refs()
    out, attempt = case.run({**call, "expect_sha256": case.sha("notes/w"), "operation_id": str(uuid.uuid4())})
    assert out["effect"] == "no-op" and case.refs() == refs
    assert not (case.base / "host" / f"{attempt}.json").exists()


def killed_after_intent(case):
    """Killed between the intent and the refs. Only the fence makes it a nonpublication."""
    call, before, tree = case.split(), case.refs(), case.git("status", "--porcelain")
    out, attempt = case.run(call, "die")
    assert out is None and case.refs() == before and case.git("status", "--porcelain") == tree
    intent = case.intent(attempt)
    assert (intent["phase"], intent["outcome"]) == ("intent", "unknown")
    assert case.status(attempt)["effect"] == "uncertain"
    late = "\n".join(("start", f"update {publication.EPOCH} {intent['epoch']['new']} {intent['epoch']['old']}",
                      f"update refs/heads/main {intent['new']} {intent['old']}", "commit", ""))
    for _ in range(2):
        out = case.recover(attempt)
        assert (out["effect"], out["outcome"], out["receipts"]) == ("refused", "not-published", []), out
    assert case.intent(attempt)["outcome"] == "not-published"
    assert case.refs()[0] == before[0] and case.git("status", "--porcelain") == tree
    # The very transaction the dead writer was about to run arrives now, late.
    fenced = case.refs()
    assert subprocess.run(["git", "-C", str(case.root), "update-ref", "--stdin"], input=late.encode(),
                          capture_output=True).returncode != 0
    assert case.refs() == fenced
    # The same plan, staged again, and a new attempt. The first attempt stays not published.
    out, _ = case.run(call)
    assert out["effect"] == "committed"
    first = case.status(attempt)
    assert first["outcome"] == "not-published" and first["receipts"] == [case.rev()]


def overtaken_attempt(case):
    """Killed after the intent and never recovered; another attempt takes the epoch."""
    call = case.split()
    _, attempt = case.run(call, "die")
    other = dict(concept_id="notes/w", expect_sha256="absent", text="Other.", actor=ACTOR,
                 operation_id=str(uuid.uuid4()))
    assert case.run(other)[0]["effect"] == "committed"
    out = case.status(attempt)
    assert (out["outcome"], out["receipts"]) == ("not-published", [])


def late_child_lands(case):
    """The writer dies, its git child lives on and publishes later."""
    call, before = case.move(), case.refs()
    with case.held_at("reference-transaction", on_refs("prepared"), call) as (child, attempt, _):
        kill(child)
        for ask in (case.status, case.recover):
            out = ask(attempt)
            assert out["effect"] == "uncertain" and "review lock" in out["message"], out
        assert case.refs() == before
        case.release()
        quiet(case, attempt)
    out = case.status(attempt)
    assert (out["outcome"], out["settlement"]) == ("published", "pending"), out
    assert case.read(f"{A}.md") is not None and case.read(f"{C}.md") is None
    # Until the files follow, no direct write may build on them. A proposal may still be filed.
    between = proposals.write_direct(case.bundle, "notes/w", actor=ACTOR, expect_sha256="absent",
                                     text="Between.")
    assert between["effect"] == "uncertain" and "committed prefix is missing" in between["message"]
    ledger = case.read(LEDGER)
    filed = case.propose("Third")
    row = case.read(LEDGER)
    assert row.startswith(ledger) and len(row) > len(ledger)
    out = case.recover(attempt)
    assert (out["outcome"], out["settlement"]) == ("published", "settled"), out
    assert case.git("status", "--porcelain").split(b"\n")[:-1] == [
        b" M meta/memory.jsonl", b"?? proposals/"]
    assert case.recover(attempt)["settlement"] == "settled"
    assert row and case.read(LEDGER) == case.git("show", f"HEAD:{LEDGER}") + row and filed.exists()


def late_edits_survive(case):
    """After the refs, before the files: drafts, a staged edit and later appends arrive."""
    call = case.move()
    with case.held_at("reference-transaction", on_refs("committed"), call) as (child, attempt, _):
        kill(child)
        case.release()
        quiet(case, attempt)
    case.owner_unlocks()
    page, log = case.root / f"{B}.md", case.root / "log.md"
    draft = page.read_bytes() + b"\nEditor draft.\n"
    page.write_bytes(draft)
    source = case.root / f"{A}.md"
    original = source.read_bytes()
    source.write_bytes(original + b"\nStaged words.\n")
    case.git("add", f"{A}.md")
    staged = case.git("ls-files", "-s", "--", f"{A}.md")
    source.write_bytes(original)
    old_ledger = case.read(LEDGER)
    memory.record(case.bundle, "propose", actor=ACTOR, proposal="late", target="charter",
                  action="update", content_sha256="0" * 64)
    row = case.read(LEDGER)
    assert row.startswith(old_ledger) and row != old_ledger
    with open(log, "ab") as fh:
        fh.write(b"\n- owner: later line\n")
    out = case.recover(attempt)
    assert (out["outcome"], out["settlement"]) == ("published", "diverged"), out
    assert out["files"][f"{B}.md"] == "diverged" and page.read_bytes() == draft
    assert out["index"][f"{A}.md"] == "diverged" and case.git("ls-files", "-s", "--", f"{A}.md") == staged
    assert not source.exists() and case.read(f"{C}.md") == case.git("show", f"HEAD:{C}.md")
    assert case.git("ls-files", "-s", "--", f"{C}.md")
    assert case.read(LEDGER) == case.git("show", f"HEAD:{LEDGER}") + row
    assert case.read("log.md") == case.git("show", "HEAD:log.md") + b"\n- owner: later line\n"
    assert case.status(attempt)["settlement"] == "diverged"


def killed_while_settling(case):
    """Killed after the index went forward and before the ledger did."""
    _, attempt = case.run(case.split(), "die-at-ledger")
    out = case.status(attempt)
    assert out["settlement"] == "pending" and out["files"][LEDGER] == "old", out
    assert out["files"][f"{A}.md"] == "new" and set(out["index"].values()) == {"new"}
    # An unrelated owner commit in between does not strand it.
    case.owner_unlocks()
    (case.root / "notes/free.md").write_text("---\ntype: Memory\ntitle: F\ndescription: F\n---\nOwner.\n")
    case.git("commit", "-qm", "owner", "--", "notes/free.md")
    assert case.recover(attempt)["settlement"] == "settled"
    assert case.status(attempt)["commit"] == case.rev("HEAD^")


def killed_git_leaves_locks(case):
    """git itself is killed with its ref locks taken; its hook lives on. Held, never cleaned up."""
    call, before = case.split(), case.refs()
    with case.held_at("reference-transaction", on_refs("prepared"), call) as (child, attempt, pid):
        os.kill(pid, signal.SIGKILL)
        assert "review lock" in case.status(attempt)["message"]
        case.release()
        out = json.loads(child.communicate(timeout=30)[0])
    assert out["effect"] == "uncertain" and "fenced" in out["message"], out
    assert case.recover(attempt)["effect"] == "uncertain"
    assert case.refs() == before and (case.root / ".git/refs/heads/main.lock").exists()


def mixed_refs(case):
    """git killed between its two ref renames: the epoch moved, the branch did not."""
    if not shutil.which("strace"):
        return "SKIP: needs strace"
    lock = ".git/refs/heads/main.lock"
    wrap = ("strace", "-f", "-qq", "-o", "/dev/null", "-e", "trace=rename", "-P", lock,
            "-P", str(case.root / lock), "-e", "inject=rename:error=EIO:signal=SIGKILL")
    call, before = case.split(), case.refs()
    out, attempt = case.run(call, "", wrap)
    if out is None:
        return "SKIP: strace may not trace here"
    main, epoch = case.refs()
    assert main == before[0] and epoch == case.intent(attempt)["epoch"]["new"], (before, main, epoch, out)
    for seen in (out, case.status(attempt), case.recover(attempt)):
        assert seen["effect"] == "uncertain" and "mixed refs" in seen["message"], seen
    assert case.refs() == (main, epoch)
    again, _ = case.run({**call, "operation_id": str(uuid.uuid4())})
    assert again["effect"] == "uncertain" and "mixed refs" in again["message"], again
    # The other half: the branch has the commit, the epoch does not.
    other = Case(case.base / "other")
    call = other.split()
    _, attempt = other.run(call, "die")
    other.git("update-ref", "refs/heads/main", other.intent(attempt)["new"])
    for seen in (other.status(attempt), other.recover(attempt)):
        assert seen["effect"] == "uncertain" and "mixed refs" in seen["message"], seen


def refused_before_refs(case):
    """Every precondition that must stop a publication leaves refs, files and index alone."""
    def untouched(call, mode=""):
        before = case.refs(), case.git("ls-files", "-s"), case.git("status", "--porcelain")
        out, attempt = case.run(call, mode)
        assert "error" in out or "raised" in out, out
        assert before == (case.refs(), case.git("ls-files", "-s"), case.git("status", "--porcelain"))
        return out, attempt

    call = case.split()
    out, attempt = untouched(call, "refuse")
    assert out["error"] == "E_PUBLICATION_INTENT" and not (case.base / "host" / f"{attempt}.json").exists()
    page, clean = case.root / f"{A}.md", case.read(f"{A}.md")
    page.write_bytes(clean + b"\nStaged.\n")
    case.git("add", f"{A}.md")
    page.write_bytes(clean)
    assert "staged change" in untouched(call)[0]["raised"]
    case.git("reset", "-q", "--", f"{A}.md")
    page.write_bytes(clean + b"\nDraft.\n")
    assert "committed bytes" in untouched(call)[0]["message"]
    page.write_bytes(clean)
    ledger = case.read(LEDGER)
    memory.record(case.bundle, "accept", actor=ACTOR, proposal=None, target=A, action="update",
                  content_sha256="0" * 64)
    assert "uncommitted mutation" in untouched(call)[0]["message"]
    (case.root / LEDGER).write_bytes(ledger)
    # Retirement still looks at the live queue and drafts, which a clone does not have.
    case.git("checkout", "-q", "--", ".", ":!" + LEDGER)
    draft = case.root / "notes/linker.md"
    draft.write_text("---\ntype: Memory\ntitle: L\ndescription: L\n---\nSee [a](a.md).\n")
    assert "notes/linker links to" in untouched(case.move())[0]["raised"]
    draft.unlink()
    proposals.propose(case.bundle, evolution.minimal_metadata(A, "Edit."), "Edit.", A, "update",
                      "queue", actor=ACTOR)
    assert "open proposal" in untouched(case.move())[0]["raised"]


def changes_during_record(case):
    """The host may take its time: a draft then stops the refs, a later proposal row does not."""
    call, main, ledger = case.split(), case.rev(), case.read(LEDGER)
    out, attempt = case.run(call, "edit")
    assert out["outcome"] == "not-published" and "notes/a.md" in out["message"], out
    assert case.rev() == main and case.read(f"{A}.md").endswith(b"Editor draft.\n")
    assert case.read(LEDGER) == ledger and case.intent(attempt)["outcome"] == "not-published"
    case.git("restore", f"{A}.md")
    out, attempt = case.run(call, "file")
    assert out["settlement"] == "settled" and case.intent(attempt)["memory"]["length"] == 0, out
    committed = case.git("show", f"HEAD:{LEDGER}")
    assert case.read(LEDGER).startswith(committed + ledger) and b'"late"' not in committed
    assert case.read(LEDGER)[len(committed + ledger):].count(b'"late"') == 1


def intent_is_bound(case):
    """An altered intent is refused rather than answered."""
    call = case.split()
    _, attempt = case.run(call)
    intent = case.intent(attempt)
    zero = {"length": 0, "sha256": evolution.digest(b"")}
    for changed in ({**intent, "log": zero}, {**intent, "attempt": str(uuid.uuid4())}, {}):
        for ask in (publication.status, publication.recover):
            try:
                ask(case.bundle, changed)
            except ValueError:
                continue
            raise AssertionError("answered an intent it cannot verify")
    # A ledger cut inside the published rows is not "old plus later rows".
    whole = case.read(LEDGER)
    committed = case.git("show", f"HEAD:{LEDGER}")
    for cut in (committed[:-1], committed[:intent["memory"]["length"] + 9]):
        (case.root / LEDGER).write_bytes(cut)
        assert case.recover(attempt)["files"][LEDGER] == "diverged" and case.read(LEDGER) == cut


def cold_restart_before_refs(case):
    """Killed before the refs; the host restarts with its record only, and fences the attempt."""
    call, before, tree = case.move(), case.refs(), case.git("status", "--porcelain")
    _, attempt = case.run(call, "die")
    intent = case.intent(attempt)
    out = case.cold("status", attempt)
    assert out["effect"] == "uncertain" and "recover" in out["message"], out
    for _ in range(2):
        out = case.cold("recover", attempt)
        assert (out["outcome"], out["receipts"], out["recorded"]) == ("not-published", [], True), out
    assert case.intent(attempt)["phase"] == "fenced"
    assert case.refs()[0] == before[0] and case.git("status", "--porcelain") == tree
    late = "\n".join(("start", f"update {publication.EPOCH} {intent['epoch']['new']} {intent['epoch']['old']}",
                      f"update refs/heads/main {intent['new']} {intent['old']}", "commit", ""))
    fenced = case.refs()
    assert subprocess.run(["git", "-C", str(case.root), "update-ref", "--stdin"], input=late.encode(),
                          capture_output=True).returncode != 0
    assert case.refs() == fenced
    # A final record the refs contradict is held, not acted on.
    case.git("update-ref", "-d", publication.EPOCH)
    refs = case.refs()
    for out in (case.cold("status", attempt), case.cold("recover", attempt)):
        assert out["effect"] == "uncertain" and "recorded as not-published" in out["message"], out
    assert case.refs() == refs


def cold_restart_after_refs(case):
    """Every ordinary operation, killed after the refs: settled from the record alone."""
    def write(cid, base, text):
        return dict(concept_id=cid, expect_sha256=base, text=text, actor=ACTOR)

    def reorganize(action, source, destination, *also):
        bases = {cid: case.sha(cid) for cid in (source, destination, *also) if cid}
        if action == "delete":
            bases.pop(destination, None)
        return dict(action=action, source=source, destination=destination, bases=bases, actor=ACTOR)

    steps = (lambda: write("notes/w", "absent", "Fictional."),
             lambda: write("notes/w", case.sha("notes/w"), "Fictional, again."),
             case.split,
             lambda: reorganize("move", B, "notes/moved", A),
             lambda: reorganize("merge", C, "notes/w", A),
             lambda: reorganize("delete", "notes/moved", "notes/w", A),
             lambda: reorganize("delete", "notes/free", None))
    for number, step in enumerate(steps):
        case.propose(f"Step {number}")          # a pending row stays after the commit's
        call = {"operation_id": str(uuid.uuid4()), **step()}
        attempt = published_then_killed(case, call)
        main, warm = case.rev(), case.status(attempt)
        assert case.intent(attempt)["phase"] == "intent" and case.cold("status", attempt) == warm
        out = case.cold("recover", attempt)
        assert (out["outcome"], out["settlement"], out["commit"]) == ("published", "settled", main), out
        assert out["bases"] == case.status(attempt)["bases"] and case.rev() == main
        assert case.intent(attempt)["phase"] == "settled"
        changed = case.git("diff", "--name-only", "HEAD", "--", ".", ":!" + LEDGER)
        assert not changed and not case.git("diff", "--cached", "--name-only"), changed


def altered_intent_is_refused_cold(case):
    """Without a request, every field the plan covers is still checked, before and after the refs."""
    in_place = str(uuid.uuid4())
    done = proposals.write_direct(case.bundle, "notes/in-place", actor=ACTOR, expect_sha256="absent",
                                  text="In place.", operation_id=in_place)
    receipt = json.loads(case.git("show", f"HEAD:{LEDGER}").splitlines()[-1])["receipt"]

    def all_refused(attempt):
        intent, other = case.intent(attempt), str(uuid.uuid4())

        def rebound(**changed):
            """Altered, with the epoch made to match again; only the commit and plan can tell."""
            new = {**intent, **changed}
            oid = publication._epoch_oid(case.bundle, new, "published")
            return {**new, "epoch": {**new["epoch"], "new": oid}}
        altered = [{**intent, key: value} for key, value in (
            ("version", 1), ("version", True), ("attempt", other), ("operation_id", other),
            ("operation_id", None), ("request", "0" * 64), ("request", None), ("ref", "refs/heads/side"),
            ("old", intent["new"]), ("new", intent["old"]), ("plan", "0" * 64), ("phase", "done"),
            ("phase", "settled" if intent["phase"] == "intent" else "intent"), ("outcome", "not-published"),
            ("epoch", {**intent["epoch"], "old": "1" * 40}), ("extra", 1),
            *((key, {**intent[key], field: value}) for key in ("memory", "log")
              for field, value in (("length", 0), ("sha256", "0" * 64))))]
        altered += [{k: v for k, v in intent.items() if k != key} for key in intent]
        altered += [rebound(attempt=other), rebound(new=intent["old"]), rebound(new=done["commit"]),
                    rebound(new=done["commit"], operation_id=in_place),
                    rebound(new=done["commit"], operation_id=in_place, request=receipt["request"]), {}]
        before, refs = case.snapshot(), case.refs()
        for changed in altered:
            for ask in (publication.status, publication.recover):
                try:
                    out = ask(case.bundle, changed)
                except ValueError:
                    continue
                raise AssertionError(f"answered an altered intent: {changed} {out}")
        assert case.snapshot() == before and case.refs() == refs

    call = case.split()
    _, attempt = case.run(call, "die")
    all_refused(attempt)
    assert case.cold("recover", attempt)["outcome"] == "not-published"
    attempt = published_then_killed(case, call)
    all_refused(attempt)
    assert case.cold("recover", attempt)["settlement"] == "settled"
    all_refused(attempt)
    # The write in place is what it was: a receipt to find by request, a replay, no attempt.
    asked = evolution.write_request("notes/in-place", base="absent", actor=ACTOR, text="In place.")
    assert publication.operation_status(case.bundle, in_place, asked)["commit"] == done["commit"]


def cold_evidence_missing_or_ambiguous(case):
    """One object of the commit is gone, or a second commit claims the operation: held."""
    call = case.move()
    attempt = published_then_killed(case, call)

    def held(reason):
        before, refs = case.snapshot(), case.refs()
        for out in (case.cold("status", attempt), publication.recover(case.bundle, case.intent(attempt))):
            assert out["effect"] == "uncertain" and reason in out["message"], out
        assert case.snapshot() == before and case.refs() == refs

    for name in (f"HEAD:{LEDGER}", f"HEAD:{C}.md", "HEAD^{tree}", f"HEAD^:{A}.md"):
        oid = case.rev(name)
        loose = case.root / ".git/objects" / oid[:2] / oid[2:]
        aside = case.base / "aside"
        loose.rename(aside)
        held("damaged")
        aside.rename(loose)
    assert case.cold("status", attempt)["settlement"] == "pending"
    main = case.rev()
    case.git("commit", "-q", "--allow-empty", "--only", "-m", f"copy\n\nOkfy-Operation: {call['operation_id']}")
    held("ambiguous receipt history")
    case.git("update-ref", "refs/heads/main", main)
    assert case.cold("recover", attempt)["settlement"] == "settled"


def published_then_killed(case, call):
    """The state both blockers start from: the refs have moved, no file has."""
    with case.held_at("reference-transaction", on_refs("committed"), call) as (child, attempt, _):
        kill(child)
        case.release()
        quiet(case, attempt)
    assert case.status(attempt)["settlement"] == "pending"
    return attempt


def owner_verbs(case):
    """Every public verb that ends in a commit of the whole index, with arguments that are valid."""
    b, free = case.bundle, "notes/free"

    def migrate():
        with contextlib.redirect_stdout(io.StringIO()):
            cmd_migrate(argparse.Namespace(bundle=case.root, mcmd="ids"))
    return {
        "ledger add": lambda: ledger.add_row(b, "r1", "s1", ["in"], "p1", ["out"], "ok"),
        "dissent add": lambda: dissent.add_row(b, "r1", free, ["d1", "d2"], "claim", "anchor", "split"),
        "dissent waive": lambda: dissent.waive(b, free, "fictional reason"),
        "eval run": lambda: evaluation.eval_run(b),
        "eval verdict": lambda: evaluation.eval_verdict(b, "latest", 0, "llm", "pass", "fits"),
        "stale": lambda: proposals.set_stale(b, free, "fictional reason"),
        "stale --clear": lambda: proposals.clear_stale(b, free),
        "refine": lambda: proposals.refine(b, free, (case.root / f"{free}.md").read_text() + "\nMore.\n"),
        "dismiss": lambda: proposals.dismiss(b, "charter", "no action"),
        "migrate ids": migrate,
    }


def provision_owner_verbs(case):
    """What the verbs above need to exist: a test query and a standing rejection."""
    purpose = case.root / "meta/purpose.md"
    meta, body = frontmatter.parse(purpose.read_text())
    meta["test_queries"] = ["unrelated"]
    purpose.write_text(frontmatter.serialize(meta, body))
    case.git("commit", "-qm", "fictional test query", "--", "meta/purpose.md")


def owner_verbs_during_settlement(case):
    """A killed publication: each verb refuses and changes nothing. Settled: each works, and the
    published pages and receipts stay. Once with a ledger never committed before, once with one."""
    provision_owner_verbs(case)
    verbs = owner_verbs(case)
    failed = []

    def all_refuse(attempt):
        for name, verb in verbs.items():
            before, main = case.snapshot(), case.rev()
            try:
                verb()
                said = "committed"
            except Exception as exc:
                said = str(exc)
            if "E_LEDGER_REWRITTEN" not in said or case.snapshot() != before or case.rev() != main:
                failed.append(f"{name}: {said[:60]!r}")
        # The backstop, for a caller that made no entry check. Nothing is staged.
        before = case.snapshot()
        (case.root / "meta/extra.json").write_text("{}")
        try:
            proposals._commit(case.bundle, ["meta/extra.json"], "fictional")
            failed.append("_commit")
        except ValueError as exc:
            assert "E_LEDGER_REWRITTEN" in str(exc)
        (case.root / "meta/extra.json").unlink()
        assert not failed, failed
        assert case.snapshot() == before
        assert case.recover(attempt)["settlement"] == "settled"

    call = case.split()
    assert not case.git("ls-files", "--", LEDGER)
    attempt = published_then_killed(case, call)
    all_refuse(attempt)
    assert case.git("ls-files", "--", LEDGER)
    queued = next((case.root / "proposals").glob("*.md"))
    proposals.reject(case.bundle, f"proposals/{queued.stem}", "fictional", as_actor="human:fixture")
    second = dict(concept_id="notes/w", expect_sha256="absent", text="Second.", actor=ACTOR,
                  operation_id=str(uuid.uuid4()))
    all_refuse(published_then_killed(case, second))
    for name, verb in verbs.items():
        main = case.rev()
        verb()
        assert case.rev("HEAD^") == main, name
        assert case.status(attempt)["settlement"] == "settled", name
    assert case.read(f"{C}.md") == case.git("show", f"HEAD:{C}.md")
    assert publication.recover(case.bundle, case.intent(attempt))["effect"] == "committed"


def restore(case, *rels):
    """What the ledger refusal's repair says: HEAD's version, in the file and in the index."""
    for rel in rels:
        (case.root / rel).write_bytes(case.git("show", f"HEAD:{rel}"))
        case.git("add", "--", rel)


def restored_ledger_is_not_settled(case):
    """The ledger is put back by hand over a killed publication. Its check passes again, but the
    index still holds the old pages: nothing may commit that index until recover moved it."""
    provision_owner_verbs(case)
    b, free = case.bundle, case.root / "notes/free.md"
    queued = [f"proposals/{path.stem}" for path in (case.root / "proposals").glob("*.md")]
    verbs = {"reject": lambda: proposals.reject(b, queued[0], "fictional", as_actor="human:fixture"),
             **owner_verbs(case),
             "accept": lambda: proposals.accept(b, queued[0], as_actor="human:fixture"),
             "_commit": lambda: proposals._commit(b, ["notes/free.md"], "fictional")}
    call = case.move()
    attempt = published_then_killed(case, call)
    published = case.rev()
    case.owner_unlocks()
    free.write_text(free.read_text() + "\nStaged draft.\n")
    case.git("add", "notes/free.md")
    staged = case.git("ls-files", "-s", "--", "notes/free.md")
    free.write_text(free.read_text() + "\nUnstaged draft.\n")
    draft = free.read_bytes()

    def all_refuse():
        failed = []
        for name, verb in verbs.items():
            before, refs = case.snapshot(), case.refs()
            try:
                verb()
                said = "committed"
            except Exception as exc:
                said = str(exc)
            if "E_PUBLICATION_PENDING" not in said or "publication.recover" not in said \
                    or attempt not in said or case.snapshot() != before or case.refs() != refs:
                failed.append(f"{name}: {said[:60]!r}, A back: "
                              f"{f'{A}.md'.encode() in case.git('ls-tree', '-r', '--name-only', 'HEAD')}, "
                              f"status {case.status(attempt)['settlement']}")
                case.git("reset", "-q", "--soft", published)
        assert not failed, "\n".join(failed)

    try:
        verbs["reject"]()
        raise AssertionError("a pending publication did not refuse")
    except ValueError as exc:       # the refusal that used to suggest the restore below
        assert "E_LEDGER_REWRITTEN" in str(exc) and "publication.recover" in str(exc), exc
    restore(case, LEDGER)
    all_refuse()
    restore(case, "log.md")
    all_refuse()
    # Nor may another publication replace the epoch that names the unsettled one.
    before, refs = case.snapshot(), case.refs()
    out, _ = case.run(dict(concept_id="notes/w", expect_sha256="absent", text="Other.", actor=ACTOR,
                           operation_id=str(uuid.uuid4())))
    assert "E_PUBLICATION_PENDING" in out.get("raised", "") and not out["applied"], out
    assert case.snapshot() == before and case.refs() == refs
    # An owner's own commit in between does not hide it.
    case.git("commit", "-qm", "owner", "--allow-empty", "--only")
    published = case.rev()
    all_refuse()
    assert case.recover(attempt)["settlement"] == "settled"
    assert case.git("ls-files", "-s", "--", "notes/free.md") == staged and free.read_bytes() == draft
    case.git("reset", "-q", "--", "notes/free.md")
    del verbs["accept"], verbs["_commit"]      # the proposal and the draft are gone by then
    for name, verb in verbs.items():
        main = case.rev()
        verb()
        assert case.rev("HEAD^") == main, name
        assert case.status(attempt)["settlement"] == "settled", name
    assert case.read(f"{A}.md") is None and case.read(f"{C}.md") == case.git("show", f"HEAD:{C}.md")


def settled_publication_blocks_nothing(case):
    """After a settled one: drafts, a later version, a page taken back by its owner, a reset with
    the commit pruned. Only a page staged at exactly its old bytes asks for a commit of its own."""
    call = dict(concept_id=B, expect_sha256=case.sha(B), text="New text.", actor=ACTOR,
                operation_id=str(uuid.uuid4()))
    page, old = case.root / f"{B}.md", case.read(f"{B}.md")
    out, attempt = case.run(call)
    assert out["settlement"] == "settled"
    count = iter(range(99))

    def add():
        main = case.rev()
        ledger.add_row(case.bundle, "r1", f"s{next(count)}", ["in"], "p1", ["out"], "ok")
        assert case.rev("HEAD^") == main

    page.write_bytes(old)                       # an unstaged draft, even of the old bytes
    add()
    assert page.read_bytes() == old and case.git("show", f"HEAD:{B}.md") != old
    page.write_bytes(old + b"\nReworked.\n")    # a staged edit rides along, as it always did
    case.git("add", f"{B}.md")
    add()
    assert case.git("show", f"HEAD:{B}.md") == page.read_bytes()
    assert case.status(attempt)["files"][f"{B}.md"] == "superseded"

    call.update(expect_sha256=case.sha(B), operation_id=str(uuid.uuid4()))
    old = page.read_bytes()
    out, attempt = case.run(call)
    assert out["settlement"] == "settled"
    page.write_bytes(old)
    case.git("add", f"{B}.md")
    before = case.snapshot()
    try:
        add()
        raise AssertionError("an old page in the index was committed")
    except ValueError as exc:
        assert "E_PUBLICATION_PENDING" in str(exc) and f"{B}.md" in str(exc), exc
        assert "do not recover" in str(exc) and "deliberate undo" in str(exc), exc
    assert case.snapshot() == before
    # The attempt is settled, so recover does not take the undo away, however often it is asked.
    for _ in range(2):
        for out in (case.recover(attempt), case.cold("recover", attempt), case.status(attempt)):
            assert (out["settlement"], out["index"][f"{B}.md"]) == ("diverged", "old"), out
        assert case.snapshot() == before and case.intent(attempt)["phase"] == "diverged"
    case.git("commit", "-qm", "owner takes it back", "--", f"{B}.md")
    add()
    assert case.git("show", f"HEAD:{B}.md") == old

    call.update(operation_id=str(uuid.uuid4()))
    out, _ = case.run(call)
    proposals.refine(case.bundle, B, old.decode())      # the sanctioned way back
    assert case.git("show", f"HEAD:{B}.md") == old
    case.git("reset", "-q", "--hard", f"{out['commit']}^")
    add()
    case.git("reflog", "expire", "--expire=now", "--all")
    case.git("update-ref", "-d", "ORIG_HEAD")
    case.git("prune", "--expire=now")
    assert not case.rev(f"{out['commit']}^{{commit}}")
    add()


def owner_verbs_wait_for_a_publication(case):
    """A healthy writer between its refs and its files: a verb waits, then builds on the result."""
    provision_owner_verbs(case)
    for name in ("ledger add", "dissent add", "eval run", "stale", "refine", "migrate ids"):
        call = dict(concept_id=f"notes/{name.replace(' ', '-')}", expect_sha256="absent", text=name,
                    actor=ACTOR, operation_id=str(uuid.uuid4()))
        with ThreadPoolExecutor(1) as pool:
            with case.held_at("reference-transaction", on_refs("committed"), call) as (child, attempt, _):
                main = case.rev()
                done = pool.submit(owner_verbs(case)[name])
                time.sleep(0.4)
                early = done.done()
                case.release()
                out = json.loads(child.communicate(timeout=30)[0])
            done.result(timeout=30)
        assert not early, f"{name} did not wait"
        assert out["settlement"] == "settled" and out["commit"] == main == case.rev("HEAD^"), (name, out)
        assert case.status(attempt)["settlement"] == "settled", name


def lost_receipts_are_reported(case):
    """The owner commits the whole old index by hand over a pending publication, by plain git."""
    call = case.move()
    attempt = published_then_killed(case, call)
    case.owner_unlocks()
    case.git("commit", "-qm", "owner, by hand")
    assert LEDGER.encode() not in case.git("ls-tree", "-r", "--name-only", "HEAD")
    main, tree = case.rev(), case.git("status", "--porcelain")
    pages = {rel: case.read(rel) for rel in (f"{A}.md", f"{B}.md", LEDGER, "log.md")}
    for out in (case.status(attempt), case.recover(attempt), case.status(attempt)):
        assert (out["outcome"], out["settlement"]) == ("published", "diverged"), out
        assert out["files"][LEDGER] == "lost" and out["files"][f"{A}.md"] == "superseded", out
    assert case.intent(attempt)["phase"] == "diverged"
    assert case.rev() == main and case.git("status", "--porcelain") == tree
    assert all(case.read(rel) == data for rel, data in pages.items())


def unresolved_merge_refuses(case):
    """Unmerged entries, a merge resolved but not committed, and one that starts during record()."""
    free = case.root / "notes/free.md"
    text = free.read_text()
    case.git("checkout", "-qb", "side")
    free.write_text(text + "\nSide.\n")
    case.git("commit", "-qm", "side", "--", "notes/free.md")
    case.git("checkout", "-q", "main")
    free.write_text(text + "\nMain.\n")
    case.git("commit", "-qm", "main", "--", "notes/free.md")
    call = case.split()

    def refused():
        before, refs = case.snapshot(), case.refs()
        out, attempt = case.run(call)
        assert "merge is in progress" in out.get("raised", ""), out
        assert not out["applied"] and not any((case.base / "scratch").iterdir())
        assert not (case.base / "host" / f"{attempt}.json").exists()
        assert case.snapshot() == before and case.refs() == refs

    case.git("merge", "-q", "side", check=False)
    assert case.git("ls-files", "-u")
    refused()
    free.write_text(text + "\nBoth.\n")
    case.git("add", "notes/free.md")
    assert not case.git("ls-files", "-u")
    refused()
    case.git("merge", "--abort")
    main, ledger_bytes = case.rev(), case.read(LEDGER)
    out, attempt = case.run(call, "merge")
    assert out["outcome"] == "not-published" and "merge is in progress" in out["message"], out
    assert case.rev() == main and case.git("ls-files", "-u") and case.read(LEDGER) == ledger_bytes
    free.write_text(text + "\nBoth.\n")
    case.git("add", "notes/free.md")
    case.git("commit", "-qm", "merged")
    assert len(case.git("rev-list", "--parents", "-1", "HEAD").split()) == 3
    out, _ = case.run(call)
    assert out["effect"] == "committed" and out["settlement"] == "settled", out


def prune(case, attempt):
    case.git("prune", "--expire=now")
    assert not case.rev(case.intent(attempt)["new"] + "^{commit}")


def held_cold(case, attempt, reason):
    """Status and recover both hold for this reason and change nothing."""
    before, refs = case.snapshot(), case.refs()
    for out in (case.cold("status", attempt), publication.recover(case.bundle, case.intent(attempt))):
        assert (out["effect"], out["outcome"]) == ("uncertain", "unknown"), out
        assert reason in out["message"], (reason, out)
    assert case.snapshot() == before and case.refs() == refs


def other_write(case, **more):
    return dict(concept_id=f"notes/{uuid.uuid4().hex}", expect_sha256="absent", text="Other.",
                actor=ACTOR, operation_id=str(uuid.uuid4()), **more)


def pruned_attempt_is_closed_by_refs(case):
    """git pruned the commit of an attempt that did not publish. Unmoved refs, or its own fence,
    or another attempt in its place, prove that; the missing commit does not."""
    call = case.split()

    def closed(attempt):
        main, tree = case.rev(), case.git("status", "--porcelain")
        for _ in range(2):
            out = case.cold("recover", attempt)
            assert (out["outcome"], out["receipts"], out["recorded"]) == ("not-published", [], True), out
        assert case.status(attempt)["outcome"] == "not-published"
        assert case.intent(attempt)["phase"] == "fenced"
        assert case.rev() == main and case.git("status", "--porcelain") == tree     # nothing overlaid

    _, first = case.run(call, "die")
    prune(case, first)
    out = case.cold("status", first)
    assert out["effect"] == "uncertain" and "recover() settles" in out["message"], out
    assert "SAME" in out["way_out"]
    # What can still be checked is checked.
    try:
        publication.recover(case.bundle, {**case.intent(first), "attempt": str(uuid.uuid4())})
        raise AssertionError("answered an intent it cannot verify")
    except ValueError:
        pass
    # A leftover lock of a killed git: the fence cannot be made, so nothing is concluded.
    lock = case.root / ".git/refs/heads/main.lock"
    lock.touch()
    out = case.cold("recover", first)
    assert out["effect"] == "uncertain" and "could not be fenced" in out["message"], out
    lock.unlink()
    closed(first)
    prune(case, first)          # its fence is what the epoch ref names, so it stays
    closed(first)
    # The branch went on without it: by an owner's commit, a write in place and a merge.
    _, advanced = case.run(call, "die")
    case.git("commit", "-q", "--allow-empty", "--only", "-m", "owner")
    write = other_write(case)
    assert proposals.write_direct(case.bundle, write.pop("concept_id"), **write)["effect"] == "committed"
    case.git("checkout", "-qb", "side", "HEAD^")
    case.git("commit", "-q", "--allow-empty", "-m", "side")
    case.git("checkout", "-q", "main")
    case.git("merge", "-q", "--no-ff", "-m", "merged", "side")
    prune(case, advanced)
    closed(advanced)
    # Another attempt took its epoch.
    _, overtaken = case.run(call, "die")
    assert case.run(other_write(case))[0]["effect"] == "committed"
    prune(case, overtaken)
    closed(overtaken)
    # The advice given: the same steps, the same plan_id, a new attempt. It lands once.
    out, _ = case.run(call)
    assert out["effect"] == "committed" and out["settlement"] == "settled", out
    again, _ = case.run(call)
    assert "already used" in again["raised"] and case.rev() == out["commit"]
    # The operation is on the branch now, so a commit that is gone may have been a copy of it.
    held_cold(case, overtaken, "contradictory evidence")


def missing_commit_proves_nothing(case):
    """Published, mixed, damaged or incomplete: a commit that cannot be read is never enough."""
    count = iter(range(99))

    def fresh():
        other = Case(case.base / f"other{next(count)}")
        return other, other.split()

    def loose(other, name):
        oid = other.rev(name)
        return other.root / ".git/objects" / oid[:2] / oid[2:]

    # Published, with or without a later commit, then the commit is lost; a commit-graph still
    # lists it, so a walk that trusts the graph would succeed.
    other, call = fresh()
    attempt = published_then_killed(other, call)
    new = loose(other, "HEAD")
    aside = other.base / "aside"
    new.rename(aside)
    held_cold(other, attempt, "damaged: branch and epoch say published")
    aside.rename(new)
    other.git("commit", "-q", "--allow-empty", "--only", "-m", "owner")
    other.git("commit-graph", "write", "--reachable")
    new.rename(aside)
    held_cold(other, attempt, "damaged: git cannot read the branch's complete history")
    # The same with the epoch put back by hand: the branch alone must still tell.
    intent = other.intent(attempt)
    other.git("update-ref", "-d", publication.EPOCH)
    assert intent["epoch"]["old"].strip("0") == ""
    held_cold(other, attempt, "damaged: git cannot read the branch's complete history")
    # Reset away as well: only the branch's reflog remembers.
    other.git("update-ref", "refs/heads/main", intent["old"])
    held_cold(other, attempt, "contradictory evidence")

    # Mixed refs, each half.
    other, call = fresh()
    _, attempt = other.run(call, "die")
    intent = other.intent(attempt)
    new, aside = loose(other, intent["new"]), other.base / "aside"
    other.git("update-ref", "refs/heads/main", intent["new"])
    new.rename(aside)
    held_cold(other, attempt, "mixed refs: the branch names")
    aside.rename(new)
    other, call = fresh()
    _, attempt = other.run(call, "die")
    other.git("update-ref", publication.EPOCH, other.intent(attempt)["epoch"]["new"])
    prune(other, attempt)
    held_cold(other, attempt, "mixed refs: the epoch says published")

    # Present but corrupt; a missing base; a cut history; the operation in place under the same id.
    other, call = fresh()
    _, attempt = other.run(call, "die")
    new = loose(other, other.intent(attempt)["new"])
    good = new.read_bytes()
    new.chmod(0o644)
    for bad in (b"garbage", b""):
        new.write_bytes(bad)
        held_cold(other, attempt, "damaged: git has the intent's commit")
    new.write_bytes(good)
    prune(other, attempt)
    other.git("commit", "-q", "--allow-empty", "--only", "-m", "owner")
    base, aside = loose(other, "HEAD^"), other.base / "aside"
    base.rename(aside)
    held_cold(other, attempt, "missing prerequisite")
    aside.rename(base)
    (other.root / ".git/shallow").write_text(other.rev() + "\n")
    held_cold(other, attempt, "missing prerequisite")
    (other.root / ".git/shallow").unlink()
    evolution.reorganize(other.bundle, **call)
    held_cold(other, attempt, "contradictory evidence")

    # A git child outlives the writer while its commit is pruned: held, and then it still lands.
    other, call = fresh()
    with other.held_at("reference-transaction", on_refs("prepared"), call) as (child, attempt, _):
        kill(child)
        prune(other, attempt)
        held_cold(other, attempt, "review lock")
        other.release()
        quiet(other, attempt)
    assert other.refs() == (other.intent(attempt)["new"], other.intent(attempt)["epoch"]["new"])
    held_cold(other, attempt, "damaged: branch and epoch say published")


def refs_that_move_during_the_decision(case):
    """The branch moves after the look and before the fence: the fence fails, nothing is concluded."""
    call = case.split()
    _, attempt = case.run(call, "die")
    prune(case, attempt)
    real, epoch = publication._epoch_oid, case.refs()[1]

    def meanwhile(bundle, intent, outcome, *, write=False):
        if write:
            # By refs alone: recover holds the index, so no `git commit` gets in between.
            new = case.git("commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "owner, just now")
            case.git("update-ref", "refs/heads/main", new.decode().strip())
        return real(bundle, intent, outcome, write=write)
    publication._epoch_oid = meanwhile
    try:
        out = publication.recover(case.bundle, case.intent(attempt))
    finally:
        publication._epoch_oid = real
    assert out["effect"] == "uncertain" and "could not be fenced" in out["message"], out
    assert case.refs()[1] == epoch
    assert case.cold("recover", attempt)["outcome"] == "not-published"


def history_moved_off_first_parent(case):
    """The documented limits: a reset, or a merge that makes the commit a second parent, is held
    until the first-parent line has the commit again. Writes in place still work."""
    call = case.split()
    out, attempt = case.run(call)
    published, base = out["commit"], case.rev("HEAD^")

    def held():
        refs = case.refs()
        write = dict(concept_id="notes/w", expect_sha256="absent", text="Other.", actor=ACTOR,
                     operation_id=str(uuid.uuid4()))
        for seen in (case.status(attempt), case.recover(attempt), case.run(write)[0]):
            assert seen["effect"] == "uncertain" and "first-parent" in seen["message"], seen
        assert case.refs() == refs

    case.git("reset", "-q", "--hard", base)
    held()
    in_place = proposals.write_direct(case.bundle, "notes/in-place", actor=ACTOR,
                                      expect_sha256="absent", text="In place.")
    assert in_place["effect"] == "committed"
    case.git("reset", "-q", "--hard", published)
    assert case.status(attempt)["settlement"] == "settled"
    # As after a pull request merge: the commit is an ancestor, by the second parent.
    case.git("checkout", "-qb", "upstream", base)
    case.git("commit", "-q", "--allow-empty", "-m", "upstream")
    case.git("merge", "-q", "--no-ff", "-m", "pull request", "main")
    case.git("checkout", "-q", "main")
    case.git("merge", "-q", "--ff-only", "upstream")
    assert published in case.git("rev-list", "HEAD").decode() and case.rev("HEAD^2") == published
    held()
    # The same merge made from the published side keeps the line.
    case.git("reset", "-q", "--hard", published)
    case.git("merge", "-q", "--no-ff", "-m", "merge upstream here", "upstream^")
    assert case.status(attempt)["settlement"] == "settled"
    write = dict(concept_id="notes/w", expect_sha256="absent", text="Other.", actor=ACTOR,
                 operation_id=str(uuid.uuid4()))
    assert case.run(write)[0]["settlement"] == "settled"


def broken_policy_is_repairable(case):
    """The owner verbs' lock does not ask for a valid `direct` block: refine repairs one."""
    purpose = case.root / "meta/purpose.md"
    good = purpose.read_text()
    meta, body = frontmatter.parse(good)
    meta["direct"] = "broken"
    purpose.write_text(frontmatter.serialize(meta, body))
    case.git("commit", "-qm", "broken", "--", "meta/purpose.md")
    proposals.refine(case.bundle, "meta/purpose", good)
    assert purpose.read_text() == good and not case.git("diff", "HEAD", "--", "meta/purpose.md")


CHECKS = (published_with_drafts_and_proposals, single_write_and_noop, killed_after_intent,
          overtaken_attempt, late_child_lands, late_edits_survive, killed_while_settling,
          killed_git_leaves_locks, mixed_refs, refused_before_refs, changes_during_record,
          intent_is_bound, cold_restart_before_refs, cold_restart_after_refs,
          altered_intent_is_refused_cold, cold_evidence_missing_or_ambiguous, owner_verbs_during_settlement, restored_ledger_is_not_settled,
          settled_publication_blocks_nothing, owner_verbs_wait_for_a_publication,
          lost_receipts_are_reported, unresolved_merge_refuses, pruned_attempt_is_closed_by_refs,
          missing_commit_proves_nothing, refs_that_move_during_the_decision,
          history_moved_off_first_parent, broken_policy_is_repairable)


def main(scratch):
    """Each check has its own bundle and process, so a few run at a time."""
    def one(check):
        done = subprocess.run([sys.executable, str(HERE), "--check", check.__name__, scratch],
                              capture_output=True, text=True, timeout=120)
        said = (done.stdout.strip() or "FAILED") if done.returncode == 0 else "FAILED"
        print(f"{check.__name__}: {said}" + (f"\n{done.stderr}" if said == "FAILED" else ""), flush=True)
        return said
    with ThreadPoolExecutor(min(4, os.cpu_count() or 1)) as pool:
        said = list(pool.map(one, CHECKS))
    failed, skipped = said.count("FAILED"), sum(s.startswith("SKIP") for s in said)
    print(f"{len(CHECKS) - failed - skipped} passed, {failed} failed, {skipped} skipped")
    return 1 if failed else 0


if __name__ == "__main__":
    if sys.argv[1] == "--writer":
        writer(*sys.argv[2:])
    elif sys.argv[1] == "--cold":
        cold(*sys.argv[2:])
    elif sys.argv[1] == "--check":
        name, where = sys.argv[2:]
        print(globals()[name](Case(Path(where) / name)) or "ok")
    else:
        sys.exit(main(sys.argv[1]))
