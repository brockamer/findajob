"""What findajob learned: the rules behind the Learned page (#1405, D3 and D4).

Plain Python over a connection, no FastAPI and no templates. Each function reads one card's
facts and returns the words the page shows, as frozen values or plain dicts. Every visible
string is a constant or a format below, and every one is in the plan's string table
(2026-12-02, strings 5 to 30).

The page reads the database inside one snapshot. :func:`companies` reads a file, so the route
calls it before that block.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any

from findajob.actions import DASHBOARD_SCORE_MIN
from findajob.calibration import ScoreCheck, Verdict, score_check
from findajob.config_loader import ConfigError, compile_title_pattern
from findajob.scoring import _feedback_clusters
from findajob.timeutil import day_window_start_utc, local_zoneinfo, parse_utc, today_local
from findajob.title_rule_audit import Rule, flagged_rules, latest_checks, pending_good_counts, rule_key
from findajob.title_rule_narrow import NoOffer, Offer, exceptions_id, page_offers, pattern_word
from findajob.user_rules import CATEGORY as USER_CATEGORY
from findajob.user_rules import UserRule, rule_id
from findajob.web import pause_words
from findajob.web.discoveries import load_discoveries_summary
from findajob.web.job_story import days_ago, format_day
from findajob.web.title_drafting import TOKEN_JOIN

# ── words (plan strings 5 to 30) ──────────────────────────────────────────────

VERDICT_SENTENCES: dict[Verdict, str] = {
    "yes": "Yes. Your stronger matches have led to more interviews.",
    "no_clear_difference": (
        "No clear difference yet. Stronger matches haven't clearly led to more interviews than weaker ones."
    ),
    "opposite": "Not so far. Your weaker matches have led to more interviews.",
    "not_enough": (
        "Not enough answers yet. This fills in as more of your applications get a reply, or go 30 days without one."
    ),
}

NOTICES: dict[str, str] = {
    "rule_undone": "Rule undone. Those jobs are back.",
    "my_rule_undone": "Rule undone. New jobs like this will show again.",
    "rule_gone": "That rule was already undone.",
    "rule_changed": (
        "That rule, or the jobs it hid, changed after you opened this page, so findajob left the rule as it was. "
        "This page is up to date now."
    ),
    "rule_not_saved": "findajob couldn't save that change. Please try again.",
}
# A title rule the user was asked about (#1474): the buttons and the notices after each answer.
SHOW_AGAIN = "Show these jobs again"
KEEP_HIDING = "Keep hiding them"
SHOWN = "Done. New jobs like these will show again."
SHOWN_ONE = "Done. New jobs like these will show again, and the good match is back on your list."
SHOWN_MANY = "Done. New jobs like these will show again, and the {n} good matches are back on your list."
KEPT = "OK, they stay hidden. findajob will ask again only if more good matches turn up."
# Narrowing a flagged rule, and undoing it (#1537).
NARROW = "Show only the ones like the good matches"
NARROW_OFFER = "You can also keep the rule but stop it hiding new jobs with {words} in the title."
NO_OFFER = (
    "findajob can't show only the good ones, because no words in their titles clearly set them apart from the rest."
)
_NARROWED_START = "Done. The rule no longer hides new jobs like the good matches, and still hides the rest."
NARROWED = f"{_NARROWED_START} You can undo this on Learned."
NARROWED_ONE = f"{_NARROWED_START} 1 good match is back on your list. You can undo this on Learned."
NARROWED_MANY = _NARROWED_START + " {n} good matches are back on your list. You can undo this on Learned."
NARROWED_NOTE = "This rule doesn't hide jobs with {words} in the title."
NARROWED_BY_HAND = "This rule doesn't hide some jobs, because of a setting added by hand."
HIDE_THOSE = "Hide those jobs too"
WIDENED = "Done. The rule hides new jobs like those again. Jobs already on your list stay there."
# A sentence names this many words; the rest are counted.
WORDS_SHOWN = 8
# Undo of a rule the user added, and the line under a rule that may hide good matches (#1474).
FLAG_LINE = "May be hiding jobs you'd want: {n} looked like good matches."
FLAG_LINE_ONE = "May be hiding jobs you'd want: 1 looked like a good match."
MY_UNDO_BODY = "findajob will show new jobs like this again. Jobs it already hid stay hidden."
SETUP_RULE_LINE_ONE = "1 rule hides jobs."
MY_UNDO_BODY_ONE = (
    "findajob will show new jobs like this again. Jobs it already hid stay hidden, "
    "except the 1 that looked like a good match: it comes back unless something else still hides it."
)
MY_UNDO_BODY_MANY = (
    "findajob will show new jobs like this again. Jobs it already hid stay hidden, "
    "except the {n} that looked like good matches: those come back unless something else still hides them."
)
UNDONE = NOTICES["my_rule_undone"]
UNDONE_ONE = "Rule undone. New jobs like this will show again, and the good match is back on your list."
UNDONE_MANY = "Rule undone. New jobs like this will show again, and the {n} good matches are back on your list."
# Which query parameter may carry which code: a success is ``?done=``, a failure is ``?action_error=``.
# The answers about a title rule that :func:`rule_notice` words.
TITLE_RULE_DONE = ("rule_shown", "rule_kept", "rule_narrowed", "rule_widened")
DONE_CODES = frozenset({"rule_undone", "my_rule_undone", *TITLE_RULE_DONE})
ERROR_CODES = frozenset({"rule_gone", "rule_changed", "rule_not_saved"})

NO_PASSED_JOBS = "You haven't passed on any jobs yet."
NO_RULES = "No rules hide jobs yet. findajob suggests one when it spots a pattern in the jobs you pass on."
COMPANIES_NEVER_RUN = "findajob looks for companies once a week. The first list appears after that."
COMPANIES_STALE_NOTE = " The weekly search for companies may have been skipped."
NO_EMAILS = "No rejections recorded from your inbox this month."
EDITED_RULE = "A rule you edited"
USER_RULE_FALLBACK = "A title rule you wrote"
USER_RULE_TAG = "You added this"

# The card lists this many reasons; "See all" shows when there are more.
REASONS_ON_CARD = 3
# An example title in a rule's words is cut to this many characters.
EXAMPLE_MAX = 60
# The companies card names this many companies.
NAMES_MAX = 3


def _plural(n: int, one: str, many: str) -> str:
    return one if n == 1 else many


# ── Is the match working? ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class MatchSummary:
    verdict: Verdict
    sentence: str
    basis: str  # "" when no application has an answer yet
    jobs: int


def match_summary(db: sqlite3.Connection, *, check: ScoreCheck | None = None) -> MatchSummary:
    """The verdict sentence and its basis. A caller that already holds the score check passes it as ``check``."""
    relevance = (check if check is not None else score_check(db)).relevance
    n = relevance.jobs
    basis = f"Based on {n} {_plural(n, 'application', 'applications')} with an answer." if n else ""
    return MatchSummary(relevance.verdict, VERDICT_SENTENCES[relevance.verdict], basis, n)


# ── Why you passed ────────────────────────────────────────────────────────────


def passed_reasons(db: sqlite3.Connection, sample: int = 6) -> list[dict[str, Any]]:
    """Unique titles per reject reason, most first: ``{reason, count, sample}``.

    Housekeeping reasons and synthetic jobs are already left out by ``_feedback_clusters``.
    """
    out: list[dict[str, Any]] = []
    for reason, titles in sorted(_feedback_clusters(db).items(), key=lambda x: -len(x[1])):
        unique = list(dict.fromkeys(titles))
        out.append({"reason": reason, "count": len(unique), "sample": unique[:sample]})
    return out


def reason_item(reason: dict[str, Any]) -> str:
    n = reason["count"]
    return f"{reason['reason']}: {n} {_plural(n, 'job', 'jobs')}"


def why_passed_line(reasons: Sequence[dict[str, Any]]) -> str:
    """The top reasons as "{reason}: {n} jobs" joined with " · ", or the empty-state sentence."""
    if not reasons:
        return NO_PASSED_JOBS
    return " · ".join(reason_item(r) for r in reasons[:REASONS_ON_CARD])


def has_more_reasons(reasons: Sequence[dict[str, Any]]) -> bool:
    return len(reasons) > REASONS_ON_CARD


# ── Rules in use ──────────────────────────────────────────────────────────────

# A generated pattern: \b, word tokens joined by \s+ (rules saved before #1406) or by the separator
# class title_drafting.TOKEN_JOIN, \b. A token is word characters or an escaped punctuation mark
# (re.escape output), e.g. ``c\+\+`` or ``front\-end``. An escaped backslash is not a word, so an
# edited pattern like ``\bfoo\\bar\b`` falls back to an example.
_TOKEN = r"(?:\w|\\[^\w\s\\])+"
_JOIN = rf"(?:\\s\+|{re.escape(TOKEN_JOIN)})"
_GENERATED = re.compile(rf"\\b({_TOKEN}(?:{_JOIN}{_TOKEN})*)\\b")
_JOIN_SPLIT = re.compile(_JOIN)
_ESCAPE = re.compile(r"\\(.)")


def rule_phrase(pattern: str) -> str | None:
    """The bare words of a generated pattern (``program manager``), or ``None`` for any other pattern."""
    match = _GENERATED.fullmatch(pattern or "")
    if not match:
        return None
    tokens = _JOIN_SPLIT.split(match.group(1))
    return " ".join(_ESCAPE.sub(r"\1", t) for t in tokens)


def rule_words(pattern: str, support_sample: Sequence[str], exceptions: Sequence[str] = ()) -> str:
    """A rule in plain words. The pattern itself is never returned.

    A title that the rule's own ``exceptions`` let through is not used as the example: the rule doesn't hide it.
    """
    words = rule_phrase(pattern)
    if words is not None:
        return f"Hides titles with “{words}”"
    passes = [compile_title_pattern(e, "rule_exceptions") for e in exceptions]
    hidden = (s.strip() for s in support_sample if isinstance(s, str) and not any(p.search(s) for p in passes))
    example = next((s for s in hidden if s), "")
    if example:
        if len(example) > EXAMPLE_MAX:
            example = example[:EXAMPLE_MAX] + "…"
        return f"Hides titles like “{example}”"
    return EDITED_RULE


@dataclass(frozen=True)
class RuleInUse:
    id: int
    words: str
    added: str  # "Added Mar 10", or "" with no readable date
    flag: str = ""  # the "may be hiding jobs" line while the rule is flagged (#1474)
    check_id: str = ""  # ``user_rules.rule_id`` of the rule; "" when neither flagged nor narrowed
    pattern: str = field(default="", compare=False, repr=False)  # never rendered; matches a flagged rule
    offer: str = ""  # under the flag line: the offer, or why there is none (#1537)
    seen: str = ""  # :func:`offer_seen`; "" for no third button
    narrowed: str = ""  # what a narrowed rule lets through, flagged or not; "" when it has no exceptions


def rules_in_use(db: sqlite3.Connection, *, today: date | None = None, tz: str | None = None) -> list[RuleInUse]:
    """Every applied rule, newest first, with no cap, so the count equals the list."""
    rows = db.execute(
        "SELECT * FROM filter_proposals WHERE status='applied' ORDER BY decided_at DESC, id DESC"
    ).fetchall()
    out: list[RuleInUse] = []
    for r in rows:
        try:
            sample = json.loads(r["support_sample"] or "[]")
        except (TypeError, ValueError):
            sample = []
        if not isinstance(sample, list):
            sample = []
        decided = parse_utc(r["decided_at"])
        added = f"Added {format_day(decided, tz=tz, today=today)}" if decided else ""
        out.append(
            RuleInUse(int(r["id"]), rule_words(r["pattern"], sample), added, pattern=(r["pattern"] or "").strip())
        )
    return out


@dataclass(frozen=True)
class UserRuleInUse:
    """A title rule the user added: opaque id, plain words, and the pattern (shown only under Advanced)."""

    id: str
    words: str
    pattern: str
    flag: str = ""
    undo_body: str = MY_UNDO_BODY
    offer: str = ""  # as on :class:`RuleInUse`
    seen: str = ""
    narrowed: str = ""


def user_rules_in_use(rules: Sequence[UserRule]) -> list[UserRuleInUse]:
    """The user's title rules in plain words, in file order. A pattern without words reads as the fallback sentence."""
    out: list[UserRuleInUse] = []
    for rule in rules:
        words = rule_words(rule.pattern, [])
        out.append(UserRuleInUse(rule.id, USER_RULE_FALLBACK if words == EDITED_RULE else words, rule.pattern))
    return out


