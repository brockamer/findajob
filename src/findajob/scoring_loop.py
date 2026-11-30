"""Pure helpers for the #1337 shadow learning loop.

The loop reads the operator's reject reasons and computes the score the scorer
*would* give a job, next to the score it did give. It never changes
``relevance_score``. This module holds the building blocks that need no
database, config or LLM access: a domain-neutral title tokenizer, IDF-weighted
cosine similarity, the neighbour test, target-role containment, key
normalisation and timestamp parsing. It adds no field or seniority vocabulary:
the only word list is the generic ``_STOPWORDS`` from ``analyze_feedback``.
"""

from __future__ import annotations

import math
import re
from collections.abc import Collection, Iterable, Mapping
from datetime import UTC, datetime

from findajob.analyze_feedback import _STOPWORDS

__all__ = [
    "build_idf",
    "company_matches",
    "cosine",
    "is_neighbor",
    "is_target_title",
    "normalize_key",
    "parse_utc",
    "tokenize_title",
]


def tokenize_title(title: str) -> frozenset[str]:
    """Casefolded word tokens of ``title``, minus pure digits and stopwords."""
    return frozenset(t for t in re.findall(r"\w+", title.casefold()) if not t.isdigit() and t not in _STOPWORDS)


def build_idf(titles: Iterable[str]) -> tuple[dict[str, float], int]:
    """Return ``({token: idf}, N)`` for a corpus of titles.

    ``idf(t) = ln((N + 1) / (df(t) + 1)) + 1``, where N is the number of
    titles and df the number of titles containing the token.
    """
    df: dict[str, int] = {}
    n = 0
    for title in titles:
        n += 1
        for token in tokenize_title(title):
            df[token] = df.get(token, 0) + 1
    return {t: math.log((n + 1) / (c + 1)) + 1.0 for t, c in df.items()}, n


def _weight(token: str, idf: Mapping[str, float], unseen: float) -> float:
    return idf.get(token, unseen)


def _unseen_weight(idf: Mapping[str, float], corpus_size: int | None) -> float:
    """Weight of a token with df 0. Exact when N is known, else the largest seen weight."""
    if corpus_size is not None:
        return math.log(corpus_size + 1) + 1.0
    return max(idf.values(), default=1.0)


def cosine(
    a: Collection[str],
    b: Collection[str],
    idf: Mapping[str, float],
    corpus_size: int | None = None,
) -> float:
    """Cosine of the IDF-weighted token sets.

    ``sum_shared idf^2 / (sqrt(sum_A idf^2) * sqrt(sum_B idf^2))``. A token
    absent from ``idf`` has df 0; pass ``corpus_size`` for its exact weight.
    """
    if not a or not b:
        return 0.0
    unseen = _unseen_weight(idf, corpus_size)
    shared = sum(_weight(t, idf, unseen) ** 2 for t in set(a) & set(b))
    norm_a = math.sqrt(sum(_weight(t, idf, unseen) ** 2 for t in set(a)))
    norm_b = math.sqrt(sum(_weight(t, idf, unseen) ** 2 for t in set(b)))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return shared / (norm_a * norm_b)


def is_neighbor(
    a_tokens: Collection[str],
    b_tokens: Collection[str],
    idf: Mapping[str, float],
    theta: float,
    corpus_size: int | None = None,
) -> bool:
    """True when two titles are close enough to share a reject reason.

    All of: the smaller token set is contained in the other; a one-token
    smaller set means the two sets are equal; the cosine is at least theta.
    Empty sets are never neighbours.
    """
    a, b = set(a_tokens), set(b_tokens)
    if not a or not b:
        return False
    small, large = (a, b) if len(a) <= len(b) else (b, a)
    if not small <= large:
        return False
    if len(small) == 1 and small != large:
        return False
    return cosine(a, b, idf, corpus_size) >= theta


def is_target_title(tokens: Collection[str], target_lines: Iterable[Collection[str]]) -> bool:
    """True when ``tokens`` is non-empty and contained in one target-role line."""
    t = set(tokens)
    if not t:
        return False
    return any(t <= set(line) for line in target_lines)


def normalize_key(s: str) -> str:
    """Casefold and collapse whitespace."""
    return " ".join(s.casefold().split())


def company_matches(a: str, b: str) -> bool:
    """Exact equality after normalisation; a blank value never matches.

    Deliberately not the word-boundary ``company_match()`` used for contacts.
    """
    na, nb = normalize_key(a or ""), normalize_key(b or "")
    if not na or not nb:
        return False
    return na == nb


def parse_utc(value: str | None) -> datetime | None:
    """Parse a stored timestamp to an aware UTC datetime, or None. Never raises.

    Accepts ``YYYY-MM-DD HH:MM:SS`` (naive, read as UTC) and ISO 8601 with
    ``T``, an offset or ``Z``.
    """
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
