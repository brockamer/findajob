"""Which words set a flagged title rule's good matches apart, so that the rule can let them through (#1537).

Read only: no writes, no user-visible text. A word that is offered becomes one of the rule's own
exceptions (``rule_exceptions``). Every choice here leans towards no offer: a title the rule hides is
never seen by the scorer or the user, and too wide an exception only costs a scorer call, but an offer
must not quietly amount to removing the rule.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic
from typing import Final, Literal

from findajob import config_loader, title_rule_audit
from findajob.actions import DASHBOARD_SCORE_MIN
from findajob.title_rule_audit import CheckedJob, Rule

HIDDEN_DAYS: Final = 90
HIDDEN_JOBS_READ: Final = 2000  # for each rule: the newest jobs it hides that are judged
HIDDEN_JOBS_SCANNED: Final = 20_000  # in total: the newest title rejects looked at to find them
PAGE_CACHE_SECONDS: Final = 300

ALWAYS_DROPPED: Final = frozenset(
    (
        "i ii iii iv v vi remote hybrid onsite full part time contract temporary temp permanent "
        "of and the for with in at to or an role position job opening hiring now urgent immediate "
        "new start non co op pre re us usa "
        "by on as from into via per our your their my we you they its is are be this that these those"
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


def let_through(conn: sqlite3.Connection, rule: Rule, exceptions: Sequence[str]) -> Literal["none", "some", "all"]:
    """How many good matches checked since the rule's last decision pass ``exceptions``, its own ones.

    A finished narrowing records a decision, and a title that passes is not checked for the rule again. So
    anything but "none" (also the answer without such a match) means that a narrowing was cut off after it
    wrote the file, or that an exception was added by hand. A flagged rule in the "all" state keeps its narrow
    button, so that the gate can finish such a narrowing.
    """
    current = tuple(config_loader.compile_title_pattern(e, "rule_exceptions") for e in exceptions)
    passes = [
        _matches_any(current, c.title)
        for c in title_rule_audit.latest_checks(conn).get(rule, ())
        if c.score >= DASHBOARD_SCORE_MIN and c.since_decision
    ]
    if not any(passes):
        return "none"
    return "all" if all(passes) else "some"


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

    def usable(word: str) -> bool:
        if word in dropped or not own.isdisjoint((word + "s", word + "es")):
            return False
        # Tested on the final pattern, so "grant" goes when a low title says "Grants".
        final = config_loader.compile_title_pattern(_word_pattern(word), "rule_exceptions")
        return not any(final.search(job.title) for job in low)

    verdicts = {word: usable(word) for job in hidden_good for word in _words(job.title)}
    found: set[str] = set()
    for job in hidden_good:
        place = {*_words(job.company), *_words(job.location)}
        left = [w for w in _words(job.title) if verdicts[w] and w not in place]
        found.update([w for w in left if _stem(w) not in SENIORITY] or left)
    by_stem: dict[str, str] = {}
    for word in sorted(found):
        by_stem.setdefault(_stem(word), word)
    words = tuple(sorted(by_stem.values()))
    patterns = tuple(_word_pattern(w) for w in words)

    # No low title passes: every word whose pattern lets one through is already dropped.
    new = tuple(config_loader.compile_title_pattern(p, "rule_exceptions") for p in patterns)
    if not all(_matches_any(new, c.title) for c in hidden_good):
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

    Two statements. The first walks the newest Stage-1 rejects (by insertion, through the ``scored_by``
    index) and reads only their titles: every other column it could test is stored after the long job
    description, which SQLite would have to walk through for each row. The second tests those columns for
    the jobs some rule matched. A rule takes at most ``HIDDEN_JOBS_READ`` jobs and is not tried again
    once it has them, so a rule that matches often leaves the others' share alone. At most
    ``HIDDEN_JOBS_SCANNED`` rejects are looked at: a rule that matches none of those gets no titles,
    and so no offer.
    """
    matched: dict[Rule, list[tuple[int, str]]] = {key: [] for key in drafts}
    filling = dict(drafts)
    rows = conn.execute(
        "SELECT rowid, id, title FROM jobs INDEXED BY idx_jobs_scored_by WHERE scored_by = 'prefilter_stage1' "
        "ORDER BY rowid DESC LIMIT ?",
        (HIDDEN_JOBS_SCANNED,),
    )
    for row, job_id, raw_title in rows:
        title = (raw_title or "").strip()
        for key, draft in list(filling.items()):
            if job_id in draft.checked_good or not draft.rule.search(title) or _matches_any(draft.current, title):
                continue
            matched[key].append((row, title))
            if len(matched[key]) >= HIDDEN_JOBS_READ:
                del filling[key]
        if not filling:
            break
    rows.close()

    wanted = sorted({row for jobs in matched.values() for row, _ in jobs})
    hidden = {
        r[0]
        for r in conn.execute(
            "SELECT rowid FROM jobs WHERE rowid IN (SELECT value FROM json_each(?)) AND created_at >= ? "
            "AND scored_by = 'prefilter_stage1' AND relevance_score = 1 AND COALESCE(dupe_of, '') = ''",
            (json.dumps(wanted), title_rule_audit.stamp(now - timedelta(days=HIDDEN_DAYS))),
        )
    }
    return {key: [title for row, title in jobs if row in hidden] for key, jobs in matched.items()}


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
    most two for the hidden jobs, read only when some rule's words pass every other test. Always worked
    out afresh, for the gate; a page calls :func:`page_offers`.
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


_PageKey = tuple[str, tuple[tuple[Rule, tuple[str, ...]], ...], int | None, int | None]
_PAGE_CACHE_ENTRIES: Final = 16
_page_cache: dict[_PageKey, tuple[float, dict[Rule, Offer | NoOffer]]] = {}
_page_cache_lock = threading.Lock()  # held for the dictionary only, never while the offers are worked out


def clear_page_cache() -> None:
    """Forget every page's offers, so that the next page works them out again."""
    with _page_cache_lock:
        _page_cache.clear()


def page_offers(
    conn: sqlite3.Connection,
    rules: Sequence[tuple[str, str]],
    exceptions: Mapping[Rule, Sequence[str]],
    *,
    now: datetime,
) -> dict[Rule, Offer | NoOffer]:
    """:func:`offers` for a page that may be drawn again every few seconds: kept ``PAGE_CACHE_SECONDS``.

    A new check, a new decision or a change to the rules or their exceptions is seen at once. Only the
    count of other hidden jobs can be out of date; the gate works the offer out again before it writes, and
    clears what is kept here (:func:`clear_page_cache`) whenever it answers anything but ``not_saved``.
    """
    if not rules:
        return {}
    keys = sorted({title_rule_audit.rule_key(category, pattern) for category, pattern in rules})
    database = next((row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"), "")
    if not database:  # in memory: nothing tells two of them apart
        return offers(conn, rules, exceptions, now=now)
    check, decision = title_rule_audit.newest_ids(conn)
    key: _PageKey = (database, tuple((k, tuple(exceptions.get(k, ()))) for k in keys), check, decision)
    with _page_cache_lock:
        kept = _page_cache.get(key)
    if kept is not None and monotonic() < kept[0]:
        return dict(kept[1])
    result = offers(conn, rules, exceptions, now=now)
    with _page_cache_lock:
        started = monotonic()
        for old in [k for k, (until, _) in _page_cache.items() if until <= started]:
            del _page_cache[old]
        while len(_page_cache) >= _PAGE_CACHE_ENTRIES:
            del _page_cache[next(iter(_page_cache))]  # the oldest
        _page_cache[key] = (started + PAGE_CACHE_SECONDS, result)
    return dict(result)
