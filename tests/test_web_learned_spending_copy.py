"""Plain copy on Learned, Spending and the restyled review pages, pinned in every state (#1405, Task 10).

One rendered page or fragment per variant, through the real routes: each is a 200, passes ``assert_plain``
and shows its own approved sentences (from the plan's string table, written out here and not read from the
constants the pages use, so a reworded constant fails this file) and none of another state's. On every page
the markup also holds no pattern escape, operation name, model id, sender address or provider brand, and no
page holds money outside ``/spending/``. Every job, company and address is fictional.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import config_loader, openrouter_credits
from findajob.calibration import DEFAULT_PARAMS, Band, Bands, ScoreCheck
from findajob.openrouter_credits import CreditInfo, CreditLookup
from findajob.web import learned
from findajob.web.routes import learned as learned_route
from findajob.web.routes import score_check as score_check_route
from findajob.web.routes import spending as spending_route
from tests.job_page_seed import _connect, client_for, make_base, seed_job
from tests.plain_copy import assert_plain, visible_text
from tests.test_routes_filter_proposals import _make_client as fp_make_client
from tests.test_routes_rejections_review import _make_client as rr_make_client
from tests.test_routes_rejections_review import _seed_job as rr_seed_job
from tests.test_routes_rejections_review import _seed_suggestion as rr_seed_suggestion
from tests.test_web_learned import _applied, _feedback, _suggestion
from tests.test_web_spending import NOW, _FrozenDatetime

Setup = Callable[[Path, pytest.MonkeyPatch], None]
Build = Callable[[Path, pytest.MonkeyPatch], str]

MODEL_ID = "anthropic/claude-sonnet-4.6"
SENDERS = ("no-reply@", "greenhouse", "hr@example.org")
OPERATIONS = (
    "resume_tailor",
    "company_researcher",
    "interview_prep",
    "podcast_tts",
    "mystery_operation",
    "cover_letter",
)
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")

# The credit lookup each test sees; a setup changes it. No test reaches the network.
_STATE: dict[str, CreditLookup] = {"lookup": CreditLookup("unknown", None)}


@pytest.fixture(autouse=True)
def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the zone and the clock, cut the network and keep every config file inside ``tmp_path``."""
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setattr(learned_route, "_now", lambda: NOW)
    monkeypatch.setattr(spending_route, "_now", lambda: NOW)
    monkeypatch.setattr("findajob.cost_rollups.datetime", _FrozenDatetime)
    _STATE["lookup"] = CreditLookup("unknown", None)
    openrouter_credits.reset_cache_for_tests()
    monkeypatch.setattr(openrouter_credits, "credit_lookup", lambda: _STATE["lookup"])
    monkeypatch.setattr(openrouter_credits, "credit_remaining", lambda: None)
    monkeypatch.setattr(config_loader, "_SPEND_CEILING_PATH", tmp_path / "ceiling-config" / "spend_ceiling.txt")
    monkeypatch.setattr(config_loader, "_RULES_PATH", tmp_path / "prefilter_rules.yaml")
    config_loader._reset_cache()
    yield
    openrouter_credits.reset_cache_for_tests()


@dataclass(frozen=True)
class Case:
    name: str
    build: Build
    expect: tuple[str, ...]  # each is in the visible text
    absent: tuple[str, ...] = ()  # none is in the visible text
    markup: tuple[str, ...] = ()  # each is in the page's markup
    markup_absent: tuple[str, ...] = ()  # none is in the page's markup
    regex_absent: tuple[str, ...] = ()  # none matches the visible text (case-insensitive)
    pattern_absent: tuple[str, ...] = ()  # none is in the markup outside the Advanced textarea and hidden fields
    spending: bool = False  # money is allowed on this page


def _strip_values(html: str) -> str:
    """The markup without the two places a rule's pattern may sit: the Advanced textarea and a hidden field."""
    html = re.sub(r"<textarea[^>]*>.*?</textarea>", "", html, flags=re.DOTALL)
    return re.sub(r'<input type="hidden"[^>]*>', "", html)


def _assert_clean(html: str, *, spending: bool) -> None:
    """What no page of this PR says, whatever state it shows."""
    assert_plain(html)
    markup = _strip_values(html)
    for escape in ("\\b", "\\s+", "\\w"):
        assert escape not in markup, f"pattern escape {escape!r} in the markup"
    for name in OPERATIONS:
        assert name not in html, f"operation name {name!r}"
    for word in (MODEL_ID, "anthropic", "sonnet"):
        assert word not in html.lower(), f"model name {word!r}"
    assert "openrouter" not in html.lower()
    for sender in SENDERS:
        assert sender not in html, f"sender {sender!r}"
    # A rule's pattern may sit in the Advanced textarea (and a "$" ends one), so the words are read without it.
    text = visible_text(markup)
    assert not _EMAIL_RE.search(text), "an address in the words"
    if not spending:
        assert "$" not in text and "¢" not in text, "money outside Spending"


# ── seeding: shared ────────────────────────────────────────────────────────────

JOB_TITLES = (
    "Operations Coordinator",
    "Office Manager",
    "Dock Supervisor",
    "Route Planner",
    "Stock Clerk",
    "Shift Lead",
    "Yard Marshal",
    "Fleet Dispatcher",
    "Inventory Analyst",
    "Billing Clerk",
)


def _reasons(counts: dict[str, int]) -> Setup:
    """Rejected jobs: ``counts`` maps a reject reason to how many different titles were rejected for it."""

    def setup(base: Path, _mp: pytest.MonkeyPatch) -> None:
        n = 0
        for reason, how_many in counts.items():
            for _ in range(how_many):
                title = JOB_TITLES[n]
                _feedback(base, seed_job(base, fingerprint=f"fb{n}", title=title), title, reason)
                n += 1

    return setup


def _rules(*rules: tuple[str, list[str], str]) -> Setup:
    """Applied rules as (pattern, support sample, decided_at)."""

    def setup(base: Path, _mp: pytest.MonkeyPatch) -> None:
        for pattern, sample, decided_at in rules:
            _applied(base, pattern, decided_at, sample)

    return setup


