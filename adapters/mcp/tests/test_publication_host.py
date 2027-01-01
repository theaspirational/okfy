"""The private publication host, against the real `serve` process over raw stdio lines.

    PYTHONPATH=core/src:adapters/mcp/src python3 -m unittest adapters/mcp/tests/test_publication_host.py

No SDK client: the test plays the host, so it decides what every answer looks like and when it
comes. Fictional bundle only. What a plan does is `test_plan.py`'s subject; here it is the wire."""
import contextlib
import json
import os
import queue
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from okfy import evolution, frontmatter
from okfy.gitenv import run_git
from okfy.init import init_bundle

KILL = getattr(signal, "SIGKILL", signal.SIGTERM)      # Windows: os.kill ends the process with it, as its exit code

ACTOR = "fixture/1"
STORED = {"result": {"stored": True}}
DENIED = {"error": {"code": -32000, "message": "denied"}}
PLAN_TOOLS = {"okfy_plan_begin", "okfy_plan_publish", "okfy_plan_discard", "okfy_publication_status",
              "okfy_publication_recover", "okfy_publication_ledger", "okfy_publication_salvage",
              "okfy_publication_reconcile", "okfy_publication_rebase"}
STAGED = {"okfy_write", "okfy_reorganize", "okfy_show", "okfy_links"}
# `main` with a short time limit; everything else as installed.
SHORT = ("import sys; from okfy_mcp import publication_host as h; h.RECORD_SECONDS = 1; "
         "from okfy_mcp.__main__ import main; sys.exit(main())")


def git(root, *args):
    return run_git(root, *args, capture_output=True, check=True, text=True).stdout


def refs(root):
    return git(root, "for-each-ref", "--format=%(refname) %(objectname)")


def sha(root, cid):
    return evolution.digest((root / f"{cid}.md").read_bytes())


def fresh():
    return str(uuid.uuid4())


def files(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and p.relative_to(root).parts[0] not in (".git", ".okfy-cache")}


class Client:
    def __init__(self, root, *, private=True, short=False, env=None):
        env = {**os.environ, **(env or {})}
        env.pop("OKFY_PUBLICATION_SCRATCH", None)
        if private:
            env["OKFY_PUBLICATION_SCRATCH"] = str(root.parent / "scratch")
        run = ["-c", SHORT] if short else ["-m", "okfy_mcp"]
        self.proc = subprocess.Popen([sys.executable, *run, "serve", str(root)], env=env, text=True,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)
        self.inbox, self.ids, self.answers, self.asked = queue.Queue(), 100, {}, []
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        self.wait(self.send("initialize", protocolVersion="2025-06-18", capabilities={},
                            clientInfo={"name": "fixture", "version": "1"}))
        self.line({"method": "notifications/initialized"})

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.proc.kill()
        self.proc.wait()
        self._reader.join(timeout=10)
        self.proc.stdout.close()
        with contextlib.suppress(BrokenPipeError):
            self.proc.stdin.close()

    def _read(self):
        for line in self.proc.stdout:
            self.inbox.put(json.loads(line))

    def line(self, message):
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.proc.stdin.flush()

    def send(self, method, **params):
        self.ids += 1
        self.line({"id": self.ids, "method": method, "params": params})
        return self.ids

    def _next(self):
        try:
            message = self.inbox.get(timeout=10)
        except queue.Empty:
            raise AssertionError(f"nothing more from the server; unread: {self.answers}") from None
        if "method" not in message:
            self.answers[message["id"]] = message
        elif "id" in message:
            self.asked.append(message)

    def wait(self, ident):
        while ident not in self.answers:
            self._next()
        return self.answers.pop(ident)

    def request(self):
        """The server's next request to the host."""
        while not self.asked:
            self._next()
        return self.asked.pop(0)

    def tools(self):
        return {t["name"]: t for t in self.wait(self.send("tools/list"))["result"]["tools"]}

    def start(self, name, **arguments):
        return self.send("tools/call", name=name, arguments=arguments)

    def result(self, ident):
        result = self.wait(ident)["result"]
        assert not result.get("isError"), result
        return json.loads(result["content"][0]["text"])

    def call(self, name, **arguments):
        return self.result(self.start(name, **arguments))

    def close(self):
        """End of input, as when the host ends."""
        self.proc.stdin.close()
        self.proc.wait(timeout=15)

    def begin(self, plan_id=None, **more):
        """An open plan with its id kept, for `step` and `publish`."""
        self.plan, self.steps = plan_id or fresh(), []
        out = self.call("okfy_plan_begin", plan_id=self.plan, actor=ACTOR, **more)
        assert out["effect"] == "open", out
        return out

    def step(self, tool, **arguments):
        arguments = {"actor": ACTOR, "operation_id": fresh(), "plan_id": self.plan, **arguments}
        out = self.call(tool, **arguments)
        if "error" not in out:
            self.steps.append(arguments["operation_id"])
        return out

    def publish(self):
        return self.start("okfy_plan_publish", plan_id=self.plan, steps=self.steps)

    def answer(self, command, reply):
        """Answers the server's next request, which must be `command`; returns what it carried."""
        asked = self.request()
        assert asked["method"] == command, asked
        self.line({"id": asked["id"], **reply})
        (value,) = asked["params"].values()
        return value

    def ready(self):
        """Opens an attempt, as a host does; returns (attempt, announcement)."""
        attempt = fresh()
        return attempt, self.answer("okfy/publication-ready", {"result": {"attempt": attempt}})


