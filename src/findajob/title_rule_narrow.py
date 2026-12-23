"""Which words set a flagged title rule's good matches apart, so that the rule can let them through (#1537).

Read only: no writes, no user-visible text. A word that is offered becomes one of the rule's own
exceptions (``rule_exceptions``). Every choice here leans towards no offer: a title the rule hides is
never seen by the scorer or the user, and too wide an exception only costs a scorer call, but an offer
must not quietly amount to removing the rule.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from findajob import config_loader, title_rule_audit
from findajob.actions import DASHBOARD_SCORE_MIN
from findajob.title_rule_audit import CheckedJob, Rule

HIDDEN_DAYS: Final = 90
HIDDEN_JOBS_READ: Final = 2000  # for each rule: the newest jobs it hides that are judged
HIDDEN_JOBS_SCANNED: Final = 20_000  # in total: the newest title rejects looked at to find them

ALWAYS_DROPPED: Final = frozenset(
    (
        "i ii iii iv v vi remote hybrid onsite full part time contract temporary temp permanent "
        "of and the for with in at to or an role position job opening hiring now urgent immediate "
        "new start non co op pre re us usa"
    ).split()
)
# Offered only for a good title with no other word left.
SENIORITY: Final = frozenset(
    "senior sr junior jr lead principal staff associate assistant chief head entry mid level".split()
)

_WORD: Final = re.compile(r"\b[^\W\d_]{2,}\b")
_ESCAPE: Final = re.compile(r"\\.")
# The three forms _word_pattern writes (and a plain \bword\b written by hand).
_PLAIN_PATTERN: Final = re.compile(r"\\b([^\W\d_]{2,})(s\?|\(\?:s\)\?)?\\b")


@dataclass(frozen=True)
class Offer:
    words: tuple[str, ...]
    patterns: tuple[str, ...]  # the new exceptions, one for each word
    id: str  # exceptions_id of the rule's exceptions once these are added


@dataclass(frozen=True)
class NoOffer:
    already_let_through: bool = False  # the current exceptions already let every good title through


@dataclass(frozen=True)
class _Draft:
    rule: re.Pattern[str]
    current: tuple[re.Pattern[str], ...]
    words: tuple[str, ...]
    patterns: tuple[str, ...]
    offer_id: str
    checked_good: frozenset[str]  # job ids


def exceptions_id(patterns: Iterable[str]) -> str:
    """A 16-hex name for one set of exceptions, order ignored."""
    return hashlib.sha256("\n".join(sorted(set(patterns))).encode()).hexdigest()[:16]


def pattern_word(pattern: str) -> str | None:
    """The plain word of an exception written as one of the offered forms, else None."""
    m = _PLAIN_PATTERN.fullmatch(pattern)
    if m is None:
        return None
    return m.group(1) + ("s" if m.group(2) == "(?:s)?" else "")


def _stem(word: str) -> str:
    """``word`` without its final "s" where that "s" can be optional, else ``word`` as it is.

    The "s" stays when what is left would be a word that is never offered ("news" is not "new") or is
    shorter than a word can be. It also stays on a word ending "ss". Words with one stem match the same titles.
    """
    short = word[:-1]
    if not word.endswith("s") or short.endswith("s") or len(short) < 2 or short in ALWAYS_DROPPED:
        return word
    return short


def _word_pattern(word: str) -> str:
    """``word`` as a title pattern, written so that :func:`pattern_word` reads it back."""
    if (stem := _stem(word)) != word:
        return rf"\b{stem}(?:s)?\b"
    return rf"\b{word}\b" if word.endswith("s") else rf"\b{word}s?\b"


def _words(text: str | None) -> list[str]:
    return _WORD.findall((text or "").lower())


def _matches_any(patterns: Sequence[re.Pattern[str]], title: str) -> bool:
    return any(p.search(title) for p in patterns)


def _draft(pattern: str, checked: Sequence[CheckedJob], exceptions: Sequence[str]) -> _Draft | NoOffer:
    """Every test that needs only the checked jobs."""
    good = [c for c in checked if c.score >= DASHBOARD_SCORE_MIN and c.since_decision]
    if not good:
        return NoOffer()
    current = tuple(config_loader.compile_title_pattern(e, "rule_exceptions") for e in exceptions)
    hidden_good = [c for c in good if not _matches_any(current, c.title)]
    if not hidden_good:
        return NoOffer(already_let_through=True)
    low = [c for c in checked if c.score < DASHBOARD_SCORE_MIN]
    if not low:  # nothing to compare the good titles against
        return NoOffer()

    rule = config_loader.compile_title_pattern(pattern)
    own = set(_words(_ESCAPE.sub(" ", pattern)))  # every branch, hit or not
    for job in (*good, *low):
        for match in rule.finditer(job.title):
            own.update(_words(match.group(0)))
            own.add(match.group(0).strip().lower())
    dropped = {word + plural for word in own for plural in ("", "s", "es")} | ALWAYS_DROPPED
    dropped.update(word for job in low for word in _words(job.title))

    found: set[str] = set()
    for job in hidden_good:
        place = {*_words(job.company), *_words(job.location)}
        left = [w for w in _words(job.title) if w not in dropped and w not in place]
        found.update([w for w in left if w not in SENIORITY] or left)
    by_stem: dict[str, str] = {}
    for word in sorted(found):
        by_stem.setdefault(_stem(word), word)
    words = tuple(sorted(by_stem.values()))
    patterns = tuple(_word_pattern(w) for w in words)

    new = tuple(config_loader.compile_title_pattern(p, "rule_exceptions") for p in patterns)
    if not all(_matches_any(new, c.title) for c in hidden_good) or any(_matches_any(new, c.title) for c in low):
        return NoOffer()
    return _Draft(
        rule=rule,
        current=current,
        words=words,
        patterns=patterns,
        offer_id=exceptions_id((*exceptions, *patterns)),
        checked_good=frozenset(c.job_id for c in good),
    )


def _hidden_jobs(conn: sqlite3.Connection, drafts: Mapping[Rule, _Draft], now: datetime) -> dict[Rule, list[str]]:
    """For each draft, the titles of the newest recent jobs its rule hides, its checked good ones aside.

    One statement over the Stage-1 rejects, newest first. A rule takes at most ``HIDDEN_JOBS_READ``
    titles and is not tried again once it has them, so a rule that matches often leaves the others'
    share alone. At most ``HIDDEN_JOBS_SCANNED`` rejects are looked at: a rule that matches none of
    those gets no titles, and so no offer.
    """
    found: dict[Rule, list[str]] = {key: [] for key in drafts}
    filling = dict(drafts)
    rows = conn.execute(
        "SELECT id, title FROM jobs WHERE created_at >= ? AND scored_by = 'prefilter_stage1' "
        "AND relevance_score = 1 AND COALESCE(dupe_of, '') = '' ORDER BY created_at DESC, id LIMIT ?",
        (title_rule_audit.stamp(now - timedelta(days=HIDDEN_DAYS)), HIDDEN_JOBS_SCANNED),
    )
    for job_id, raw_title in rows:
        title = (raw_title or "").strip()
        for key, draft in list(filling.items()):
            if job_id in draft.checked_good or not draft.rule.search(title) or _matches_any(draft.current, title):
                continue
            found[key].append(title)
            if len(found[key]) >= HIDDEN_JOBS_READ:
                del filling[key]
        if not filling:
            break
    rows.close()
    return found


def _keeps_hiding_most(draft: _Draft, others: Sequence[str]) -> bool:
    """True when fewer than half of the other jobs the rule hides would pass the new exceptions."""
    new = tuple(config_loader.compile_title_pattern(p, "rule_exceptions") for p in draft.patterns)
    return bool(others) and 2 * sum(_matches_any(new, title) for title in others) < len(others)


def offers(
    conn: sqlite3.Connection,
    rules: Sequence[tuple[str, str]],
    exceptions: Mapping[Rule, Sequence[str]],
    *,
    now: datetime,
) -> dict[Rule, Offer | NoOffer]:
    """For each rule in ``rules`` (flagged ones), the words it could let through, or that there are none.

    ``exceptions`` is ``config_loader.load_rule_exceptions()``. One statement for the checks, and at
    most one for the hidden jobs, read only when some rule's words pass every other test.
    """
    if not rules:
        return {}
    keys = [title_rule_audit.rule_key(category, pattern) for category, pattern in rules]
    checked = title_rule_audit.latest_checks(conn)
    drafts = {key: _draft(key[1], checked.get(key, ()), exceptions.get(key, ())) for key in keys}
    passing = {key: d for key, d in drafts.items() if isinstance(d, _Draft)}
    hidden = _hidden_jobs(conn, passing, now) if passing else {}

    out: dict[Rule, Offer | NoOffer] = {}
    for key, draft in drafts.items():
        if isinstance(draft, NoOffer):
            out[key] = draft
        elif _keeps_hiding_most(draft, hidden[key]):
            out[key] = Offer(draft.words, draft.patterns, draft.offer_id)
        else:
            out[key] = NoOffer()
    return out