def rules_line(n: int) -> str:
    """The Rules card's sentence for ``n`` rules, suggested and user-added together."""
    if n == 0:
        return NO_RULES
    if n == 1:
        return "1 rule hides jobs. Undo it if you change your mind."
    return f"{n} rules hide jobs. Undo any of them."


@dataclass(frozen=True)
class SetupRuleInUse:
    """A flagged or narrowed title rule that is neither suggested-and-applied nor added by the user
    (e.g. a starting rule)."""

    id: str
    words: str
    flag: str = ""
    offer: str = ""  # as on :class:`RuleInUse`
    seen: str = ""
    narrowed: str = ""


@dataclass(frozen=True)
class RulesCard:
    rules: list[RuleInUse]
    mine: list[UserRuleInUse]
    setup: list[SetupRuleInUse]
    line: str


def flag_line(n: int) -> str:
    """The line under a rule that looked like it hides ``n`` good matches."""
    return FLAG_LINE_ONE if n == 1 else FLAG_LINE.format(n=n)


def undo_body(n: int) -> str:
    """The Undo confirm of a user rule: ``n`` good matches would come back."""
    if n <= 0:
        return MY_UNDO_BODY
    return MY_UNDO_BODY_ONE if n == 1 else MY_UNDO_BODY_MANY.format(n=n)


