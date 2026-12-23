"""The private publication host, against the real `serve` process over raw stdio lines.

No SDK client: the test plays the host, so it decides what every answer looks like and when it
comes. Synthetic bundle only."""
import json
import os
import queue
import subprocess
import sys
import threading
import time
import uuid

import pytest

from okfy import evolution, frontmatter
from okfy.gitenv import run_git
from okfy.init import init_bundle

ACTOR = "fixture/1"
STORED = {"result": {"stored": True}}
# `main` with a short time limit; everything else as installed.
SHORT = ("import sys; from okfy_mcp import publication_host as h; h.RECORD_SECONDS = 1; "
         "from okfy_mcp.__main__ import main; sys.exit(main())")


def git(root, *args):
    return run_git(root, *args, capture_output=True, check=True, text=True).stdout


def refs(root):
    return git(root, "for-each-ref", "--format=%(refname) %(objectname)")


def sha(root, cid):
    return evolution.digest((root / f"{cid}.md").read_bytes())


@pytest.fixture
def root(tmp_path, monkeypatch):
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Fixture")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "fixture@example.invalid")
    (tmp_path / "empty").mkdir()
    (tmp_path / "scratch").mkdir()
    root = init_bundle(tmp_path / "memory", tmp_path / "empty")
    purpose = root / "meta/purpose.md"
    meta, body = frontmatter.parse(purpose.read_text())
    meta["direct"] = {"prefixes": ["notes/"], "proposal_only": ["dna"]}
    purpose.write_text(frontmatter.serialize(meta, body))
    (root / "notes").mkdir()
    for cid, text in (("dna", "Operator provisioned."), ("notes/a", "One."), ("notes/b", "Two.")):
        (root / f"{cid}.md").write_text(
            frontmatter.serialize(evolution.minimal_metadata(cid, text), text))
    git(root, "add", "-A")
    git(root, "commit", "-qm", "operator provisioning")
    return root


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
        threading.Thread(target=self._read, daemon=True).start()
        self.wait(self.send("initialize", protocolVersion="2025-06-18", capabilities={},
                            clientInfo={"name": "fixture", "version": "1"}))
        self.line({"method": "notifications/initialized"})

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.proc.kill()
        self.proc.wait()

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


def write(root, cid="notes/a", **extra):
    return {"concept_id": cid, "expect_sha256": sha(root, cid), "actor": ACTOR, "content": "Changed.",
            "evidence": {"kind": "agent-inference"}, **extra}


def fresh():
    return str(uuid.uuid4())


def test_default_connection_has_no_host_surface(root):
    with Client(root, private=False) as c:
        tools = c.tools()
        assert "okfy_publication_recover" not in tools
        assert all("attempt" not in t["inputSchema"]["properties"] for t in tools.values())
        assert c.wait(c.start("okfy_publication_recover", intent={}))["result"]["isError"]
        out = c.call("okfy_write", **write(root))
        assert out["effect"] == "committed" and "outcome" not in out and not c.asked
        assert "refs/okfy/epoch" not in refs(root)


def test_private_connection_advertises(root):
    with Client(root) as c:
        tools = c.tools()
        assert "okfy_propose" not in tools
        for name, tool in tools.items():
            hosted = name in ("okfy_write", "okfy_reorganize")
            assert ("attempt" in tool["inputSchema"]["properties"]) == hosted
            assert "attempt" not in tool["inputSchema"].get("required", [])
        assert tools["okfy_publication_recover"]["inputSchema"]["required"] == ["intent"]
        with Client(root, private=False) as plain:
            ordinary = plain.tools()
            assert set(ordinary) - set(tools) == {"okfy_propose"}
            for name, tool in ordinary.items():
                if name == "okfy_propose":
                    continue
                assert tools[name]["description"] == tool["description"]


