"""Plain-text queries: FTS5 phrases, word forms, strict boundaries and short excerpts."""

import re
import unicodedata
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Protocol

from snowballstemmer.english_stemmer import EnglishStemmer
from snowballstemmer.russian_stemmer import RussianStemmer

from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.services.policy import clean_text

MAX_QUERY = 160
# Combining marks that FTS5 `unicode61` keeps inside a word, such as the stress in "за́мок".
_MARKS = "\u0300-\u0304\u0306-\u030c\u030f\u0311\u031b\u0323-\u0328\u032d\u032e\u0330\u0331"
_WORD = rf"[\w{_MARKS}]"
_NOTHING = re.compile(r"(?!)")
_LETTERS = re.compile(rf"(?:[^\W\d_][{_MARKS}]*){{3,}}")
LONG = 4  # letters from which a term also matches the beginning of a longer word


_CYRILLIC = re.compile(r"[а-яё]+")
_LATIN = re.compile(r"[a-z]+")
# A vowel that comes and goes: ошибка, ошибок; настройка, настроек; строка, строк.
_FLEETING = re.compile(r"(?<=[бвгджзклмнпрстфхцчшщь])[ое]к$")
_FLEETING_AFTER_VOWEL = re.compile(r"(?<=[аеиоуыэюя])ек$")
MIN_PREFIX = 3


class _Term(Protocol):
    @property
    def fts(self) -> str | None:
        """Safe FTS5 expression, None for a term without letters and digits."""
        ...

    def search(self, text: str) -> tuple[int, int] | None: ...


class _Exact:
    """`API-314`, `!42` and `retry_policy` match only between word boundaries."""

    def __init__(self, term: str) -> None:
        # FTS5 splits a quoted term exactly as it split the stored text.
        self.fts = _quoted(term) if re.search(r"\w", term) else None
        self._pattern = _pattern(term)

    def search(self, text: str) -> tuple[int, int] | None:
        match = self._pattern.search(text)
        return match.span() if match else None


class _Word:
    """Any form of the word, and longer words that start with it."""

    def __init__(self, term: str) -> None:
        self._start = _folded(term)
        self._bases = _bases(self._start)
        beginnings = _beginnings(self._start) | {term, term.lower()}
        self._long = sum(char.isalpha() for char in term) >= LONG
        self.fts = "(" + " OR ".join(_quoted(text) + "*" for text in sorted(beginnings)) + ")"
        options = "|".join(re.escape(text) for text in sorted(beginnings))
        self._candidates = re.compile(rf"(?<!{_WORD})(?:{options}){_WORD}*", re.IGNORECASE)

    def search(self, text: str) -> tuple[int, int] | None:
        for match in self._candidates.finditer(text):
            word = _folded(match[0])
            if self._bases & _bases(word) or (self._long and word.startswith(self._start)):
                return match.span()
        return None


@dataclass(frozen=True, slots=True)
class Query:
    """All whitespace-separated terms must occur.

    A term of three or more letters matches the forms of that word. Every other term, such as
    `API-314`, `!42` or `retry_policy`, must match exactly between word boundaries.
    """

    text: str
    fts: str  # safe FTS5 expression; selects candidates only
    _terms: tuple[_Term, ...]
    _literal: re.Pattern[str]

    @classmethod
    def parse(cls, raw: str) -> Query:
        text = " ".join(clean_text(raw).split())
        if not 1 <= len(text) <= MAX_QUERY:
            raise ToolError("invalid_argument", f"query must have 1 to {MAX_QUERY} characters.")
        terms = tuple(
            _Word(term) if _LETTERS.fullmatch(term) else _Exact(term) for term in text.split(" ")
        )
        expressions = [term.fts for term in terms if term.fts]
        if not expressions:
            raise ToolError("invalid_argument", "query must contain a letter or a digit.")
        return cls(text, " AND ".join(expressions), terms, _pattern(text))

    def find(self, text: str) -> tuple[int, int] | None:
        """Span of the first term, or None unless every term matches."""
        spans = []
        for term in self._terms:
            span = term.search(text)
            if span is None:
                return None
            spans.append(span)
        return min(spans)

    def exact(self, text: str) -> bool:
        """The whole query occurs literally between word boundaries."""
        return self._literal.search(text) is not None

    def by_date(self) -> Query:
        """The same matches without a preference for exact ones."""
        return replace(self, _literal=_NOTHING)


def _quoted(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def _pattern(term: str) -> re.Pattern[str]:
    left = rf"(?<!{_WORD})" if re.match(_WORD, term) else ""
    right = rf"(?!{_WORD})" if re.search(rf"{_WORD}\Z", term) else ""
    return re.compile(left + re.escape(term) + right, re.IGNORECASE)


def _folded(word: str) -> str:
    return word.lower().replace("ё", "е")


def _stem(word: str) -> str:
    """Words of other alphabets are their own stem."""
    if _CYRILLIC.fullmatch(word):
        return str(RussianStemmer().stemWord(word))
    return str(EnglishStemmer().stemWord(word)) if _LATIN.fullmatch(word) else word


@lru_cache(maxsize=8192)
def _bases(word: str) -> frozenset[str]:
    """Words with a base in common are forms of one word."""
    bases = {_FLEETING.sub("к", _FLEETING_AFTER_VOWEL.sub("йк", _stem(word)))}
    if word.endswith(("ой", "ою", "ое")) and len(word) > LONG:
        bases.add(word[:-1])  # деплой is a noun, although it looks like an adjective
    return frozenset(bases)


def _beginnings(word: str) -> set[str]:
    """What the forms of a word start with in the index, which keeps ё while people write either."""
    stem = _stem(word)
    if _LATIN.fullmatch(stem):
        stem = stem.rstrip("eiy")  # make, making; query, queries
    common = next((n for n, (a, b) in enumerate(zip(word, stem, strict=False)) if a != b), None)
    found = {word[: max(MIN_PREFIX, min(len(word), len(stem)) if common is None else common)]}
    for base in _bases(word):
        if _CYRILLIC.fullmatch(base) and base.endswith("к") and len(base) > MIN_PREFIX:
            body = base[:-1]
            fleeting = {body[:-1] + "ек"} if body.endswith("й") else {body + "ок", body + "ек"}
            found |= {base} | fleeting
    return found | {
        text[:i] + "ё" + text[i + 1 :] for text in found for i, c in enumerate(text) if c == "е"
    }


def _joins_previous(char: str) -> bool:
    return char in "\u200d\ufe0e\ufe0f" or unicodedata.combining(char) != 0 or "🏻" <= char <= "🏿"


def excerpt(text: str, limit: int, span: tuple[int, int] | None = None) -> tuple[str, bool]:
    """At most `limit` characters around `span`, never splitting a combined character."""
    if len(text) <= limit:
        return text, False
    start = 0
    if span is not None and span[1] > limit - 1:
        start = max(0, min(span[0] - limit // 3, len(text) - limit + 1))
    head, end = ("…" if start else ""), start + limit - 1 - (1 if start else 0)
    end = min(end, len(text))
    while start < end and start and (_joins_previous(text[start]) or text[start - 1] == "\u200d"):
        start += 1
    while (
        end < len(text)
        and end > start
        and (_joins_previous(text[end]) or text[end - 1] == "\u200d")
    ):
        end -= 1
    return head + text[start:end].strip() + ("…" if end < len(text) else ""), True