def rules_card(
    db: sqlite3.Connection,
    mine: Sequence[UserRule],
    *,
    title_rules: Sequence[tuple[str, str]],
    exceptions: Mapping[Rule, Sequence[str]] | None = None,
    today: date | None = None,
    tz: str | None = None,
    now: datetime | None = None,
) -> RulesCard:
    """The Rules in use card: suggested, user and setup rules, each decorated while flagged or narrowed.

    A fixed number of statements, whatever the number of rules: :func:`rules_in_use`, ``flagged_rules``,
    ``pending_good_counts``, ``page_offers`` for the flagged rules and at most one ``latest_checks``.
    ``title_rules`` is every ``(category, pattern)`` of the rules file; ``mine`` the user's rules in it;
    ``exceptions`` the rules' own exceptions (#1537). An exception for a rule that is not in
    ``title_rules`` shows nothing. ``now`` is timezone-aware.
    """
    applied = rules_in_use(db, today=today, tz=tz)
    flagged = {(f.category, f.pattern): f for f in flagged_rules(db, title_rules)}
    pending: dict[Rule, int] = pending_good_counts(db)
    excepted = exceptions or {}
    in_file = dict.fromkeys(rule_key(category, pattern) for category, pattern in title_rules)
    narrowed = [key for key in in_file if excepted.get(key)]
    offers = offers_for(db, list(flagged), excepted, now=now or datetime.now(UTC))

    def note(key: Rule) -> dict[str, Any]:
        """The fields a rule's row gains from its offer and its exceptions."""
        current = excepted.get(key, ()) if key in in_file else ()
        offer = offers.get(key)
        # A rule that already lets every good match through says so once, in ``narrowed``.
        let_through = isinstance(offer, NoOffer) and offer.already_let_through
        return {
            "offer": "" if let_through else offer_note(offer, current),
            "seen": offer_seen(offer, current),
            "narrowed": narrowed_note(current),
        }

    used: set[Rule] = set()
    rules: list[RuleInUse] = []
    for r in applied:
        key = ("auto_added", r.pattern)
        f = flagged.get(key)
        if (f is not None or key in narrowed) and key not in used:
            used.add(key)
            if f is not None:
                r = replace(r, words=rule_words(r.pattern, f.titles, excepted.get(key, ())), flag=flag_line(f.good))
            r = replace(r, check_id=rule_id(*key), **note(key))
        rules.append(r)
    user: list[UserRuleInUse] = []
    for u in user_rules_in_use(mine):
        key = (USER_CATEGORY, u.pattern)
        u = replace(u, undo_body=undo_body(pending.get(key, 0)))
        f = flagged.get(key)
        if f is not None or key in narrowed:
            used.add(key)
            u = replace(u, **note(key))
        if f is not None:
            words = rule_words(u.pattern, f.titles, excepted.get(key, ()))
            u = replace(u, words=u.words if words == EDITED_RULE else words, flag=flag_line(f.good))
        user.append(u)
    others = [key for key in dict.fromkeys((*flagged, *narrowed)) if key not in used]
    # A narrowed rule that is not flagged and has no words of its own is described by a title it still
    # hides: a low-rated one that its exceptions do not let through.
    wordless = any(key not in flagged and rule_phrase(key[1]) is None for key in others)
    checked = latest_checks(db) if wordless else {}
    setup: list[SetupRuleInUse] = []
    titles: Sequence[str]
    for key in others:
        f = flagged.get(key)
        if f:
            titles = f.titles
        else:
            titles = [c.title for c in checked.get(key, ()) if c.score < DASHBOARD_SCORE_MIN]
        flag = flag_line(f.good) if f else ""
        words = rule_words(key[1], titles, excepted.get(key, ()))
        setup.append(SetupRuleInUse(rule_id(*key), words, flag, **note(key)))
    # A lone starting rule has no Undo of its own, so its line does not offer one.
    line = (
        SETUP_RULE_LINE_ONE
        if not rules and not user and len(setup) == 1
        else rules_line(len(rules) + len(user) + len(setup))
    )
    return RulesCard(rules, user, setup, line)


