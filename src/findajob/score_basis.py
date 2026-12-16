"""The AI's own score for a job, apart from what the learning trial changed (#1391).

A leaf module: it imports only the standard library, so any reader can use it
without an import cycle.
"""

from __future__ import annotations

__all__ = ["BASE_SCORE_SQL", "LOWERED_SQL", "base_score", "is_lowered"]


def base_score(relevance: int | None, llm: int | None, scored_by: str | None) -> int | None:
    """The AI's score for a job: what a rule or the loop did not change.

    For ``scored_by == 'llm'`` it is the larger of ``relevance`` and ``llm``
    (a NULL counts as 0, but both NULL give ``None``). For any other
    ``scored_by`` it is ``relevance``: a prefilter or operator score stands, and
    a stale ``llm`` value is ignored.
    """
    if scored_by != "llm":
        return relevance
    if relevance is None and llm is None:
        return None
    return max(relevance or 0, llm or 0)


def is_lowered(relevance: int | None, llm: int | None, scored_by: str | None) -> bool:
    """True when the loop lowered the job: an LLM score with ``relevance < llm``."""
    return scored_by == "llm" and relevance is not None and llm is not None and relevance < llm


def BASE_SCORE_SQL(alias: str) -> str:  # noqa: N802 - reads as a constant in queries
    """SQL fragment for :func:`base_score` on table alias ``alias``. NULL when both scores are NULL."""
    a = alias
    return (
        f"(CASE WHEN {a}.scored_by = 'llm' THEN "
        f"(CASE WHEN {a}.relevance_score IS NULL AND {a}.llm_relevance_score IS NULL THEN NULL "
        f"ELSE MAX(COALESCE({a}.relevance_score, 0), COALESCE({a}.llm_relevance_score, 0)) END) "
        f"ELSE {a}.relevance_score END)"
    )


def LOWERED_SQL(alias: str) -> str:  # noqa: N802
    """SQL fragment for :func:`is_lowered` on table alias ``alias``."""
    a = alias
    return (
        f"COALESCE({a}.scored_by = 'llm' AND {a}.llm_relevance_score IS NOT NULL "
        f"AND {a}.relevance_score < {a}.llm_relevance_score, 0)"
    )
