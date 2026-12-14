"""Tests for the Spending view model (#1405, D7). No network: credit is passed in."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from findajob.openrouter_credits import CreditInfo, CreditLookup
from findajob.spend_ceiling import _WARNING_THRESHOLD
from findajob.web import spending
from findajob.web.routes.settings_models import format_cost
from tests.job_page_seed import _connect, make_base, seed_job

TZ = "UTC"
NOW = datetime(2026, 3, 18, 12, 0, tzinfo=ZoneInfo(TZ))  # a Wednesday; the week began Sunday Mar 15
_FMT = "%Y-%m-%d %H:%M:%S"
UNKNOWN = CreditLookup(status="unknown", info=None)


def _roles(tmp_path: Path) -> Path:
    """A config dir with a few role files carrying frontmatter groups."""
    roles = tmp_path / "config" / "roles"
    roles.mkdir(parents=True, exist_ok=True)
    (roles / "job_scorer.md").write_text(
        "---\nmodel: x\ngroup: scoring\ncost_operations: [score, rescore]\n---\nbody\n", encoding="utf-8"
    )
    (roles / "resume_tailor.md").write_text("---\nmodel: x\ngroup: application\n---\nbody\n", encoding="utf-8")
    (roles / "company_researcher.md").write_text("---\nmodel: x\ngroup: research\n---\nbody\n", encoding="utf-8")
    (roles / "interview_prep.md").write_text("---\nmodel: x\ngroup: interview\n---\nbody\n", encoding="utf-8")
    return tmp_path / "config"


@pytest.fixture
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


def _cost(base: Path, job_id: str | None, operation: str, usd: float | None, at: str = "2026-03-14 10:00:00") -> None:
    conn = _connect(base)
    try:
        conn.execute(
            "INSERT INTO cost_log (job_id, operation, model, cost_usd, logged_at) VALUES (?, ?, 'm', ?, ?)",
            (job_id, operation, usd, at),
        )
        conn.commit()
    finally:
        conn.close()


def _build(base: Path, config_dir: Path, *, ceiling: float | None = None, credit: CreditLookup = UNKNOWN):
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    try:
        return spending.build(
            conn,
            now=NOW,
            tz=TZ,
            ceiling=ceiling,
            credit=credit,
            groups=spending.operation_groups(config_dir),
        )
    finally:
        conn.close()


# ── budget_state ──────────────────────────────────────────────────────────────


def test_budget_state_none_without_a_ceiling():
    assert spending.budget_state(5.0, None) == "none"
    assert spending.budget_state(5.0, 0.0) == "none"


def test_budget_state_thresholds_follow_the_alert():
    ceiling = 10.0
    assert spending.budget_state(ceiling * (_WARNING_THRESHOLD - 0.01), ceiling) == "ok"
    assert spending.budget_state(ceiling * _WARNING_THRESHOLD, ceiling) == "nearly"
    assert spending.budget_state(ceiling * 0.99, ceiling) == "nearly"
    assert spending.budget_state(ceiling, ceiling) == "used_up"
    assert spending.budget_state(ceiling * 2, ceiling) == "used_up"
    assert spending.budget_state(0.0, ceiling) == "ok"


# ── operation_groups ──────────────────────────────────────────────────────────


def test_operation_groups_from_role_files(tmp_path: Path):
    groups = spending.operation_groups(_roles(tmp_path))
    assert groups["score"] == "scoring"
    assert groups["rescore"] == "scoring"
    assert groups["resume_tailor"] == "application"
    assert groups["company_researcher"] == "research"
    assert groups["podcast_tts"] == "interview"
    assert spending.group_of(groups, "podcast_tts_two_hosts") == "interview"
    assert spending.group_of(groups, "mystery_operation") == "other"
    assert "mystery_operation" not in groups


def test_operation_groups_missing_roles_dir_still_knows_the_fixed_names(tmp_path: Path):
    groups = spending.operation_groups(tmp_path / "nope")
    assert spending.group_of(groups, "podcast_tts") == "interview"
    assert spending.group_of(groups, "score") == "scoring"
    assert spending.group_of(groups, "rescore") == "scoring"
    assert spending.group_of(groups, "resume_tailor") == "other"


# ── build: tiles ──────────────────────────────────────────────────────────────


def test_tiles_figures_and_sub_lines(base: Path, tmp_path: Path):
    cfg = _roles(tmp_path)
    jid = seed_job(base, fingerprint="a")
    _cost(base, jid, "resume_tailor", 0.50, "2026-03-16 10:00:00")  # this week, this month
    _cost(base, jid, "score", 0.10, "2026-03-17 10:00:00")
    _cost(base, jid, "resume_tailor", 0.40, "2026-03-02 10:00:00")  # this month, before this week
    result = _build(base, cfg, ceiling=10.0)

    assert [t.label for t in result.tiles] == ["This week", "This month so far", "Likely this month", "Credit left"]
    week, month, likely, credit = result.tiles
    assert week.figure == format_cost(0.60)
    assert week.sub == "Since Sunday."
    assert month.figure == format_cost(1.00)
    assert month.sub == f"Of your {format_cost(10.0)} monthly budget."
    assert likely.figure.startswith("about ")
    assert likely.sub == "If the last seven days' pace keeps up."
    assert credit.figure == "" and credit.sub == "Not available for your account right now."
    assert result.budget_state == "ok"
    assert result.notice == ""


def test_likely_is_never_below_month_so_far(base: Path, tmp_path: Path):
    jid = seed_job(base, fingerprint="a")
    _cost(base, jid, "resume_tailor", 2.0, "2026-03-02 10:00:00")  # none in the last 7 days
    result = _build(base, _roles(tmp_path))
    assert result.tiles[2].figure == f"about {format_cost(2.0)}"


def test_no_budget_sub_line_and_button(base: Path, tmp_path: Path):
    result = _build(base, _roles(tmp_path), ceiling=None)
    assert result.tiles[1].sub == "No monthly budget."
    assert result.budget_state == "none"
    assert result.notice == ""
    assert result.budget_button == "Set a budget"
    assert [(t.button_label, t.button_url) for t in result.tiles] == [
        ("", ""),
        ("Set a budget", "/settings/spend-ceiling/"),
        ("", ""),
        ("", ""),
    ]


@pytest.mark.parametrize(
    ("spent", "state", "notice"),
    [
        (
            9.0,
            "nearly",
            "Your monthly budget is nearly used.",
        ),
        (
            10.0,
            "used_up",
            "Your monthly budget is used up. findajob has paused its AI work until next month, "
            "or until you raise the budget.",
        ),
    ],
)
def test_budget_notice_cards(base: Path, tmp_path: Path, spent: float, state: str, notice: str):
    jid = seed_job(base, fingerprint="a")
    _cost(base, jid, "resume_tailor", spent, "2026-03-05 10:00:00")
    result = _build(base, _roles(tmp_path), ceiling=10.0)
    assert result.budget_state == state
    assert result.notice == notice
    assert result.budget_button == "Change budget"
    assert all(t.button_label == "" and t.button_url == "" for t in result.tiles)  # the notice holds the button


def test_ok_budget_has_no_notice_and_no_button(base: Path, tmp_path: Path):
    result = _build(base, _roles(tmp_path), ceiling=10.0)
    assert result.notice == ""
    assert result.budget_button == ""
    assert all(t.button_label == "" for t in result.tiles)
    assert "nearly" not in result.notice and "used up" not in result.notice


# ── build: credit tile ────────────────────────────────────────────────────────


def test_credit_ok_shows_the_figure(base: Path, tmp_path: Path):
    credit = CreditLookup("ok", CreditInfo(remaining_usd=12.5, state="normal"))
    tile = _build(base, _roles(tmp_path), credit=credit).tiles[3]
    assert tile.figure == format_cost(12.5)
    assert tile.pill == ""
    assert tile.sub == ""


@pytest.mark.parametrize("state", ["amber", "red"])
def test_credit_low_shows_the_pill(base: Path, tmp_path: Path, state):
    credit = CreditLookup("ok", CreditInfo(remaining_usd=0.9, state=state))
    tile = _build(base, _roles(tmp_path), credit=credit).tiles[3]
    assert tile.figure == format_cost(0.9)
    assert tile.pill == "Running low."


def test_credit_no_limit_and_unknown_use_their_own_words(base: Path, tmp_path: Path):
    no_limit = _build(base, _roles(tmp_path), credit=CreditLookup("no_limit", None)).tiles[3]
    unknown = _build(base, _roles(tmp_path), credit=UNKNOWN).tiles[3]
    assert no_limit.sub == "No limit set on your AI key."
    assert unknown.sub == "Not available for your account right now."
    assert no_limit.figure == "" and unknown.figure == ""
    assert no_limit.pill == "" and unknown.pill == ""


def test_credit_figure_never_negative(base: Path, tmp_path: Path):
    credit = CreditLookup("ok", CreditInfo(remaining_usd=-0.2, state="red"))
    assert _build(base, _roles(tmp_path), credit=credit).tiles[3].figure == format_cost(0.0)


# ── build: cost per job ───────────────────────────────────────────────────────


def test_jobs_rows_title_url_and_group_lines(base: Path, tmp_path: Path):
    cfg = _roles(tmp_path)
    jid = seed_job(base, fingerprint="fp-a", title="Operations Coordinator", company="Lakeside Supply")
    _cost(base, jid, "score", 0.05)
    _cost(base, jid, "company_researcher", 0.30)
    _cost(base, jid, "resume_tailor", 0.10)
    _cost(base, jid, "resume_tailor", 0.15)
    _cost(base, jid, "interview_prep", 0.20)
    _cost(base, jid, "mystery_operation", 0.01)
    result = _build(base, cfg)

    assert len(result.jobs) == 1
    row = result.jobs[0]
    assert row.name == "Operations Coordinator at Lakeside Supply"
    assert row.url == "/jobs/fp-a/"
    assert row.cost == format_cost(0.81)
    # Fixed order of string 63, one line per group that has spend, costs summed per group.
    assert [(g.label, g.cost) for g in row.groups] == [
        ("Checking the match", format_cost(0.05)),
        ("Researching the company", format_cost(0.30)),
        ("Writing the application", format_cost(0.25)),
        ("Interview prep", format_cost(0.20)),
        ("Other", format_cost(0.01)),
    ]
    assert "score" not in {g.label for g in row.groups}


def test_jobs_skip_a_cost_row_whose_job_is_gone(base: Path, tmp_path: Path):
    cfg = _roles(tmp_path)
    jid = seed_job(base, fingerprint="fp-a")
    _cost(base, jid, "resume_tailor", 0.10)
    _cost(base, "no-such-job", "resume_tailor", 0.90, "2026-03-14 11:00:00")
    result = _build(base, cfg)
    assert [j.url for j in result.jobs] == ["/jobs/fp-a/"]
    assert all("no-such-job" not in j.url for j in result.jobs)


def test_jobs_speculative_title_drops_its_prefix(base: Path, tmp_path: Path):
    jid = seed_job(base, fingerprint="fp-s", title="[SPEC] Office Manager", company="Riverbend Goods", synthetic=1)
    _cost(base, jid, "company_researcher", 0.10)
    row = _build(base, _roles(tmp_path)).jobs[0]
    assert row.name == "Office Manager at Riverbend Goods"
    assert "[SPEC]" not in row.name


def test_jobs_newest_spend_first_and_scoring_only_jobs_absent(base: Path, tmp_path: Path):
    cfg = _roles(tmp_path)
    older = seed_job(base, fingerprint="old", title="Office Manager")
    newer = seed_job(base, fingerprint="new")
    only_scoring = seed_job(base, fingerprint="sc")
    _cost(base, older, "resume_tailor", 0.10, "2026-03-10 10:00:00")
    _cost(base, newer, "resume_tailor", 0.10, "2026-03-14 10:00:00")
    _cost(base, only_scoring, "score", 0.10, "2026-03-14 11:00:00")
    assert [j.url for j in _build(base, cfg).jobs] == ["/jobs/new/", "/jobs/old/"]


def test_jobs_empty_and_typical_none(base: Path, tmp_path: Path):
    result = _build(base, _roles(tmp_path))
    assert result.jobs == ()
    assert result.typical == ""


def test_typical_sentence_uses_the_median(base: Path, tmp_path: Path):
    cfg = _roles(tmp_path)
    for i, usd in enumerate((0.10, 0.20, 0.90)):
        jid = seed_job(base, fingerprint=f"t{i}")
        _cost(base, jid, "resume_tailor", usd)
    result = _build(base, cfg)
    assert result.typical == f"Researching a job and writing its application usually costs about {format_cost(0.20)}."


def test_typical_ignores_jobs_older_than_ninety_days(base: Path, tmp_path: Path):
    jid = seed_job(base, fingerprint="ancient")
    _cost(base, jid, "resume_tailor", 0.50, "2025-10-01 10:00:00")
    assert _build(base, _roles(tmp_path)).typical == ""


def test_per_job_list_is_capped_at_twenty(base: Path, tmp_path: Path):
    cfg = _roles(tmp_path)
    for i in range(25):
        jid = seed_job(base, fingerprint=f"j{i:02d}")
        _cost(base, jid, "resume_tailor", 0.10, f"2026-03-14 10:{i:02d}:00")
    result = _build(base, cfg)
    assert len(result.jobs) == 20
    assert result.jobs_cap_note == "The 20 most recent jobs."


def test_per_job_cap_note_hidden_when_under_the_cap(base: Path, tmp_path: Path):
    jid = seed_job(base, fingerprint="a")
    _cost(base, jid, "resume_tailor", 0.10)
    assert _build(base, _roles(tmp_path)).jobs_cap_note == ""


def test_statement_count_does_not_grow_with_jobs(base: Path, tmp_path: Path):
    cfg = _roles(tmp_path)

    def run() -> int:
        conn = sqlite3.connect(base / "pipeline.db")
        conn.row_factory = sqlite3.Row
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        try:
            spending.build(conn, now=NOW, tz=TZ, ceiling=10.0, credit=UNKNOWN, groups=spending.operation_groups(cfg))
        finally:
            conn.close()
        return len(statements)

    for i in range(3):
        _cost(base, seed_job(base, fingerprint=f"a{i}"), "resume_tailor", 0.1)
    few = run()
    for i in range(15):
        _cost(base, seed_job(base, fingerprint=f"b{i}"), "resume_tailor", 0.1)
    assert run() == few


# ── words ─────────────────────────────────────────────────────────────────────


def test_fixed_words():
    assert spending.TITLE == "Spending - findajob"
    assert spending.HEADING == "Spending"
    assert spending.SUBLINE == "What findajob's AI work has cost. Each figure is what your AI provider charged."
    assert spending.JOBS_HEADING == "Cost per job"
    assert spending.JOBS_DISCLOSURE == "What it paid for"
    assert (
        spending.JOBS_NOTE == "Checking each new job costs a little too. That is in the totals above, not in this list."
    )
    assert spending.JOBS_EMPTY == "Nothing yet. Costs show here once findajob researches a job for you."


def test_no_raw_float_reaches_the_page_words(base: Path, tmp_path: Path):
    jid = seed_job(base, fingerprint="a")
    _cost(base, jid, "resume_tailor", 0.123456789)
    result = _build(
        base,
        _roles(tmp_path),
        ceiling=10.0,
        credit=CreditLookup("ok", CreditInfo(remaining_usd=3.141592653, state="amber")),
    )
    words = [t.figure + " " + t.sub + " " + t.pill for t in result.tiles]
    words += [j.cost + " " + " ".join(g.cost for g in j.groups) for j in result.jobs] + [result.typical]
    text = " ".join(words)
    assert "0.12345" not in text and "3.1415" not in text and "0.1234" not in text


def test_utc_is_the_clock_for_now():
    # NOW must be tz-aware: the helpers read its zone, so a naive value would be a test bug.
    assert NOW.tzinfo is not None and NOW.astimezone(UTC).hour == 12


def test_job_without_a_company_is_just_the_title(base: Path, tmp_path: Path):
    for fp, company in (("fp-blank", " "), ("fp-empty", "")):
        jid = seed_job(base, fingerprint=fp, title="Operations Coordinator", company=company)
        _cost(base, jid, "resume_tailor", 0.05)
    names = {row.name for row in _build(base, _roles(tmp_path)).jobs}
    assert names == {"Operations Coordinator"}


def test_operation_groups_put_the_rule_check_on_its_own_line(tmp_path: Path):
    groups = spending.operation_groups(_roles(tmp_path))
    assert groups["title_rule_audit"] == "rules" and spending.GROUP_WORDS["rules"] == "Checking your rules"
    assert spending.LINE_ORDER == ("scoring", "rules", "research", "application", "interview", "other")


def test_a_researched_job_shows_checking_your_rules_after_checking_the_match(base: Path, tmp_path: Path):
    jid = seed_job(base, fingerprint="a")
    _cost(base, jid, "resume_tailor", 0.40)
    _cost(base, jid, "score", 0.01)
    _cost(base, jid, "title_rule_audit", 0.0005)
    labels = [g.label for g in _build(base, _roles(tmp_path)).jobs[0].groups]
    assert labels[:2] == ["Checking the match", "Checking your rules"]


def test_a_job_with_only_rule_check_spend_is_not_listed(base: Path, tmp_path: Path):
    jid = seed_job(base, fingerprint="a")
    _cost(base, jid, "title_rule_audit", 0.0005)
    assert _build(base, _roles(tmp_path)).jobs == ()
