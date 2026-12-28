"""okfy_query finds Ukrainian word forms, and searches one folder or one commit."""
import hashlib
import json
import math
import os
import subprocess

import pytest

from okfy import frontmatter, index
from okfy.bm25 import BM25, NEAR_WEIGHT, tokenize
from okfy.bundle import Bundle
from okfy.query import query
from okfy.words import stem
from okfy_mcp import handlers
from okfy_mcp.resolve import Target
from okfy_mcp.server import build_server


def page(title="", description="", body="", type_="note", **more) -> str:
    extra = "".join(f"{k}: {v}\n" for k, v in more.items())
    return f"---\ntype: {type_}\ntitle: {title!r}\ndescription: {description!r}\n{extra}---\n\n{body}\n"


def write(root, files: dict[str, str]) -> None:
    for name, text in files.items():
        p = root / f"{name}.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


def git(root, *args) -> str:
    return subprocess.run(["git", "-C", root, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           "-c", "commit.gpgsign=false", *args], check=True, capture_output=True, text=True).stdout.strip()


def commit(root) -> str:
    git(root, "add", "-A")
    git(root, "commit", "-qm", "x")
    return git(root, "rev-parse", "HEAD")


@pytest.fixture
def root(tmp_path):
    write(tmp_path, {"meta/purpose": page(type_="Purpose"), "meta/corpus": page(type_="CorpusSnapshot")})
    git(tmp_path, "init", "-q")
    return tmp_path


def bodies(root, **texts: str) -> None:
    write(root, {f"notes/{k}": page(body=v) for k, v in texts.items()})


def ids(root, text, **kw) -> list[str]:
    return [h["id"].removeprefix("notes/") for h in query(Bundle(root), text, **kw)["results"]]


# ------------------------------------------------------------ word forms
@pytest.mark.parametrize("asked", ["пам'ять", "ПАМ’ЯТІ", "памʼять", "пам`ять", "память"])
def test_an_apostrophe_is_part_of_the_word_whichever_mark_it_is(root, asked):
    bodies(root, a="Пам'ять", b="памʼяті", c="пам’яттю", split="пам ять яті", other="пам’ятник")
    assert sorted(ids(root, asked)) == ["a", "b", "c"]


def test_endings_match_both_ways_and_look_alikes_do_not(root):
    forms = ["ціна", "ціни", "ціні", "ціну", "ціною", "цін", "цінам", "цінами", "цінах"]
    others = ["цінність", "оцінка", "цінник", "ціль", "рука", "річка"]
    bodies(root, **{f"w{i}": w for i, w in enumerate(forms + others)})
    for asked in forms:
        assert sorted(ids(root, asked, n=50)) == sorted(f"w{i}" for i in range(len(forms)))
    for asked in ("підпис", "місток", "як"):
        assert ids(root, asked) == []


@pytest.mark.parametrize("one, other", [("стіл", "столу"), ("книга", "книзі"), ("зв'язок", "зв’язку"), ("піч", "печі")])
def test_a_spelling_alternation_is_found_below_the_exact_form_in_both_directions(root, one, other):
    bodies(root, a=one, b=other, c="столику книжка печиво")
    assert ids(root, one) == ["a", "b"]
    assert ids(root, other) == ["b", "a"]
    out = query(Bundle(root), one)["results"]
    assert out[1]["score"] / out[0]["score"] == pytest.approx(NEAR_WEIGHT, abs=2e-3)


def test_several_forms_of_one_word_are_one_term(root):
    bodies(root, a="ціна запису", b="запис")
    assert query(Bundle(root), "ціна ціни ціну")["results"] == query(Bundle(root), "ціна")["results"]


def test_other_languages_and_identifiers_match_exactly_as_before(root):
    for word in ("releases", "rc", "don", "жыў", "ёлка", "так", "task1"):
        assert stem(word) == word
    assert tokenize("Don't `quote' rc.4 O’Neil") == ["don", "t", "quote", "rc", "4", "o", "neil"]
    bodies(root, a="release rc.4 TASK-7", b="releases rc.5")
    assert ids(root, "release") == ["a"]
    assert ids(root, "rc.4") == ["a", "b"]           


def test_the_score_of_english_is_plain_bm25():
    docs = [["price", "list", "price"], ["price"], ["other", "words", "here", "now"]]
    average = sum(map(len, docs)) / 3
    def expected(f, length):
        return math.log(1 + 1.5 / 2.5) * f * 2.5 / (f + 1.5 * (0.25 + 0.75 * length / average))
    found = dict(BM25(docs).search(["price"]))
    assert found == {0: pytest.approx(expected(2, 3)), 1: pytest.approx(expected(1, 1))}


