"""What counts as the same word in a search: Ukrainian word forms and
apostrophes (every search), and words written with separators, such as `rc.4`,
`TASK-123` or `follow-up` (a search with `whole_words`).

Rules only, no dictionary. The word forms are for words spelled wholly in the
Ukrainian alphabet; any other word matches itself alone.
"""
import datetime
import re
from collections.abc import Iterable
from functools import lru_cache

# The marks people type inside пам'ять. Between two Ukrainian letters they are
# one apostrophe and not a word boundary; elsewhere (don't, 'quoted') nothing changes.
_APOSTROPHE = re.compile(r"(?<=[а-щьюяіїєґ])['’‘ʼʻ`´](?=[а-щьюяіїєґ])", re.IGNORECASE)


def without_apostrophes(text: str) -> str:
    return _APOSTROPHE.sub("", text)


# ---------------------------------------------------------------- word forms
_UKRAINIAN = re.compile(r"[а-щьюяіїєґ]+")
# One common noun or adjective ending, never a chain of suffixes.
_ENDING = re.compile(
    r"(?:і?ями|ами|ими|іми|ь?ого|ь?ому|ь?ої|ою|ею|і?єю|ом|ем|єм|ів|їв|ей|ах|і?ях|ам|і?ям"
    r"|ий|ій|их|іх|им|ім|ія|ію|ії|[аиіїуоеєюяь])$")
_DOUBLED = re.compile(r"([дтзсцлнжчш])\1$")
_CLOSED_I = re.compile(r"і(?:ст|[бвгґджзклмнпрстфхцчшщ])$")


def is_ukrainian(word: str) -> bool:
    return _UKRAINIAN.fullmatch(word) is not None


@lru_cache(maxsize=1 << 17)
def stem(word: str) -> str:
    """запису, записами -> запис. A word that is short or not Ukrainian is its own stem."""
    if len(word) < 4 or not is_ukrainian(word):
        return word
    base = _ENDING.sub("", word, count=1)
    if len(base) < 3 or base == word:
        return word
    return _DOUBLED.sub(r"\1", base)          # пам'яттю / пам'ять, рішення / рішень


@lru_cache(maxsize=1 << 17)
def alternates(word: str) -> tuple[str, ...]:
    """Other stems this Ukrainian word may have: стіл / столу, книга / книзі.
    Guesses in the marked direction only; two guesses are never chained."""
    base = stem(word)
    if len(base) < 3 or not is_ukrainian(base):
        return ()
    out = []
    m = _CLOSED_I.search(base)
    if m:
        head, tail = base[:m.start()], base[m.start() + 1:]
        out += [head + "о" + tail, head + "е" + tail]      # стіл / столу, піч / печі
    if len(base) > 3 and base.endswith("ок"):
        out.append(base[:-2] + "к")                        # зв'язок / зв'язку
    for ending, consonant in (("зі", "г"), ("ці", "к"), ("сі", "х")):
        if word.endswith(ending):
            out.append(base[:-1] + consonant)              # книга / книзі
    return tuple(out)


