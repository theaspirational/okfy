"""okfy_write(label=..., span=...): the commit subject says why the caller wrote.

Synthetic bundle, the registered FastMCP tools, real git commits."""
import asyncio
import hashlib
import json
import uuid

import pytest

from okfy import evolution, frontmatter, proposals
from okfy.bundle import Bundle
from okfy.gitenv import run_git
from okfy.init import init_bundle
from okfy_mcp.server import build_server

ACTOR = "importer/1"
EVIDENCE = {"kind": "external-source", "ref": "synthetic:review"}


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


def write(root, cid, **extra):
    args = dict(concept_id=cid, expect_sha256="absent", content=f"Body of {cid}.", evidence=EVIDENCE,
                actor=ACTOR, operation_id=ident(), **extra)
    return args, tool(build_server(root), "okfy_write", **args)


def commit_view(root, commit):
    subject, author, operation, span, actor = git(
        root, "show", "-s",
        "--format=%s%x00%an%x00%(trailers:key=Okfy-Operation,valueonly)%x00"
        "%(trailers:key=Okfy-Span,valueonly)%x00%(trailers:key=Okfy-Actor,valueonly)",
        commit).split("\0")
    return dict(subject=subject, author=author, operation=operation.strip(), span=span.strip(),
                actor=actor.strip())


def tip(root):
    return git(root, "rev-parse", "HEAD").strip()


def untouched(root, head):
    return tip(root) == head and not git(root, "status", "--porcelain")


@pytest.mark.parametrize("label, span, prefix, trailer", [
    ("nightly", [12, 480], "memory(nightly)", "12-480"),
    ("cache-ttl", [0, 0], "memory(cache-ttl)", "0-0"),
    ("import #3", [980, 1199], "memory(import #3)", "980-1199"),
    ("weekly digest 2", None, "memory(weekly digest 2)", ""),
    ("x" * 40, None, f"memory({'x' * 40})", ""),
    (None, [7, 9], "memory", "7-9"),
])
def test_the_label_is_in_the_subject_and_the_span_a_trailer(root, label, span, prefix, trailer):
    cid = "notes/labelled"
    given = {k: v for k, v in (("label", label), ("span", span)) if v is not None}
    args, result = write(root, cid, **given, note="why")
    assert result["effect"] == "committed" and result["persisted"] and not result["replayed"]
    # The result and the ledger keep their own `origin`: the channel, not the caller's label.
    assert result["origin"] == "agent-direct"
    seen = commit_view(root, result["commit"])
    assert seen == dict(subject=f"{prefix}: write: {cid}", author=ACTOR, operation=args["operation_id"],
                        span=trailer, actor=ACTOR)
    row = json.loads((root / "meta/memory.jsonl").read_text().splitlines()[-1])
    assert row["origin"] == "agent-direct" and row["actor"] == ACTOR and row["target"] == cid
    assert sorted(row["receipt"]) == ["id", "operation", "request", "sha256"]
    # The log line is the one it was: the caller's note, nothing made from the label.
    assert sum(line.endswith(f"direct: write: {cid} by {ACTOR} ({args['operation_id']}) — why")
               for line in (root / "log.md").read_text().splitlines()) == 1
    # The same request again is the same operation; one commit.
    head = tip(root)
    assert tool(build_server(root), "okfy_write", **args) == {**result, "replayed": True}
    assert untouched(root, head)