# ------------------------------------------------------------ folder
def test_prefix_searches_one_folder_ranked_on_its_own(root):
    write(root, {"notes/a": page(body="garden"), "notes/team/b": page(body="garden"),
                 "notes-old/c": page(body="garden"), "core/d": page(body="garden")})
    b = Bundle(root)
    assert ids(root, "garden", prefix="notes/") == ["a", "team/b"]
    out = query(b, "garden", prefix="notes")
    assert out["prefix"] == "notes/" and "commit" not in out
    assert out["results"] == query(b, "garden", prefix="notes/")["results"]
    assert ids(root, "garden", prefix="notes/team/") == ["team/b"]
    # The other folders do not weigh in: two documents, both hold the word.
    assert out["results"][0]["score"] == round(math.log(1 + 0.5 / 2.5), 3)
    assert "prefix" not in query(b, "garden")
    for bad in ("", "/", "/notes", "notes//a", "../x", "notes/./a"):
        with pytest.raises(ValueError, match="E_QUERY_PREFIX"):
            query(b, "garden", prefix=bad)
    for bad in ("", "/notes"):
        with pytest.raises(ValueError, match="E_QUERY_PREFIX"):
            query(b, "garden", exclude_prefix=bad)
    assert handlers.h_query(Target(root), "garden", prefix="none/")["empty_reason"] == "filtered-out"
    assert handlers.h_query(Target(root), "nowhere", prefix="notes/")["empty_reason"] == "no-term-matched"


def test_exclude_prefix_leaves_one_folder_out_by_its_name_and_not_its_type(root):
    write(root, {"notes/a": page(body="garden"), "notes/meetings/x": page(type_="Meeting", body="garden"),
                 "notes/misfiled": page(type_="Meeting", body="garden"), "notes/meetings-old/y": page(body="garden")})
    out = query(Bundle(root), "garden", prefix="notes/", exclude_prefix="notes/meetings")
    assert sorted(h["id"] for h in out["results"]) == ["notes/a", "notes/meetings-old/y", "notes/misfiled"]


# ------------------------------------------------------------ commit
def test_commit_searches_that_version_and_nothing_else(root):
    bodies(root, a="first garden", b="gone")
    (root / "notes/link.md").symlink_to(root / "meta/purpose.md")
    v1 = commit(root)
    bodies(root, a="second garden")
    (root / "notes/b.md").unlink()
    v2 = commit(root)
    bodies(root, a="draft", c="garden draft")
    git(root, "add", "notes/c.md")
    b = Bundle(root)
    for version, body in ((v1, "gone"), (v2, None)):
        out = query(b, "garden", commit=version)
        assert out["commit"] == version
        assert [h["id"] for h in out["results"]] == ["notes/a"]
        assert out["results"][0]["bytes"] == int(git(root, "cat-file", "-s", f"{version}:notes/a.md"))
        assert [h["id"] for h in query(b, "gone", commit=version)["results"]] == (["notes/b"] if body else [])
    assert ids(root, "draft") == ["a", "c"]
    assert query(b, "draft", commit=v2)["results"] == []
    assert handlers.h_query(Target(root), "draft", commit=v2)["empty_reason"] == "no-term-matched"


def test_a_commit_that_cannot_be_read_whole_is_refused_not_answered(root):
    bodies(root, a="first garden", b="other")
    v1 = commit(root)
    t = Target(root)
    git(root, "tag", "-a", "-m", "t", "v", v1)
    for bad in ("main", "HEAD", v1[:12], v1.upper(), "f" * 40, git(root, "rev-parse", "v"), git(root, "rev-parse", f"{v1}^{{tree}}")):
        assert handlers.safe_call(handlers.h_query, t, "garden", commit=bad)["error"] == "E_QUERY_COMMIT", bad
    assert handlers.safe_call(handlers.h_query, t, "garden", commit=v1, passages=True)["error"] == "E_QUERY_COMMIT"
    oid = git(root, "rev-parse", f"{v1}:notes/b.md")
    path = root / ".git/objects" / oid[:2] / oid[2:]
    other = git(root, "rev-parse", f"{v1}:notes/a.md")
    whole = path.read_bytes()
    path.chmod(0o600)
    for damage in (whole[:8], (root / ".git/objects" / other[:2] / other[2:]).read_bytes(), None):
        path.write_bytes(damage) if damage else path.unlink()
        out = handlers.safe_call(handlers.h_query, t, "garden", commit=v1)
        assert out["error"] == "E_QUERY_COMMIT" and "results" not in out
    path.write_bytes(whole)
    assert [h["id"] for h in handlers.h_query(t, "garden", commit=v1)["results"]] == ["notes/a"]


# ------------------------------------------------------------ pages
def test_a_page_that_does_not_parse_is_found_by_its_text_and_hides_no_other(root):
    bodies(root, good="garden")
    write(root, {"notes/bare": "garden without frontmatter", "notes/broken": "---\ntitle: [\n---\ngarden",
                 "notes/shape": "---\ntype: [a]\naliases: 5\n---\ngarden"})
    (root / "notes/bytes.md").write_bytes(b"\xffgarden \xfe garden")
    v = commit(root)
    for more in ({}, {"commit": v}, {"exclude_type": ["Meeting"]}):
        assert sorted(ids(root, "garden", **more)) == ["bare", "broken", "bytes", "good", "shape"]