def _discoveries(generated: str, names: list[str]) -> Setup:
    def setup(base: Path, _mp: pytest.MonkeyPatch) -> None:
        folder = base / "candidate_context"
        folder.mkdir(exist_ok=True)
        payload = {"generated_at": generated, "companies": [{"name": n} for n in names]}
        (folder / "discovered_companies.json").write_text(json.dumps(payload), encoding="utf-8")

    return setup


def _paused(base: Path, _mp: pytest.MonkeyPatch) -> None:
    (base / "config").mkdir(exist_ok=True)
    (base / "config" / "search_pause.json").write_text('{"paused_since": "2026-03-01T00:00:00+00:00"}\n')


def _emails(confirmed: int, pending: int, *, reassigned: int = 0) -> Setup:
    def setup(base: Path, _mp: pytest.MonkeyPatch) -> None:
        n = 0
        for action, how_many in (("confirmed", confirmed), ("reassigned", reassigned), ("pending", pending)):
            for _ in range(how_many):
                n += 1
                _suggestion(base, n, action, None if action == "pending" else "2026-03-05 10:00:00")

    return setup


def _check(verdict: str, jobs: int, waiting: int = 0, *, readable: bool = True) -> ScoreCheck:
    shape = ((8, 0, 0), (7, 1, 0), (9, 2, 1), (6, 3, 1))
    bands = tuple(
        Band(
            label=DEFAULT_PARAMS.band_labels[i],
            index=i,
            jobs=j,
            interviews=iv,
            offers=o,
            readable=readable,
        )
        for i, (j, iv, o) in enumerate(shape)
    )
    relevance = Bands(bands=bands, jobs=jobs, interviews=6, offers=2, z=None, verdict=verdict)  # type: ignore[arg-type]
    other = Bands(bands=(), jobs=0, interviews=0, offers=0, z=None, verdict="not_enough")
    return ScoreCheck(relevance, other, other, waiting)


def _verdict(verdict: str, jobs: int, waiting: int = 0, *, readable: bool = True) -> Setup:
    check = _check(verdict, jobs, waiting, readable=readable)

    def setup(_base: Path, mp: pytest.MonkeyPatch) -> None:
        mp.setattr(learned, "score_check", lambda db: check)
        mp.setattr(score_check_route, "score_check", lambda db: check)

    return setup


def _page(url: str, *setups: Setup) -> Build:
    """A page on a migrated, onboarded base, seeded by ``setups``, fetched with a GET."""

    def build(tmp_path: Path, mp: pytest.MonkeyPatch) -> str:
        base = make_base(tmp_path, mp)
        for setup in setups:
            setup(base, mp)
        response: TestClient = client_for(base)
        got = response.get(url)
        assert got.status_code == 200, url
        return got.text

    return build


# ── Learned ────────────────────────────────────────────────────────────────────

VERDICTS = {
    "yes": "Yes. Your stronger matches have led to more interviews.",
    "no_clear_difference": (
        "No clear difference yet. Stronger matches haven't clearly led to more interviews than weaker ones."
    ),
    "opposite": "Not so far. Your weaker matches have led to more interviews.",
    "not_enough": (
        "Not enough answers yet. This fills in as more of your applications get a reply, or go 30 days without one."
    ),
}
NO_PASSED = "You haven't passed on any jobs yet."
NO_RULES = "No rules hide jobs yet. findajob suggests one when it spots a pattern in the jobs you pass on."
NEVER_RUN = "findajob looks for companies once a week. The first list appears after that."
STALE_NOTE = "The weekly search for companies may have been skipped."
NO_EMAILS = "No rejections recorded from your inbox this month."
LEARNED_BASE = (
    "What findajob learned",
    "findajob's questions show up in Next steps. This page keeps the record.",
    "Is the match working?",
    "Why you passed",
    "Rules in use",
    "Companies found for you",
    "Emails you confirmed",
    "Details",
)
UNDO_WORDS = (
    "Undo this rule?",
    "Jobs this rule hid when you turned it on come back. findajob won't suggest this rule again.",
)
RULE_FLEET = r"\bfleet\s+readiness\b"
RULE_DOCK = r"\bdock\s+lead\b"
FIRST_RULE_DATE = "2026-03-10 09:00:00"


def _others(verdict: str) -> tuple[str, ...]:
    return tuple(s for k, s in VERDICTS.items() if k != verdict)


def _learned(name: str, *setups: Setup, **kw: object) -> Case:
    expect = tuple(kw.pop("expect", ()))  # type: ignore[arg-type]
    return Case(name, _page("/learned/", *setups), LEARNED_BASE + expect, **kw)  # type: ignore[arg-type]


