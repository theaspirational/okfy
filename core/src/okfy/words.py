"""What counts as the same word in a search: Ukrainian word forms and
apostrophes (every search), and words written with separators, such as `rc.4`,
`TASK-123` or `follow-up` (a search with `whole_words`).

Rules only, no dictionary. The word forms are for words spelled wholly in the
Ukrainian alphabet; any other word matches itself alone.
"""
import datetime
import re
import unicodedata
from collections.abc import Container, Iterable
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


def prose_parts(word: str, folders: Container[str] = ()) -> list[str]:
    """The words of a compound made of letters only (follow-up, tea/coffee).
    None for a version, a numbered ID or a concept path, one that starts with one of the bundle's
    top `folders`: their parts mean something else."""
    top, slash, _ = word.partition("/")
    if not _PROSE.fullmatch(word) or (slash and top in folders):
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
def excerpt(text: str, direct: Iterable[str], near: Iterable[str], tokens: int) -> str:
    """At most about `tokens` tokens of `text` around the first of `direct`
    in it, else around the first of `near`, else its beginning."""
    direct, near = set(direct), set(near)
    wanted = direct | near
    # Same length as `text`, so that positions hold.
    plain = _APOSTROPHE.sub("ʼ", text)
    found = None
    for m in _WORD.finditer(plain):
        low = without_apostrophes(m.group(0)).lower()
        # Every form of a word is a piece of it: the forms of a long path are many, and most words have none that is asked for.
        if not any(w in low for w in wanted):
            continue
        spots = [(m.span(), {low})]
        if is_compound(low):
            spots = [(m.span(), _compound_forms(m.group(0), plain, m.start()))]
            spots += [((m.start() + p.start(), m.start() + p.end()), {without_apostrophes(p.group(0)).lower()})
                      for p in re.finditer(r"[^\W_]+", m.group(0))]
        for span, forms in spots:
            if forms & direct:
                return _around(text, _asked(m, span, forms & direct), tokens)
            if found is None and forms & near:
                found = _asked(m, span, forms & near)
    return _around(text, found or (0, 0), tokens)


def _asked(word: re.Match, span: tuple[int, int], forms: set[str]) -> tuple[int, int]:
    """Where in a compound the form stands: a long path is shown around the component that was asked for."""
    if span != word.span():
        return span
    low = word.group(0).lower()
    at, form = min(((low.find(f), f) for f in forms if f in low), default=(0, low))
    return word.start() + at, word.start() + at + len(form)


CUT = "…"
# Text without a space this near its cut is cut where the room ends.
_EDGE = 40


def _spaceless(char: str) -> bool:
    """Of a script that writes no spaces to cut at: Chinese and Japanese, Thai, Lao, Burmese and Khmer."""
    return unicodedata.east_asian_width(char) in "WF" or "\u0e00" <= char <= "\u0eff" or "\u1000" <= char <= "\u109f" or "\u1780" <= char <= "\u17ff"


def _cost(text: str) -> int:
    """In quarters of a token, with no tokenizer at hand: about four letters of English make one, and two of any other script."""
    return sum(1 if c < "\x80" else 2 for c in text)


def _around(text: str, span: tuple[int, int], tokens: int) -> str:
    """The text around `span` that `tokens` have room for, in whole words, with CUT where it goes on."""
    text, before = text.rstrip(), len(text) - len(text.lstrip())
    room = 4 * tokens
    if len(text) <= room and _cost(text) <= room:
        return text[before:]
    room -= 2 * _cost(CUT + " ")
    if room <= 0:
        return ""
    start, end = max(before, min(span[0], len(text))), min(span[1], len(text))
    # The match itself first, whole only if there is room; then half of the rest before it, and what is left after it.
    end, room = _reach(text, start, end, room)
    at, spare = _back(text, before, start, room // 2)
    to, spare = _reach(text, end, len(text), room - room // 2 + spare)
    at, _ = _back(text, before, at, spare)
    if at > before and not _spaceless(text[at]):
        at = next((i + 1 for i in range(at - 1, min(start, at + _EDGE)) if text[i].isspace()),
                  start if start - at <= _EDGE else at)
    if to < len(text) and not _spaceless(text[to]):
        to = next((i for i in range(to, max(end, to - _EDGE) - 1, -1) if text[i].isspace()),
                  end if start < end < to <= end + _EDGE else to)
    return (CUT + " " if at > before else "") + text[at:to].strip() + (" " + CUT if to < len(text) else "")


def _reach(text: str, at: int, limit: int, room: int) -> tuple[int, int]:
    """How far forward from `at` the room goes, and what is left of it."""
    while at < limit and room >= _cost(text[at]):
        room -= _cost(text[at])
        at += 1
    return at, room


def _back(text: str, limit: int, at: int, room: int) -> tuple[int, int]:
    while at > limit and room >= _cost(text[at - 1]):
        at -= 1
        room -= _cost(text[at])
    return at, room