# ── Narrowing a title rule (#1537) ────────────────────────────────────────────


def quoted_words(words: Sequence[str]) -> str:
    """``“a”``, ``“a” or “b”``, ``“a”, “b” or “c”``; past :data:`WORDS_SHOWN` the rest are counted."""
    shown = [f"“{word}”" for word in words[:WORDS_SHOWN]]
    more = len(words) - len(shown)
    if more:
        return f"{', '.join(shown)} or {'1 other word' if more == 1 else f'{more} other words'}"
    return shown[0] if len(shown) == 1 else f"{', '.join(shown[:-1])} or {shown[-1]}"


def narrowed_note(exceptions: Sequence[str]) -> str:
    """What a narrowed rule lets through, in plain words; "" for a rule with no exceptions."""
    if not exceptions:
        return ""
    words = list(dict.fromkeys(word for e in exceptions if (word := pattern_word(e))))
    return NARROWED_NOTE.format(words=quoted_words(words)) if words else NARROWED_BY_HAND


def offer_note(offer: Offer | NoOffer | None, exceptions: Sequence[str]) -> str:
    """The sentence under a flagged rule: the offer, or why there is none; "" when nothing was worked out."""
    if isinstance(offer, Offer):
        return NARROW_OFFER.format(words=quoted_words(offer.words))
    if offer is None:
        return ""
    return narrowed_note(exceptions) if offer.already_let_through else NO_OFFER