@pytest.mark.anyio
async def test_the_tool_offers_the_new_arguments_and_all_are_optional(root):
    write(root, {"notes/a": page(body="Пам’ять rc.4"), "core/b": page(body="пам'ять")})
    v = commit(root)
    server = build_server(root)
    tool = next(t for t in await server.list_tools() if t.name == "okfy_query")
    assert tool.inputSchema["required"] == ["text"]
    assert {"prefix", "commit"} <= tool.inputSchema["properties"].keys()
    answer = await server.call_tool("okfy_query", {"text": "пам'яттю", "prefix": "notes/", "commit": v})
    out = json.loads(answer[0].text)
    assert [h["id"] for h in out["results"]] == ["notes/a"]
    assert (out["prefix"], out["commit"]) == ("notes/", v)
    assert out["results"][0]["matched"]["terms"] == ["памяттю"]


@pytest.fixture
def anyio_backend():
    return "asyncio"


# ------------------------------------------------------------ found in review
def test_a_title_or_description_that_is_no_text_hides_no_page(root):
    bodies(root, good="garden")
    write(root, {"notes/day": "---\ntype: note\ntitle: 2026-12-15\ndescription: 5\n---\ngarden",
                 "notes/empty": "---\ntype: note\ntitle:\ndescription:\n---\ngarden",
                 "notes/shape": "---\ntype: note\ntitle: [a, b]\ndescription: {a: 1}\n---\ngarden"})
    hits = {h["id"]: h for h in handlers.h_query(Target(root), "garden", prefix="notes/")["results"]}
    assert set(hits) == {"notes/good", "notes/day", "notes/empty", "notes/shape"}
    assert (hits["notes/day"]["title"], hits["notes/day"]["description"], hits["notes/empty"]["title"]) == ("2026-12-15", "5", "")


def test_a_pipe_among_the_pages_does_not_stop_the_search(root):
    bodies(root, a="garden")
    os.mkfifo(root / "notes/pipe.md")
    assert ids(root, "garden") == ["a"]


def test_searches_of_two_folders_in_turn_parse_each_page_once(root, monkeypatch):
    bodies(root, a="garden", b="gardens")
    write(root, {"notes/meetings/r": page(type_="Meeting", body="garden")})
    parsed, parse = [], frontmatter.parse
    monkeypatch.setattr(index.frontmatter, "parse", lambda text, fast=False: parsed.append(text) or parse(text, fast))
    entries = lambda prefix: [e["id"] for e in index.search_entries(Bundle(root), prefix)]  # noqa: E731
    monkeypatch.setattr(index, "_searched", {})
    for _ in range(2):
        assert entries("notes/") == ["notes/a", "notes/b", "notes/meetings/r"]
        assert entries("notes/meetings/") == ["notes/meetings/r"]
    assert len(parsed) == 3
    (root / "notes/b.md").unlink()
    entries("notes/")
    assert {e["id"] for e in index._searched.values()} == {"notes/a", "notes/meetings/r"}


def test_a_cache_written_before_the_apostrophe_was_one_word_is_not_searched(root):
    """A bundle packaged by the OKFy before this search, and no page changed since."""
    bodies(root, a="пам'ять")
    built = index.build_index(Bundle(root))
    for e in built["concepts"]:
        e["tokens"] = [w for t in e["tokens"] for w in (("пам", "ять") if t == "память" else (t,))]
    old = {**built, "schema": "okfy-index@2", "content_fingerprint": index.content_digest(built["concepts"])}
    (root / "meta/package.json").write_text("{}")
    index.save_index(Bundle(root), old)
    assert ids(root, "пам'ять") == ["a"]


def test_a_page_and_the_listing_can_be_read_at_a_commit_too(root):
    bodies(root, a="first", b="gone")
    v1, t = commit(root), Target(root)
    text = (root / "notes/a.md").read_text()
    bodies(root, a="draft", c="new")
    (root / "notes/b.md").unlink()
    shown = handlers.h_show(t, "notes/a", commit=v1)
    assert (shown["content"], shown["sha256"], shown["commit"]) == (text, hashlib.sha256(text.encode()).hexdigest(), v1)
    listed = handlers.h_overview(t, listing=True, commit=v1)
    assert [c["id"] for c in listed["concepts"]] == ["meta/corpus", "meta/purpose", "notes/a", "notes/b"]
    assert (listed["commit"], listed["unreadable"], listed["concepts"][2]["sha256"]) == (v1, [], shown["sha256"])
    assert "commit" not in handlers.h_overview(t, listing=True) and "draft" in handlers.h_show(t, "notes/a")["content"]
    for call in (lambda: handlers.h_show(t, "notes/c", commit=v1), lambda: handlers.h_show(t, "notes/a", commit="HEAD"),
                 lambda: handlers.h_show(t, concept_ids=["notes/a"], commit=v1), lambda: handlers.h_overview(t, commit=v1)):
        assert "error" in handlers.safe_call(call)