LEARNED_CASES = [
    # Is the match working? One case per verdict, and the basis in its three forms.
    _learned(
        "match-yes",
        _verdict("yes", 30),
        expect=(VERDICTS["yes"], "Based on 30 applications with an answer."),
        absent=_others("yes") + ("Based on 1 application",),
    ),
    _learned(
        "match-unclear",
        _verdict("no_clear_difference", 30),
        expect=(VERDICTS["no_clear_difference"], "Based on 30 applications with an answer."),
        absent=_others("no_clear_difference"),
    ),
    _learned(
        "match-opposite-one-application",
        _verdict("opposite", 1),
        expect=(VERDICTS["opposite"], "Based on 1 application with an answer."),
        absent=_others("opposite") + ("applications with an answer",),
    ),
    _learned(
        "match-not-enough",
        _verdict("not_enough", 0),
        expect=(VERDICTS["not_enough"],),
        absent=_others("not_enough") + ("Based on",),
    ),
    _learned(
        "match-real-empty-database",
        expect=(VERDICTS["not_enough"],),
        absent=_others("not_enough") + ("Based on",),
    ),
    # Why you passed: none, one, three, four reasons.
    _learned(
        "passed-none",
        expect=(NO_PASSED,),
        absent=("See all", ": 1 job", " jobs ·"),
        markup_absent=("/board/filter-proposals/#passed",),
    ),
    _learned(
        "passed-one",
        _reasons({"Skills Mismatch": 1}),
        expect=("Skills Mismatch: 1 job",),
        absent=(NO_PASSED, "1 jobs", "See all", "Operations Coordinator"),
        markup_absent=("/board/filter-proposals/#passed",),
    ),
    _learned(
        "passed-three",
        _reasons({"Skills Mismatch": 3, "Geography": 2, "Compensation": 1}),
        expect=("Skills Mismatch: 3 jobs · Geography: 2 jobs · Compensation: 1 job",),
        absent=(NO_PASSED, "See all", "Operations Coordinator", "Office Manager"),
        markup_absent=("/board/filter-proposals/#passed",),
    ),
    _learned(
        "passed-four-offers-see-all",
        _reasons({"Skills Mismatch": 4, "Geography": 3, "Compensation": 2, "Seniority": 1}),
        expect=("Skills Mismatch: 4 jobs · Geography: 3 jobs · Compensation: 2 jobs", "See all"),
        absent=(NO_PASSED, "Seniority", "Operations Coordinator"),
        markup=('href="/board/filter-proposals/#passed"',),
    ),
    # Rules in use: none, one, two (one edited, with an example), one edited with no example.
    _learned(
        "rules-none",
        expect=(NO_RULES,),
        absent=("Undo", "Undo it if you change", "Undo any of them", "Hides titles", "Added "),
        markup_absent=("/revert",),
    ),
    _learned(
        "rules-one",
        _rules((RULE_FLEET, [], FIRST_RULE_DATE)),
        expect=(
            "1 rule hides jobs. Undo it if you change your mind.",
            "Hides titles with “fleet readiness”",
            "Added Mar 10",
            "Undo",
            "Undo rule",
        )
        + UNDO_WORDS,
        absent=(NO_RULES, "rules hide jobs", "A rule you edited", "Hides titles like"),
        markup=('name="next"', 'value="learned"', "/board/filter-proposals/1/revert"),
    ),
    _learned(
        "rules-two-one-edited-with-an-example",
        _rules((RULE_FLEET, [], FIRST_RULE_DATE), ("(coordinator|manager)", ["Office Manager"], "2026-03-12 09:00:00")),
        expect=(
            "2 rules hide jobs. Undo any of them.",
            "Hides titles with “fleet readiness”",
            "Hides titles like “Office Manager”",
            "Added Mar 12",
            "Added Mar 10",
        )
        + UNDO_WORDS,
        absent=(NO_RULES, "1 rule hides", "A rule you edited"),
        pattern_absent=("coordinator|manager",),
    ),
    _learned(
        "rules-one-edited-without-an-example",
        _rules(("^(foo|bar)$", [], FIRST_RULE_DATE)),
        expect=("1 rule hides jobs. Undo it if you change your mind.", "A rule you edited", "Undo rule"),
        absent=(NO_RULES, "Hides titles", "rules hide jobs"),
        pattern_absent=("foo|bar",),
    ),
    # Companies found for you: never run, zero, fresh (many names), one, stale.
    _learned(
        "companies-never-run",
        expect=(NEVER_RUN,),
        absent=("updated", "Including", STALE_NOTE, "No companies in the last search"),
    ),
    _learned(
        "companies-zero",
        _discoveries("2026-03-16T04:00:00+00:00", []),
        expect=("No companies in the last search, updated 2 days ago.",),
        absent=(NEVER_RUN, "Including", STALE_NOTE, "0 companies"),
    ),
    _learned(
        "companies-fresh-names-the-first-three",
        _discoveries(
            "2026-03-16T04:00:00+00:00",
            ["Lakeside Supply", "Riverbend Goods", "Lakeside Freight", "Riverbend Foods"],
        ),
        expect=(
            "4 companies, updated 2 days ago.",
            "Including Lakeside Supply, Riverbend Goods and Lakeside Freight.",
        ),
        absent=(NEVER_RUN, STALE_NOTE, "Riverbend Foods", "No companies in the last search"),
    ),
    _learned(
        "companies-one-yesterday",
        _discoveries("2026-03-17T04:00:00+00:00", ["Lakeside Supply"]),
        expect=("1 company, updated yesterday.", "Including Lakeside Supply."),
        absent=(NEVER_RUN, STALE_NOTE, "1 companies", "2 days ago", "Riverbend"),
    ),
    _learned(
        "companies-stale",
        _discoveries("2026-03-05T04:00:00+00:00", ["Lakeside Supply", "Riverbend Goods", "Lakeside Freight"]),
        expect=(
            "3 companies, updated 13 days ago. " + STALE_NOTE,
            "Including Lakeside Supply, Riverbend Goods and Lakeside Freight.",
        ),
        absent=(NEVER_RUN, "No companies in the last search", "2 days ago"),
    ),
    _learned(
        "companies-stale-while-paused",
        _discoveries("2026-03-05T04:00:00+00:00", ["Lakeside Supply", "Riverbend Goods", "Lakeside Freight"]),
        _paused,
        expect=(
            "3 companies, updated 13 days ago.",
            "Including Lakeside Supply, Riverbend Goods and Lakeside Freight.",
        ),
        absent=(NEVER_RUN, "No companies in the last search", "2 days ago", STALE_NOTE),
    ),
    # Emails you confirmed: none, one, several with one waiting, none with several waiting.
    _learned(
        "emails-none",
        expect=(NO_EMAILS,),
        absent=(
            "1 rejection recorded",
            "2 rejections recorded",
            "3 rejections recorded",
            "Answer",
            "waiting for your answer",
        ),
        markup_absent=("/board/rejections-review/",),
    ),
    _learned(
        "emails-one-nothing-waiting",
        _emails(1, 0),
        expect=("1 rejection recorded from your inbox this month.",),
        absent=(NO_EMAILS, "1 rejections", "Answer", "waiting for your answer"),
        markup_absent=("/board/rejections-review/",),
    ),
    _learned(
        "emails-several-one-waiting",
        _emails(2, 1, reassigned=1),
        expect=(
            "3 rejections recorded from your inbox this month.",
            "1 more is waiting for your answer.",
            "Answer",
        ),
        absent=(NO_EMAILS, "1 more are waiting", "1 rejection recorded"),
        markup=('href="/board/rejections-review/"',),
    ),
    _learned(
        "emails-none-confirmed-two-waiting",
        _emails(0, 2),
        expect=(NO_EMAILS, "2 more are waiting for your answer.", "Answer"),
        absent=("1 more is waiting", "2 rejections recorded", "1 rejection recorded"),
        markup=('href="/board/rejections-review/"',),
    ),
    # Notices: the two fixed sentences and nothing for anything else.
    Case(
        "notice-undone",
        _page("/learned/?done=rule_undone"),
        LEARNED_BASE + ("Rule undone. Those jobs are back.",),
        absent=("That rule was already undone.",),
    ),
    Case(
        "notice-already-undone",
        _page("/learned/?action_error=rule_gone"),
        LEARNED_BASE + ("That rule was already undone.",),
        absent=("Rule undone. Those jobs are back.",),
    ),
    Case(
        "notice-unknown-code-shows-nothing",
        _page("/learned/?done=rule_gone&action_error=rule_undone"),
        LEARNED_BASE,
        absent=("Rule undone", "already undone", "rule_gone", "rule_undone"),
        markup_absent=("rule_gone", "rule_undone", 'role="status"'),
    ),
    # Everything at once.
    _learned(
        "learned-everything-filled",
        _verdict("yes", 30),
        _reasons({"Skills Mismatch": 4, "Geography": 3, "Compensation": 2, "Seniority": 1}),
        _rules((RULE_FLEET, [], FIRST_RULE_DATE), (RULE_DOCK, [], "2026-03-12 09:00:00")),
        _discoveries("2026-03-05T04:00:00+00:00", ["Lakeside Supply", "Riverbend Goods"]),
        _emails(2, 1),
        expect=(
            VERDICTS["yes"],
            "Skills Mismatch: 4 jobs",
            "See all",
            "2 rules hide jobs. Undo any of them.",
            "Hides titles with “dock lead”",
            "2 companies, updated 13 days ago. " + STALE_NOTE,
            "2 rejections recorded from your inbox this month.",
            "1 more is waiting for your answer.",
        ),
        absent=_others("yes") + (NO_PASSED, NO_RULES, NEVER_RUN, NO_EMAILS),
    ),
]


