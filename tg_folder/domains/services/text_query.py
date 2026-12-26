"""Plain-text queries: FTS5 phrases, strict boundaries and short excerpts."""

import re
import unicodedata
from dataclasses import dataclass, replace

from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.services.policy import clean_text

MAX_QUERY = 160
# Combining marks that FTS5 `unicode61` keeps inside a word, such as the stress in "за́мок".
_MARKS = "\u0300-\u0304\u0306-\u030c\u030f\u0311\u031b\u0323-\u0328\u032d\u032e\u0330\u0331"
_WORD = rf"[\w{_MARKS}]"
_NOTHING = re.compile(r"(?!)")
_LETTERS = re.compile(rf"(?:[^\W\d_][{_MARKS}]*){{4,}}")


@dataclass(frozen=True, slots=True)
class Query:
    """All whitespace-separated terms must occur.

    A term of four or more letters matches the beginning of a word. Every other term, such as
    `API-314`, `!42` or `retry_policy`, must match exactly between word boundaries.
    """

    text: str
    fts: str  # safe FTS5 expression; selects candidates only
    _terms: tuple[re.Pattern[str], ...]
    _literal: re.Pattern[str]

    @classmethod
    def parse(cls, raw: str) -> Query:
        text = " ".join(clean_text(raw).split())
        if not 1 <= len(text) <= MAX_QUERY:
            raise ToolError("invalid_argument", f"query must have 1 to {MAX_QUERY} characters.")
        terms = text.split(" ")
        # FTS5 splits a quoted term exactly as it split the stored text.
        phrases = [
            '"' + term.replace('"', '""') + '"' + ("*" if _is_word(term) else "")
            for term in terms
            if re.search(r"\w", term)
        ]
        if not phrases:
            raise ToolError("invalid_argument", "query must contain a letter or a digit.")
        return cls(
            text,
            " AND ".join(phrases),
            tuple(_pattern(term, prefix=_is_word(term)) for term in terms),
            _pattern(text, prefix=False),
        )

    def find(self, text: str) -> tuple[int, int] | None:
        """Span of the first term, or None unless every term matches."""
        spans = []
        for pattern in self._terms:
            match = pattern.search(text)
            if match is None:
                return None
            spans.append(match.span())
        return min(spans)

    def exact(self, text: str) -> bool:
        """The whole query occurs literally between word boundaries."""
        return self._literal.search(text) is not None

    def by_date(self) -> Query:
        """The same matches without a preference for exact ones."""
        return replace(self, _literal=_NOTHING)


def _is_word(term: str) -> bool:
    return _LETTERS.fullmatch(term) is not None


def _pattern(term: str, *, prefix: bool) -> re.Pattern[str]:
    left = rf"(?<!{_WORD})" if re.match(_WORD, term) else ""
    right = rf"(?!{_WORD})" if not prefix and re.search(rf"{_WORD}\Z", term) else ""
    return re.compile(left + re.escape(term) + right, re.IGNORECASE)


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
