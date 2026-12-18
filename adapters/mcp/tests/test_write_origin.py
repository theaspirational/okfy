"""okfy_write(write_origin=...): the commit subject says which memory review made a change.

Synthetic bundle, the registered FastMCP tools, real git commits. The test of an operation committed
before the field existed needs the unchanged sources: OKFY_LABEL_BASE names a checkout of them."""
import asyncio
import hashlib
import inspect
import json
import os
import subprocess
import sys
import uuid

import pytest

from okfy import evolution, frontmatter, proposals
from okfy.bundle import Bundle
from okfy.gitenv import run_git
from okfy.init import init_bundle
from okfy_mcp.server import build_server

ACTOR = "memory-review/1"
EVIDENCE = {"kind": "external-source", "ref": "synthetic:review"}
BASE = os.environ.get("OKFY_LABEL_BASE", "")


def git(root, *args):
    return run_git(root, *args, capture_output=True, check=True).stdout.decode()


@pytest.fixture
def root(tmp_path, monkeypatch):
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Fixture")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "fixture@example.invalid")
    corpus = tmp_path / "empty"
    corpus.mkdir()
    root = init_bundle(tmp_path / "memory", corpus)
    purpose = root / "meta/purpose.md"
    meta, body = frontmatter.parse(purpose.read_text())
    meta["direct"] = {"prefixes": ["core/", "notes/"], "proposal_only": ["dna"]}
    purpose.write_text(frontmatter.serialize(meta, body))
    for cid, text in (("dna", "Operator provisioned."), ("notes/a", "One."), ("notes/b", "Two.")):
        path = root / f"{cid}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(frontmatter.serialize(evolution.minimal_metadata(cid, text), text))
    git(root, "add", "-A")
    git(root, "commit", "-qm", "operator provisioning")
    return root


def tool(server, name, **args):
    result = asyncio.run(server.call_tool(name, args))
    return json.loads(result[0].text)


def ident():
    return str(uuid.uuid4())


def write(root, cid, origin=None, **extra):
    args = dict(concept_id=cid, expect_sha256="absent", content=f"Body of {cid}.", evidence=EVIDENCE,
                actor=ACTOR, operation_id=ident(), **extra)
    if origin is not None:
        args["write_origin"] = origin
    return args, tool(build_server(root), "okfy_write", **args)


def commit_view(root, commit):
    subject, author, operation, seq, actor = git(
        root, "show", "-s",
        "--format=%s%x00%an%x00%(trailers:key=Okfy-Operation,valueonly)%x00"
        "%(trailers:key=Okfy-Review-Seq,valueonly)%x00%(trailers:key=Okfy-Actor,valueonly)",
        commit).split("\0")
    return dict(subject=subject, author=author, operation=operation.strip(), seq=seq.strip(),
                actor=actor.strip())


def tip(root):
    return git(root, "rev-parse", "HEAD").strip()


def untouched(root, head):
    return tip(root) == head and not git(root, "status", "--porcelain")


@pytest.mark.parametrize("origin, prefix, seq", [
    ({"kind": "memory-review", "trigger": "early", "seq": [12, 480]}, "memory(early)", "12-480"),
    ({"kind": "memory-review", "trigger": "cache-ttl", "seq": [1451, 1610]}, "memory(cache-ttl)", "1451-1610"),
    ({"kind": "memory-review", "trigger": "quiet", "seq": [1611, 1700]}, "memory(quiet)", "1611-1700"),
    ({"kind": "memory-review", "trigger": "context-full", "seq": [0, 0]}, "memory(context-full)", "0-0"),
    ({"kind": "memory-review", "trigger": "gap", "gap": 3, "seq": [980, 1199]}, "memory(gap #3)", "980-1199"),
    ({"kind": "memory-review", "trigger": "gap", "gap": 0}, "memory(gap #0)", ""),
    ({"kind": "memory-review", "trigger": "manual"}, "memory(manual)", ""),
    ({"kind": "memory-review", "trigger": "proactive", "seq": [7, 9]}, "memory(proactive)", "7-9"),
    ({"kind": "memory-review", "trigger": "unknown"}, "memory(unknown)", ""),
])
def test_each_trigger_has_its_subject_and_the_bounds_are_a_trailer(root, origin, prefix, seq):
    cid = "notes/labelled"
    args, result = write(root, cid, origin, note="review note")
    assert result["effect"] == "committed" and result["persisted"] and not result["replayed"]
    # The result and the ledger keep their own `origin`: the channel, not the caller's reason.
    assert result["origin"] == "agent-direct"
    seen = commit_view(root, result["commit"])
    assert seen == dict(subject=f"{prefix}: write: {cid}", author=ACTOR, operation=args["operation_id"],
                        seq=seq, actor=ACTOR)
    row = json.loads((root / "meta/memory.jsonl").read_text().splitlines()[-1])
    assert row["origin"] == "agent-direct" and row["actor"] == ACTOR and row["target"] == cid
    assert sorted(row["receipt"]) == ["id", "operation", "request", "sha256"]
    # The log line is the one it was: the caller's note, nothing made from the origin.
    assert sum(line.endswith(f"direct: write: {cid} by {ACTOR} ({args['operation_id']}) — review note")
               for line in (root / "log.md").read_text().splitlines()) == 1
    # The same request again is the same operation; one commit.
    head = tip(root)
    assert tool(build_server(root), "okfy_write", **args) == {**result, "replayed": True}
    assert untouched(root, head)