# ── Spending ───────────────────────────────────────────────────────────────────

SPENDING_BASE = (
    "Spending",
    "What findajob's AI work has cost. Each figure is what your AI provider charged.",
    "This week",
    "Since Sunday.",
    "This month so far",
    "Likely this month",
    "If the last seven days' pace keeps up.",
    "Credit left",
    "Cost per job",
)
BUDGET_NEARLY = "Your monthly budget is nearly used."
BUDGET_USED_UP = (
    "Your monthly budget is used up. findajob has paused its AI work until next month, or until you raise the budget."
)
CREDIT_UNKNOWN = "Not available for your account right now."
CREDIT_NO_LIMIT = "No limit set on your AI key."
LOW = "Running low."
NO_JOBS_YET = "Nothing yet. Costs show here once findajob researches a job for you."
JOBS_NOTE = "Checking each new job costs a little too. That is in the totals above, not in this list."
GROUP_LABELS = (
    "Checking the match",
    "Researching the company",
    "Writing the application",
    "Interview prep",
    "Other",
)


def _budget(spent: float | None, ceiling: float | None) -> Setup:
    """A monthly budget of ``ceiling`` (or none) with ``spent`` already used in March."""

    def setup(base: Path, _mp: pytest.MonkeyPatch) -> None:
        if ceiling is not None:
            path = base / "ceiling-config" / "spend_ceiling.txt"
            path.parent.mkdir(exist_ok=True)
            path.write_text(f"{ceiling}\n", encoding="utf-8")
        if spent:
            _cost(base, None, "resume_tailor", spent, "2026-03-05 10:00:00")

    return setup


def _cost(base: Path, job_id: str | None, operation: str, usd: float, at: str = "2026-03-14 10:00:00") -> None:
    conn = _connect(base)
    try:
        conn.execute(
            "INSERT INTO cost_log (job_id, operation, model, cost_usd, logged_at) VALUES (?, ?, ?, ?, ?)",
            (job_id, operation, MODEL_ID, usd, at),
        )
        conn.commit()
    finally:
        conn.close()


def _credit(status: str, remaining: float | None = None, state: str = "normal") -> Setup:
    info = CreditInfo(remaining_usd=remaining, state=state) if remaining is not None else None  # type: ignore[arg-type]

    def setup(_base: Path, _mp: pytest.MonkeyPatch) -> None:
        _STATE["lookup"] = CreditLookup(status, info)  # type: ignore[arg-type]

    return setup


def _jobs_with_spend(operations: tuple[str, ...], jobs: int = 1) -> Setup:
    def setup(base: Path, _mp: pytest.MonkeyPatch) -> None:
        for i in range(jobs):
            jid = seed_job(base, fingerprint=f"fp-{i}", title="Operations Coordinator", company="Lakeside Supply")
            for op in operations:
                _cost(base, jid, op, 0.10 if op in ("score", "mystery_operation") else 0.20)

    return setup


def _spend(name: str, *setups: Setup, **kw: object) -> Case:
    expect = tuple(kw.pop("expect", ()))  # type: ignore[arg-type]
    return Case(name, _page("/spending/", *setups), SPENDING_BASE + expect, spending=True, **kw)  # type: ignore[arg-type]


ALL_OPERATIONS = (
    "score",
    "company_researcher",
    "resume_tailor",
    "interview_prep",
    "podcast_tts_deep_dive",
    "mystery_operation",
)

