"""Own Okapi BM25 — no embeddings, no deps (ADR-0001, ADR-0004)."""
import math
import re
from collections.abc import Container, Iterable
from typing import NamedTuple

from okfy.words import alternates, is_compound, is_ukrainian, prose_parts, stem, without_apostrophes, words

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


def tokenize(text: str) -> list[str]:
    return [t.lower() for t in _TOKEN_RE.findall(without_apostrophes(text or ""))]


# Dropped from the QUERY only (query.search_pool): the index keeps every
# token, so no bundle's index fingerprint moves. In a small corpus a word
# like "who" carries real idf and dragged an unrelated concept to rank 2.
# ponytail: English only; add a language's words when an eval run shows the need
STOPWORDS = frozenset(
    "a an and are as at be by did do does for from how in is it of on or "
    "that the this to was what which who with".split())


def query_terms(text: str, protected: frozenset[str] | set[str] = frozenset(),
                whole_words: bool = False) -> list[str]:
    """The query's scoring terms. A stopword is dropped unless it is in
    `protected`: the query's own tokens when the whole query is a concept's
    title or alias (query.domain_tokens). A query that names a concept is
    vocabulary, not noise; the same words in any other query stay noise.
    `whole_words` keeps `rc.4` or `follow-up` one term, and each term once. A
    query of stopwords alone ("IT") then keeps them: an empty result would say
    that no page holds it."""
    found = dict.fromkeys(words(text)) if whole_words else tokenize(text)
    kept = [t for t in found if t not in STOPWORDS or t in protected]
    return kept or (list(found) if whole_words else [])


# What a match through a spelling alternation, or through one part of a
# compound, adds: this share of an exact match.
NEAR_WEIGHT = 0.4


class Term(NamedTuple):
    """One query term and the words of some vocabulary that match it."""
    text: str
    exact: tuple[str, ...]   # the word itself, or the forms of a Ukrainian word
    near: tuple[str, ...]    # its spelling alternations, or the parts of a compound


def match_terms(terms: Iterable[str], vocabulary: Iterable[str],
                folders: Container[str] = ()) -> list[Term]:
    """`terms` against `vocabulary` (the words of the pages searched). Only a
    Ukrainian word has forms (okfy.words); any other term matches itself alone.
    Several forms of one Ukrainian word in the query are one term. `folders`: the
    bundle's top folders of concept IDs, which no word made of parts starts with."""
    by_stem: dict[str, list[str]] = {}
    by_guess: dict[str, list[str]] = {}
    terms = list(terms)
    if any(is_ukrainian(w) for t in terms for w in (t, *prose_parts(t, folders))):
        for w in vocabulary:
            if is_ukrainian(w):
                by_stem.setdefault(stem(w), []).append(w)
                for guess in alternates(w):
                    by_guess.setdefault(guess, []).append(w)

    def forms(word: str) -> list[str]:
        return by_stem.get(stem(word), []) if is_ukrainian(word) else [word]

    out: list[Term] = []
    stems: set[str] = set()
    for t in terms:
        if is_ukrainian(t):
            if stem(t) in stems:
                continue
            stems.add(stem(t))
        near = [w for p in prose_parts(t, folders) if p not in STOPWORDS for w in forms(p)]
        near += [w for guess in alternates(t) for w in by_stem.get(guess, [])]
        near += by_guess.get(stem(t), [])
        out.append(Term(t, tuple(forms(t)), tuple(dict.fromkeys(near))))
    # A word that is an exact match of one term is no guess for another.
    sure = {w for t in out if not is_compound(t.text) for w in t.exact}
    return [t if is_compound(t.text) else t._replace(near=tuple(w for w in t.near if w not in sure))
            for t in out]


def matched(terms: Iterable[str], vocabulary: set[str], folders: Container[str] = ()) -> list[Term]:
    """The terms that `vocabulary` (one page's words) holds, with only the words it holds."""
    found = (t._replace(exact=tuple(w for w in t.exact if w in vocabulary))
             for t in match_terms(terms, vocabulary, folders))
    return [t for t in found if t.exact or any(w in vocabulary for w in t.near)]


class BM25:
    """`compounds`: per document, its words written with separators (okfy.words),
    counted beside its tokens and not in its length."""

    def __init__(self, docs: list[list[str]], k1: float = 1.5, b: float = 0.75,
                 compounds: list[list[str]] | None = None):
        self.k1, self.b = k1, b
        self.N = len(docs)
        self.doc_len = [len(d) for d in docs]
        self.avgdl = (sum(self.doc_len) / self.N) if self.N else 0.0
        self.tf: list[dict[str, int]] = []
        self.df: dict[str, int] = {}
        for i, d in enumerate(docs):
            counts: dict[str, int] = {}
            for t in (*d, *(compounds[i] if compounds else ())):
                counts[t] = counts.get(t, 0) + 1
            self.tf.append(counts)
            for t in counts:
                self.df[t] = self.df.get(t, 0) + 1

    def _idf(self, n: int) -> float:
        """The weight of a term that `n` documents hold."""
        return math.log(1 + (self.N - n + 0.5) / (n + 0.5))

    def _counts(self, found: tuple[str, ...]) -> dict[int, int]:
        """How often each document holds any of these words."""
        found = tuple(w for w in found if w in self.df)
        if not found:
            return {}
        if len(found) == 1:
            return {i: tf[found[0]] for i, tf in enumerate(self.tf) if found[0] in tf}
        out = {}
        for i, tf in enumerate(self.tf):
            f = sum(tf.get(w, 0) for w in found)
            if f:
                out[i] = f
        return out

    def search(self, query_tokens: list[str], n: int = 10,
               folders: Container[str] = ()) -> list[tuple[int, float]]:
        scores = [0.0] * self.N
        norm = [self.k1 * (1 - self.b + self.b * length / (self.avgdl or 1.0)) for length in self.doc_len]

        def gain(f: int, i: int) -> float:
            return f * (self.k1 + 1) / (f + norm[i])

        for term in match_terms(query_tokens, self.df, folders):
            exact, near = self._counts(term.exact), self._counts(term.near)
            if is_compound(term.text):
                # Its parts count only where the compound is not written whole, are rated by
                # their own frequency, and never as rarer than the compound itself.
                parts = {i: f for i, f in near.items() if i not in exact}
                whole = self._idf(len(exact))
                part = self._idf(max(len(parts), len(exact)))
                for i, f in exact.items():
                    scores[i] += whole * gain(f, i)
                for i, f in parts.items():
                    scores[i] += part * NEAR_WEIGHT * gain(f, i)
                continue
            idf = self._idf(len(exact.keys() | near.keys()))
            for i, f in exact.items():
                scores[i] += idf * gain(f, i)
            for i, f in near.items():
                # Only what the guess adds beside the exact matches is discounted.
                sure = exact.get(i, 0)
                scores[i] += idf * NEAR_WEIGHT * (gain(sure + f, i) - (gain(sure, i) if sure else 0.0))
        scored = [(i, s) for i, s in enumerate(scores) if s > 0.0]
        scored.sort(key=lambda x: (-x[1], x[0]))
        return scored[:n]