def test_publishes_after_the_answer_and_stays_responsive(root):
    with Client(root) as c:
        before, attempt, operation = refs(root), fresh(), fresh()
        call = c.start("okfy_write", **write(root, attempt=attempt, operation_id=operation))
        asked = c.request()
        assert asked["method"] == "host/command" and set(asked["params"]) == {"command", "intent"}
        assert asked["params"]["command"] == "okfy/publication-record"
        intent = asked["params"]["intent"]
        assert (intent["attempt"], intent["operation_id"], intent["phase"]) == (
            attempt, operation, "intent")
        # Held: the lock is taken, nothing is published, and the connection still answers,
        # even with a second write waiting for that lock.
        second = c.start("okfy_write", **write(root, "notes/b", attempt=fresh()))
        assert "result" in c.wait(c.send("ping"))
        assert c.call("okfy_show", concept_id="notes/a")["sha256"] == sha(root, "notes/a")
        busy = c.call("okfy_publication_recover", intent=intent)
        assert busy["effect"] == "uncertain"
        assert refs(root) == before and not c.answers
        c.line({"id": asked["id"], **STORED})
        settled = c.request()
        assert settled["params"]["intent"] == {**intent, "phase": "settled", "outcome": "published"}
        c.line({"id": settled["id"], **STORED})
        out = c.result(call)
        assert (out["effect"], out["outcome"], out["recorded"]) == ("committed", "published", True)
        assert out["commit"] == intent["new"] == git(root, "rev-parse", f"{out['commit']}").strip()
        for _ in range(2):
            c.line({"id": c.request()["id"], **STORED})
        assert c.result(second)["outcome"] == "published"


@pytest.mark.parametrize("answer", [
    {"error": {"code": -32000, "message": "denied"}}, {"result": {"stored": False}},
    {"result": {"stored": 1}}, {"result": {"stored": "true"}}, {"result": {}},
    {"result": {"stored": True, "more": 1}}])
def test_any_other_answer_stops_before_the_refs(root, answer):
    with Client(root) as c:
        before, page = refs(root), sha(root, "notes/a")
        call = c.start("okfy_write", **write(root, attempt=fresh()))
        asked = c.request()
        c.line({"id": asked["id"], **answer})
        out = c.result(call)
        assert (out["error"], out["effect"]) == ("E_PUBLICATION_INTENT", "refused")
        assert refs(root) == before and sha(root, "notes/a") == page and not c.asked
        # The stored intent of a denied attempt can be fenced, and then never publishes.
        fenced = c.call("okfy_publication_recover", intent=asked["params"]["intent"])
        assert fenced["outcome"] == "not-published" and fenced["intent"]["phase"] == "fenced"


@pytest.mark.parametrize("answer", [None, {"id": 987654, **STORED}, {"id": 0, "result": [True]}])
def test_no_matching_answer_times_out(root, answer):
    with Client(root, short=True) as c:
        before = refs(root)
        call = c.start("okfy_write", **write(root, attempt=fresh()))
        c.request()
        if answer:
            c.line(answer)
        assert c.result(call)["error"] == "E_PUBLICATION_INTENT"
        assert refs(root) == before
        assert "result" in c.wait(c.send("ping"))


def test_end_of_input_stops_before_the_refs(root):
    with Client(root) as c:
        before = refs(root)
        c.start("okfy_write", **write(root, attempt=fresh()))
        c.request()
        c.proc.stdin.close()
        assert c.proc.wait(timeout=15) is not None      # well before RECORD_SECONDS
        assert refs(root) == before


def test_no_attempt_no_direct_change(root):
    with Client(root) as c:
        before, page = refs(root), sha(root, "notes/a")
        for extra in ({}, {"attempt": ""}, {"attempt": fresh().upper()}, {"attempt": "x"}):
            assert c.call("okfy_write", **write(root, **extra))["effect"] == "refused"
            assert c.call("okfy_reorganize", action="delete", source="notes/a", actor=ACTOR,
                          bases={"notes/a": page}, operation_id=fresh(), **extra)["effect"] == "refused"
        assert refs(root) == before and sha(root, "notes/a") == page and not c.asked


def files(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and p.relative_to(root).parts[0] not in (".git", ".okfy-cache")}


def test_private_connection_never_files_a_proposal(root):
    text = (root / "dna.md").read_text() + "More."
    with Client(root) as c:
        before, attempt = (refs(root), files(root)), fresh()
        # With a valid attempt and no operation_id this once filed `dna`, then `dna-2`.
        for extra in ({"attempt": attempt}, {"attempt": attempt}, {}, {"attempt": "x"},
                      {"attempt": fresh(), "operation_id": fresh()}):
            out = c.call("okfy_write", **write(root, "dna", content=text, **extra))
            assert out["effect"] == "refused" and "proposal" not in out
            assert (out["error"] == "E_DIRECT_LANE") == (extra.get("attempt") not in (None, "x"))
        for cid in ("proposals/x", "elsewhere/x"):
            out = c.call("okfy_write", concept_id=cid, expect_sha256="absent", actor=ACTOR,
                         content="New.", attempt=fresh())
            assert out["effect"] == "refused"
        assert c.wait(c.start("okfy_propose", target_id="dna", action="flag", note="n", actor=ACTOR,
                              flag_type="other"))["result"]["isError"]
        assert (refs(root), files(root)) == before and not c.asked
    with Client(root, private=False) as c:
        assert c.call("okfy_write", **write(root, "dna", content=text))["channel"] == "proposal"
        assert c.call("okfy_propose", target_id="dna", action="flag", note="n", actor=ACTOR,
                      flag_type="other")["effect"] == "filed"