SPENDING_CASES = [
    # The four budget states.
    _spend(
        "budget-none",
        expect=("No monthly budget.", "Set a budget"),
        absent=("Of your", "Change budget", BUDGET_NEARLY, BUDGET_USED_UP),
        markup=('href="/settings/spend-ceiling/"',),
    ),
    _spend(
        "budget-ok",
        _budget(5.0, 50),
        expect=("Of your $50.00 monthly budget.", "$5.00"),
        absent=("No monthly budget.", "Set a budget", "Change budget", BUDGET_NEARLY, BUDGET_USED_UP),
        markup_absent=('href="/settings/spend-ceiling/"',),
    ),
    _spend(
        "budget-nearly",
        _budget(42.5, 50),
        expect=("Of your $50.00 monthly budget.", BUDGET_NEARLY, "Change budget"),
        absent=("No monthly budget.", "Set a budget", BUDGET_USED_UP, "paused its AI work"),
        markup=('href="/settings/spend-ceiling/"',),
    ),
    _spend(
        "budget-used-up",
        _budget(51.0, 50),
        expect=("Of your $50.00 monthly budget.", BUDGET_USED_UP, "Change budget"),
        absent=("No monthly budget.", "Set a budget", BUDGET_NEARLY),
        markup=('href="/settings/spend-ceiling/"',),
    ),
    # The credit statuses.
    _spend(
        "credit-ok-plenty",
        _credit("ok", 12.5, "normal"),
        expect=("$12.50",),
        absent=(LOW, CREDIT_UNKNOWN, CREDIT_NO_LIMIT),
    ),
    _spend(
        "credit-ok-running-low-amber",
        _credit("ok", 3.0, "amber"),
        expect=("$3.00", LOW),
        absent=(CREDIT_UNKNOWN, CREDIT_NO_LIMIT),
    ),
    _spend(
        "credit-ok-running-low-red",
        _credit("ok", 0.5, "red"),
        expect=("50¢", LOW),
        absent=(CREDIT_UNKNOWN, CREDIT_NO_LIMIT),
    ),
    _spend(
        "credit-no-limit",
        _credit("no_limit"),
        expect=(CREDIT_NO_LIMIT,),
        absent=(CREDIT_UNKNOWN, LOW),
    ),
    _spend(
        "credit-unknown",
        _credit("unknown"),
        expect=(CREDIT_UNKNOWN,),
        absent=(CREDIT_NO_LIMIT, LOW),
    ),
    # Cost per job: empty (a match check alone is not listed), filled, partial, capped.
    _spend(
        "jobs-empty",
        _jobs_with_spend(("score",)),
        expect=(NO_JOBS_YET,),
        absent=("What it paid for", "usually costs about", "The 20 most recent jobs.", JOBS_NOTE)
        + ("Operations Coordinator", "Lakeside Supply"),
        markup_absent=("/jobs/fp-0/",),
    ),
    _spend(
        "jobs-filled-every-group",
        _jobs_with_spend(ALL_OPERATIONS),
        expect=(
            "Operations Coordinator at Lakeside Supply",
            "What it paid for",
            JOBS_NOTE,
            "Researching a job and writing its application usually costs about",
        )
        + GROUP_LABELS,
        absent=(NO_JOBS_YET, "The 20 most recent jobs."),
        markup=('href="/jobs/fp-0/"',),
    ),
    _spend(
        "jobs-filled-one-group",
        _jobs_with_spend(("company_researcher",)),
        expect=("Operations Coordinator at Lakeside Supply", "What it paid for", "Researching the company", JOBS_NOTE),
        absent=(NO_JOBS_YET, "The 20 most recent jobs.", "Writing the application", "Interview prep", "Other")
        + ("Checking the match",),
    ),
    _spend(
        "jobs-capped-at-twenty",
        _jobs_with_spend(("company_researcher", "resume_tailor"), jobs=20),
        expect=("The 20 most recent jobs.", "usually costs about", JOBS_NOTE),
        absent=(NO_JOBS_YET,),
    ),
    # Everything at once.
    _spend(
        "spending-everything-filled",
        _budget(45.0, 50),
        _credit("ok", 3.0, "amber"),
        _jobs_with_spend(ALL_OPERATIONS),
        expect=("Of your $50.00 monthly budget.", BUDGET_NEARLY, "Change budget", "$3.00", LOW, "What it paid for")
        + GROUP_LABELS,
        absent=(BUDGET_USED_UP, CREDIT_UNKNOWN, CREDIT_NO_LIMIT, NO_JOBS_YET, "No monthly budget."),
    ),
]


# ── the three restyled pages and their fragments ──────────────────────────────

SCOPE_LINE = (
    "This counts the jobs you applied to that have an answer: an interview, an offer, a rejection, "
    "or no reply after 30 days. It uses only findajob's own records and sends nothing anywhere."
)
OLD_SCORE_WORDS = ("Scored", "6 or lower", "9–10", "higher-scored", "lower-scored", "Do higher scores")
BAND_ROWS = (
    "Weak or fair matches: 0 of 8 led to an interview, 0 to an offer.",
    "Good matches: 1 of 7 led to an interview, 0 to an offer.",
    "Strong matches: 2 of 9 led to an interview, 1 to an offer.",
    "Very strong matches: 3 of 6 led to an interview, 1 to an offer.",
)
BAND_ROWS_UNREADABLE = (
    "Weak or fair matches: not enough answers yet.",
    "Good matches: not enough answers yet.",
    "Strong matches: not enough answers yet.",
    "Very strong matches: not enough answers yet.",
)


def _score(name: str, *setups: Setup, **kw: object) -> Case:
    expect = tuple(kw.pop("expect", ()))  # type: ignore[arg-type]
    return Case(
        name,
        _page("/board/score-check/", *setups),
        ("Is the match working?", SCOPE_LINE, "Details") + expect,
        **kw,  # type: ignore[arg-type]
    )


SCORE_CHECK_CASES = [
    _score(
        "score-check-yes-with-two-waiting",
        _verdict("yes", 30, waiting=2),
        expect=(VERDICTS["yes"], "Based on 30 applications with an answer.", "Still waiting to hear on 2 applications.")
        + BAND_ROWS,
        absent=_others("yes") + OLD_SCORE_WORDS + BAND_ROWS_UNREADABLE[:1],
    ),
    _score(
        "score-check-unclear-with-one-waiting",
        _verdict("no_clear_difference", 30, waiting=1),
        expect=(VERDICTS["no_clear_difference"], "Still waiting to hear on 1 application.") + BAND_ROWS,
        absent=_others("no_clear_difference") + OLD_SCORE_WORDS + ("1 applications", "2 applications"),
    ),
    _score(
        "score-check-opposite-one-application",
        _verdict("opposite", 1),
        expect=(VERDICTS["opposite"], "Based on 1 application with an answer.") + BAND_ROWS,
        absent=_others("opposite") + OLD_SCORE_WORDS + ("applications with an answer", "Still waiting"),
    ),
    _score(
        "score-check-not-enough-with-unreadable-bands",
        _verdict("not_enough", 0, readable=False),
        expect=(VERDICTS["not_enough"],) + BAND_ROWS_UNREADABLE,
        absent=_others("not_enough") + OLD_SCORE_WORDS + ("Based on", "Still waiting", "led to an interview"),
    ),
    _score(
        "score-check-real-empty-database",
        expect=(VERDICTS["not_enough"],),
        absent=_others("not_enough") + OLD_SCORE_WORDS + ("Based on", "Still waiting"),
    ),
]


