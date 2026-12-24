"""The Next steps page's plain copy, pinned in every step and state (#1404).

One rendered page per variant, through the real route: each is a 200, passes ``assert_plain``, and
its visible text shows the variant's own approved sentences and none of another kind's. The words are
written out here, not read from the constants the page uses, so a reworded constant fails this file.
On every page the text also holds no money, no version, no "weeks ago", no stage code and no
internal word, and the page holds none of the private values the rows carry (the sender's address,
the zone name, the "[SPEC]" prefix, a rule's pattern). Every job is fictional.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import actions, openrouter_credits
from findajob.openrouter_credits import CreditInfo, CreditLookup
from findajob.web import decide, next_steps, update_check
from findajob.web.routes import next_steps as next_route
from tests.job_page_seed import add_posting_check, add_stage, make_folder, seed_job
from tests.plain_copy import assert_plain, visible_text
from tests.test_web_next_steps import (  # noqa: F401  # fixtures are used by name
    CHANGELOG,
    PREP_PACK,
    WHEN,
    _clock,
    _config,
    _credit,
    _sql,
    _task,
    base,
    client,
)
from tests.title_rule_seed import seed_flagged, write_rules

# ruff: noqa: F811 - the imported fixtures are named again as test arguments

Setup = Callable[[Path, pytest.MonkeyPatch, dict[str, Path]], None]

SENDER = "hr@example.org"
ZONE = "Asia/Tokyo"
SEEDED_VERSIONS = ("9.8.7", "9.9.0")
SUBJECT = "Update on your application"
OPEN_ENDED = "Operations Coordinator."

# The marker of each kind of card: the words that show a card of that kind is on the page. A variant
# lists the kinds it has; every other marker must be absent, so a state never shows another's card.
MARKERS: dict[str, tuple[str, ...]] = {
    "decide": ("Decide on", "Start deciding", "findajob wasn't sure about"),
    "interviewing": ("Interviewing at", "Interviewing for", "Open prep pack", "writing your interview notes"),
    "drafts": ("Drafts ready for", "Review and send"),
    "research_done": ("Research done", "Read briefing"),
    "no_reply": ("No reply from", "No reply on", "Follow up, or record that they passed."),
    "rejection": ("Help findajob learn", "looks like a no", "looks like rejections"),
    "researching": ("This page updates when it's done.", "Writing drafts for"),
    "rule_check": (
        "A rule may be hiding jobs you'd want",
        "Show these jobs again",
        "Keep hiding them",
        "may be hiding",
        "Show only the ones like the good matches",
        "You can also keep the rule",
        "findajob can't show only the good ones",
        "This rule doesn't hide",
    ),
    "rule": ("findajob suggests", "Nothing is hidden until you say yes."),
    "update": ("A new version is ready", "What's new", "How to update"),
    "money": (
        "Your monthly budget is used up",
        "Your monthly budget is nearly used",
        "Your AI credit is running low",
        "New research may stop before the month ends.",
        "See spending",
    ),
    "setup": (
        "Choose where findajob looks for jobs",
        "Set a monthly budget",
        "New time zone waiting",
        "setup item",
    ),
    "empty": ("All done for today.", "Your first search hasn't run yet.", "findajob is searching now."),
    "queue": ("queued", "waiting because", "waiting for you to start"),
    "closed": (
        "you haven't applied to has closed",
        "you haven't applied to have closed",
        "Archive it",
        "Archive them",
    ),
}

# What no Next steps page says, whatever it shows.
_STAGE_CODE_RE = re.compile(
    r"\b(scored|briefing_ready|materials_drafted|prep_in_progress|manual_review|response_received|"
    r"waitlisted|not_selected|interview_prep|prep_phase_b|company_rejection)\b"
)
_VERSION_RE = re.compile(r"\b\d+\.\d+\.\d+\b|\bv\d+\.\d+")
_INTERNAL_RE = re.compile(r"triage|adapter|regex", re.IGNORECASE)


@dataclass(frozen=True)
class Variant:
    name: str
    setup: Setup
    kinds: frozenset[str]  # the kinds of card the page shows (see ``MARKERS``)
    expect: tuple[str, ...]  # each is in the visible text
    absent: tuple[str, ...] = ()  # none is in the visible text
    flags: tuple[str, ...] = ()  # none is anywhere in the page, markup included


def _kinds(*names: str) -> frozenset[str]:
    return frozenset(names)


# ── seeding ────────────────────────────────────────────────────────────────────


def _nothing(_base: Path, _mp: pytest.MonkeyPatch, _cfg: dict[str, Path]) -> None:
    return None


def _money(spent: float, credit: str | None = None) -> Setup:
    """A budget of 10 with ``spent`` used in March (the page clock), and low credit when ``credit`` is a state."""

    def setup(base: Path, mp: pytest.MonkeyPatch, cfg: dict[str, Path]) -> None:
        _quiet(base)
        cfg["ceiling"].write_text("10\n", encoding="utf-8")
        if spent:
            _sql(
                base,
                "INSERT INTO cost_log (job_id, operation, model, cost_usd, logged_at) "
                "VALUES (NULL, 'prep', 'm', ?, '2026-03-10 10:00:00')",
                spent,
            )
        if credit:
            lookup = CreditLookup(status="ok", info=CreditInfo(remaining_usd=2.0, state=credit))  # type: ignore[arg-type]
            mp.setattr(openrouter_credits, "credit_lookup", lambda: lookup)

    return setup


def _quiet(base: Path) -> None:
    """One rejected job: jobs exist (so it is not a first run) and nothing asks for the user."""
    seed_job(base, fingerprint="rj", url="https://example.org/rj", stage="rejected", company="Quarry Street Works")


def _jobs(
    base: Path, prefix: str, n: int, stage: str, *, applied_at: str | None = None, company: str = "Lakeside Supply"
) -> None:
    for i in range(n):
        job_id = seed_job(
            base,
            fingerprint=f"{prefix}{i}",
            url=f"https://example.org/{prefix}{i}",
            stage=stage,
            company=company,
            stage_updated="2026-03-20 09:00:00",
        )
        if applied_at:
            add_stage(base, job_id, "applied", at=applied_at, old="materials_drafted")


def _mail(
    base: Path,
    n: int,
    *,
    subject: str = SUBJECT,
    company: str | None = "Riverbend Goods",
    matched: str | None = None,
) -> None:
    _sql(
        base,
        "INSERT INTO rejection_suggestions (gmail_message_id, received_at, detected_at, sender, subject, "
        "body_excerpt, extracted_company, matched_job_id, match_status, confidence, suggested_reason, user_action) "
        "VALUES (?, '2026-03-20 10:00:00', '2026-03-21 10:00:00', ?, ?, 'We went another way.', ?, ?, 'none', "
        "'high', 'company_rejection', 'pending')",
        f"m{n}",
        SENDER,
        subject,
        company,
        matched,
    )


def _closed(n: int) -> Setup:
    """``n`` jobs saved for later whose posting closed: nothing else on the page asks about them."""

    def setup(base: Path, _mp: pytest.MonkeyPatch, _cfg: dict[str, Path]) -> None:
        for i in range(n):
            job_id = seed_job(base, fingerprint=f"cl{i}", url=f"https://example.org/cl{i}", stage="waitlisted")
            add_posting_check(base, job_id, missed="2026-03-19 09:00:00", closed="2026-03-19 09:00:00")

    return setup


def _decide(strong: int, good: int, check: int) -> Setup:
    def setup(base: Path, _mp: pytest.MonkeyPatch, _cfg: dict[str, Path]) -> None:
        for i in range(strong):
            seed_job(base, fingerprint=f"s{i}", url=f"https://example.org/s{i}", relevance_score=9)
        for i in range(good):
            seed_job(base, fingerprint=f"g{i}", url=f"https://example.org/g{i}", relevance_score=7)
        for i in range(check):
            seed_job(
                base,
                fingerprint=f"c{i}",
                url=f"https://example.org/c{i}",
                stage="manual_review",
                relevance_score=None,
                score_flag_reason="Scorer timeout after 30s",
            )

    return setup


def _interviewing(variant: str) -> Setup:
    def setup(base: Path, _mp: pytest.MonkeyPatch, _cfg: dict[str, Path]) -> None:
        folder = make_folder(base, "co-iv", {PREP_PACK: "Questions to expect."}) if variant == "pack" else None
        job_id = seed_job(
            base,
            fingerprint="iv",
            url="https://example.org/iv",
            stage="interview",
            company="Northgate Parts",
            prep_folder_path=str(folder) if folder else None,
        )
        if variant == "writing":
            _task(base, job_id, "interview_prep")

    return setup


def _one(stage: str, company: str, title: str, *, applied_at: str | None = None) -> Setup:
    def setup(base: Path, _mp: pytest.MonkeyPatch, _cfg: dict[str, Path]) -> None:
        job_id = seed_job(
            base,
            fingerprint="one",
            url="https://example.org/one",
            stage=stage,
            company=company,
            title=title,
            stage_updated="2026-03-20 09:00:00",
        )
        if applied_at:
            add_stage(base, job_id, "applied", at=applied_at, old="materials_drafted")

    return setup


def _researching(kind: str) -> Setup:
    def setup(base: Path, _mp: pytest.MonkeyPatch, _cfg: dict[str, Path]) -> None:
        job_id = seed_job(
            base,
            fingerprint="pi",
            url="https://example.org/pi",
            stage="prep_in_progress",
            company="Westfield Mills",
        )
        _task(base, job_id, kind)

    return setup


def _summary(prefix: str, stage: str, *, applied_at: str | None = None) -> Setup:
    def setup(base: Path, _mp: pytest.MonkeyPatch, _cfg: dict[str, Path]) -> None:
        _jobs(base, prefix, 4, stage, applied_at=applied_at)

    return setup


def _emails(n: int) -> Setup:
    def setup(base: Path, _mp: pytest.MonkeyPatch, _cfg: dict[str, Path]) -> None:
        _quiet(base)
        for i in range(n):
            _mail(base, i)

    return setup


def _email_matched(base: Path, _mp: pytest.MonkeyPatch, _cfg: dict[str, Path]) -> None:
    seed_job(
        base,
        fingerprint="rj",
        url="https://example.org/rj",
        stage="rejected",
        company="Lakeside Supply",
        title="Operations Coordinator",
    )
    _mail(base, 1, matched="id-rj")


def _email_company(base: Path, _mp: pytest.MonkeyPatch, _cfg: dict[str, Path]) -> None:
    _quiet(base)
    _mail(base, 1)


def _email_subject(base: Path, _mp: pytest.MonkeyPatch, _cfg: dict[str, Path]) -> None:
    _quiet(base)
    _mail(base, 1, company=None)


def _email_long(base: Path, _mp: pytest.MonkeyPatch, _cfg: dict[str, Path]) -> None:
    _quiet(base)
    _mail(base, 1, subject="Your application " + "and our long reply " * 6 + "ENDMARK")


def _rules(*specs: tuple[str, int]) -> Setup:
    """One pending rule per ``(pattern, preview danger count)``."""

    def setup(base: Path, _mp: pytest.MonkeyPatch, _cfg: dict[str, Path]) -> None:
        _quiet(base)
        for i, (pattern, danger) in enumerate(specs):
            _sql(
                base,
                "INSERT INTO filter_proposals (pattern, pattern_norm, status, preview_danger_count) "
                "VALUES (?, ?, 'pending', ?)",
                pattern,
                f"norm{i}",
                danger,
            )

    return setup


def _title_rules(*goods: int, single: bool = False) -> Setup:
    """One flagged title rule per entry of ``goods`` (its good checks). ``single`` words each as one good match."""

    def setup(base: Path, mp: pytest.MonkeyPatch, cfg: dict[str, Path]) -> None:
        _quiet(base)
        patterns = [rf"\bnight\s+porter{i}\b" for i in range(len(goods))]
        write_rules(cfg["ceiling"].parent / "prefilter_rules.yaml", *patterns)
        for i, (pattern, good) in enumerate(zip(patterns, goods, strict=True)):
            seed_flagged(base, pattern, good=good, tag=f"t{i}x")
        if single:
            real = next_steps.flagged_rules
            mp.setattr(
                next_steps,
                "flagged_rules",
                lambda db, rules: [replace(f, good=1 if "porter0" in f.pattern else f.good) for f in real(db, rules)],
            )

    return setup


_OFFICE = (r"\boffice\s+manager\b", 0)
_OPS = (r"\boperations\s+coordinator\b", 0)


def _update(base: Path, mp: pytest.MonkeyPatch, _cfg: dict[str, Path]) -> None:
    _quiet(base)
    banner = update_check.UpdateBanner(
        current=SEEDED_VERSIONS[0], latest=SEEDED_VERSIONS[1], substrate="docker", changelog_url=CHANGELOG
    )
    mp.setattr(update_check, "update_banner_state", lambda request, background_tasks: banner)


def _setup_items(*, sources: bool, budget: bool, zone: bool) -> Setup:
    def setup(base: Path, mp: pytest.MonkeyPatch, cfg: dict[str, Path]) -> None:
        _quiet(base)
        if sources:
            cfg["sources"].unlink()
        if budget:
            cfg["ceiling"].unlink()
        if zone:
            mp.setenv("TZ", "America/New_York")
            (base / "data" / "timezone").write_text(ZONE + "\n", encoding="utf-8")

    return setup


def _all_done(base: Path, _mp: pytest.MonkeyPatch, _cfg: dict[str, Path]) -> None:
    _quiet(base)


def _all_done_no_search(base: Path, mp: pytest.MonkeyPatch, _cfg: dict[str, Path]) -> None:
    _quiet(base)
    mp.setattr(decide, "next_search_words", lambda now: None)


def _searching(base: Path, mp: pytest.MonkeyPatch, _cfg: dict[str, Path]) -> None:
    _quiet(base)
    mp.setattr(next_route, "is_currently_running", lambda slug, root: slug == "triage")


def _queue(*holds: str | None, block: str | None = None) -> Setup:
    """One waiting job per entry of ``holds`` (``None`` is in line); ``block`` is what stops a start now."""

    def setup(base: Path, mp: pytest.MonkeyPatch, _cfg: dict[str, Path]) -> None:
        _quiet(base)
        for i, hold in enumerate(holds):
            job_id = seed_job(base, fingerprint=f"q{i}", url=f"https://example.org/q{i}")
            _sql(base, "INSERT INTO prep_queue (job_id, action, hold_reason) VALUES (?, 'research', ?)", job_id, hold)
        mp.setattr(actions, "waiting_block", lambda db: block)

    return setup


# ── the variants ───────────────────────────────────────────────────────────────

_REVIEW = "Review the resume and cover letter, send them, then mark it applied."
_BRIEFING = "Read the briefing, then decide whether to write the application."
_RULE_LINE = "Based on jobs you passed on. Nothing is hidden until you say yes."  # the summary card
_EFFECT = (
    "Hide them and findajob hides these in your list now, and new ones it finds. "
    "You can still see them under Weak matches on All jobs, and undo this any time on Learned."
)
_OFFICE_TITLE = "Hide jobs with \u201coffice manager\u201d in the title?"
_OPS_TITLE = "Hide jobs with \u201coperations coordinator\u201d in the title?"

VARIANTS: tuple[Variant, ...] = (
    # waiting preps
    Variant(
        "queue-one",
        _queue(None),
        _kinds("queue"),
        ("1 job queued", "Open"),
        ("jobs queued", "waiting", "Decide on", "All done for today."),
    ),
    Variant(
        "queue-many",
        _queue(None, None),
        _kinds("queue"),
        ("2 jobs queued",),
        ("1 job queued", "waiting"),
    ),
    Variant(
        "queue-held-budget-one",
        _queue("budget", block="budget"),
        _kinds("queue"),
        ("1 job is waiting because your monthly budget is used up",),
        ("jobs are waiting", "queued", "OpenRouter", "to start"),
    ),
    Variant(
        "queue-held-budget-many",
        _queue("budget", "credit", block="budget"),
        _kinds("queue"),
        ("2 jobs are waiting because your monthly budget is used up",),
        ("job is waiting", "queued", "OpenRouter"),
    ),
    Variant(
        "queue-held-free-to-start-one",
        _queue("budget"),
        _kinds("queue"),
        ("1 job is waiting for you to start it",),
        ("because", "queued", "jobs are waiting"),
    ),
    Variant(
        "queue-held-and-in-line",
        _queue(None, "budget", "credit"),
        _kinds("queue"),
        ("1 job queued", "2 jobs are waiting for you to start them"),
        ("because", "jobs queued", "job is waiting"),
    ),
    # decide
    Variant(
        "decide-strong-and-good",
        _decide(1, 1, 0),
        _kinds("decide"),
        ("Good morning. 1 thing today.", "Decide on 2 new matches", "1 strong, 1 good.", "Start deciding"),
        ("more need a look", "more needs a look", "Have a look at"),
    ),
    Variant(
        "decide-one-match",
        _decide(1, 0, 0),
        _kinds("decide"),
        ("Decide on 1 new match", "1 strong.", "Start deciding"),
        ("new matches", "good.", "more needs a look"),
    ),
    Variant(
        "decide-with-one-to-check",
        _decide(2, 1, 1),
        _kinds("decide"),
        ("Decide on 3 new matches", "2 strong, 1 good. 1 more needs a look."),
        ("more need a look", "Have a look at", "Scorer timeout"),
        ("Scorer timeout",),
    ),
    Variant(
        "decide-with-two-to-check",
        _decide(0, 2, 2),
        _kinds("decide"),
        ("Decide on 2 new matches", "2 good. 2 more need a look."),
        ("more needs a look", "strong", "Have a look at"),
    ),
    Variant(
        "check-only-one",
        _decide(0, 0, 1),
        _kinds("decide"),
        ("Have a look at 1 job", "findajob wasn't sure about this one.", "Start deciding"),
        ("Have a look at 1 jobs", "Decide on", "about these"),
        ("Scorer timeout",),
    ),
    Variant(
        "check-only-many",
        _decide(0, 0, 2),
        _kinds("decide"),
        ("Have a look at 2 jobs", "findajob wasn't sure about these.", "Start deciding"),
        ("Have a look at 1 job", "Decide on", "about this one"),
        ("Scorer timeout",),
    ),
    # interviewing
    Variant(
        "interviewing-pack-ready",
        _interviewing("pack"),
        _kinds("interviewing"),
        ("Interviewing at Northgate Parts", "Operations Coordinator. Your prep pack is ready.", "Open prep pack"),
        ("writing your interview notes", "This page updates", "Interviewing for 1 jobs", "companies"),
    ),
    Variant(
        "interviewing-notes-being-written",
        _interviewing("writing"),
        _kinds("interviewing"),
        (
            "Interviewing at Northgate Parts",
            "Operations Coordinator. findajob is writing your interview notes.",
            "Open",
        ),
        ("Your prep pack is ready.", "Open prep pack"),
    ),
    Variant(
        "interviewing-nothing-yet",
        _interviewing("none"),
        _kinds("interviewing"),
        ("Interviewing at Northgate Parts", OPEN_ENDED, "Open"),
        ("Your prep pack is ready.", "Open prep pack", "writing your interview notes"),
    ),
    # drafts, research done, no reply
    Variant(
        "drafts-ready",
        _one("materials_drafted", "Lakeside Supply", "Operations Coordinator"),
        _kinds("drafts"),
        ("Drafts ready for Lakeside Supply", f"Operations Coordinator. {_REVIEW}", "Review and send"),
        ("Research done", "Read briefing", "Drafts ready for 1 jobs"),
    ),
    Variant(
        "research-done",
        _one("briefing_ready", "Riverbend Goods", "Office Manager"),
        _kinds("research_done"),
        ("Research done: Riverbend Goods", f"Office Manager. {_BRIEFING}", "Read briefing"),
        ("Drafts ready", "Review and send", "Research done for"),
    ),
    Variant(
        "no-reply",
        _one("applied", "Lakeside Supply", "Office Manager", applied_at="2026-03-15 12:00:00"),
        _kinds("no_reply"),
        (
            "No reply from Lakeside Supply in 15 days",
            "Office Manager. Follow up, or record that they passed.",
            "Open",
        ),
        ("weeks ago", "in two weeks", "Interviewing at"),
    ),
    # researching
    Variant(
        "researching-one",
        _researching("prep"),
        _kinds("researching"),
        ("Researching Westfield Mills", "Operations Coordinator. This page updates when it's done.", "Open"),
        ("Writing drafts for", "Research done", "Researching 1 jobs"),
    ),
    Variant(
        "writing-drafts-one",
        _researching("prep_phase_b"),
        _kinds("researching"),
        ("Writing drafts for Westfield Mills", "Operations Coordinator. This page updates when it's done."),
        ("Researching Westfield Mills", "Drafts ready for"),
    ),
    # summaries (over three)
    Variant(
        "summary-interviewing",
        _summary("iv", "interview"),
        _kinds("interviewing"),
        ("Interviewing for 4 jobs", "See them"),
        ("Interviewing at Lakeside Supply", "Open prep pack", "Your prep pack is ready.", "companies"),
    ),
    Variant(
        "summary-drafts",
        _summary("dr", "materials_drafted"),
        _kinds("drafts"),
        ("Drafts ready for 4 jobs", "See them"),
        ("Drafts ready for Lakeside Supply", "Review and send", _REVIEW),
    ),
    Variant(
        "summary-research-done",
        _summary("rd", "briefing_ready"),
        _kinds("research_done"),
        ("Research done for 4 jobs", "See them"),
        ("Research done: Lakeside Supply", "Read briefing", _BRIEFING),
    ),
    Variant(
        "summary-no-reply",
        _summary("ap", "applied", applied_at="2026-03-15 12:00:00"),
        _kinds("no_reply"),
        ("No reply on 4 jobs in two weeks", "See them"),
        ("No reply from Lakeside Supply", "in 15 days", "weeks ago", "Follow up, or record", "companies"),
    ),
    Variant(
        "summary-researching",
        _summary("pi", "prep_in_progress"),
        _kinds(),
        ("Researching 4 jobs", "See them"),
        ("Researching Lakeside Supply", "Writing drafts for", "This page updates"),
    ),
    Variant(
        "summary-rejection-emails",
        _emails(4),
        _kinds("rejection"),
        ("Help findajob learn: 4 emails look like rejections", "Answer them"),
        ("is this a rejection?", "looks like a no", SUBJECT),
        (SENDER, "We went another way."),
    ),
    # rejection emails, three line variants
    Variant(
        "rejection-email-matched-to-a-job",
        _email_matched,
        _kinds("rejection"),
        (
            "Help findajob learn: is this a rejection?",
            "“Update on your application” from Lakeside Supply looks like a no for Operations Coordinator.",
            "Yes, it's a rejection",
            "Different job…",
        ),
        ("Riverbend Goods", "emails look like rejections", "Answer them"),
        (SENDER, "We went another way."),
    ),
    Variant(
        "rejection-email-names-a-company",
        _email_company,
        _kinds("rejection"),
        (
            "Help findajob learn: is this a rejection?",
            "“Update on your application” from Riverbend Goods looks like a no.",
            "Different job…",
        ),
        ("looks like a no for", "Answer them"),
        (SENDER, "We went another way."),
    ),
    Variant(
        "rejection-email-subject-only",
        _email_subject,
        _kinds("rejection"),
        (
            "Help findajob learn: is this a rejection?",
            "“Update on your application” looks like a no.",
            "Different job…",
        ),
        ("from Riverbend Goods", "looks like a no for", "Answer them"),
        (SENDER, "We went another way."),
    ),
    Variant(
        "rejection-email-long-subject-is-cut",
        _email_long,
        _kinds("rejection"),
        ("Help findajob learn: is this a rejection?", "Your application and our long reply", "…”"),
        ("ENDMARK",),
        (SENDER, "ENDMARK"),
    ),
    # a title rule that may hide good matches
    Variant(
        "title-rule-two-good-matches",
        _title_rules(2),
        _kinds("rule_check", "empty"),
        (
            "A rule may be hiding jobs you'd want",
            "findajob checked a few jobs this rule hid, and 2 looked like good matches.",
            "Show these jobs again",
            "Keep hiding them",
        ),
        ("looked like a good match.", "rules may be hiding"),
        (r"\b", r"\s+", "night\\s"),
    ),
    Variant(
        "title-rules-singular-and-plural-across-cards",
        _title_rules(2, 3, 2, single=True),
        _kinds("rule_check", "empty"),
        (
            "and 1 looked like a good match.",
            "and 3 looked like good matches.",
            "and 2 looked like good matches.",
            "Show these jobs again",
        ),
        ("rules may be hiding",),
        (r"\b", r"\s+"),
    ),
    # suggested rules
    Variant(
        "one-rule",
        _rules(_OFFICE),
        _kinds("rule", "empty"),
        (
            _OFFICE_TITLE,
            "Based on jobs you passed on. " + _EFFECT,
            "Hide them",
            "No, keep showing them",
            "Also",
        ),
        ("Have a look", "suggests 1 rules", "suggests 2 rules", "Hides titles with", "Nothing is hidden until"),
        (r"\b", r"\s+"),
    ),
    Variant(
        "two-rules-are-two-cards",
        _rules(_OFFICE, _OPS),
        _kinds("rule", "empty"),
        (
            _OFFICE_TITLE,
            _OPS_TITLE,
            _EFFECT,
            "Hide them",
            "No, keep showing them",
            "Also",
        ),
        ("Have a look", "findajob suggests 2 rules"),
        (r"\b", r"\s+"),
    ),
    Variant(
        "a-rule-that-would-hide-a-good-match-is-looked-at-first",
        _rules((r"\boffice\s+manager\b", 2)),
        _kinds("rule", "empty"),
        (
            _OFFICE_TITLE,
            "Some of these look like good matches, so have a look before you decide.",
            "Have a look",
            "Also",
        ),
        ("No, keep showing them", "Hide them"),
        (r"\b", r"\s+"),
    ),
    Variant(
        "four-rules-are-one-summary",
        _rules(_OFFICE, _OPS, (r"\bfront\s+desk\b", 0), (r"\bmail\s+clerk\b", 0)),
        _kinds("rule", "empty"),
        ("findajob suggests 4 rules", _RULE_LINE, "Have a look", "Also"),
        ("Hide them", "No, keep showing them", "findajob suggests a rule", "Hides titles", "office manager"),
        (r"\b", r"\s+"),
    ),
    # the update card
    Variant(
        "update-card",
        _update,
        _kinds("update", "empty"),
        ("A new version is ready", "See what's new, then update when it suits you.", "What's new", "How to update"),
        SEEDED_VERSIONS,
        SEEDED_VERSIONS,
    ),
    # setup cards, alone and grouped
    Variant(
        "setup-sources-alone",
        _setup_items(sources=True, budget=False, zone=False),
        _kinds("setup", "empty"),
        (
            "Choose where findajob looks for jobs",
            "It is using its starting list of job sites.",
            "Set up",
        ),
        ("setup item", "Set a monthly budget", "New time zone waiting", "adapter"),
    ),
    Variant(
        "setup-budget-alone",
        _setup_items(sources=False, budget=True, zone=False),
        _kinds("setup", "empty"),
        ("Set a monthly budget", "Nothing limits spending yet.", "Set up"),
        ("setup item", "Choose where findajob looks", "New time zone waiting", "spend ceiling"),
    ),
    Variant(
        "setup-time-zone-alone",
        _setup_items(sources=False, budget=False, zone=True),
        _kinds("setup", "empty"),
        (
            "New time zone waiting",
            "Your new time zone starts after the next update.",
            "Time zone settings",
        ),
        ("setup item", "Set a monthly budget", "Choose where findajob looks", "Tokyo"),
        (ZONE, "Tokyo", "America/New_York"),
    ),
    Variant(
        "setup-one-more-waiting",
        _setup_items(sources=True, budget=True, zone=False),
        _kinds("setup", "empty"),
        (
            "Choose where findajob looks for jobs",
            "It is using its starting list of job sites. One more setup item is waiting.",
        ),
        ("Set a monthly budget", "Nothing limits spending yet.", "Two more setup items", "New time zone waiting"),
    ),
    Variant(
        "setup-two-more-waiting",
        _setup_items(sources=True, budget=True, zone=True),
        _kinds("setup", "empty"),
        (
            "Choose where findajob looks for jobs",
            "It is using its starting list of job sites. Two more setup items are waiting.",
        ),
        ("One more setup item", "Set a monthly budget", "New time zone waiting", "Tokyo"),
        (ZONE, "Tokyo"),
    ),
    # empty states
    Variant(
        "first-run",
        _nothing,
        _kinds("empty"),
        (
            "Good morning.",
            f"Your first search hasn't run yet. It runs {WHEN}.",
            "Search now",
        ),
        ("things today", "Most important first", "All done for today.", "findajob is searching now.", "Start deciding"),
    ),
    Variant(
        "all-done-with-a-next-search",
        _all_done,
        _kinds("empty"),
        ("Good morning.", f"All done for today. The next search runs {WHEN}.", "Search now"),
        ("things today", "Most important first", "Your first search hasn't run yet.", "Start deciding"),
    ),
    Variant(
        "all-done-without-a-next-search",
        _all_done_no_search,
        _kinds("empty"),
        ("Good morning.", "All done for today."),
        ("The next search runs", "things today", "Your first search hasn't run yet."),
    ),
    Variant(
        "searching",
        _searching,
        _kinds("empty"),
        ("Good morning.", "findajob is searching now. New matches show up here when it finishes."),
        ("Search now", "All done for today.", "Your first search hasn't run yet.", "things today"),
    ),
    # the money cards (#1405): no figure and no "$", and one button to Spending
    Variant(
        "budget-nearly-used",
        _money(8.5),
        _kinds("money", "empty"),
        ("Your monthly budget is nearly used", "New research may stop before the month ends.", "See spending"),
        ("is used up", "credit is running low", "Set a monthly budget", "paused"),
    ),
    Variant(
        "budget-used-up",
        _money(10.0),
        _kinds("money", "empty"),
        (
            "Your monthly budget is used up",
            "findajob has paused its AI work until next month, or until you raise the budget.",
            "See spending",
        ),
        ("nearly used", "New research may stop", "credit is running low", "Set a monthly budget"),
    ),
    Variant(
        "credit-running-low",
        _money(1.0, "amber"),
        _kinds("money", "empty"),
        (
            "Your AI credit is running low",
            "Add credit with your AI provider so findajob can keep working.",
            "See spending",
        ),
        ("monthly budget", "nearly used", "paused", "Set a monthly budget"),
    ),
    Variant(
        "budget-used-up-and-credit-low",
        _money(10.0, "red"),
        _kinds("money", "empty"),
        ("Your monthly budget is used up", "Your AI credit is running low", "See spending"),
        ("nearly used", "Set a monthly budget"),
    ),
    Variant(
        "one-closed-job",
        _closed(1),
        _kinds("closed", "empty"),
        (
            "1 job you haven't applied to has closed",
            "Its posting is gone. You can archive it, and undo that later.",
            "See it",
            "Archive it",
        ),
        ("have closed", "Archive them"),
    ),
    Variant(
        "several-closed-jobs",
        _closed(2),
        _kinds("closed", "empty"),
        (
            "2 jobs you haven't applied to have closed",
            "Their postings are gone. You can archive them, and undo that later.",
            "See them",
            "Archive them",
        ),
        ("has closed", "Archive it"),
    ),
)


def _render(client: TestClient) -> str:
    response = client.get("/next/")
    assert response.status_code == 200
    assert_plain(response.text)
    return response.text


@pytest.mark.parametrize("variant", VARIANTS, ids=[v.name for v in VARIANTS])
def test_each_state_says_its_own_plain_words(
    variant: Variant,
    base: Path,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    _config: dict[str, Path],
) -> None:
    variant.setup(base, monkeypatch, _config)
    html = _render(client)
    text = visible_text(html)

    for wanted in variant.expect:
        assert wanted in text, (variant.name, wanted)
    for unwanted in variant.absent:
        assert unwanted not in text, (variant.name, unwanted)
    for flag in variant.flags:
        assert flag not in html, (variant.name, flag)

    # Every other kind of card stays off the page. A kind a variant lists is not checked: its words
    # are the ones in ``expect``.
    for kind, markers in MARKERS.items():
        if kind in variant.kinds:
            continue
        for marker in markers:
            assert marker not in text, (variant.name, kind, marker)


@pytest.mark.parametrize("variant", VARIANTS, ids=[v.name for v in VARIANTS])
def test_no_state_shows_money_versions_codes_or_internal_words(
    variant: Variant,
    base: Path,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    _config: dict[str, Path],
) -> None:
    variant.setup(base, monkeypatch, _config)
    html = _render(client)
    text = visible_text(html)

    assert "$" not in text and "USD" not in text, variant.name
    assert not _VERSION_RE.search(text), (variant.name, _VERSION_RE.search(text))  # the version is on About only
    assert "weeks ago" not in text, variant.name
    assert not _STAGE_CODE_RE.search(text), (variant.name, _STAGE_CODE_RE.search(text))
    assert not _INTERNAL_RE.search(text), (variant.name, _INTERNAL_RE.search(text))
    assert "[SPEC]" not in html, variant.name
    assert SENDER not in html, variant.name
    assert ZONE not in html and "Tokyo" not in html, variant.name
    for version in SEEDED_VERSIONS:
        assert version not in html, (variant.name, version)


@pytest.mark.parametrize(
    ("holds", "words"),
    [
        (("credit",), "1 job is waiting because your OpenRouter credit is used up"),
        (("credit", "credit"), "2 jobs are waiting because your OpenRouter credit is used up"),
    ],
    ids=["one", "many"],
)
def test_the_credit_card_names_openrouter(
    holds: tuple[str, ...],
    words: str,
    base: Path,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    _config: dict[str, Path],
) -> None:
    """Without :func:`_render`: these approved words name OpenRouter, which the plain-copy check refuses."""
    _queue(*holds, block="credit")(base, monkeypatch, _config)
    response = client.get("/next/")
    assert response.status_code == 200
    assert words in visible_text(response.text)


def test_an_outreach_job_never_shows_its_prefix(base: Path, client: TestClient) -> None:
    """A speculative job's title carries "[SPEC] " in the database; no card shows it, in any kind."""
    seed_job(
        base,
        fingerprint="sp1",
        url="https://example.org/sp1",
        stage="briefing_ready",
        company="Riverbend Goods",
        title="[SPEC] Office Manager",
        synthetic=1,
        source="web_speculative",
    )
    seed_job(
        base,
        fingerprint="sp2",
        url="https://example.org/sp2",
        stage="materials_drafted",
        company="Lakeside Supply",
        title="[SPEC] Operations Coordinator",
        synthetic=1,
        source="web_speculative",
    )
    html = _render(client)
    text = visible_text(html)
    assert "Research done: Riverbend Goods" in text
    assert f"Office Manager. {_BRIEFING}" in text
    assert f"Operations Coordinator. {_REVIEW}" in text
    assert "[SPEC]" not in html
    assert "SPEC" not in text


def test_the_poll_fragment_is_as_plain_as_the_page(base: Path, client: TestClient) -> None:
    """The fragment the poll swaps in carries the same words and none of the private values."""
    job_id = seed_job(base, fingerprint="pi", url="https://example.org/pi", stage="prep_in_progress")
    _task(base, job_id, "prep")
    _mail(base, 1)
    response = client.get("/next/steps", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert_plain(response.text)
    text = visible_text(response.text)
    assert "Researching Lakeside Supply" in text
    assert "Help findajob learn: is this a rejection?" in text
    assert SENDER not in response.text
    assert "$" not in text and not _VERSION_RE.search(text)
    assert "Decide on" not in text


def test_the_variant_table_is_well_formed() -> None:
    """A guard on the suite itself: each variant has a unique name, known kinds and a negative check."""
    names = [v.name for v in VARIANTS]
    assert len(names) == len(set(names))
    for v in VARIANTS:
        assert v.kinds <= set(MARKERS), v.name
        assert v.expect, v.name
        assert v.absent or v.flags, v.name
