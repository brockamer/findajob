"""Rules for the Learned page (#1405, Task 3): plain words and counts, no HTML.

Fictional data only. The contract test compares ``passed_reasons`` with the old
``routes/filter_proposals._path_a`` output for the same seed.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from findajob.calibration import Bands, ScoreCheck
from findajob.web import learned
from findajob.web.routes import filter_proposals as fp_routes
from tests.job_page_seed import make_base, seed_job
from tests.plain_copy import assert_plain


def _conn(base: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    return conn


def _bands(verdict: str, jobs: int) -> Bands:
    return Bands(bands=(), jobs=jobs, interviews=0, offers=0, z=None, verdict=verdict)  # type: ignore[arg-type]


def _feedback(base: Path, job_id: str, title: str, reason: str) -> None:
    conn = _conn(base)
    try:
        conn.execute(
            "INSERT INTO feedback_log (job_id, title, company, reject_reason) VALUES (?, ?, 'Lakeside Supply', ?)",
            (job_id, title, reason),
        )
        conn.commit()
    finally:
        conn.close()


def _proposal(base: Path, pattern: str, status: str, decided_at: str | None = None, sample: list[str] | None = None):
    conn = _conn(base)
    try:
        conn.execute(
            "INSERT INTO filter_proposals (pattern, pattern_norm, status, decided_at, support_sample) "
            "VALUES (?, ?, ?, ?, ?)",
            (pattern, pattern, status, decided_at, json.dumps(sample or [])),
        )
        conn.commit()
    finally:
        conn.close()


# ── match_summary ─────────────────────────────────────────────────────────────

_SENTENCES = {
    "yes": "Yes. Your stronger matches have led to more interviews.",
    "no_clear_difference": (
        "No clear difference yet. Stronger matches haven't clearly led to more interviews than weaker ones."
    ),
    "opposite": "Not so far. Your weaker matches have led to more interviews.",
    "not_enough": (
        "Not enough answers yet. This fills in as more of your applications get a reply, or go 30 days without one."
    ),
}


@pytest.mark.parametrize("verdict", list(_SENTENCES))
def test_match_summary_sentence_per_verdict(verdict, monkeypatch, tmp_path):
    base = make_base(tmp_path, monkeypatch)
    check = ScoreCheck(_bands(verdict, 12), _bands("not_enough", 0), _bands("not_enough", 0), 0)
    monkeypatch.setattr(learned, "score_check", lambda db: check)
    conn = _conn(base)
    try:
        s = learned.match_summary(conn)
    finally:
        conn.close()
    assert s.verdict == verdict
    assert s.sentence == _SENTENCES[verdict]
    assert s.jobs == 12
    assert s.basis == "Based on 12 applications with an answer."
    assert_plain(f"<p>{s.sentence}</p><p>{s.basis}</p>")
    assert "higher-scored" not in s.sentence


def test_match_summary_basis_singular_and_zero(monkeypatch, tmp_path):
    base = make_base(tmp_path, monkeypatch)
    conn = _conn(base)
    try:
        for jobs, basis in ((1, "Based on 1 application with an answer."), (0, "")):
            check = ScoreCheck(_bands("yes", jobs), _bands("not_enough", 0), _bands("not_enough", 0), 0)
            monkeypatch.setattr(learned, "score_check", lambda db, c=check: c)
            assert learned.match_summary(conn).basis == basis
    finally:
        conn.close()


def test_match_summary_on_empty_database_is_not_enough(monkeypatch, tmp_path):
    base = make_base(tmp_path, monkeypatch)
    conn = _conn(base)
    try:
        s = learned.match_summary(conn)
    finally:
        conn.close()
    assert s.verdict == "not_enough"
    assert s.jobs == 0
    assert s.basis == ""
    assert s.sentence == _SENTENCES["not_enough"]


# ── passed_reasons ────────────────────────────────────────────────────────────


def test_passed_reasons_unique_titles_order_and_exclusions(monkeypatch, tmp_path):
    base = make_base(tmp_path, monkeypatch)
    for i in range(3):
        seed_job(base, fingerprint=f"a{i}")
    seed_job(base, fingerprint="syn", synthetic=1)
    # Two rejections of the same title count once.
    _feedback(base, "id-a0", "Operations Coordinator", "Skills Mismatch")
    _feedback(base, "id-a1", "Operations Coordinator", "Skills Mismatch")
    _feedback(base, "id-a2", "Office Manager", "Skills Mismatch")
    _feedback(base, "id-a0", "Office Manager", "Wrong Seniority")
    # Housekeeping reasons and synthetic jobs never show.
    _feedback(base, "id-a1", "Office Manager", "Stale/Closed")
    _feedback(base, "id-a1", "Office Manager", "Already Applied")
    _feedback(base, "id-a1", "Office Manager", "Other")
    _feedback(base, "id-syn", "[SPEC] Riverbend Goods", "Wrong Seniority")
    conn = _conn(base)
    try:
        out = learned.passed_reasons(conn)
    finally:
        conn.close()
    assert [(r["reason"], r["count"]) for r in out] == [("Skills Mismatch", 2), ("Wrong Seniority", 1)]
    assert out[0]["sample"] == ["Office Manager", "Operations Coordinator"]
    assert all("Stale/Closed" != r["reason"] for r in out)
    assert all("[SPEC]" not in t for r in out for t in r["sample"])


def test_passed_reasons_sample_cap(monkeypatch, tmp_path):
    base = make_base(tmp_path, monkeypatch)
    seed_job(base, fingerprint="a")
    for i in range(9):
        _feedback(base, "id-a", f"Office Manager {i}", "Skills Mismatch")
    conn = _conn(base)
    try:
        assert len(learned.passed_reasons(conn)[0]["sample"]) == 6
        assert len(learned.passed_reasons(conn, sample=2)[0]["sample"]) == 2
    finally:
        conn.close()


def test_passed_reasons_equals_old_path_a(monkeypatch, tmp_path):
    base = make_base(tmp_path, monkeypatch)
    seed_job(base, fingerprint="a")
    for i, reason in enumerate(["Skills Mismatch"] * 4 + ["Wrong Seniority"] * 2 + ["Pay Too Low"]):
        _feedback(base, "id-a", f"Office Manager {i}", reason)
    _feedback(base, "id-a", "Office Manager 0", "Skills Mismatch")
    conn = _conn(base)
    try:
        assert learned.passed_reasons(conn) == fp_routes._path_a(conn)
        assert learned.passed_reasons(conn)  # not vacuous
    finally:
        conn.close()


def test_why_passed_line_top_three_and_more():
    reasons = [
        {"reason": "Skills Mismatch", "count": 3, "sample": []},
        {"reason": "Wrong Seniority", "count": 1, "sample": []},
        {"reason": "Pay Too Low", "count": 1, "sample": []},
        {"reason": "Bad Fit", "count": 1, "sample": []},
    ]
    line = learned.why_passed_line(reasons)
    assert line == "Skills Mismatch: 3 jobs · Wrong Seniority: 1 job · Pay Too Low: 1 job"
    assert "Bad Fit" not in line
    assert learned.has_more_reasons(reasons) is True
    assert learned.has_more_reasons(reasons[:3]) is False
    assert learned.why_passed_line([]) == "You haven't passed on any jobs yet."


# ── rules_in_use ──────────────────────────────────────────────────────────────


def test_rules_in_use_has_no_cap_and_skips_other_statuses(monkeypatch, tmp_path):
    base = make_base(tmp_path, monkeypatch)
    for i in range(25):
        _proposal(base, rf"\brule{i}\b", "applied", f"2026-03-{(i % 28) + 1:02d} 10:00:00")
    _proposal(base, r"\bpending\b", "pending")
    _proposal(base, r"\breverted\b", "reverted", "2026-03-05 10:00:00")
    _proposal(base, r"\bskipped\b", "skipped", "2026-03-05 10:00:00")
    conn = _conn(base)
    try:
        rules = learned.rules_in_use(conn, today=date(2026, 6, 1))
    finally:
        conn.close()
    assert len(rules) == 25
    words = [r.words for r in rules]
    assert not any("pending" in w or "reverted" in w or "skipped" in w for w in words)
    assert all(r.id > 0 for r in rules)


def test_rules_in_use_newest_first_and_added_day(monkeypatch, tmp_path):
    base = make_base(tmp_path, monkeypatch)
    _proposal(base, r"\bold\s+rule\b", "applied", "2026-03-01 10:00:00")
    _proposal(base, r"\bnew\s+rule\b", "applied", "2026-03-10 10:00:00")
    conn = _conn(base)
    try:
        rules = learned.rules_in_use(conn, today=date(2026, 6, 1))
    finally:
        conn.close()
    assert [r.words for r in rules] == ["Hides titles with “new rule”", "Hides titles with “old rule”"]
    assert [r.added for r in rules] == ["Added Mar 10", "Added Mar 1"]


def test_rules_in_use_uses_support_sample_for_edited_pattern(monkeypatch, tmp_path):
    base = make_base(tmp_path, monkeypatch)
    _proposal(base, "(a|b)", "applied", "2026-03-01 10:00:00", sample=["Office Manager"])
    conn = _conn(base)
    try:
        (rule,) = learned.rules_in_use(conn, today=date(2026, 6, 1))
    finally:
        conn.close()
    assert rule.words == "Hides titles like “Office Manager”"
    assert "(a|b)" not in rule.words


def test_rules_line_wording():
    assert (
        learned.rules_line(0)
        == "No rules hide jobs yet. findajob suggests one when it spots a pattern in the jobs you pass on."
    )
    assert learned.rules_line(1) == "1 rule hides jobs. Undo it if you change your mind."
    assert learned.rules_line(3) == "3 rules hide jobs. Undo any of them."


# ── rule_words ────────────────────────────────────────────────────────────────


def test_rule_words_from_generated_patterns():
    assert learned.rule_words(r"\bfleet\s+readiness\b", []) == "Hides titles with “fleet readiness”"
    assert learned.rule_words(r"\bc\+\+\s+lead\b", []) == "Hides titles with “c++ lead”"
    assert learned.rule_words(r"\bcoordinator\b", []) == "Hides titles with “coordinator”"
    assert learned.rule_words(r"\bfront\-end\s+lead\b", []) == "Hides titles with “front-end lead”"


@pytest.mark.parametrize(
    ("title", "words"),
    [
        ("Operations/Logistics Coordinator", "operations logistics coordinator"),
        ("Sales & Marketing Lead", "sales marketing"),
        ("Office Manager, East", "office manager east"),
        ("C++ Developer", "c++ developer"),
        ("Sales-Ops Analyst", "sales ops analyst"),
    ],
)
def test_rule_words_reads_the_current_draft(title, words):
    from findajob.web.title_drafting import draft_title_pattern

    assert learned.rule_words(draft_title_pattern(title), []) == f"Hides titles with “{words}”"


def test_rule_words_reads_the_old_and_the_new_join_alike():
    old = r"\boperations\s+logistics\s+coordinator\b"
    new = r"\boperations[\s/&,-]+logistics[\s/&,-]+coordinator\b"
    mixed = r"\boperations\s+logistics[\s/&,-]+coordinator\b"
    for pattern in (old, new, mixed):
        assert learned.rule_words(pattern, []) == "Hides titles with “operations logistics coordinator”"
    # A class that is not the drafted one is an edited rule.
    assert learned.rule_words(r"\boperations[\s/]+coordinator\b", []) == "A rule you edited"
    assert learned.rule_words(r"\boperations[\s/&,-]+\b", []) == "A rule you edited"


def test_rule_words_edited_pattern_uses_example_or_fallback():
    assert learned.rule_words("(a|b)", ["Office Manager"]) == "Hides titles like “Office Manager”"
    assert learned.rule_words("(a|b)", []) == "A rule you edited"
    assert learned.rule_words("", []) == "A rule you edited"
    # A shape that is almost generated but not quite is "edited".
    assert learned.rule_words(r"\bfleet\s+readiness", ["Office Manager"]).startswith("Hides titles like")
    assert learned.rule_words(r"\bfleet\s+(a|b)\b", []) == "A rule you edited"


def test_rule_words_example_cut_at_sixty():
    long = "Operations Coordinator " * 5
    out = learned.rule_words("(a|b)", [long])
    assert out == f"Hides titles like “{long[:60]}…”"
    short = learned.rule_words("(a|b)", ["x" * 60])
    assert short == f"Hides titles like “{'x' * 60}”"


@pytest.mark.parametrize(
    "pattern, sample, expected",
    [
        (r"\bfoo\\bar\b", ["Office Manager"], "Hides titles like “Office Manager”"),
        (r"\bfoo\\bar\b", [], "A rule you edited"),
        (r"\b\\s\+\b", ["Office Manager"], "Hides titles like “Office Manager”"),
        (r"\b\\s\+\b", [], "A rule you edited"),
    ],
)
def test_rule_words_escaped_backslash_falls_back_with_no_backslash(pattern, sample, expected):
    out = learned.rule_words(pattern, sample)
    assert out == expected
    assert "\\" not in out


@pytest.mark.parametrize(
    "pattern, sample",
    [
        (r"\bfleet\s+readiness\b", []),
        (r"\bc\+\+\s+lead\b", []),
        ("(a|b)", ["Office Manager"]),
        ("(a|b)", []),
        (r"^\bfoo(?:bar)\b$", []),
    ],
)
def test_rule_words_never_shows_the_pattern(pattern, sample):
    out = learned.rule_words(pattern, sample)
    assert "\\b" not in out and "\\s" not in out
    assert_plain(f"<p>{out}</p>")


# ── companies ─────────────────────────────────────────────────────────────────


def _discovered(base: Path, generated_at: str, names: list[str]) -> None:
    folder = base / "candidate_context"
    folder.mkdir(exist_ok=True)
    (folder / "discovered_companies.json").write_text(
        json.dumps({"generated_at": generated_at, "companies": [{"name": n} for n in names]}), encoding="utf-8"
    )


def test_companies_never_run(tmp_path):
    c = learned.companies(tmp_path, today=date(2026, 3, 20))
    assert c.line == "findajob looks for companies once a week. The first list appears after that."
    assert c.names_line == ""
    assert c.stale is False


def test_companies_fresh_with_names(tmp_path):
    _discovered(tmp_path, "2026-03-18T06:00:00Z", ["Lakeside Supply", "Riverbend Goods", "Acme Two", "Acme Three"])
    c = learned.companies(tmp_path, today=date(2026, 3, 20))
    assert c.line == "4 companies, updated 2 days ago."
    assert c.names_line == "Including Lakeside Supply, Riverbend Goods and Acme Two."
    assert c.stale is False
    assert "may have been skipped" not in c.line


def test_companies_one_and_today(tmp_path):
    _discovered(tmp_path, "2026-03-20T06:00:00Z", ["Lakeside Supply"])
    c = learned.companies(tmp_path, today=date(2026, 3, 20))
    assert c.line == "1 company, updated today."
    assert c.names_line == "Including Lakeside Supply."


def test_companies_stale_appends_note(tmp_path):
    _discovered(tmp_path, "2026-03-08T06:00:00Z", ["Lakeside Supply", "Riverbend Goods"])
    c = learned.companies(tmp_path, today=date(2026, 3, 20))
    assert c.stale is True
    assert c.line == "2 companies, updated 12 days ago. The weekly search for companies may have been skipped."
    assert c.names_line == "Including Lakeside Supply and Riverbend Goods."


@pytest.mark.parametrize("tz", ["America/Los_Angeles", "Asia/Tokyo", "UTC"])
def test_companies_date_stamp_is_a_calendar_day_in_any_zone(tmp_path, tz):
    # The runner writes a bare UTC calendar date; it must read as that day, not shift with the zone.
    _discovered(tmp_path, "2026-03-20", ["Lakeside Supply"])
    assert learned.companies(tmp_path, today=date(2026, 3, 20), tz=tz).line == "1 company, updated today."
    _discovered(tmp_path, "2026-03-19", ["Lakeside Supply"])
    assert learned.companies(tmp_path, today=date(2026, 3, 20), tz=tz).line == "1 company, updated yesterday."
    _discovered(tmp_path, "2026-03-18", ["Lakeside Supply"])
    assert learned.companies(tmp_path, today=date(2026, 3, 20), tz=tz).line == "1 company, updated 2 days ago."


def test_companies_late_evening_run_behind_utc_reads_as_that_zones_day(tmp_path):
    # #1439: 8:30 PM on Mar 19 in Los Angeles is Mar 20 in UTC; the card says "yesterday" on Mar 20 there.
    _discovered(tmp_path, "2026-03-20T03:30:00+00:00", ["Lakeside Supply"])
    la = "America/Los_Angeles"
    assert learned.companies(tmp_path, today=date(2026, 3, 19), tz=la).line == "1 company, updated today."
    assert learned.companies(tmp_path, today=date(2026, 3, 20), tz=la).line == "1 company, updated yesterday."
    assert learned.companies(tmp_path, today=date(2026, 3, 20), tz="UTC").line == "1 company, updated today."


@pytest.mark.parametrize("tz", ["America/Los_Angeles", "Asia/Tokyo"])
def test_companies_stale_flag_and_wording_use_one_day_count(tmp_path, tz):
    _discovered(tmp_path, "2026-03-08", ["Lakeside Supply"])
    c = learned.companies(tmp_path, today=date(2026, 3, 20), tz=tz)
    assert c.stale is True
    assert c.line.startswith("1 company, updated 12 days ago.")
    _discovered(tmp_path, "2026-03-10", ["Lakeside Supply"])
    c = learned.companies(tmp_path, today=date(2026, 3, 20), tz=tz)
    assert c.stale is False
    assert c.line == "1 company, updated 10 days ago."


def test_companies_names_drop_a_trailing_period(tmp_path):
    _discovered(tmp_path, "2026-03-20", ["Acme Inc."])
    assert learned.companies(tmp_path, today=date(2026, 3, 20)).names_line == "Including Acme Inc."
    _discovered(tmp_path, "2026-03-20", ["Acme Inc.", "Beta Co.", "Gamma Ltd."])
    assert (
        learned.companies(tmp_path, today=date(2026, 3, 20)).names_line == "Including Acme Inc, Beta Co and Gamma Ltd."
    )


def test_companies_zero(tmp_path):
    _discovered(tmp_path, "2026-03-19T06:00:00Z", [])
    c = learned.companies(tmp_path, today=date(2026, 3, 20))
    assert c.line == "No companies in the last search, updated yesterday."
    assert c.names_line == ""


# ── emails_confirmed ──────────────────────────────────────────────────────────


def _suggestion(base: Path, n: int, action: str, at: str | None) -> None:
    conn = _conn(base)
    try:
        conn.execute(
            "INSERT INTO rejection_suggestions (gmail_message_id, received_at, sender, subject, body_excerpt, "
            "match_status, confidence, suggested_reason, user_action, user_action_at) "
            "VALUES (?, '2026-03-01 00:00:00', 'hr@example.org', 'Update', 'x', 'matched', 'high', 'x', ?, ?)",
            (f"m{n}", action, at),
        )
        conn.commit()
    finally:
        conn.close()


def test_emails_confirmed_counts_this_month_only(monkeypatch, tmp_path):
    base = make_base(tmp_path, monkeypatch)
    monkeypatch.setenv("TZ", "UTC")
    _suggestion(base, 1, "confirmed", "2026-03-02 10:00:00")
    _suggestion(base, 2, "reassigned", "2026-03-09 10:00:00")
    _suggestion(base, 3, "confirmed", "2026-02-27 10:00:00")  # last month
    _suggestion(base, 4, "dismissed", "2026-03-05 10:00:00")
    _suggestion(base, 7, "elsewhere", "2026-03-06 10:00:00")  # #1558: a rejection for no tracked job
    _suggestion(base, 5, "pending", None)
    _suggestion(base, 6, "pending", None)
    conn = _conn(base)
    try:
        e = learned.emails_confirmed(conn, now=datetime(2026, 3, 15, 12, tzinfo=UTC))
    finally:
        conn.close()
    assert e.confirmed == 2
    assert e.pending == 2
    assert e.line == "2 rejections recorded from your inbox this month."
    assert e.pending_line == "2 more are waiting for your answer."


def test_emails_confirmed_local_month_boundary(monkeypatch, tmp_path):
    base = make_base(tmp_path, monkeypatch)
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    # Dec 1 03:00 UTC is still Nov 30 evening in Los Angeles: not this month.
    _suggestion(base, 1, "confirmed", "2026-12-01 03:00:00")
    # Dec 1 09:00 UTC is Dec 1 01:00 locally: this month.
    _suggestion(base, 2, "confirmed", "2026-12-01 09:00:00")
    conn = _conn(base)
    try:
        e = learned.emails_confirmed(conn, now=datetime(2026, 12, 15, 20, tzinfo=UTC))
    finally:
        conn.close()
    assert e.confirmed == 1
    assert e.line == "1 rejection recorded from your inbox this month."


def test_emails_confirmed_none_and_one_pending(monkeypatch, tmp_path):
    base = make_base(tmp_path, monkeypatch)
    monkeypatch.setenv("TZ", "UTC")
    _suggestion(base, 1, "pending", None)
    conn = _conn(base)
    try:
        e = learned.emails_confirmed(conn, now=datetime(2026, 3, 15, 12, tzinfo=UTC))
    finally:
        conn.close()
    assert e.confirmed == 0
    assert e.line == "No rejections recorded from your inbox this month."
    assert e.pending_line == "1 more is waiting for your answer."


def test_emails_confirmed_no_pending_has_no_second_line(monkeypatch, tmp_path):
    base = make_base(tmp_path, monkeypatch)
    monkeypatch.setenv("TZ", "UTC")
    conn = _conn(base)
    try:
        e = learned.emails_confirmed(conn, now=datetime(2026, 3, 15, 12, tzinfo=UTC))
    finally:
        conn.close()
    assert e.pending == 0
    assert e.pending_line == ""


# ── NOTICES ───────────────────────────────────────────────────────────────────


def test_notices():
    assert set(learned.NOTICES) == {"rule_undone", "my_rule_undone", "rule_gone", "rule_changed", "rule_not_saved"}
    assert learned.notice("rule_changed") == (
        "That rule, or the jobs it hid, changed after you opened this page, so findajob left the rule as it was. "
        "This page is up to date now."
    )
    assert learned.notice("rule_not_saved") == "findajob couldn't save that change. Please try again."
    assert learned.notice("my_rule_undone") == "Rule undone. New jobs like this will show again."
    assert learned.notice("rule_undone") == "Rule undone. Those jobs are back."
    assert learned.notice("rule_gone") == "That rule was already undone."
    assert learned.notice("<script>") == ""
    assert learned.notice(None) == ""
    assert learned.notice("") == ""


def test_match_summary_uses_a_given_check_and_does_not_recompute(monkeypatch, tmp_path):
    base = make_base(tmp_path, monkeypatch)
    given = ScoreCheck(_bands("opposite", 9), _bands("not_enough", 0), _bands("not_enough", 0), 0)

    def _boom(db):
        raise AssertionError("score_check must not run when a check is given")

    monkeypatch.setattr(learned, "score_check", _boom)
    conn = _conn(base)
    try:
        s = learned.match_summary(conn, check=given)
    finally:
        conn.close()
    assert s.verdict == "opposite"
    assert s.jobs == 9


def test_companies_stale_note_is_left_out_while_paused(tmp_path):
    """#1467: a skipped weekly search is expected while the search is paused."""
    _discovered(tmp_path, "2026-03-08T06:00:00Z", ["Lakeside Supply", "Riverbend Goods"])
    c = learned.companies(tmp_path, today=date(2026, 3, 20), paused=True)
    assert c.line == "2 companies, updated 12 days ago."
    assert "may have been skipped" not in c.line
    assert c.names_line == "Including Lakeside Supply and Riverbend Goods."


def test_companies_never_run_while_paused_says_it_will_not_update(tmp_path):
    c = learned.companies(tmp_path, today=date(2026, 3, 20), paused=True)
    assert c.line == "Your search is paused, so this won't update until you resume it."
    assert c.names_line == "" and c.stale is False


def test_a_rule_is_not_described_by_a_title_its_exceptions_let_through() -> None:
    pattern, passes, hidden = r"(?=x)y", "Community Lead", "Night Lead"
    assert (
        learned.rule_words(pattern, [passes, hidden], [r"\bcommunity\b"]) == f"Hides titles like \u201c{hidden}\u201d"
    )
    assert learned.rule_words(pattern, [passes], [r"\bcommunity\b"]) == learned.EDITED_RULE