FP_PAGE_BASE = (
    "Rules that hide jobs",
    "findajob suggests a rule when it sees a pattern in the jobs you pass on. Nothing is hidden until you say yes.",
    "Suggested",
    "In use",
    "Jobs you passed on",
    "Grouped by reason. Nothing here hides a job on its own.",
)
CARD_WORDS = ("Advanced", "The rule's pattern. Edit with care.", "Hide them", "No, keep showing them")
PATTERN_ERROR = "findajob couldn't use that pattern. Check it under Advanced, or skip this rule."
HX = {"HX-Request": "true"}
R_OPS = r"\boperations\s+coordinator\b"
R_DOCK = r"\bdock\s+lead\b"


def _proposal(
    conn: sqlite3.Connection,
    *,
    pattern: str = R_OPS,
    status: str = "pending",
    count: int = 4,
    reason: str = "Skills Mismatch",
    sample: list[str] | None = None,
    preview: int = 3,
    danger: int = 0,
) -> int:
    cur = conn.execute(
        "INSERT INTO filter_proposals (pattern, pattern_norm, category, status, support_count, source_reason, "
        "support_sample, preview_count, preview_danger_count, affected_jobs, created_at, decided_at) "
        "VALUES (?, ?, 'auto_added', ?, ?, ?, ?, ?, ?, '[]', '2026-03-01 10:00:00', '2026-03-10 09:00:00')",
        (pattern, pattern, status, count, reason, json.dumps(sample or []), preview, danger),
    )
    conn.commit()
    return int(cur.lastrowid or 0)


def _dangerous(conn: sqlite3.Connection, titles: tuple[str, ...]) -> None:
    for i, title in enumerate(titles):
        conn.execute(
            "INSERT INTO jobs (id, fingerprint, url, source, title, company, relevance_score, scored_by, stage) "
            "VALUES (?, ?, ?, 'test', ?, 'Lakeside Supply', 8, 'llm', 'scored')",
            (f"d{i}", f"fpd{i}", f"https://example.org/{i}", title),
        )
    conn.commit()


def _history(conn: sqlite3.Connection, rows: tuple[tuple[str, str], ...]) -> None:
    for title, reason in rows:
        conn.execute(
            "INSERT INTO feedback_log (job_id, title, company, reject_reason) "
            "VALUES ('no-job', ?, 'Riverbend Goods', ?)",
            (title, reason),
        )
    conn.commit()


def _fp(
    seed: Callable[[sqlite3.Connection], None],
    act: Callable[[TestClient], str] = lambda client: client.get("/board/filter-proposals/").text,
    *,
    patch: Callable[[pytest.MonkeyPatch], None] | None = None,
) -> Build:
    def build(tmp_path: Path, mp: pytest.MonkeyPatch) -> str:
        conn, client = fp_make_client(tmp_path, mp)
        try:
            seed(conn)
            if patch is not None:
                patch(mp)
            return act(client)
        finally:
            conn.close()

    return build


def _card(client: TestClient) -> str:
    response = client.get("/board/filter-proposals/1/card")
    assert response.status_code == 200
    return response.text


def _apply(pattern: str, *, confirm: bool = False) -> Callable[[TestClient], str]:
    def act(client: TestClient) -> str:
        data = {"pattern": pattern, **({"confirm": "1"} if confirm else {})}
        response = client.post("/board/filter-proposals/1/apply", data=data, headers=HX)
        assert response.status_code == 200
        return response.text

    return act


def _gone(mp: pytest.MonkeyPatch) -> None:
    """The proposal is skipped by another click while the apply runs, then the pattern fails."""

    def fail(db: sqlite3.Connection, proposal_id: int, *_a: object, **_k: object) -> None:
        db.execute("UPDATE filter_proposals SET status='skipped' WHERE id=?", (proposal_id,))
        db.commit()
        raise config_loader.ConfigError("bad pattern")

    mp.setattr("findajob.filter_proposals.apply_proposal", fail)


def _seed_full_page(conn: sqlite3.Connection) -> None:
    _proposal(conn, sample=["Operations Coordinator", "Senior Operations Coordinator"])
    _proposal(conn, pattern=R_DOCK, status="applied")
    _proposal(conn, pattern="^(foo|bar)$", status="applied", sample=["Office Manager"])
    _history(conn, (("Office Manager", "Skills Mismatch"), ("Dock Supervisor", "Geography")))


RULE_CARD_ABSENT = (PATTERN_ERROR, "This would also hide", "Hide them anyway", "Cancel")