def offer_seen(offer: Offer | NoOffer | None, exceptions: Sequence[str]) -> str:
    """The ``seen`` of the narrow button on a flagged rule; "" for no button.

    A flagged rule that already lets every good match through gets the button with its own exceptions: its
    narrowing may have been cut off before anything came back, and this click finishes it.
    """
    if isinstance(offer, Offer):
        return offer.id
    if offer is not None and offer.already_let_through and exceptions:
        return exceptions_id(exceptions)
    return ""


def offers_for(
    db: sqlite3.Connection,
    rules: Sequence[Rule],
    exceptions: Mapping[Rule, Sequence[str]],
    *,
    now: datetime,
) -> dict[Rule, Offer | NoOffer]:
    """``page_offers`` for a page: ``now`` is timezone-aware; a rules file that cannot be used gives none."""
    try:
        return page_offers(db, rules, exceptions, now=now)
    except ConfigError:
        return {}


# ── Companies found for you ───────────────────────────────────────────────────


@dataclass(frozen=True)
class Companies:
    line: str
    names_line: str  # "" when there is nothing to name
    stale: bool


def companies(base_root: Path, *, today: date | None = None, tz: str | None = None, paused: bool = False) -> Companies:
    """The weekly company search, from its JSON sidecar (a file read, so call it outside the snapshot).

    While the search is paused (#1467) the weekly run is skipped on purpose, so the line leaves out
    the "may have been skipped" note, and a company search that never ran says the page will not update.
    """
    current = today if today is not None else today_local(tz)
    summary = load_discoveries_summary(base_root, today=current, tz=tz)
    if summary is None:
        return Companies(pause_words.NOT_UPDATING if paused else COMPANIES_NEVER_RUN, "", False)
    # generated_at_date is already the run's day in this zone: put it at local noon so days_ago
    # counts the same days as summary.days_since (which drives the stale flag).
    stamp_day = date.fromisoformat(summary.generated_at_date)
    when = days_ago(datetime.combine(stamp_day, time(12), tzinfo=local_zoneinfo(tz)), today=current, tz=tz)
    n = summary.count
    if n == 0:
        return Companies(f"No companies in the last search, updated {when}.", "", summary.is_stale)
    line = f"{n} {_plural(n, 'company', 'companies')}, updated {when}."
    if summary.is_stale and not paused:
        line += COMPANIES_STALE_NOTE
    # A trailing "." would double up with the sentence's own full stop ("Acme Inc..").
    names = [name for name in (raw.rstrip(".") for raw in summary.top_names[:NAMES_MAX]) if name]
    names_line = ""
    if names:
        joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" and {names[-1]}"
        names_line = f"Including {joined}."
    return Companies(line, names_line, summary.is_stale)


