"""What counts as the same word in a search: Ukrainian word forms and
apostrophes.

Rules only, no dictionary. The word forms are for words spelled wholly in the
Ukrainian alphabet; any other word matches itself alone.
"""
import re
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