FILTER_CASES = [
    Case(
        "rules-page-empty",
        _fp(lambda conn: None),
        FP_PAGE_BASE
        + (
            "No suggestions right now. findajob looks for new ones once a week.",
            "No rules hide jobs yet.",
            NO_PASSED,
        ),
        absent=CARD_WORDS + ("Undo", "such as", "Added "),
        markup_absent=("/revert", "hx-post"),
    ),
    Case(
        "rules-page-filled",
        _fp(_seed_full_page),
        FP_PAGE_BASE
        + CARD_WORDS
        + UNDO_WORDS
        + (
            "Hides titles with “operations coordinator”",
            "Based on 4 jobs you passed on as “Skills Mismatch”, such as “Operations Coordinator”.",
            "When findajob suggested it, it matched 3 jobs in your list.",
            "Hides titles with “dock lead”",
            "Hides titles like “Office Manager”",
            "Undo",
            "Undo rule",
            "Added ",
            "Skills Mismatch: 1 job, such as “Office Manager”",
            "Geography: 1 job, such as “Dock Supervisor”",
        ),
        absent=(
            "No suggestions right now.",
            "No rules hide jobs yet.",
            NO_PASSED,
            "such as “Operations Coordinator”, “Senior",
        )
        + RULE_CARD_ABSENT,
        markup=(
            'hx-post="/board/filter-proposals/1/apply"',
            'hx-target="#proposal-1"',
            "/board/filter-proposals/2/revert",
            'name="next" value="rules"',
        ),
        markup_absent=('value="learned"',),
        pattern_absent=("foo|bar",),
    ),
    # The suggestion card and its preview sentence in each form.
    Case(
        "rule-card-matched-no-jobs",
        _fp(lambda conn: _proposal(conn, preview=0), _card),
        CARD_WORDS
        + (
            "Hides titles with “operations coordinator”",
            "When findajob suggested it, it matched no jobs in your list.",
        ),
        absent=("matched 0 jobs", "good or strong matches you haven't acted on") + RULE_CARD_ABSENT,
    ),
    Case(
        "rule-card-matched-one-job",
        _fp(lambda conn: _proposal(conn, preview=1), _card),
        CARD_WORDS + ("When findajob suggested it, it matched 1 job in your list.",),
        absent=("1 jobs", "matched no jobs", "good or strong matches you haven't acted on") + RULE_CARD_ABSENT,
    ),
    Case(
        "rule-card-matched-several-with-danger",
        _fp(lambda conn: _proposal(conn, preview=5, danger=2), _card),
        CARD_WORDS
        + (
            "When findajob suggested it, it matched 5 jobs in your list. "
            "2 of them are good or strong matches you haven't acted on.",
        ),
        absent=("matched no jobs", "matched 1 job") + RULE_CARD_ABSENT,
        markup=("rule-danger",),
    ),
    Case(
        "rule-card-without-an-example",
        _fp(lambda conn: _proposal(conn, count=7, reason="Geography", sample=[]), _card),
        CARD_WORDS + ("Based on 7 jobs you passed on as “Geography”.",),
        absent=("such as",) + RULE_CARD_ABSENT,
    ),
    Case(
        "rule-card-edited-pattern-shows-an-example-in-words",
        _fp(lambda conn: _proposal(conn, pattern="^(foo|bar)$", sample=["Office Manager"]), _card),
        CARD_WORDS + ("Hides titles like “Office Manager”", "such as “Office Manager”"),
        absent=("A rule you edited", "Hides titles with") + RULE_CARD_ABSENT,
        pattern_absent=("foo|bar",),
    ),
    Case(
        "rule-card-edited-pattern-without-an-example",
        _fp(lambda conn: _proposal(conn, pattern="^(foo|bar)$"), _card),
        CARD_WORDS + ("A rule you edited",),
        absent=("Hides titles",) + RULE_CARD_ABSENT,
        pattern_absent=("foo|bar",),
    ),
    # The danger confirm: one job and several.
    Case(
        "confirm-one-good-match",
        _fp(
            lambda conn: (_proposal(conn, preview=1, danger=1), _dangerous(conn, ("Operations Coordinator",)))[0],
            _apply(R_OPS),
        ),
        (
            "This would also hide 1 good or strong match",
            "You haven't acted on them yet:",
            "Operations Coordinator",
            "They will leave your list. Hide them only if that's what you want.",
            "Hide them anyway",
            "Cancel",
        ),
        absent=("good or strong matches", "1 good or strong matches", "Advanced", "No, keep showing them", "matched"),
        markup=(
            'name="confirm"',
            'hx-post="/board/filter-proposals/1/apply"',
            'hx-get="/board/filter-proposals/1/card"',
        ),
    ),
    Case(
        "confirm-several-good-matches",
        _fp(
            lambda conn: (
                _proposal(conn, preview=2, danger=2),
                _dangerous(conn, ("Operations Coordinator", "Senior Operations Coordinator")),
            )[0],
            _apply(R_OPS),
        ),
        (
            "This would also hide 2 good or strong matches",
            "You haven't acted on them yet:",
            "Operations Coordinator",
            "Senior Operations Coordinator",
            "They will leave your list. Hide them only if that's what you want.",
            "Hide them anyway",
            "Cancel",
        ),
        absent=("also hide 1 good", "good or strong match ", "Advanced", "No, keep showing them"),
    ),
    # The pattern error: the card comes back with it, or the sentence stands alone.
    Case(
        "pattern-error-keeps-the-card",
        _fp(lambda conn: _proposal(conn), _apply("[")),
        (PATTERN_ERROR,) + CARD_WORDS + ("Hides titles with “operations coordinator”",),
        absent=("unterminated", "This would also hide", "Hide them anyway", "Cancel"),
        markup=('role="alert"',),
    ),
    Case(
        "pattern-error-for-a-proposal-that-is-gone",
        _fp(lambda conn: _proposal(conn), _apply("["), patch=_gone),
        (PATTERN_ERROR,),
        absent=(
            "Hide them",
            "No, keep showing them",
            "The rule's pattern. Edit with care.",
            "This would also hide",
            "Hide them anyway",
            "bad pattern",
        ),
        markup_absent=("<textarea", "proposal-1"),
    ),
]


# Rejection emails.
RR_BASE = (
    "Is this a rejection?",
    "findajob found these emails in your inbox. Say whether each one is a no. Nothing changes until you answer.",
)
RR_CARD = ("Show the email", "Different job…", "Which job is this about?", "Job")
NO_TARGETS = "No jobs are waiting on a reply, so there is nothing to choose."
RR_PRIVATE = (
    r"\b(high|low|medium)\b",
    r"\bnot_selected\b",
    r"\bCompany passed\b",
    r"\bgreenhouse\b",
    r"\bConfidence\b",
)


def _rr_job(
    conn: sqlite3.Connection, job_id: str, stage: str = "applied", title: str = "Operations Coordinator"
) -> None:
    rr_seed_job(conn, job_id=job_id, stage=stage, company="Lakeside Supply")
    conn.execute("UPDATE jobs SET title = ? WHERE id = ?", (title, job_id))
    conn.commit()


def _rr_suggestion(
    conn: sqlite3.Connection,
    suggestion_id: int,
    matched: str | None,
    *,
    sender: str | None = None,
    company: str = "Lakeside Supply",
) -> None:
    rr_seed_suggestion(
        conn,
        suggestion_id=suggestion_id,
        matched_job_id=matched,
        match_status="matched" if matched else "unmatched",
        confidence="high" if matched else "low",
    )
    conn.execute(
        "UPDATE rejection_suggestions SET subject = 'Update on your application', extracted_company = ?, "
        "extracted_role = 'Operations Coordinator' WHERE id = ?",
        (company, suggestion_id),
    )
    if sender:
        conn.execute("UPDATE rejection_suggestions SET sender = ? WHERE id = ?", (sender, suggestion_id))
    conn.commit()