# ------------------------------------------------- words written with separators
_WORD = re.compile(r"[^\W_]+(?:(?:[./]|[-_]+)[^\W_]+)*")
# Tried only where a word starts, and never given back a letter: linear in a long run of letters.
_COMPOUND = re.compile(r"(?<![^\W_])[^\W_]++(?:(?:[./]|[-_]+)[^\W_]+)+")
_SEPARATOR = re.compile(r"[./_-]")
_PROSE = re.compile(r"[^\W\d_]+(?:(?:-[^\W\d_]+)+|/[^\W\d_]+)")
_RELEASE_TAG = re.compile(r"-(rc\.\d+)$")
# The number of v0.32.0 and of gpt-5.5: a letter or a name of letters, then digits with a dot.
_NUMBERED = re.compile(r"(?:v|(?:[^\W\d_]+-)+v?)(\d+(?:\.\d+)+)")
# Of a longer path every component, and runs up to this long: all runs of a path of n would be n * n / 2.
_RUN = 8
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}(?:t\d{2})?")
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T[\d:+.Z-]*[\dZ](?=\.?(?:[\s'\"`,;)\]!?|]|$))")


def words(text: str) -> list[str]:
    """The words of a query, separators kept: `rc.4` and `follow-up` are one word each."""
    return [w.lower() for w in _WORD.findall(without_apostrophes(text or ""))]


def is_compound(word: str) -> bool:
    return _SEPARATOR.search(word) is not None


def prose_parts(word: str) -> list[str]:
    """The words of a compound made of letters only (follow-up, Slack/Zulip).
    None for a version, a numbered ID or a concept path: their parts mean something else."""
    if not _PROSE.fullmatch(word) or word.startswith(("notes/", "core/", "dna/", "meta/")):
        return []
    return re.split(r"[-/]", word)


def _is_date(stamp: str) -> bool:
    try:
        datetime.datetime.fromisoformat(stamp)
    except ValueError:
        return False
    return True


def _compound_forms(raw: str, text: str, at: int) -> set[str]:
    """What the compound `raw`, found at text[at:], may be asked for as: itself,
    one or several neighbouring components of a path, a file name without `.md`, the
    release tag of a version (v0.32.0-rc.4), the number of a named or `v` version
    (gpt-5.5, v0.32.0), and the day and the month of a date or timestamp."""
    low = raw.lower()
    forms = {low}
    parts = low.split("/")
    runs = ("/".join(parts[i:i + n]) for i in range(len(parts)) for n in range(1, min(_RUN, len(parts) - i) + 1))
    for name in (low, *runs):
        forms.add(name)
        name = name.removesuffix(".md")
        forms.add(name)
        tag = _RELEASE_TAG.search(name)
        if tag:
            forms.add(tag.group(1))
        number = _NUMBERED.fullmatch(name)
        if number:
            forms.add(number.group(1))
    if _DAY.fullmatch(low):
        stamp = low
        if len(low) > 10:                  # the word ends at the first colon of a timestamp
            m = _TIMESTAMP.match(text, at)
            stamp = m.group(0) if m else ""
        if _is_date(stamp):
            forms |= {low[:10], low[:7]}
    return {f for f in forms if is_compound(f)}


def compounds(text: str) -> list[str]:
    """Every compound a page's text can be found by, one entry per occurrence."""
    text = without_apostrophes(text or "")
    return [f for m in _COMPOUND.finditer(text) for f in sorted(_compound_forms(m.group(0), text, m.start()))]


# ---------------------------------------------------------------- excerpts
_SHOWN_FIELDS = re.compile(
    r"^(?:title|description|aliases|tags|period_start|period_end):[^\n]*(?:\n[ \t-][^\n]*)*", re.MULTILINE)


def excerpt(text: str, direct: Iterable[str], near: Iterable[str], chars: int) -> str:
    """At most `chars` characters of a page's text around the first of `direct`
    in it, else around the first of `near`. Of the frontmatter only the fields a search reads count."""
    if len(text) <= chars:
        return text
    direct, near = set(direct), set(near)
    head = text.find("\n---", 3) if text.startswith("---\n") else -1
    fields = [m.span() for m in _SHOWN_FIELDS.finditer(text, 0, max(head, 0))]
    # Same length as `text`, so that positions hold.
    plain = _APOSTROPHE.sub("ʼ", text)
    found = None
    for m in _WORD.finditer(plain):
        if m.start() < head and not any(a <= m.start() < b for a, b in fields):
            continue
        spots = [(m.span(), {without_apostrophes(m.group(0)).lower()})]
        if is_compound(m.group(0)):
            spots = [(m.span(), _compound_forms(m.group(0), plain, m.start()))]
            spots += [((m.start() + p.start(), m.start() + p.end()), {without_apostrophes(p.group(0)).lower()})
                      for p in re.finditer(r"[^\W_]+", m.group(0))]
        for span, forms in spots:
            if forms & direct:
                return _around(text, span, chars)
            if found is None and forms & near:
                found = span
    return _around(text, found or (0, 0), chars)


def _around(text: str, span: tuple[int, int], chars: int) -> str:
    start, end = span
    left = max(0, (chars - (end - start)) // 2)
    at = max(0, min(start - left, len(text) - chars))
    return text[at:at + chars]
