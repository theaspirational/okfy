import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from okfy import frontmatter
from okfy.gitenv import run_git

RESERVED_FILES = {"index.md", "log.md"}
DRAFT_DIR = "drafts"
PROPOSAL_DIR = "proposals"
CACHE_DIR = ".okfy-cache"
SKIP_DIRS = {CACHE_DIR, ".git"}
ROOT_DOC_FILES = {"README.md", "AGENTS.md", "CLAUDE.md"}  # generated docs, not concepts
# v0.24: generated, non-resident output directories. `index/` holds the
# per-directory listings `okfy package --shard-index` moves out of index.md;
# `protocols/` holds packaged discipline text (e.g. protocols/memory.md) that
# AGENTS.md only points at. Both are written by `okfy package`, never by an
# owner or agent, so they are reserved the same way index.md/log.md are:
# excluded from concept discovery unconditionally, at the bundle root only.
RESERVED_DIRS = {"index", "protocols"}
RESERVED_ID_ROOTS = {"meta", PROPOSAL_DIR, DRAFT_DIR} | RESERVED_DIRS | SKIP_DIRS
# What `okfy init` writes: a bundle is known by these, not by its folder name,
# because `--embed` may put one at any path inside the corpus.
BUNDLE_MARKERS = {"meta/purpose.md": "Purpose", "meta/corpus.md": "CorpusSnapshot"}


def markers_match(read) -> bool:
    """`read(rel)` returns the text of a marker file (or raises OSError /
    UnicodeDecodeError / ValueError when it is absent or unreadable). True iff
    every marker is there with the frontmatter `type` init gives it."""
    for rel, typ in BUNDLE_MARKERS.items():
        try:
            meta, _ = frontmatter.parse(read(rel))
        except (OSError, ValueError):            # absent, undecodable, not frontmatter
            return False
        if meta.get("type") != typ:
            return False
    return True


def is_bundle_dir(path) -> bool:
    """The marker files with the frontmatter `type` init gives them: a corpus
    folder that merely has its own meta/purpose.md and meta/corpus.md is corpus."""
    return markers_match(lambda rel: (Path(path) / rel).read_text(encoding="utf-8"))


def drop_bundle_paths(root, rels, is_bundle=None) -> list[str]:
    """`rels` (posix, relative to `root`) minus every path inside a bundle
    nested under `root` — a corpus listing must not read a bundle as corpus.
    `is_bundle(dir_rel)` decides whether a directory is a bundle; the default
    reads the live files under `root` (is_bundle_dir). Git-mode diffs pass a
    probe over a committed tree instead (update.corpus_diff)."""
    seen: dict[str, bool] = {}
    probe = is_bundle or (lambda d: is_bundle_dir(Path(root) / d))

    def inside(rel: str) -> bool:
        parts = rel.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            d = "/".join(parts[:i])
            if d not in seen:
                seen[d] = probe(d)
            if seen[d]:
                return True
        return False
    return [r for r in rels if not inside(r)]


@dataclass
class Concept:
    id: str
    path: Path
    meta: dict
    body: str


def page_text(raw: bytes) -> str:
    """A page as every reader sees it: line ends as `\n`; a byte that is not UTF-8 as U+FFFD."""
    return raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def hidden(name: str) -> bool:
    """A name at the bundle root that another program keeps its own things under: nothing of the bundle is there."""
    return name.startswith(".")


def _is_concept_path(parts: tuple[str, ...], include_drafts=False, include_proposals=False) -> bool:
    """Whether the .md file at these path parts below the bundle root holds a concept."""
    if hidden(parts[0]) or parts[0] in RESERVED_DIRS or parts[-1] in RESERVED_FILES:
        return False
    if len(parts) == 1 and parts[0] in ROOT_DOC_FILES:
        return False
    if parts[0] == DRAFT_DIR and not include_drafts:
        return False
    return include_proposals or parts[0] != PROPOSAL_DIR