def _rr(seed: Callable[[sqlite3.Connection], None]) -> Build:
    def build(tmp_path: Path, _mp: pytest.MonkeyPatch) -> str:
        conn, client = rr_make_client(tmp_path)
        try:
            seed(conn)
            response = client.get("/board/rejections-review/")
            assert response.status_code == 200
            return response.text
        finally:
            conn.close()

    return build


def _seed_rr_one_matched(conn: sqlite3.Connection) -> None:
    _rr_job(conn, "job-1")
    _rr_job(conn, "job-2", title="Office Manager")
    _rr_suggestion(conn, 1, "job-1")


def _seed_rr_unmatched(conn: sqlite3.Connection) -> None:
    _rr_job(conn, "job-1")
    _rr_suggestion(conn, 1, None)


def _seed_rr_both(conn: sqlite3.Connection) -> None:
    _rr_job(conn, "job-1")
    _rr_job(conn, "job-2", title="Office Manager", stage="interview")
    _rr_suggestion(conn, 1, "job-1", sender="hr@example.org")
    _rr_suggestion(conn, 2, None)


def _seed_rr_no_targets(conn: sqlite3.Connection) -> None:
    _rr_job(conn, "job-1", stage="scored")
    _rr_suggestion(conn, 1, None)


REJECTION_CASES = [
    Case(
        "emails-page-empty",
        _rr(lambda conn: None),
        RR_BASE + ("No emails waiting. findajob checks your inbox every 30 minutes.",),
        absent=("Yes, it's a rejection", "Show the email", "Different job…", "1 waiting.", "2 waiting."),
        markup_absent=("hx-post", "suggestion-1"),
        regex_absent=RR_PRIVATE,
    ),
    Case(
        "emails-page-one-matched-email",
        _rr(_seed_rr_one_matched),
        RR_BASE
        + RR_CARD
        + (
            "1 waiting.",
            "“Update on your application”",
            "From Lakeside Supply, about Operations Coordinator.",
            "Yes, it's a rejection",
            "Choose…",
            "Operations Coordinator at Lakeside Supply",
            "Office Manager at Lakeside Supply",
            "Record rejection",
        ),
        absent=("findajob couldn't tell which job this is about.", NO_TARGETS, "No emails waiting.", "2 waiting."),
        markup=(
            'id="suggestion-1"',
            'hx-post="/board/rejections-review/1/confirm"',
            'hx-post="/board/rejections-review/1/dismiss"',
            'hx-post="/board/rejections-review/1/reattribute"',
        ),
        regex_absent=RR_PRIVATE + (r"\(applied\)", r"\bNone\b"),
    ),
    Case(
        "emails-page-one-unmatched-email",
        _rr(_seed_rr_unmatched),
        RR_BASE
        + RR_CARD
        + (
            "1 waiting.",
            "findajob couldn't tell which job this is about.",
            "Operations Coordinator at Lakeside Supply",
            "Record rejection",
        ),
        absent=("Yes, it's a rejection", "From Lakeside Supply", NO_TARGETS, "No emails waiting."),
        markup=('hx-post="/board/rejections-review/1/dismiss"',),
        markup_absent=("/board/rejections-review/1/confirm",),
        regex_absent=RR_PRIVATE + (r"\bNone\b",),
    ),
    Case(
        "emails-page-two-emails-with-an-address-on-one",
        _rr(_seed_rr_both),
        RR_BASE
        + RR_CARD
        + (
            "2 waiting.",
            "From Lakeside Supply, about Operations Coordinator.",
            "findajob couldn't tell which job this is about.",
            "Yes, it's a rejection",
        ),
        absent=("1 waiting.", NO_TARGETS, "No emails waiting."),
        markup=('id="suggestion-1"', 'id="suggestion-2"'),
        markup_absent=("/board/rejections-review/2/confirm",),
        regex_absent=RR_PRIVATE,
    ),
    Case(
        "emails-page-no-job-to-pick",
        _rr(_seed_rr_no_targets),
        RR_BASE
        + (
            "1 waiting.",
            "findajob couldn't tell which job this is about.",
            "Different job…",
            "Which job is this about?",
            NO_TARGETS,
        ),
        absent=("Choose…", "Record rejection", "Yes, it's a rejection", "Operations Coordinator at Lakeside Supply"),
        markup_absent=("<select",),
        regex_absent=RR_PRIVATE,
    ),
]


ALL_CASES = LEARNED_CASES + SPENDING_CASES + SCORE_CHECK_CASES + FILTER_CASES + REJECTION_CASES
assert len({c.name for c in ALL_CASES}) == len(ALL_CASES), "case names must be unique"


@pytest.mark.parametrize("case", ALL_CASES, ids=[c.name for c in ALL_CASES])
def test_copy_in_every_state(case: Case, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert not set(case.expect) & set(case.absent), "a string is both expected and forbidden"
    html = case.build(tmp_path, monkeypatch)
    _assert_clean(html, spending=case.spending)
    text = visible_text(html)
    for sentence in case.expect:
        assert sentence in text, f"missing {sentence!r}"
    for sentence in case.absent:
        assert sentence not in text, f"unexpected {sentence!r}"
    for piece in case.markup:
        assert piece in html, f"missing markup {piece!r}"
    for piece in case.markup_absent:
        assert piece not in html, f"unexpected markup {piece!r}"
    for piece in case.pattern_absent:
        assert piece not in _strip_values(html), f"pattern {piece!r} outside Advanced"
    for pattern in case.regex_absent:
        assert not re.search(pattern, text, re.IGNORECASE), f"unexpected {pattern!r}"


# ── meta: the pin covers what it says it covers ───────────────────────────────


def test_every_state_named_in_the_plan_has_a_case() -> None:
    names = {c.name for c in ALL_CASES}
    for verdict in ("yes", "unclear", "opposite", "not-enough"):
        assert any(n.startswith(f"match-{verdict}") for n in names), verdict
    for budget in ("none", "ok", "nearly", "used-up"):
        assert f"budget-{budget}" in names
    for credit in ("ok-plenty", "ok-running-low-amber", "no-limit", "unknown"):
        assert f"credit-{credit}" in names
    for jobs in ("empty", "filled-every-group", "capped-at-twenty"):
        assert f"jobs-{jobs}" in names
    assert {"rules-page-empty", "rules-page-filled", "emails-page-empty"} <= names
    assert {"confirm-one-good-match", "confirm-several-good-matches", "pattern-error-keeps-the-card"} <= names