def test_a_request_without_origin_is_the_request_it_always_was(root):
    cid = "notes/plain"
    args, result = write(root, cid, note="review=manual")
    seen = commit_view(root, result["commit"])
    assert seen == dict(subject=f"memory: write: {cid}", author=ACTOR, operation=args["operation_id"],
                        seq="", actor=ACTOR)
    # The digest an operation ID is bound to, by the formula of the version before the field
    # (`_write_direct`, ebb8827d): exactly these seven keys.
    before_the_field = hashlib.sha256(json.dumps({
        "write": cid, "base": "absent", "actor": ACTOR, "text": args["content"], "patch": None,
        "note": "review=manual", "evidence": EVIDENCE,
    }, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    row = json.loads((root / "meta/memory.jsonl").read_text().splitlines()[-1])
    assert row["receipt"]["request"] == before_the_field


def test_an_operation_id_is_bound_to_its_origin(root):
    cid = "notes/bound"
    origin = {"kind": "memory-review", "trigger": "gap", "gap": 3, "seq": [980, 1199]}
    args, result = write(root, cid, origin)
    head = tip(root)
    for other in ({**origin, "gap": 4}, {**origin, "seq": [980, 1200]},
                  {"kind": "memory-review", "trigger": "gap", "gap": 3},
                  {"kind": "memory-review", "trigger": "manual"}, None):
        again = {k: v for k, v in args.items() if k != "write_origin"}
        if other is not None:
            again["write_origin"] = other
        refused = tool(build_server(root), "okfy_write", **again)
        assert refused["error"] == "E_MEMORY_OPERATION" and refused["effect"] == "refused"
        assert "different request" in refused["message"]
        assert untouched(root, head)
    assert tool(build_server(root), "okfy_write", **args) == {**result, "replayed": True}


@pytest.mark.skipif(not os.path.isdir(os.path.join(BASE, "core", "src", "okfy")),
                    reason="OKFY_LABEL_BASE does not name the unchanged sources")
def test_an_operation_committed_before_the_field_replays_and_cannot_be_relabelled(root):
    cid, operation = "notes/older", ident()
    request = dict(concept_id=cid, expect_sha256="absent", text="Written by the version before.",
                   evidence=EVIDENCE, actor=ACTOR, operation_id=operation, note="review=cache-ttl seq=4-9")
    code = (
        "import inspect, json, sys\n"
        "from pathlib import Path\n"
        "import okfy\n"
        "from okfy import proposals\n"
        "from okfy.bundle import Bundle\n"
        "base, root, request = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])\n"
        "assert Path(okfy.__file__).is_relative_to(base), okfy.__file__\n"
        "assert 'write_origin' not in inspect.signature(proposals.write_direct).parameters\n"
        "cid = request.pop('concept_id')\n"
        "print(json.dumps(proposals.write_direct(Bundle(Path(root)), cid, **request)))\n")
    src = [os.path.join(BASE, "core", "src"), os.path.join(BASE, "adapters", "mcp", "src")]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(src)}
    ran = subprocess.run([sys.executable, "-c", code, BASE, str(root), json.dumps(request)],
                         capture_output=True, text=True, env=env)
    assert ran.returncode == 0, ran.stderr
    older = json.loads(ran.stdout)
    assert older["effect"] == "committed" and not older["replayed"]
    assert "write_origin" in inspect.signature(proposals.write_direct).parameters  # this process runs the new code
    head = tip(root)
    assert commit_view(root, head)["subject"] == f"memory: write: {cid}"
    mcp = dict(concept_id=cid, expect_sha256="absent", content=request["text"], evidence=EVIDENCE,
               actor=ACTOR, operation_id=operation, note=request["note"])
    # The same request on the new version: the committed operation, found and proven by its receipt.
    replay = tool(build_server(root), "okfy_write", **mcp)
    assert replay["replayed"] is True and replay["commit"] == head and replay["sha256"] == older["sha256"]
    assert untouched(root, head)
    # It gets no label after the fact: with an origin it is another request.
    relabel = tool(build_server(root), "okfy_write",
                   **mcp, write_origin={"kind": "memory-review", "trigger": "cache-ttl", "seq": [4, 9]})
    assert relabel["error"] == "E_MEMORY_OPERATION" and "different request" in relabel["message"]
    assert untouched(root, head)


BAD = [
    {"kind": "memory-review", "trigger": "nightly"},
    {"kind": "memory-review", "trigger": "Early"},
    {"kind": "memory-review", "trigger": "early\n\nOkfy-Operation: 00000000-0000-4000-8000-000000000000"},
    {"kind": "memory-review", "trigger": ["early"]},
    {"kind": "memory-review"},
    {"trigger": "early"},
    {"kind": "review", "trigger": "early"},
    {"kind": "memory-review", "trigger": "early", "summary": "anything"},
    {"kind": "memory-review", "trigger": "early", "gap": 3},
    {"kind": "memory-review", "trigger": "gap"},
    {"kind": "memory-review", "trigger": "gap", "gap": "3"},
    {"kind": "memory-review", "trigger": "gap", "gap": -1},
    {"kind": "memory-review", "trigger": "gap", "gap": 1.0},
    {"kind": "memory-review", "trigger": "gap", "gap": True},
    {"kind": "memory-review", "trigger": "gap", "gap": 2 ** 53},
    {"kind": "memory-review", "trigger": "manual", "seq": [5]},
    {"kind": "memory-review", "trigger": "manual", "seq": [5, 6, 7]},
    {"kind": "memory-review", "trigger": "manual", "seq": [6, 5]},
    {"kind": "memory-review", "trigger": "manual", "seq": [-1, 5]},
    {"kind": "memory-review", "trigger": "manual", "seq": ["5", "6"]},
    {"kind": "memory-review", "trigger": "manual", "seq": [5, 6.5]},
    {"kind": "memory-review", "trigger": "manual", "seq": "5-6"},
    {"kind": "memory-review", "trigger": "manual", "seq": None},
    {},
]


@pytest.mark.parametrize("origin", BAD, ids=range(len(BAD)))
def test_any_other_origin_is_refused_and_nothing_is_written(root, origin):
    head = tip(root)
    _, refused = write(root, "notes/refused", origin)
    assert refused["error"] == "E_MEMORY_OPERATION" and refused["effect"] == "refused"
    assert "persisted" not in refused and untouched(root, head)
    # Nothing of the refused value comes back in the message.
    for word in ("nightly", "Early", "Okfy-Operation", "anything", "summary"):
        assert word not in refused["message"]
    # The same request without the origin is an ordinary write.
    _, plain = write(root, "notes/refused")
    assert plain["effect"] == "committed"


def test_origin_past_the_tool_schema_is_refused_by_the_core(root):
    head = tip(root)
    for origin in ("memory-review", ["memory-review", "early"], {1: "memory-review"}, 7):
        with pytest.raises(ValueError, match="E_MEMORY_OPERATION"):
            proposals.write_direct(Bundle(root), "notes/core", actor=ACTOR, expect_sha256="absent",
                                   text="Body.", evidence=EVIDENCE, operation_id=ident(), write_origin=origin)
        assert untouched(root, head)
    # A tuple is the same record as a list: one canonical form in the digest.
    operation = ident()
    kwargs = dict(actor=ACTOR, expect_sha256="absent", text="Body.", evidence=EVIDENCE, operation_id=operation)
    first = proposals.write_direct(Bundle(root), "notes/core", **kwargs,
                                   write_origin={"kind": "memory-review", "trigger": "manual", "seq": (5, 6)})
    again = proposals.write_direct(Bundle(root), "notes/core", **kwargs,
                                   write_origin={"trigger": "manual", "seq": [5, 6], "kind": "memory-review"})
    assert first["effect"] == "committed" and again == {**first, "replayed": True}


def test_origin_is_only_for_a_direct_memory_write(root, tmp_path):
    origin = {"kind": "memory-review", "trigger": "manual"}
    head = tip(root)
    # A proposal-only page: refused, not filed as a proposal with the origin dropped.
    dna = evolution.digest((root / "dna.md").read_bytes())
    refused = tool(build_server(root), "okfy_write", concept_id="dna", expect_sha256=dna, actor=ACTOR,
                   patch=[{"old": "Operator", "new": "Agent"}], write_origin=origin)
    assert "error" in refused and "write_origin is only supported" in refused["message"]
    assert untouched(root, head) and not list((root / "proposals").glob("*.md"))
    # A bundle routed by type has no operation receipts: refused too.
    corpus = tmp_path / "empty-2"
    corpus.mkdir()
    typed = init_bundle(tmp_path / "typed", corpus)
    with pytest.raises(ValueError, match="write_origin is only supported"):
        proposals.write_direct(Bundle(typed), "notes/x", actor=ACTOR, expect_sha256="absent",
                               text="Body.", write_origin=origin)


def test_reorganize_keeps_its_subject_and_the_tool_lists_the_field(root):
    server = build_server(root)
    a = evolution.digest((root / "notes/a.md").read_bytes())
    moved = tool(server, "okfy_reorganize", action="move", source="notes/a", destination="notes/moved",
                 bases={"notes/a": a, "notes/moved": "absent"}, actor=ACTOR, operation_id=ident())
    assert moved["effect"] == "committed"
    assert commit_view(root, moved["commit"])["subject"].startswith("memory: move: ")
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    # What a caller reads to learn that this server takes the field.
    properties = tools["okfy_write"].inputSchema["properties"]
    assert "write_origin" in properties and "origin" not in properties
    assert "write_origin" not in tools["okfy_reorganize"].inputSchema["properties"]