class Bundle:
    has_cache = True         # `.okfy-cache/index.json` describes these files

    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise FileNotFoundError(f"bundle root not found: {self.root}")

    def iter_md_files(self, include_drafts=False, include_proposals=False):
        for p in sorted(self.root.rglob("*.md")):
            if _is_concept_path(p.relative_to(self.root).parts, include_drafts, include_proposals):
                yield p

    def concept_id(self, path: Path) -> str:
        return path.relative_to(self.root).with_suffix("").as_posix()

    def load(self, path: Path) -> Concept:
        meta, body = frontmatter.parse(path.read_text(encoding="utf-8"))
        return Concept(self.concept_id(path), path, meta, body)

    def concepts(self, include_drafts=False, include_proposals=False) -> list[Concept]:
        return [self.load(p) for p in self.iter_md_files(include_drafts, include_proposals)]

    def get(self, cid: str) -> Concept | None:
        p = (self.root / f"{cid}.md").resolve()
        if not p.is_relative_to(self.root) or not p.is_file():
            return None
        return self.load(p)

    def pages(self, prefix: str = ""):
        """`(id, bytes)` of every concept file whose ID starts with `prefix`,
        sorted by path. What went away, cannot be read or is no file is left out."""
        for p in self.iter_md_files():
            cid = self.concept_id(p)
            if cid.startswith(prefix):
                raw = self.page(cid)
                if raw is not None:
                    yield cid, raw

    def folders(self) -> set[str]:
        """The top folders that concept IDs start with. A link is none: its pages are not read either."""
        with os.scandir(self.root) as scan:
            tops = [e.name for e in scan if e.is_dir(follow_symlinks=False)]
        return {top for top in tops
                if any(f.endswith(".md") and _is_concept_path((top, f))
                       for _, _, files in os.walk(self.root / top) for f in files)}

    def page(self, cid: str) -> bytes | None:
        path = self.root / f"{cid}.md"
        try:
            return path.read_bytes() if path.is_file() else None    # a pipe would never end
        except OSError:
            return None

    def purpose(self) -> dict:
        c = self.get("meta/purpose")
        return c.meta if c else {}

    def plan(self) -> Concept | None:
        return self.get("meta/extraction-plan")