@pytest.mark.parametrize("stop", ["cancel", "eof"])
def test_a_lost_call_after_the_intent_is_settled_by_recover(root, stop):
    with Client(root) as c:
        before = refs(root)
        call = c.start("okfy_write", **write(root, attempt=fresh()))
        asked = c.request()
        c.line({"id": asked["id"], **STORED})
        c.request()                     # refs have moved; this outcome is never answered
        if stop == "eof":
            c.proc.stdin.close()
            c.proc.wait(timeout=15)
        else:
            c.line({"method": "notifications/cancelled", "params": {"requestId": call}})
            assert c.wait(call)["error"]["message"] == "Request cancelled"
            assert "result" in c.wait(c.send("ping"))
    moved = refs(root)
    assert moved != before
    with Client(root) as c:
        for _ in range(2):
            out = c.call("okfy_publication_recover", intent=asked["params"]["intent"])
            assert (out["outcome"], out["settlement"]) == ("published", "settled")
        assert refs(root) == moved and not c.asked


def test_cancelled_before_the_answer_never_publishes(root):
    with Client(root) as c:
        before = refs(root)
        first = c.start("okfy_write", **write(root, attempt=fresh()))
        asked = c.request()
        # Waits for the lock and is then refused: a cancelled call that ends without a record.
        second = c.start("okfy_write", **write(root, "notes/b", attempt=fresh(),
                                               expect_sha256="0" * 64))
        assert "result" in c.wait(c.send("ping"))
        for call in (second, first):
            c.line({"method": "notifications/cancelled", "params": {"requestId": call}})
            assert c.wait(call)["error"]["message"] == "Request cancelled"
        c.line({"id": asked["id"], **STORED})       # too late
        out = c.call("okfy_publication_recover", intent=asked["params"]["intent"])
        for _ in range(50):             # the cancelled calls may still hold the lock
            if out["effect"] != "uncertain":
                break
            time.sleep(0.1)
            out = c.call("okfy_publication_recover", intent=asked["params"]["intent"])
        assert out["outcome"] == "not-published" and out["intent"]["phase"] == "fenced"
        assert git(root, "rev-parse", "HEAD").strip() in before and not c.asked
        third = c.start("okfy_write", **write(root, "notes/b", attempt=fresh()))
        for _ in range(2):
            c.line({"id": c.request()["id"], **STORED})
        assert c.result(third)["outcome"] == "published"


def test_reorganize_and_a_denied_outcome(root):
    with Client(root) as c:
        call = c.start("okfy_reorganize", action="move", source="notes/a", destination="notes/c",
                       bases={"notes/a": sha(root, "notes/a"), "notes/c": "absent"}, actor=ACTOR,
                       operation_id=fresh(), attempt=fresh())
        asked = c.request()
        c.line({"id": asked["id"], **STORED})
        c.line({"id": c.request()["id"], "error": {"code": -32000, "message": "denied"}})
        out = c.result(call)
        assert (out["outcome"], out["recorded"]) == ("published", False)
        assert (root / "notes/c.md").exists() and not (root / "notes/a.md").exists()
        again = c.call("okfy_publication_recover", intent=asked["params"]["intent"])
        assert (again["outcome"], again["settlement"]) == ("published", "settled")
        assert "recorded" not in again and not c.asked


def test_unusable_setting_does_not_start(root):
    for value, args in (("", []), ("relative", []), (str(root), []), (str(root / "none"), []),
                        (str(root.parent / "scratch"), ["--http"])):
        done = subprocess.run([sys.executable, "-m", "okfy_mcp", "serve", str(root), *args],
                              env={**os.environ, "OKFY_PUBLICATION_SCRATCH": value},
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
        assert done.returncode == 2 and "OKFY_PUBLICATION_SCRATCH" in done.stderr