def test_a_request_without_a_label_has_no_key_for_one(root):
    cid = "notes/plain"
    args, result = write(root, cid, note="by hand")
    seen = commit_view(root, result["commit"])
    assert seen == dict(subject=f"memory: write: {cid}", author=ACTOR, operation=args["operation_id"],
                        span="", actor=ACTOR)
    # The digest an operation ID is bound to: exactly these seven keys.
    expected = hashlib.sha256(json.dumps({
        "write": cid, "base": "absent", "actor": ACTOR, "text": args["content"], "patch": None,
        "note": "by hand", "evidence": EVIDENCE,
    }, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    row = json.loads((root / "meta/memory.jsonl").read_text().splitlines()[-1])
    assert row["receipt"]["request"] == expected


def test_an_operation_id_is_bound_to_its_label_and_span(root):
    cid = "notes/bound"
    given = {"label": "import #3", "span": [980, 1199]}
    args, result = write(root, cid, **given)
    head = tip(root)
    for other in ({**given, "label": "import #4"}, {**given, "span": [980, 1200]}, {"label": "import #3"},
                  {"span": [980, 1199]}, {}):
        again = {k: v for k, v in args.items() if k not in given}
        refused = tool(build_server(root), "okfy_write", **again, **other)
        assert refused["error"] == "E_MEMORY_OPERATION" and refused["effect"] == "refused"
        assert "different request" in refused["message"]
        assert untouched(root, head)
    assert tool(build_server(root), "okfy_write", **args) == {**result, "replayed": True}


@pytest.mark.parametrize("bad", [
    {"label": ""}, {"label": "Nightly"}, {"label": " nightly"}, {"label": "nightly "}, {"label": "a  b"},
    {"label": "a--b"}, {"label": "#3"}, {"label": "a#3"}, {"label": "x" * 41}, {"label": "нічний"},
    {"label": "nightly): x"}, {"label": "nightly\n"},
    {"label": "nightly\n\nOkfy-Operation: 00000000-0000-4000-8000-000000000000"},
    {"span": []}, {"span": [5]}, {"span": [5, 6, 7]}, {"span": [6, 5]}, {"span": [-1, 5]}, {"span": [0, 2 ** 53]},
], ids=repr)
def test_any_other_label_or_span_is_refused_and_nothing_is_written(root, bad):
    head = tip(root)
    _, refused = write(root, "notes/refused", **bad)
    assert refused["error"] == "E_MEMORY_OPERATION" and refused["effect"] == "refused"
    assert "persisted" not in refused and untouched(root, head)
    assert "Okfy-Operation" not in refused["message"]       # nothing of the refused value comes back
    # The same request without it is an ordinary write.
    _, plain = write(root, "notes/refused")
    assert plain["effect"] == "committed"


def test_what_the_tool_schema_stops_is_refused_by_the_core_too(root):
    head = tip(root)
    for bad in ({"label": 7}, {"label": ["nightly"]}, {"span": "5-6"}, {"span": {5: 6}}, {"span": ["5", "6"]},
                {"span": [5, 6.5]}, {"span": [True, 2]}):
        with pytest.raises(ValueError, match="E_MEMORY_OPERATION"):
            proposals.write_direct(Bundle(root), "notes/core", actor=ACTOR, expect_sha256="absent",
                                   text="Body.", evidence=EVIDENCE, operation_id=ident(), **bad)
        assert untouched(root, head)
    # A tuple is the same span as a list: one canonical form in the digest.
    kwargs = dict(actor=ACTOR, expect_sha256="absent", text="Body.", evidence=EVIDENCE, operation_id=ident())
    first = proposals.write_direct(Bundle(root), "notes/core", **kwargs, span=(5, 6))
    again = proposals.write_direct(Bundle(root), "notes/core", **kwargs, span=[5, 6])
    assert first["effect"] == "committed" and again == {**first, "replayed": True}


def test_a_label_is_only_for_a_direct_write_by_path(root, tmp_path):
    head = tip(root)
    # A proposal-only page: refused, not filed as a proposal with the label dropped.
    dna = evolution.digest((root / "dna.md").read_bytes())
    for given in ({"label": "nightly"}, {"span": [1, 2]}):
        refused = tool(build_server(root), "okfy_write", concept_id="dna", expect_sha256=dna, actor=ACTOR,
                       patch=[{"old": "Operator", "new": "Agent"}], **given)
        assert "error" in refused and "label and span are only supported" in refused["message"]
        assert untouched(root, head) and not list((root / "proposals").glob("*.md"))
    # A bundle routed by type has no operation receipts: refused too.
    corpus = tmp_path / "empty-2"
    corpus.mkdir()
    typed = init_bundle(tmp_path / "typed", corpus)
    with pytest.raises(ValueError, match="label and span are only supported"):
        proposals.write_direct(Bundle(typed), "notes/x", actor=ACTOR, expect_sha256="absent",
                               text="Body.", label="nightly")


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
    assert {"label", "span"} <= set(properties)
    assert not {"label", "span"} & set(tools["okfy_reorganize"].inputSchema["properties"])