class CommittedBundle(Bundle):
    """The concept pages of one commit of the bundle's repository, whatever its
    files, index and branches hold now. It gives pages, not files: `page`,
    `pages`, `get` and what reads through them.

    Only plain files count: a symlink or a submodule in the commit is no page.
    Raises ValueError E_QUERY_COMMIT when the commit, or a page of it, is not there
    or not intact: an incomplete answer would look like a complete one."""
    has_cache = False

    def __init__(self, root: Path, commit: str):
        super().__init__(root)
        self.commit = commit
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
            raise self._refusal(f"{commit!r} is not a full commit ID")
        kind, _ = self._objects([commit])[commit]
        if kind != "commit":
            raise self._refusal(f"{commit} is a {kind}, not a commit")
        self._oids: dict[str, str] = {}
        self._read: dict[str, bytes] = {}      # what `pages` already fetched and checked
        for row in self._git("ls-tree", "-r", "-z", commit).split(b"\0")[:-1]:
            head, name = row.split(b"\t", 1)
            mode, _, oid = head.decode("ascii").split(" ")
            path = os.fsdecode(name)
            if mode.startswith("100") and path.endswith(".md") and _is_concept_path(tuple(path.split("/"))):
                self._oids[path.removesuffix(".md")] = oid

    @staticmethod
    def _refusal(why: str) -> ValueError:
        return ValueError(f"E_QUERY_COMMIT: {why} — pass the full ID of a commit whose objects this repository has")

    def _git(self, *args, **kw) -> bytes:
        # No transport: in a partial clone git would ask a remote for an object that is not here.
        r = run_git(self.root, "--no-replace-objects", *args, capture_output=True,
                    env={"GIT_ALLOW_PROTOCOL": "", "GIT_OPTIONAL_LOCKS": "0"}, **kw)
        if r.returncode != 0:
            raise self._refusal("git could not read it: " + r.stderr.decode("utf-8", "replace").strip()[:200])
        return r.stdout

    def _objects(self, oids: list[str]) -> dict[str, tuple[str, bytes]]:
        out = self._git("cat-file", "--batch", "--buffer", input="".join(f"{o}\n" for o in oids).encode())
        found, at = {}, 0
        for oid in oids:
            end = out.find(b"\n", at)
            head = out[at:end].decode("utf-8", "replace").split(" ")
            if len(head) != 3 or head[0] != oid:
                raise self._refusal(f"object {oid} is missing or unreadable")
            data = out[end + 1:end + 1 + int(head[2])]
            digest = hashlib.sha1 if len(oid) == 40 else hashlib.sha256
            # Git prints a loose object without checking it against its name.
            if digest(f"{head[1]} {len(data)}\0".encode() + data).hexdigest() != oid:
                raise self._refusal(f"object {oid} is damaged")
            found[oid] = (head[1], data)
            at = end + 1 + len(data) + 1
        return found

    def pages(self, prefix: str = ""):
        wanted = {cid: self._oids[cid] for cid in sorted(self._oids, key=lambda c: f"{c}.md".split("/"))
                  if cid.startswith(prefix)}
        objects = self._objects(sorted(set(wanted.values()))) if wanted else {}
        self._read.update((oid, data) for oid, (_, data) in objects.items())
        for cid, oid in wanted.items():
            yield cid, self._read[oid]

    def folders(self) -> set[str]:
        return {cid.partition("/")[0] for cid in self._oids if "/" in cid}

    def page(self, cid: str) -> bytes | None:
        oid = self._oids.get(cid)
        if oid is not None and oid not in self._read:
            self._read[oid] = self._objects([oid])[oid][1]
        return None if oid is None else self._read[oid]

    def get(self, cid: str) -> Concept | None:
        raw = self.page(cid)
        return None if raw is None else Concept(cid, self.root / f"{cid}.md", *frontmatter.parse(page_text(raw)))


def listing_paths(bundle, unreadable: list[str]):
    """Live concept discovery: surface failed subtrees, never follow links.

    Keep Bundle.iter_md_files' root exclusions without changing legacy scans.
    A trailing slash in unreadable denotes an unenumerated directory (./ for
    the root); other entries name concept ids or refused symlink paths.
    """
    pending = [bundle.root]
    excluded = RESERVED_DIRS | {DRAFT_DIR, PROPOSAL_DIR}
    while pending:
        directory = pending.pop()
        rel_dir = directory.relative_to(bundle.root).as_posix()
        try:
            with os.scandir(directory) as scan:
                children = sorted(scan, key=lambda e: e.name)
        except OSError:
            unreadable.append(rel_dir + "/")
            continue
        for entry in children:
            path = directory / entry.name
            if directory == bundle.root and (hidden(entry.name) or entry.name in excluded):
                continue
            rel = path.relative_to(bundle.root).as_posix()
            try:
                mode = entry.stat(follow_symlinks=False).st_mode
            except OSError:
                unreadable.append(bundle.concept_id(path) if path.suffix == ".md" else rel)
                continue
            if stat.S_ISDIR(mode):
                pending.append(path)
                continue
            if entry.name in RESERVED_FILES:
                continue
            if directory == bundle.root and entry.name in ROOT_DOC_FILES:
                continue
            if stat.S_ISLNK(mode):
                # Refuse even in-root links: do not inspect a target to decide
                # whether an otherwise skipped link is an unreadable subtree.
                unreadable.append(bundle.concept_id(path) if path.suffix == ".md" else rel + "/")
            elif path.suffix == ".md":
                if stat.S_ISREG(mode):
                    yield path
                else:
                    unreadable.append(bundle.concept_id(path))