# ── Emails you confirmed ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class EmailsConfirmed:
    confirmed: int
    pending: int
    line: str
    pending_line: str  # "" when nothing is pending


def emails_confirmed(db: sqlite3.Connection, *, now: datetime | None = None, tz: str | None = None) -> EmailsConfirmed:
    """Rejection emails the user confirmed or reassigned this local calendar month, and how many still wait."""
    today = today_local(tz, now)
    # Local midnight on the 1st of this month, as a naive-UTC string.
    start = day_window_start_utc(today.day, tz, now)
    confirmed = db.execute(
        "SELECT COUNT(*) FROM rejection_suggestions "
        "WHERE user_action IN ('confirmed', 'reassigned') AND user_action_at >= ?",
        (start,),
    ).fetchone()[0]
    pending = db.execute("SELECT COUNT(*) FROM rejection_suggestions WHERE user_action = 'pending'").fetchone()[0]
    if confirmed:
        line = f"{confirmed} {_plural(confirmed, 'rejection', 'rejections')} recorded from your inbox this month."
    else:
        line = NO_EMAILS
    if pending == 0:
        pending_line = ""
    elif pending == 1:
        pending_line = "1 more is waiting for your answer."
    else:
        pending_line = f"{pending} more are waiting for your answer."
    return EmailsConfirmed(confirmed, pending, line, pending_line)


# ── Notices ───────────────────────────────────────────────────────────────────


def rule_notice(done: str | None, n: int | None) -> str:
    """The sentence for a title rule's answer, one of :data:`TITLE_RULE_DONE`.

    ``rule_shown`` and ``rule_narrowed`` are worded by ``n``, the good matches that came back. ``n`` is the already
    validated count (:func:`findajob.web.return_to.parse_n`): 1 and 2 or more change the words, 0 and ``None``
    give the plain sentence. Any other ``done`` gives "".
    """
    if done == "rule_kept":
        return KEPT
    if done == "rule_widened":
        return WIDENED
    if done == "rule_shown":
        none, one, many = SHOWN, SHOWN_ONE, SHOWN_MANY
    elif done == "rule_narrowed":
        none, one, many = NARROWED, NARROWED_ONE, NARROWED_MANY
    else:
        return ""
    if n is None or n <= 0:
        return none
    return one if n == 1 else many.format(n=n)


def page_notice(done: str | None, error: str | None, n: int | None = None) -> str:
    """The sentence for the ``done`` and ``action_error`` query values of Learned or the rules page.

    ``done`` shows only a success code and ``action_error`` only a failure code, so a code in the wrong
    parameter, and any unknown value, shows nothing and is never echoed.
    """
    if error in ERROR_CODES:
        return notice(error)
    if done in TITLE_RULE_DONE:
        return rule_notice(done, n)
    if done == "my_rule_undone":
        if n is None or n <= 0:
            return UNDONE
        return UNDONE_ONE if n == 1 else UNDONE_MANY.format(n=n)
    if done in DONE_CODES:
        return notice(done)
    return ""


def notice(code: str | None) -> str:
    """The sentence for a ``?done=`` or ``?action_error=`` code; anything else gives "" and is never echoed."""
    return NOTICES.get(code or "", "")