class Host(unittest.TestCase):
    def setUp(self):
        made = tempfile.TemporaryDirectory(prefix="okfy-host-test-")
        self.addCleanup(made.cleanup)
        self.base = Path(made.name).resolve()
        env = {"HOME": str(self.base), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        for role in ("AUTHOR", "COMMITTER"):
            env[f"GIT_{role}_NAME"], env[f"GIT_{role}_EMAIL"] = "Fixture", "fixture@example.invalid"
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        (self.base / "empty").mkdir()
        self.scratch = self.base / "scratch"
        self.scratch.mkdir(mode=0o700)
        self.root = root = init_bundle(self.base / "memory", self.base / "empty")
        purpose = root / "meta/purpose.md"
        meta, body = frontmatter.parse(purpose.read_text())
        meta["direct"] = {"prefixes": ["notes/", "core/"], "proposal_only": ["dna"]}
        purpose.write_text(frontmatter.serialize(meta, body))
        for cid, text in (("dna", "Operator provisioned."), ("notes/a", "One."), ("notes/b", "See [a](a.md)."),
                          ("core/c", "Core.")):
            (root / f"{cid}.md").parent.mkdir(exist_ok=True)
            (root / f"{cid}.md").write_text(frontmatter.serialize(evolution.minimal_metadata(cid, text), text))
        git(root, "branch", "-M", "main")
        git(root, "add", "-A")
        git(root, "commit", "-qm", "operator provisioning")

    def staged(self, client, cid="notes/a", text="Changed."):
        """One staged step in a new plan."""
        client.begin()
        out = client.step("okfy_write", concept_id=cid, expect_sha256=sha(self.root, cid), content=text)
        self.assertEqual(out["effect"], "staged", out)
        return out

    def recovered(self, client, intent):
        """`recover`, as long as a cancelled call may still hold the lock."""
        for _ in range(50):
            out = client.call("okfy_publication_recover", intent=intent)
            if out["effect"] != "uncertain":
                break
            time.sleep(0.1)
        return out


class Surface(Host):
    def test_ordinary_connection_is_unchanged(self):
        with Client(self.root, private=False) as c:
            tools = c.tools()
            self.assertFalse(PLAN_TOOLS & set(tools))
            for tool in tools.values():
                self.assertFalse({"plan_id", "attempt"} & set(tool["inputSchema"]["properties"]))
            self.assertTrue(c.wait(c.start("okfy_plan_begin", plan_id=fresh(), actor=ACTOR))["result"]["isError"])
            out = c.call("okfy_write", concept_id="notes/a", expect_sha256=sha(self.root, "notes/a"), actor=ACTOR,
                         content="Changed.")
            self.assertEqual((out["effect"], out["persisted"], c.asked), ("committed", True, []))
            self.assertEqual(git(self.root, "rev-parse", "HEAD").strip(), out["commit"])
            self.assertNotIn("refs/okfy/epoch", refs(self.root))
            filed = c.call("okfy_write", concept_id="dna", expect_sha256=sha(self.root, "dna"), actor=ACTOR,
                           content=(self.root / "dna.md").read_text() + "More.")
            self.assertEqual(filed["channel"], "proposal")

    def test_private_connection_advertises(self):
        with Client(self.root) as c, Client(self.root, private=False) as plain:
            tools, ordinary = c.tools(), plain.tools()
            self.assertEqual(set(tools) - set(ordinary), PLAN_TOOLS)
            self.assertEqual(set(ordinary) - set(tools), {"okfy_propose"})
            for name in set(ordinary) & set(tools):
                self.assertEqual(tools[name]["description"], ordinary[name]["description"])
                mine, theirs = (t[name]["inputSchema"] for t in (tools, ordinary))
                self.assertEqual("plan_id" in mine["properties"], name in STAGED)
                mine["properties"].pop("plan_id", None)
                self.assertEqual((mine["properties"], mine.get("required")), (theirs["properties"], theirs.get("required")))
            self.assertEqual(tools["okfy_plan_publish"]["inputSchema"]["required"], ["plan_id", "steps"])

    def test_nothing_is_written_or_filed_without_a_plan(self):
        page, before = sha(self.root, "notes/a"), (refs(self.root), files(self.root))
        with Client(self.root) as c:
            other = fresh()
            for extra in ({}, {"plan_id": None}, {"plan_id": other}, {"attempt": fresh()}):
                for out in (c.call("okfy_write", concept_id="notes/a", expect_sha256=page, actor=ACTOR,
                                   content="Changed.", operation_id=fresh(), **extra),
                            c.call("okfy_reorganize", action="delete", source="notes/a", actor=ACTOR,
                                   bases={"notes/a": page}, operation_id=fresh(), **extra)):
                    self.assertEqual(out["effect"], "refused", out)
            self.assertIn("error", c.call("okfy_show", concept_id="notes/a", plan_id=other))
            c.begin()
            for cid in ("dna", "proposals/x", "elsewhere/x"):
                base = sha(self.root, cid) if cid == "dna" else "absent"
                out = c.step("okfy_write", concept_id=cid, expect_sha256=base, content="New.")
                self.assertEqual((out["effect"], "proposal" in out), ("refused", False), out)
            self.assertEqual(c.call("okfy_plan_begin", plan_id=other, actor=ACTOR)["effect"], "refused")
            self.assertEqual(c.call("okfy_plan_discard", plan_id=other)["effect"], "refused")
            self.assertEqual(c.call("okfy_plan_discard", plan_id=c.plan), {"effect": "discarded", "plan_id": c.plan})
            self.assertEqual(c.call("okfy_plan_discard", plan_id=c.plan)["effect"], "refused")
            self.assertEqual(c.asked, [])
        self.assertEqual((refs(self.root), files(self.root)), before)

    def test_unusable_setting_does_not_start(self):
        shared = self.base / "shared"
        shared.mkdir()
        shared.chmod(0o755)
        for value, args in (("", []), ("relative", []), (str(self.root), []), (str(self.root / "none"), []),
                            *([(str(shared), [])] if os.name == "posix" else []),      # Windows closes it to others itself
                            (str(self.scratch), ["--http"])):
            with self.subTest(value=value, args=args):
                done = subprocess.run([sys.executable, "-m", "okfy_mcp", "serve", str(self.root), *args],
                                      env={**os.environ, "OKFY_PUBLICATION_SCRATCH": value},
                                      stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
                self.assertEqual(done.returncode, 2)
                self.assertIn("OKFY_PUBLICATION_SCRATCH", done.stderr)


class Publishing(Host):
    def test_three_steps_over_the_wire(self):
        with Client(self.root) as c:
            old, before = git(self.root, "rev-parse", "HEAD").strip(), files(self.root)
            opened = c.begin(watch=["core/"])
            self.assertEqual((opened["old"], opened["ref"], opened["version"]), (old, "refs/heads/main", 1))
            text = (self.root / "core/c.md").read_text()
            self.assertEqual(opened["watched"], [{"path": "core/c.md", "sha256": sha(self.root, "core/c"), "content": text}])
            wrote = c.step("okfy_write", concept_id="core/c", expect_sha256=sha(self.root, "core/c"),
                           content="Core. See [a](/notes/a.md).", evidence={"kind": "agent-inference"})
            self.assertEqual((wrote["effect"], wrote["persisted"], wrote["channel"], wrote["step"]),
                             ("staged", False, "plan", 1))
            self.assertNotIn("commit", wrote)
            # The bases of the move are read from the staged view; the live one is still the old.
            links = c.call("okfy_links", concept_id="notes/a", plan_id=c.plan)
            self.assertEqual(sorted(links["backlinks"]), ["core/c", "notes/b"])
            self.assertEqual(c.call("okfy_links", concept_id="notes/a")["backlinks"], ["notes/b"])
            bases = {cid: c.call("okfy_show", concept_id=cid, plan_id=c.plan)["sha256"]
                     for cid in ("notes/a", *links["backlinks"])}
            self.assertEqual(bases["core/c"], wrote["sha256"])
            self.assertEqual(c.call("okfy_show", concept_id="core/c")["sha256"], sha(self.root, "core/c"))
            moved = c.step("okfy_reorganize", action="move", source="notes/a", destination="notes/z",
                           bases={**bases, "notes/z": "absent"})
            self.assertEqual((moved["effect"], moved["step"]), ("staged", 2), moved)
            c.step("okfy_write", concept_id="notes/z", expect_sha256=moved["versions"]["notes/z"], content="Last.")
            said = json.dumps([opened, wrote, links, moved])
            self.assertNotIn(str(self.scratch), said)
            self.assertNotIn("okfy-plan-", said)
            self.assertEqual((files(self.root), git(self.root, "rev-parse", "HEAD").strip()), (before, old))

            call = c.publish()
            attempt, ready = c.ready()
            self.assertEqual((ready["plan_id"], ready["old"], ready["steps"]), (c.plan, old, c.steps))
            self.assertEqual(ready["watched"], {"core/c.md": moved["watched"][0]["sha256"]})
            intent = c.answer("okfy/publication-record", STORED)
            self.assertEqual((intent["attempt"], intent["operation_id"], intent["phase"], intent["new"], intent["request"]),
                             (attempt, c.plan, "intent", ready["new"], ready["request"]))
            settled = c.answer("okfy/publication-record", STORED)
            self.assertEqual(settled, {**intent, "phase": "settled", "outcome": "published"})
            out = c.result(call)
            self.assertEqual((out["effect"], out["outcome"], out["recorded"], out["steps"], out["commit"]),
                             ("committed", "published", True, 3, ready["new"]))
            self.assertEqual({page["path"]: sha(self.root, page["path"][:-3]) for page in moved["watched"]}, ready["watched"])
            self.assertEqual(git(self.root, "rev-list", "--count", f"{old}..HEAD").strip(), "1")
            self.assertEqual(c.call("okfy_publication_status", intent=intent)["settlement"], "settled")
            self.assertEqual(list(self.scratch.iterdir()), [])
            # The plan is closed, and the next one works on the same connection.
            self.assertEqual(c.call("okfy_plan_publish", plan_id=c.plan, steps=c.steps)["effect"], "refused")
            self.staged(c, "notes/z", "Next.")
            call = c.publish()
            c.ready()
            for _ in range(2):
                c.answer("okfy/publication-record", STORED)
            self.assertEqual(c.result(call)["outcome"], "published")

    def test_responsive_and_locked_while_the_host_is_asked(self):
        with Client(self.root) as c:
            self.staged(c)
            before, call = refs(self.root), c.publish()
            asked = c.request()
            self.assertEqual(asked["method"], "okfy/publication-ready")
            # The writer lock is held already, and still when the intent is stored.
            writer = subprocess.Popen([sys.executable, "-c", (
                "import sys; from okfy import proposals; from okfy.bundle import Bundle; "
                "proposals.write_direct(Bundle(sys.argv[1]), 'notes/w', actor='x/1', expect_sha256='absent', text='W.')"),
                str(self.root)])
            self.addCleanup(writer.wait)
            self.addCleanup(writer.kill)
            self.assertIn("result", c.wait(c.send("ping")))
            self.assertEqual(c.call("okfy_show", concept_id="notes/a")["sha256"], sha(self.root, "notes/a"))
            busy = c.call("okfy_write", plan_id=c.plan, concept_id="notes/b", expect_sha256="absent", actor=ACTOR,
                          operation_id=fresh(), content="Late.")
            self.assertEqual((busy["effect"], "at work" in busy["message"]), ("refused", True))
            c.line({"id": asked["id"], "result": {"attempt": fresh()}})
            asked = c.request()
            self.assertEqual(c.call("okfy_publication_recover", intent=asked["params"]["intent"])["effect"], "uncertain")
            self.assertEqual((refs(self.root), writer.poll()), (before, None))
            c.line({"id": asked["id"], **STORED})
            c.answer("okfy/publication-record", STORED)
            self.assertEqual(c.result(call)["outcome"], "published")
            self.assertEqual(writer.wait(timeout=20), 0)

    def test_all_no_op_asks_nobody(self):
        with Client(self.root) as c:
            before = refs(self.root)
            c.begin()
            out = c.step("okfy_write", concept_id="notes/a", expect_sha256=sha(self.root, "notes/a"),
                         content=(self.root / "notes/a.md").read_text())
            self.assertEqual((out["effect"], out["persisted"], out["step"]), ("no-op", False, 1), out)
            out = c.result(c.publish())
            self.assertEqual((out["effect"], out["steps"], out["persisted"], c.asked), ("no-op", 1, False, []))
            self.assertEqual((refs(self.root), list(self.scratch.iterdir())), (before, []))

    def test_a_denied_outcome_changes_nothing(self):
        with Client(self.root) as c:
            self.staged(c)
            call = c.publish()
            c.ready()
            intent = c.answer("okfy/publication-record", STORED)
            c.answer("okfy/publication-record", DENIED)
            out = c.result(call)
            self.assertEqual((out["outcome"], out["recorded"]), ("published", False))
            out = c.call("okfy_publication_recover", intent=intent)
            self.assertEqual((out["outcome"], out["settlement"], c.asked), ("published", "settled", []))


class Rewritten(Host):
    """The branch lost the last published commit: refused until the host, which has settled it, says so."""

    def published(self, client, text):
        self.staged(client, text=text)
        call = client.publish()
        client.ready()
        for _ in range(2):
            client.answer("okfy/publication-record", STORED)
        out = client.result(call)
        self.assertEqual(out["outcome"], "published", out)
        return out["commit"]

    def test_publishes_again_after_a_rebase(self):
        with Client(self.root) as c:
            self.published(c, "First.")
            lost = self.published(c, "Second.")
            epoch, main = (git(self.root, "rev-parse", ref).strip() for ref in ("refs/okfy/epoch", "HEAD"))
            before = refs(self.root), files(self.root)
            for args in ((epoch, main), ("0" * 40, main), (epoch, "x"), ("", "")):
                out = c.call("okfy_publication_rebase", epoch=args[0], main=args[1])
                self.assertEqual((out["effect"], out["error"]), ("refused", "E_PUBLICATION_REBASE"), out)
            self.assertEqual((refs(self.root), files(self.root)), before)

            git(self.root, "reset", "-q", "--hard", "HEAD~1")
            main = git(self.root, "rev-parse", "HEAD").strip()
            self.assertEqual(c.call("okfy_plan_begin", plan_id=fresh(), actor=ACTOR)["effect"], "uncertain")
            kept = files(self.root), git(self.root, "ls-files", "-s")
            self.assertEqual(c.call("okfy_publication_rebase", epoch=epoch, main=lost)["effect"], "refused")
            out = c.call("okfy_publication_rebase", epoch=epoch, main=main)
            self.assertEqual(out, {"version": 1, "effect": "rebased", "reason": None})
            self.assertEqual((files(self.root), git(self.root, "ls-files", "-s")), kept)
            self.assertEqual(git(self.root, "rev-parse", "HEAD").strip(), main)
            record = json.loads(git(self.root, "cat-file", "blob", "refs/okfy/epoch"))
            self.assertEqual((record["epoch"], record["outcome"], record["commit"]), (epoch, "not-published", None))
            # The same again finds another epoch. The next plan is published on what the branch has now.
            self.assertEqual(c.call("okfy_publication_rebase", epoch=epoch, main=main)["effect"], "refused")
            new = self.published(c, "Third.")
            self.assertEqual(git(self.root, "rev-parse", f"{new}^").strip(), main)


class Unanswered(Host):
    """The host denies, answers something else, is late, or is gone, at both points where it is asked."""

    def test_any_other_answer_to_ready(self):
        with Client(self.root) as c:
            before = refs(self.root), files(self.root)
            for answer in (DENIED, *({"result": r} for r in ({}, {"attempt": None}, {"attempt": fresh().upper()},
                                                             {"attempt": fresh(), "more": 1}, {"stored": True}))):
                with self.subTest(answer=answer):
                    self.staged(c)
                    call = c.publish()
                    c.answer("okfy/publication-ready", answer)
                    out = c.result(call)
                    self.assertEqual((out["error"], out["effect"]), ("E_PUBLICATION_READY", "refused"))
                    self.assertEqual((refs(self.root), files(self.root), c.asked), (*before, []))

    def test_any_other_answer_to_record(self):
        with Client(self.root) as c:
            page = sha(self.root, "notes/a")
            for answer in (DENIED, *({"result": r} for r in ({}, {"stored": False}, {"stored": 1}, {"stored": "true"},
                                                             {"stored": True, "more": 1}))):
                with self.subTest(answer=answer):
                    main = git(self.root, "rev-parse", "HEAD")
                    self.staged(c)
                    call = c.publish()
                    c.ready()
                    intent = c.answer("okfy/publication-record", answer)
                    out = c.result(call)
                    self.assertEqual((out["error"], out["effect"]), ("E_PUBLICATION_INTENT", "refused"))
                    self.assertEqual((git(self.root, "rev-parse", "HEAD"), sha(self.root, "notes/a")), (main, page))
                    # It may be stored all the same: it can be fenced, and then never publishes.
                    fenced = c.call("okfy_publication_recover", intent=intent)
                    self.assertEqual((fenced["outcome"], fenced["intent"]["phase"]), ("not-published", "fenced"))

    def test_no_answer_in_time_and_one_that_is_late(self):
        with Client(self.root, short=True) as c:
            before = refs(self.root)
            for point in ("ready", "record"):
                with self.subTest(point):
                    self.staged(c)
                    call = c.publish()
                    if point == "record":
                        c.ready()
                    asked = c.request()
                    c.line({"id": 987654, **STORED})        # no answer to anything
                    c.line({"id": asked["id"], "result": [True]})       # nor is this one, to the SDK
                    self.assertEqual(c.result(call)["error"], f"E_PUBLICATION_{'READY' if point == 'ready' else 'INTENT'}")
                    c.line({"id": asked["id"], "result": {"attempt": fresh()} if point == "ready" else STORED["result"]})
                    self.assertIn("result", c.wait(c.send("ping")))
                    self.assertEqual((refs(self.root), c.asked), (before, []))
            self.assertEqual(list(self.scratch.iterdir()), [])

    def test_lost_host(self):
        """End of input, or OKFy killed, while a plan is open or the host is asked: all old."""
        before = refs(self.root), files(self.root)
        for point in ("staged", "ready", "record"):
            for how in ("eof", "killed"):
                with self.subTest(point, how=how):
                    with Client(self.root) as c:
                        self.staged(c)
                        if point != "staged":
                            c.publish()
                            if point == "record":
                                c.ready()
                            asked = c.request()
                        if how == "eof":
                            c.close()       # well before RECORD_SECONDS
                            self.assertEqual(list(self.scratch.iterdir()), [])
                        else:
                            c.proc.send_signal(KILL)
                            c.proc.wait()
                            self.assertEqual(len(list(self.scratch.iterdir())), 1)
                    self.assertEqual((refs(self.root), files(self.root)), before)
                    with Client(self.root) as c:
                        c.begin()           # removes the clone the killed one left
                        self.assertEqual(len(list(self.scratch.iterdir())), 1)
                        c.call("okfy_plan_discard", plan_id=c.plan)
                        if point == "record":
                            intent = asked["params"]["intent"]
                            self.assertEqual(c.call("okfy_publication_status", intent=intent)["effect"], "uncertain")
                            self.assertEqual(self.recovered(c, intent)["outcome"], "not-published")
                            git(self.root, "update-ref", "-d", "refs/okfy/epoch")

    def test_lost_after_the_refs(self):
        for stop in ("cancel", "eof"):
            with self.subTest(stop):
                with Client(self.root) as c:
                    before = refs(self.root)
                    self.staged(c, text=f"Changed by {stop}.")
                    call = c.publish()
                    c.ready()
                    intent = c.answer("okfy/publication-record", STORED)
                    c.request()                 # the refs have moved; this outcome is never answered
                    if stop == "eof":
                        c.close()
                    else:
                        c.line({"method": "notifications/cancelled", "params": {"requestId": call}})
                        self.assertEqual(c.wait(call)["error"]["message"], "Request cancelled")
                        self.assertIn("result", c.wait(c.send("ping")))
                moved = refs(self.root)
                self.assertNotEqual(moved, before)
                with Client(self.root) as c:
                    for _ in range(2):
                        out = self.recovered(c, intent)
                        self.assertEqual((out["outcome"], out["settlement"]), ("published", "settled"))
                    self.assertEqual((refs(self.root), c.asked), (moved, []))

    def test_cancelled_while_the_host_is_asked(self):
        """An answer that comes after the cancellation starts nothing."""
        with Client(self.root) as c:
            main = git(self.root, "rev-parse", "HEAD")
            for point in ("ready", "record"):
                with self.subTest(point):
                    self.staged(c)
                    call = c.publish()
                    if point == "record":
                        c.ready()
                    asked = c.request()
                    c.line({"method": "notifications/cancelled", "params": {"requestId": call}})
                    self.assertEqual(c.wait(call)["error"]["message"], "Request cancelled")
                    c.line({"id": asked["id"], **({"result": {"attempt": fresh()}} if point == "ready" else STORED)})
                    if point == "record":
                        self.assertEqual(self.recovered(c, asked["params"]["intent"])["outcome"], "not-published")
                    for _ in range(50):         # until the worker thread has let go of the plan
                        if c.call("okfy_plan_discard", plan_id=c.plan)["message"].find("at work") < 0:
                            break
                        time.sleep(0.1)
                    self.assertEqual((git(self.root, "rev-parse", "HEAD"), c.asked), (main, []))
            self.staged(c)
            call = c.publish()
            c.ready()
            for _ in range(2):
                c.answer("okfy/publication-record", STORED)
            self.assertEqual(c.result(call)["outcome"], "published")


if __name__ == "__main__":
    unittest.main()
