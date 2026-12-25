"""The All jobs chips (#1403, D1): one stored condition per chip, the partition and the counts."""

from __future__ import annotations

import dataclasses
import itertools
import sqlite3
from datetime import date
from pathlib import Path

import pytest

from findajob import actions, classification
from findajob.web import all_jobs, decide, job_actions, job_story, new_matches, queue_words
from findajob.web.company_history import fetch_company_history
from findajob.web.filters.url import ParsedFilters
from findajob.web.routes import board
from tests.fetch_stand_ins import FETCH_STAND_INS
from tests.job_page_seed import add_posting_check, add_stage, make_base, make_folder, seed_job
from tests.plain_copy import plain_copy_problems

STATUS_VIEWS = [v.id for v in all_jobs.VIEWS[1:]]

# D1 "All only": the rows no status chip holds.
ALL_ONLY = {"st_discovered", "st_enriched", "sib9", "run8", "aside_disc", "aside_enr"}


@pytest.fixture
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


def _conn(base: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    return conn


def _fps(conn: sqlite3.Connection, view_id: str) -> set[str]:
    """The fingerprints one chip's stored condition selects, run alone."""
    view = {v.id: v for v in all_jobs.VIEWS}[view_id]
    where, params = view.where(new_matches.kept_briefing_fingerprints(conn))
    return {r[0] for r in conn.execute(f"SELECT fingerprint FROM jobs WHERE {where}", params)}


def _seed(base: Path) -> None:
    """One row per case. Each gets its own company and title, so no row is another's sibling by accident."""
    n = itertools.count(1)

    def job(fp: str, **cols: object) -> str:
        i = next(n)
        return seed_job(base, fingerprint=fp, company=f"Harbor Freight Co-op {i}", title=f"Coordinator {i}", **cols)

    for stage in job_story.STAGES:
        job(f"st_{stage}", stage=stage, relevance_score=None if stage in ("discovered", "enriched") else 8)
    for score in (9, 7, 6, 3):
        job(f"sc{score}", relevance_score=score)
    job("scnull", relevance_score=None)
    kept = make_folder(base, "kept-briefing", {"briefing.md": "# Briefing\n"})
    empty = make_folder(base, "empty-folder", {})
    job("kept8", relevance_score=8, prep_folder_path=str(kept))
    job("empty8", relevance_score=8, prep_folder_path=str(empty))
    job("kept5", relevance_score=5, prep_folder_path=str(kept))
    seed_job(base, fingerprint="sib9", company="Lakeside Supply", title="Operations Coordinator", relevance_score=9)
    seed_job(base, fingerprint="sib_app", company="Lakeside Supply", title="Operations Coordinator", stage="applied")
    run8 = job("run8", relevance_score=8)
    aside_disc = job("aside_disc", stage="rejected")
    add_stage(base, aside_disc, "rejected", old="discovered")
    aside_enr = job("aside_enr", stage="rejected")
    add_stage(base, aside_enr, "rejected", old="enriched")
    user_pass = job("user_pass", stage="rejected")
    add_stage(base, user_pass, "rejected", old="scored")
    job("no_history", stage="rejected")
    job("dupe_scored", relevance_score=9, dupe_of="id-sc9")
    dupe = job("dupe", stage="rejected", dupe_of="id-user_pass")
    add_stage(base, dupe, "rejected", old="scored")
    conn = _conn(base)
    try:
        conn.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES (?, 'prep', 'running')", (run8,))
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def seeded(base: Path):
    _seed(base)
    conn = _conn(base)
    try:
        yield conn
    finally:
        conn.close()


def test_view_ids_and_order_are_the_frozen_contract() -> None:
    assert [v.id for v in all_jobs.VIEWS] == [
        "all",
        "new",
        "ready",
        "researching",
        "applied",
        "interviewing",
        "offer",
        "later",
        "backup",
        "check",
        "you-passed",
        "they-passed",
        "withdrew",
        "fair",
        "weak",
        "archived",
    ]
    assert [v.label for v in all_jobs.VIEWS] == [
        "All",
        "New",
        "Ready for you",
        "Researching",
        "Applied",
        "Interviewing",
        "Offer",
        "Later",
        "Backup",
        "Check this one",
        "You passed",
        "They passed",
        "Withdrew",
        "Fair matches",
        "Weak matches",
        "Archived",
    ]


def test_each_row_matches_at_most_one_status_view(seeded: sqlite3.Connection) -> None:
    sets = {v: _fps(seeded, v) for v in STATUS_VIEWS}
    assert any(sets.values())
    for left, right in itertools.combinations(STATUS_VIEWS, 2):
        assert not sets[left] & sets[right], (left, right)


def test_the_rows_in_no_status_view_are_the_all_only_list(seeded: sqlite3.Connection) -> None:
    in_a_view = set().union(*(_fps(seeded, v) for v in STATUS_VIEWS))
    everything = _fps(seeded, "all")
    assert everything - in_a_view == ALL_ONLY
    assert not ALL_ONLY & in_a_view
    assert "user_pass" in in_a_view  # a pass the user made has a chip


def test_new_is_decides_match_group_and_check_is_its_check_group(seeded: sqlite3.Connection) -> None:
    q = new_matches.load_queue(seeded)
    assert any(i.group == "match" for i in q) and any(i.group == "check" for i in q)
    assert "dupe_scored" not in {i.fingerprint for i in q}  # a duplicate is not a new match
    assert _fps(seeded, "new") == {i.fingerprint for i in q if i.group == "match"}
    assert _fps(seeded, "check") == {i.fingerprint for i in q if i.group == "check"}


def test_placement(seeded: sqlite3.Connection) -> None:
    ready, new = _fps(seeded, "ready"), _fps(seeded, "new")
    assert "kept8" in ready and "kept8" not in new
    assert "kept5" in ready and "kept5" not in _fps(seeded, "fair")
    assert "empty8" in new and "empty8" not in ready
    assert {"st_briefing_ready", "st_materials_drafted"} <= ready
    assert "st_scored" not in ready

    fair, weak = _fps(seeded, "fair"), _fps(seeded, "weak")
    assert "sc6" in fair and "sc6" not in weak
    assert {"sc3", "scnull"} <= weak
    assert not {"sc3", "scnull"} & fair
    assert "st_manual_review" not in weak and "st_manual_review" in _fps(seeded, "check")

    applied = _fps(seeded, "applied")
    assert {"st_applied", "st_response_received"} <= applied
    assert "st_interview" not in applied and "st_offer" not in applied
    assert "st_interview" in _fps(seeded, "interviewing")
    assert "st_offer" in _fps(seeded, "offer")

    passed = _fps(seeded, "you-passed")
    assert {"user_pass", "no_history", "st_rejected"} <= passed
    assert not {"aside_disc", "aside_enr", "dupe"} & passed
    assert not {"dupe", "dupe_scored"} & _fps(seeded, "all")
    assert "user_pass" in _fps(seeded, "all")

    researching = _fps(seeded, "researching")
    assert "st_prep_in_progress" in researching and "st_briefing_ready" not in researching
    later = _fps(seeded, "later")
    assert "st_waitlisted" in later and "st_withdrawn_fallback" not in later
    backup = _fps(seeded, "backup")
    assert "st_withdrawn_fallback" in backup and "st_waitlisted" not in backup
    they = _fps(seeded, "they-passed")
    assert "st_not_selected" in they and "st_rejected" not in they
    withdrew = _fps(seeded, "withdrew")
    assert "st_withdrawn" in withdrew and "st_withdrawn_fallback" not in withdrew


def test_counts_equal_each_chips_own_rows(seeded: sqlite3.Connection) -> None:
    got = all_jobs.counts(seeded)
    assert got == {v.id: len(_fps(seeded, v.id)) for v in all_jobs.VIEWS}
    non_dupes = seeded.execute("SELECT COUNT(*) FROM jobs WHERE COALESCE(dupe_of,'') = ''").fetchone()[0]
    assert got["all"] == non_dupes
    assert got["all"] < seeded.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    assert got["all"] > sum(got[v] for v in STATUS_VIEWS)  # the All-only rows


def test_counts_on_an_empty_database_has_every_id_at_zero(base: Path) -> None:
    conn = _conn(base)
    try:
        assert all_jobs.counts(conn) == {v.id: 0 for v in all_jobs.VIEWS}
    finally:
        conn.close()


def test_view_url() -> None:
    assert all_jobs.view_url("you-passed") == "/jobs/?view=you-passed"
    assert all_jobs.view_url("all") == "/jobs/?view=all"
    with pytest.raises(KeyError):
        all_jobs.view_url("bogus")


def test_an_empty_kept_set_renders_as_a_constant() -> None:
    views = {v.id: v for v in all_jobs.VIEWS}
    where, _ = views["fair"].where(frozenset())
    assert "IN ()" not in where and "IN ()" not in views["ready"].where(frozenset())[0]
    where, params = views["ready"].where(frozenset({"a", "b"}))
    assert where.count("?") == len(params) and {"a", "b"} <= set(params)


def test_set_aside_sql_agrees_with_the_function(seeded: sqlite3.Connection) -> None:
    rows = seeded.execute("SELECT id, fingerprint, stage, dupe_of FROM jobs WHERE stage = 'rejected'").fetchall()
    assert len(rows) >= 6
    aside_sql = {r[0] for r in seeded.execute(f"SELECT fingerprint FROM jobs WHERE {job_actions.SET_ASIDE_SQL}")}
    aside_fn = {
        r["fingerprint"]
        for r in rows
        if job_actions.set_aside_by_findajob(seeded, r["id"], r["stage"], bool(r["dupe_of"]))
    }
    assert aside_sql == aside_fn == {"aside_disc", "aside_enr"}


def test_kept_briefing_fingerprints_is_the_folder_with_a_briefing(seeded: sqlite3.Connection) -> None:
    assert new_matches.kept_briefing_fingerprints(seeded) == frozenset({"kept8", "kept5"})


def test_a_duplicate_is_in_no_chip_in_any_stage(base: Path) -> None:
    """Triage writes a duplicate as rejected; the rule holds for any stage.

    Decide's match group agrees. Its check group still deals a duplicate card (pinned in
    ``test_web_decide.py``), so the Check chip is the one place the chip and the deck differ.
    """
    for i, stage in enumerate(("scored", "manual_review", "applied", "rejected")):
        seed_job(
            base,
            fingerprint=f"d{i}",
            stage=stage,
            relevance_score=9,
            company=f"Dupe Co {i}",
            title=f"T{i}",
            dupe_of="x",
        )
    seed_job(base, fingerprint="real", relevance_score=9)
    conn = _conn(base)
    try:
        for view in all_jobs.VIEWS:
            assert not {f"d{i}" for i in range(4)} & _fps(conn, view.id), view.id
        assert _fps(conn, "new") == {"real"}
        match_group = {i.fingerprint for i in new_matches.load_queue(conn) if i.group == "match"}
        assert match_group == {"real"}  # decide's match group agrees: no duplicate in it
        assert all_jobs.counts(conn)["all"] == 1
    finally:
        conn.close()


def test_an_archived_job_is_in_no_chip_and_not_in_all(base: Path) -> None:
    """#1465: archiving is a flag, so a job of every stage leaves every chip and the All count."""
    for i, stage in enumerate(job_story.STAGES):
        seed_job(
            base,
            fingerprint=f"arch_{stage}",
            stage=stage,
            relevance_score=None if stage in ("discovered", "enriched") else 8,
            company=f"Archive Co {i}",
            title=f"Archivist {i}",
            archived_at="2026-03-11T10:00:00+00:00",
        )
    kept = make_folder(base, "arch-kept", {"briefing.md": "# Briefing\n"})
    seed_job(
        base,
        fingerprint="arch_kept",
        company="Archive Co K",
        title="Archivist K",
        relevance_score=8,
        prep_folder_path=str(kept),
        archived_at="2026-03-11T10:00:00+00:00",
    )
    seed_job(
        base,
        fingerprint="arch_fair",
        company="Archive Co F",
        title="Archivist F",
        relevance_score=6,
        archived_at="2026-03-11T10:00:00+00:00",
    )
    seed_job(
        base,
        fingerprint="arch_weak",
        company="Archive Co W",
        title="Archivist W",
        relevance_score=3,
        archived_at="2026-03-11T10:00:00+00:00",
    )
    seed_job(base, fingerprint="live", relevance_score=9)
    archived = {f"arch_{s}" for s in job_story.STAGES} | {"arch_kept", "arch_fair", "arch_weak"}
    conn = _conn(base)
    try:
        for view in all_jobs.VIEWS:
            if view.id != "archived":
                assert not archived & _fps(conn, view.id), view.id
        assert _fps(conn, "new") == {"live"}
        assert _fps(conn, "archived") == archived
        got = all_jobs.counts(conn)
        assert got["all"] == 1
        assert got["archived"] == len(archived)
        assert got == {v.id: len(_fps(conn, v.id)) for v in all_jobs.VIEWS}
    finally:
        conn.close()


def test_an_archived_application_still_hides_a_scored_sibling_from_new(base: Path) -> None:
    """#1465: the sibling rule keeps counting an archived applied job; you did apply."""
    seed_job(
        base,
        fingerprint="arch_applied",
        stage="applied",
        company="Lakeside Supply",
        title="Operations Coordinator",
        archived_at="2026-03-11T10:00:00+00:00",
    )
    seed_job(base, fingerprint="sib", company="Lakeside Supply", title="Operations Coordinator", relevance_score=9)
    conn = _conn(base)
    try:
        assert _fps(conn, "new") == set()
        assert "sib" in _fps(conn, "all")
        assert new_matches.load_queue(conn) == []
    finally:
        conn.close()


def test_the_archived_chip_holds_every_archived_job_that_is_not_a_duplicate(base: Path) -> None:
    """#1465: the Archived chip is the flag, whatever the stage; an archived duplicate is in no chip."""
    at = "2026-03-11T10:00:00+00:00"
    for i, stage in enumerate(job_story.STAGES):
        seed_job(
            base,
            fingerprint=f"a_{stage}",
            stage=stage,
            company=f"Archive Co {i}",
            title=f"Archivist {i}",
            archived_at=at,
        )
    seed_job(base, fingerprint="a_dupe", stage="rejected", dupe_of="id-a_scored", archived_at=at)
    seed_job(base, fingerprint="a_dupe_scored", relevance_score=9, dupe_of="id-a_scored", archived_at=at)
    seed_job(base, fingerprint="live", relevance_score=9)
    conn = _conn(base)
    try:
        assert _fps(conn, "archived") == {f"a_{s}" for s in job_story.STAGES}
        assert not {"a_dupe", "a_dupe_scored"} & {fp for v in all_jobs.VIEWS for fp in _fps(conn, v.id)}
        got = all_jobs.counts(conn)
        assert got["archived"] == len(job_story.STAGES)
        assert got["all"] == 1 and got["new"] == 1
        assert got["archived"] == len(_fps(conn, "archived"))
    finally:
        conn.close()


def test_every_archived_row_wears_the_archived_pill_and_tells_its_stage_in_the_story(base: Path) -> None:
    """#1465: the pill is "Archived" even for a check row, which would otherwise read Check or New."""
    at = "2026-03-11T10:00:00+00:00"
    seed_job(base, fingerprint="a_mr", stage="manual_review", relevance_score=None, archived_at=at)
    seed_job(base, fingerprint="a_sc", relevance_score=8, company="Other Co", archived_at=at)
    seed_job(base, fingerprint="a_ap", stage="applied", company="Third Co", archived_at=at)
    add_stage(base, "id-a_ap", "applied", at="2026-03-09 10:00:00", old="briefing_ready")
    for fp in ("a_mr", "a_sc", "a_ap"):
        v = _rv(base, fp, view="archived")
        assert v.pill == "Archived", fp
    assert _rv(base, "a_ap", view="archived").story.startswith("Applied 3 days ago")
    assert _rv(base, "a_sc", view="archived").story.startswith("Found 2 days ago")


def test_the_archived_chip_sorts_by_found_by_default() -> None:
    assert all_jobs.ListState.parse({"view": "archived"}).effective_sort == "found"


# ── The row model (D5) ────────────────────────────────────────────────────────

TODAY = date(2026, 3, 12)  # the default seeded ``created_at`` is 2026-03-10: "2 days ago"


@pytest.fixture(autouse=True)
def _utc(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the stack's zone: ``local_zoneinfo`` reads ``TZ`` from the environment on each call."""
    monkeypatch.setenv("TZ", "UTC")


def _rv(
    base: Path,
    fp: str,
    *,
    view: str = "all",
    show: tuple[str, ...] = (),
    drafting: bool = False,
    reasons: tuple[str, ...] = (),
    history: dict | None = None,
    waiting: queue_words.Waiting | None = None,
) -> all_jobs.RowView:
    """The row model for one seeded job, built from the list's own query row (what the page uses)."""
    conn = _conn(base)
    try:
        kept = new_matches.kept_briefing_fingerprints(conn)
        state = all_jobs.ListState.parse({"view": view})
        rows, _ = all_jobs.list_query(conn, state, kept, 0)
        row = next(r for r in rows if r["fingerprint"] == fp)
        return all_jobs.row_view(
            row,
            db=conn,
            kept=kept,
            today=TODAY,
            show=show,
            company_history=history,
            drafting=drafting,
            reasons=reasons,
            waiting=waiting,
        )
    finally:
        conn.close()


def test_a_scored_row_tells_when_it_was_found_and_why_it_matched(base: Path) -> None:
    seed_job(base, fingerprint="s7", relevance_score=7, strengths_alignment="Ran shipping for two sites.")
    v = _rv(base, "s7")
    assert v.story == "Found 2 days ago · Ran shipping for two sites."
    assert v.pill == "New"
    assert "Check this one" not in v.story
    assert "manual" not in v.story and "scored" not in v.story


def test_a_prefilter_row_shows_no_detail(base: Path) -> None:
    seed_job(base, fingerprint="hr", relevance_score=1, strengths_alignment="Hard reject: title matched a rule.")
    v = _rv(base, "hr")
    assert v.story == "Found 2 days ago"
    assert "Hard reject" not in v.story
    assert "·" not in v.story


def test_a_kept_briefing_adds_no_detail_and_reads_briefing_ready(base: Path) -> None:
    folder = make_folder(base, "kept-b", {"briefing.md": "# Briefing\n"})
    seed_job(base, fingerprint="kb", relevance_score=8, prep_folder_path=str(folder))
    v = _rv(base, "kb")
    assert v.pill == "Briefing ready"
    assert v.story == "Found 2 days ago"
    assert "Ran shipping" not in v.story


def test_manual_review_says_why_it_needs_a_check(base: Path) -> None:
    seed_job(base, fingerprint="mr", stage="manual_review", relevance_score=None, raw_jd_text="short")
    v = _rv(base, "mr")
    assert v.story == "Found 2 days ago · The posting was too short to judge."
    assert "manual_review" not in v.story


def test_a_long_posting_is_judged_from_its_length_without_the_text(base: Path) -> None:
    """D6: ``check_reason`` takes ``jd_len``; the list never reads the posting."""
    long_jd = "Coordinate deliveries. " * 40
    seed_job(
        base,
        fingerprint="lg",
        stage="manual_review",
        relevance_score=None,
        raw_jd_text=long_jd,
        score_flag_reason="Scorer returned no JSON",
    )
    seed_job(base, fingerprint="sh", stage="manual_review", relevance_score=None, raw_jd_text="x" * 10)
    seed_job(base, fingerprint="nojd", stage="manual_review", relevance_score=None, raw_jd_text=None)
    assert _rv(base, "lg").story.endswith(decide.CHECK_FAILED)
    assert job_actions.LINE_TOO_SHORT not in _rv(base, "lg").story
    assert _rv(base, "sh").story.endswith(job_actions.LINE_TOO_SHORT)
    assert _rv(base, "nojd").story.endswith(job_actions.LINE_TOO_SHORT)
    conn = _conn(base)
    try:
        row = next(r for r in all_jobs.list_query(conn, all_jobs.ListState(), frozenset(), 0)[0])
        assert "raw_jd_text" not in row.keys()
    finally:
        conn.close()


def test_check_reason_with_a_length_agrees_with_the_posting_text() -> None:
    for text in ("", "x" * 10, "x" * 1000, "  " + "x" * 5 + "   "):
        by_text = decide.check_reason(None, text, 5)
        by_len = decide.check_reason(None, None, 5, jd_len=len(text.strip()))
        assert by_len == by_text
    assert decide.check_reason(None, None, 5, jd_len=None) == job_actions.LINE_TOO_SHORT


@pytest.mark.parametrize("stand_in", FETCH_STAND_INS)
def test_check_reason_reads_a_fetch_stand_in_as_no_posting(stand_in: str) -> None:
    """#1517: the text path and the list's length path agree on every stand-in."""
    assert decide.check_reason("Scorer returned no JSON", stand_in, 5) == job_actions.LINE_TOO_SHORT


@pytest.mark.parametrize("stand_in", FETCH_STAND_INS)
def test_the_list_reads_a_fetch_stand_in_as_no_posting(base: Path, stand_in: str) -> None:
    """#1517: the list's ``jd_len`` is 0 for a stand-in, so the row says the posting is too short."""
    seed_job(
        base,
        fingerprint="si",
        stage="manual_review",
        relevance_score=None,
        raw_jd_text=stand_in,
        score_flag_reason="Scorer returned no JSON",
    )
    assert _rv(base, "si").story.endswith(job_actions.LINE_TOO_SHORT)


@pytest.mark.parametrize(
    "text",
    [
        *FETCH_STAND_INS,
        None,
        "",
        "Coordinate deliveries across two warehouses.",
        "[ERROR fetching JD: no closing bracket",
        "[error fetching JD: lower case]",
        "[LinkedIn JD unavailable]",
        "[ERROR fetching JD:]",
        "[No description available] and more",
        "x[No URL available]",
    ],
)
def test_the_list_sql_stand_in_test_matches_is_fetch_placeholder(text: str | None) -> None:
    """``JD_LEN_SQL`` is ``is_fetch_placeholder`` in SQL: 0 exactly when the regex matches."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE jobs (raw_jd_text TEXT)")
        conn.execute("INSERT INTO jobs VALUES (?)", (text,))
        (jd_len,) = conn.execute(f"SELECT {all_jobs.JD_LEN_SQL} FROM jobs").fetchone()
    finally:
        conn.close()
    if classification.is_fetch_placeholder(text):
        assert jd_len == 0
    else:
        assert jd_len == (None if text is None else len(text.strip()))


def test_the_list_reads_a_posting_that_mentions_a_stand_in_by_its_length(base: Path) -> None:
    text = "Coordinate deliveries. [ERROR fetching JD: x] was in an old copy of this posting]"
    seed_job(
        base,
        fingerprint="mention",
        stage="manual_review",
        relevance_score=None,
        raw_jd_text="See notes. " + text,
        score_flag_reason="Scorer returned no JSON",
    )
    assert _rv(base, "mention").story.endswith(decide.CHECK_FAILED)


def test_the_length_the_list_selects_ignores_surrounding_whitespace(base: Path) -> None:
    seed_job(base, fingerprint="pad", stage="manual_review", relevance_score=None, raw_jd_text="short" + " \n\t" * 400)
    assert _rv(base, "pad").story.endswith(job_actions.LINE_TOO_SHORT)


def test_a_synthetic_applied_row_says_sent(base: Path) -> None:
    job = seed_job(base, fingerprint="sy", stage="applied", synthetic=1, title="[SPEC] Dock Lead")
    add_stage(base, job, "applied", at="2026-03-09 10:00:00", old="scored")
    v = _rv(base, "sy")
    assert v.story == "Sent 3 days ago"
    assert v.title == "Dock Lead"
    assert "Applied" not in v.story


def test_an_interview_row_dates_the_application_from_the_audit_row(base: Path) -> None:
    job = seed_job(base, fingerprint="iv", stage="interview", stage_updated="2026-03-11 08:00:00")
    add_stage(base, job, "applied", at="2026-03-03 10:00:00", old="scored")
    add_stage(base, job, "interview", at="2026-03-11 08:00:00", old="applied")
    v = _rv(base, "iv")
    assert v.story == "Applied 9 days ago"
    assert v.pill == "Interviewing"
    assert "1 day" not in v.story and "yesterday" not in v.story


def test_an_applied_row_with_no_audit_row_uses_the_stage_date(base: Path) -> None:
    seed_job(base, fingerprint="ia", stage="interview", stage_updated="2026-03-07 08:00:00")
    assert _rv(base, "ia").story == "Applied 5 days ago"


def test_a_renamed_reason_shows_in_its_current_words(base: Path) -> None:
    job = seed_job(
        base, fingerprint="rn", stage="rejected", reject_reason="Low Fit Score", stage_updated="2026-03-08 09:00:00"
    )
    add_stage(base, job, "rejected", at="2026-03-08 09:00:00", old="scored")
    v = _rv(base, "rn", reasons=("Not a good fit", "Geography"))
    assert v.story == "You passed 4 days ago · Not a good fit"
    assert v.pill == "You passed"
    assert "Low Fit Score" not in v.story


def test_a_reason_with_no_rename_shows_as_stored(base: Path) -> None:
    job = seed_job(
        base, fingerprint="pa", stage="rejected", reject_reason="Geography", stage_updated="2026-03-08 09:00:00"
    )
    add_stage(base, job, "rejected", at="2026-03-08 09:00:00", old="scored")
    assert _rv(base, "pa", reasons=("Not a good fit", "Geography")).story == "You passed 4 days ago · Geography"


def test_a_set_aside_row_says_findajob_set_it_aside(base: Path) -> None:
    job = seed_job(base, fingerprint="sa", stage="rejected", reject_reason="", stage_updated="2026-03-11 09:00:00")
    add_stage(base, job, "rejected", at="2026-03-11 09:00:00", old="discovered")
    v = _rv(base, "sa")
    assert v.story == "findajob set this one aside yesterday"
    assert v.pill == "findajob set this one aside"
    assert "You passed" not in v.story


def test_the_other_closing_steps(base: Path) -> None:
    seed_job(
        base,
        fingerprint="np",
        stage="not_selected",
        reject_reason="Position filled",
        stage_updated="2026-03-12 01:00:00",
    )
    seed_job(
        base, fingerprint="wd", stage="withdrawn", reject_reason="Took another job", stage_updated="2026-03-02 01:00:00"
    )
    seed_job(base, fingerprint="bk", stage="withdrawn_fallback", reject_reason="", stage_updated="2026-03-10 01:00:00")
    assert _rv(base, "np").story == "They passed today · Position filled"
    assert _rv(base, "wd").story == "Withdrew 10 days ago · Took another job"
    assert _rv(base, "bk").story == "Withdrew 2 days ago"


def test_the_prep_steps(base: Path) -> None:
    seed_job(base, fingerprint="pr", stage="prep_in_progress", stage_updated="2026-03-12 01:00:00")
    seed_job(base, fingerprint="br", stage="briefing_ready", stage_updated="2026-03-11 01:00:00")
    seed_job(base, fingerprint="dr", stage="materials_drafted", stage_updated="2026-03-09 01:00:00")
    assert _rv(base, "pr").story == "Research started today"
    assert _rv(base, "br").story == "Researched yesterday"
    assert _rv(base, "dr").story == "Drafts written 3 days ago"


def test_drafting_changes_the_pill_of_a_prep_row(base: Path) -> None:
    seed_job(base, fingerprint="pd", stage="prep_in_progress", stage_updated="2026-03-12 01:00:00")
    assert _rv(base, "pd", drafting=True).pill == "Writing drafts…"
    assert _rv(base, "pd", drafting=False).pill == "Researching…"


def test_a_waitlisted_row_notes_an_open_application_at_the_same_company(base: Path) -> None:
    seed_job(base, fingerprint="wl", stage="waitlisted", company="Lakeside Supply", stage_updated="2026-03-09 01:00:00")
    seed_job(
        base,
        fingerprint="wl_free",
        stage="waitlisted",
        company="Other Co",
        title="T2",
        stage_updated="2026-03-09 01:00:00",
    )
    seed_job(
        base,
        fingerprint="wl_rej",
        stage="waitlisted",
        company="Third Co",
        title="T3",
        stage_updated="2026-03-09 01:00:00",
    )
    seed_job(base, fingerprint="open", stage="materials_drafted", company="Lakeside Supply", title="T4")
    seed_job(base, fingerprint="closed", stage="not_selected", company="Third Co", title="T5")
    open_line = "You have an application open at this company."
    assert _rv(base, "wl").story == f"Saved for later 3 days ago · {open_line}"
    assert _rv(base, "wl_free").story == "Saved for later 3 days ago"
    assert open_line not in _rv(base, "wl_free").story
    assert open_line not in _rv(base, "wl_rej").story  # a closed job at the company does not block


def test_the_match_mark_shows_on_scored_and_hides_on_review_applied_and_closed(base: Path) -> None:
    seed_job(base, fingerprint="m7", relevance_score=7)
    seed_job(base, fingerprint="m_mr", stage="manual_review", relevance_score=7)
    seed_job(base, fingerprint="m_ap", stage="applied", relevance_score=9)
    seed_job(base, fingerprint="m_rj", stage="rejected", relevance_score=9)
    seed_job(base, fingerprint="m_null", relevance_score=None)
    seed_job(base, fingerprint="m_wl", stage="waitlisted", relevance_score=6)
    assert _rv(base, "m7").score_for_mark == 7
    assert _rv(base, "m_wl").score_for_mark == 6
    assert _rv(base, "m_mr").score_for_mark is None
    assert _rv(base, "m_ap").score_for_mark is None
    assert _rv(base, "m_rj").score_for_mark is None
    assert _rv(base, "m_null").score_for_mark is None


def test_the_row_links_to_the_job_page(base: Path) -> None:
    seed_job(base, fingerprint="lnk", company="Lakeside Supply", title="Operations Coordinator")
    v = _rv(base, "lnk")
    assert (v.fp, v.href, v.title, v.company) == ("lnk", "/jobs/lnk/", "Operations Coordinator", "Lakeside Supply")


def test_extras_come_in_the_d5_order_whatever_order_show_names_them(base: Path) -> None:
    job = seed_job(
        base,
        fingerprint="ex",
        stage="applied",
        location="Springfield",
        remote_status="Hybrid",
        comp_estimate="$50k to $60k",
        known_contacts="Jo Park",
        user_notes="Call on Monday.",
    )
    add_stage(base, job, "applied", at="2026-03-10 10:00:00")
    seed_job(base, fingerprint="prev", company="Lakeside Supply", stage="applied", title="Dock Supervisor")
    show = ("pay", "people", "history", "notes", "place", "found")
    v = _rv(base, "ex", show=show)
    assert v.extras == (
        "Springfield · Hybrid",
        "$50k to $60k",
        "People you know",
        "Found 2 days ago",
        "You applied here before: Dock Supervisor.",
        "Call on Monday.",
    )


def test_found_is_skipped_when_the_story_already_says_found(base: Path) -> None:
    seed_job(base, fingerprint="fs", relevance_score=7, location="Springfield", remote_status="Hybrid")
    v = _rv(base, "fs", show=("place", "found"))
    assert v.story.startswith("Found 2 days ago")
    assert v.extras == ("Springfield · Hybrid",)
    assert "Found" not in " ".join(v.extras)


def test_an_unset_extra_gives_no_pill_and_an_unchosen_one_is_absent(base: Path) -> None:
    seed_job(base, fingerprint="ne", comp_estimate="", known_contacts="", user_notes="", location="", remote_status="")
    assert _rv(base, "ne", show=("pay", "people", "notes", "place", "history")).extras == ()
    seed_job(base, fingerprint="hasall", company="Co 2", title="T9", comp_estimate="$40k", user_notes="Note")
    assert _rv(base, "hasall").extras == ()  # the default shows none
    assert _rv(base, "hasall", show=("pay",)).extras == ("$40k",)
    assert "Note" not in " ".join(_rv(base, "hasall", show=("pay",)).extras)


def test_an_unknown_show_name_is_ignored(base: Path) -> None:
    seed_job(base, fingerprint="uk", comp_estimate="$40k")
    assert _rv(base, "uk", show=("pay", "score", "stage")).extras == ("$40k",)


def test_history_uses_the_history_given_and_does_not_fetch_it_again(
    base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_job(base, fingerprint="hx", company="Lakeside Supply", relevance_score=7)
    seed_job(base, fingerprint="hprev", company="Lakeside Supply", stage="applied", title="Dock Supervisor")
    conn = _conn(base)
    try:
        hist = fetch_company_history(conn)
    finally:
        conn.close()

    def boom(db: sqlite3.Connection) -> None:
        raise AssertionError("fetch_company_history was called")

    monkeypatch.setattr(decide, "fetch_company_history", boom)
    v = _rv(base, "hx", show=("history",), history=hist)
    assert v.extras == ("You applied here before: Dock Supervisor.",)


def test_the_view_is_frozen(base: Path) -> None:
    seed_job(base, fingerprint="fz")
    v = _rv(base, "fz")
    with pytest.raises(dataclasses.FrozenInstanceError):
        v.story = "x"  # type: ignore[misc]


def test_no_row_text_carries_a_score_a_stage_code_or_a_money_sign_from_the_model(base: Path) -> None:
    seed_job(base, fingerprint="pl", stage="manual_review", relevance_score=None, raw_jd_text="short")
    seed_job(base, fingerprint="pl2", relevance_score=8, strengths_alignment="Ran shipping for two sites.")
    for fp in ("pl", "pl2"):
        v = _rv(base, fp)
        text = f"{v.pill} {v.story}"
        assert plain_copy_problems(text) == []
        assert "manual_review" not in text and "scored" not in text and "8" not in text


def test_the_waitlist_blocking_stages_are_one_constant_shared_with_the_board(base: Path) -> None:
    assert all_jobs.BLOCKING_APP_STAGES_SQL == "('applied','interview','offer','materials_drafted','prep_in_progress')"
    sql, _ = board._waitlist_query(ParsedFilters())
    assert f"j2.stage IN {all_jobs.BLOCKING_APP_STAGES_SQL}" in sql
    assert "j2.stage IN ('applied','interview','offer','materials_drafted','prep_in_progress')" in sql


def test_a_set_aside_row_shows_no_reason_even_when_triage_stored_other(base: Path) -> None:
    """Triage stores ``Other`` on the jobs it closes itself. The row says findajob set it aside, nothing more."""
    job = seed_job(base, fingerprint="so", stage="rejected", reject_reason="Other", stage_updated="2026-03-09 09:00:00")
    add_stage(base, job, "rejected", at="2026-03-09 09:00:00", old="discovered")
    v = _rv(base, "so", reasons=("Not a good fit", "Geography"))
    assert v.story == "findajob set this one aside 3 days ago"
    assert "Other" not in v.story
    # The same reason on a job the user passed on still shows.
    user = seed_job(
        base, fingerprint="up", stage="rejected", reject_reason="Other", stage_updated="2026-03-09 09:00:00"
    )
    add_stage(base, user, "rejected", at="2026-03-09 09:00:00", old="scored")
    assert _rv(base, "up").story == "You passed 3 days ago · Other"


def test_view_where_is_the_chip_condition(base: Path) -> None:
    _seed(base)
    conn = _conn(base)
    try:
        kept = new_matches.kept_briefing_fingerprints(conn)
    finally:
        conn.close()
    assert kept  # the seed keeps a briefing, so the kept-dependent chips differ from the empty case
    for view in all_jobs.VIEWS:
        assert all_jobs.view_where(view.id, kept) == view.where(kept)
        assert all_jobs.view_where(view.id, frozenset()) == view.where(frozenset())
    assert all_jobs.view_where("new", kept) != all_jobs.view_where("new", frozenset())


def test_view_where_refuses_an_unknown_id() -> None:
    with pytest.raises(KeyError):
        all_jobs.view_where("bogus", frozenset())
    with pytest.raises(KeyError):
        all_jobs.view_where("", frozenset())


# ── view_fingerprints (#1463) ─────────────────────────────────────────────────


def _paged(conn: sqlite3.Connection, state: all_jobs.ListState, kept: frozenset[str]) -> list[str]:
    out: list[str] = []
    offset = 0
    while True:
        rows, more = all_jobs.list_query(conn, state, kept, offset)
        out += [r["fingerprint"] for r in rows]
        if not more:
            return out
        offset += all_jobs.PAGE_SIZE


@pytest.mark.parametrize("view", sorted(all_jobs.VIEW_IDS))
@pytest.mark.parametrize("sort", sorted(all_jobs.SORTS))
def test_view_fingerprints_equal_the_pages_in_every_view_and_sort(
    seeded: sqlite3.Connection, view: str, sort: str
) -> None:
    kept = new_matches.kept_briefing_fingerprints(seeded)
    state = all_jobs.ListState(view=view, sort=sort)
    assert all_jobs.view_fingerprints(seeded, state, kept, limit=1000) == _paged(seeded, state, kept)


def test_the_seeded_data_fills_several_views_so_the_parity_test_is_not_vacuous(seeded: sqlite3.Connection) -> None:
    kept = new_matches.kept_briefing_fingerprints(seeded)
    filled = [v for v in all_jobs.VIEW_IDS if _paged(seeded, all_jobs.ListState(view=v), kept)]
    assert len(filled) >= 5


def _seed_weak(base: Path, n: int) -> None:
    for i in range(n):
        seed_job(
            base,
            fingerprint=f"w{i:03d}",
            company=f"Porter Works {i}" if i % 2 else f"Quarry {i}",
            title=f"Clerk {i}",
            relevance_score=3,
            created_at=f"2026-03-{1 + i % 28:02d}T{i % 24:02d}:00:00+00:00",
        )


def test_view_fingerprints_cross_pages_and_stop_at_the_limit(base: Path) -> None:
    _seed_weak(base, 120)
    conn = _conn(base)
    kept = new_matches.kept_briefing_fingerprints(conn)
    state = all_jobs.ListState(view="weak", sort="company")
    full = all_jobs.view_fingerprints(conn, state, kept, limit=1000)
    assert len(full) == 120
    assert full == _paged(conn, state, kept)
    assert all_jobs.view_fingerprints(conn, state, kept, limit=101) == full[:101]


def test_view_fingerprints_respect_the_search_and_filters(base: Path) -> None:
    seed_job(base, fingerprint="p1", company="Porter Works", title="Clerk", relevance_score=3, known_contacts="Sam")
    seed_job(base, fingerprint="p2", company="Porter Works", title="Driver", relevance_score=3)
    seed_job(base, fingerprint="o1", company="Quarry", title="Clerk", relevance_score=3, known_contacts="Sam")
    conn = _conn(base)
    kept = new_matches.kept_briefing_fingerprints(conn)
    q = all_jobs.ListState(view="weak", q="porter")
    assert set(all_jobs.view_fingerprints(conn, q, kept, limit=50)) == {"p1", "p2"}
    both = all_jobs.ListState(view="weak", q="porter", people=True)
    assert all_jobs.view_fingerprints(conn, both, kept, limit=50) == ["p1"]
    assert all_jobs.view_fingerprints(conn, both, kept, limit=50) == _paged(conn, both, kept)


def test_only_keeps_the_given_jobs_the_view_holds_in_view_order(base: Path) -> None:
    seed_job(base, fingerprint="a", company="Alpha", title="One", relevance_score=3)
    seed_job(base, fingerprint="b", company="Beta", title="Two", relevance_score=3)
    seed_job(base, fingerprint="x", company="Xeno", title="Three", stage="applied")
    seed_job(
        base, fingerprint="z", company="Zed", title="Four", relevance_score=3, archived_at="2026-03-11T10:00:00+00:00"
    )
    conn = _conn(base)
    kept = new_matches.kept_briefing_fingerprints(conn)
    weak = all_jobs.ListState(view="weak")
    got = all_jobs.view_fingerprints(conn, weak, kept, limit=500, only=["x", "z", "b", "a", "nope"])
    assert got == [fp for fp in all_jobs.view_fingerprints(conn, weak, kept, limit=500) if fp in {"a", "b"}]
    assert sorted(got) == ["a", "b"]
    arch = all_jobs.ListState(view="archived")
    assert all_jobs.view_fingerprints(conn, arch, kept, limit=500, only=["z", "a"]) == ["z"]
    assert all_jobs.view_fingerprints(conn, weak, kept, limit=500, only=[]) == []


def test_view_fingerprints_follow_real_applied_times_and_archived_rows(base: Path) -> None:
    # id order is a, b, c, d; applied times run c, a, d, b
    times = {
        "a": "2026-03-05 10:00:00",
        "b": "2026-03-09 10:00:00",
        "c": "2026-03-01 10:00:00",
        "d": "2026-03-07 10:00:00",
    }
    for i, (fp, at) in enumerate(times.items()):
        job = seed_job(base, fingerprint=fp, company=f"Applied Co {i}", title=f"Role {i}", stage="applied")
        add_stage(base, job, "applied", at=at, old="scored")
    for i in range(2):
        seed_job(
            base,
            fingerprint=f"arch{i}",
            company=f"Archive Co {i}",
            title=f"Archivist {i}",
            archived_at="2026-03-11T10:00:00+00:00",
        )
    conn = _conn(base)
    kept = new_matches.kept_briefing_fingerprints(conn)
    state = all_jobs.ListState(view="applied", sort="applied")
    got = all_jobs.view_fingerprints(conn, state, kept, limit=1000)
    assert got == _paged(conn, state, kept)
    assert sorted(got) == ["a", "b", "c", "d"]
    assert got[0] != "a"
    for sort in sorted(all_jobs.SORTS):
        arch = all_jobs.ListState(view="archived", sort=sort)
        fps = all_jobs.view_fingerprints(conn, arch, kept, limit=1000)
        assert sorted(fps) == ["arch0", "arch1"]
        assert fps == _paged(conn, arch, kept)


def test_the_row_carries_closed_only_once_the_posting_is_closed(base: Path) -> None:
    add_posting_check(
        base, seed_job(base, fingerprint="gone"), missed="2026-03-09 08:00:00", closed="2026-03-10 08:00:00"
    )
    add_posting_check(base, seed_job(base, fingerprint="once"), missed="2026-03-10 08:00:00")
    seed_job(base, fingerprint="none")
    assert [_rv(base, fp).posting_pill for fp in ("gone", "once", "none")] == ["Closed", "", ""]


# ── "Offer accepted" (#1468) ──


def _accept(base: Path, fp: str) -> None:
    """Mark a seeded Offer job as accepted through the real gate, with every step off."""
    conn = _conn(base)
    try:
        result = actions.request_accept_offer(
            conn, fp, pause_search=False, withdraw=False, seen="", archive_waiting=False, base=base
        )
    finally:
        conn.close()
    assert result.outcome == "done"


def test_an_accepted_offer_reads_offer_accepted_in_the_offer_and_all_lists(base: Path) -> None:
    seed_job(base, fingerprint="acc", stage="offer")
    seed_job(base, fingerprint="plain", stage="offer", company="Northfield Depot")
    _accept(base, "acc")
    for view in ("offer", "all"):
        assert (_rv(base, "acc", view=view).pill, _rv(base, "acc", view=view).tone) == ("Offer accepted", "good")
        assert _rv(base, "plain", view=view).pill == "Offer"


def test_an_archived_accepted_offer_still_reads_archived(base: Path) -> None:
    seed_job(base, fingerprint="acc", stage="offer")
    _accept(base, "acc")
    conn = _conn(base)
    try:
        actions.archive_jobs(conn, ["id-acc"])
    finally:
        conn.close()
    assert _rv(base, "acc", view="archived").pill == "Archived"


def test_accepting_an_offer_changes_no_chip_count(base: Path) -> None:
    seed_job(base, fingerprint="acc", stage="offer")

    def chip_counts() -> dict[str, int]:
        conn = _conn(base)
        try:
            return {view: len(_fps(conn, view)) for view in ["all", *STATUS_VIEWS]}
        finally:
            conn.close()

    before = chip_counts()
    _accept(base, "acc")
    assert chip_counts() == before


# ── Jobs that wait to be prepped (#1523) ───────────────────────────────────────

# Every stage a prep can be queued from, with the action that queues it. A Redo can start at ``rejected``.
QUEUEABLE = (
    ("scored", "research"),
    ("manual_review", "research"),
    ("briefing_ready", "write"),
    ("materials_drafted", "redo"),
    ("rejected", "redo"),
    ("waitlisted", "bring_back"),
)


def _queue(base: Path, job_id: str, action: str = "research", hold: str | None = None) -> None:
    conn = _conn(base)
    try:
        conn.execute("INSERT INTO prep_queue (job_id, action, hold_reason) VALUES (?, ?, ?)", (job_id, action, hold))
        conn.commit()
    finally:
        conn.close()


def _queued_job(base: Path, fp: str, stage: str = "scored", action: str = "research", **cols: object) -> str:
    hold = cols.pop("hold", None)
    job_id = seed_job(base, fingerprint=fp, stage=stage, company=f"{fp} Co", title=f"{fp} role", **cols)
    _queue(base, job_id, action, hold)  # type: ignore[arg-type]
    return job_id


@pytest.mark.parametrize(("stage", "action"), QUEUEABLE)
@pytest.mark.parametrize("hold", [None, "budget"], ids=["in-line", "held"])
def test_a_queued_job_is_in_researching_and_in_no_other_status_chip(
    base: Path, stage: str, action: str, hold: str | None
) -> None:
    _queued_job(base, "q", stage, action, hold=hold)
    conn = _conn(base)
    try:
        assert [v for v in STATUS_VIEWS if "q" in _fps(conn, v)] == ["researching"]
        assert "q" in _fps(conn, "all")
        got = all_jobs.counts(conn)
        assert got == {v.id: len(_fps(conn, v.id)) for v in all_jobs.VIEWS}
        assert got["researching"] == 1 and got["all"] == 1
    finally:
        conn.close()


def test_a_queued_job_with_a_kept_briefing_is_not_ready_for_you(base: Path) -> None:
    kept = make_folder(base, "kept-briefing", {"briefing.md": "# Briefing\n"})
    _queued_job(base, "q", "scored", "redo", prep_folder_path=str(kept))
    conn = _conn(base)
    try:
        assert [v for v in STATUS_VIEWS if "q" in _fps(conn, v)] == ["researching"]
    finally:
        conn.close()


def test_an_archived_job_with_a_row_is_only_in_archived(base: Path) -> None:
    # The row is inserted after the archive, as if the trigger had been lost in a table rebuild.
    _queued_job(base, "q", archived_at="2026-03-11T10:00:00+00:00")
    conn = _conn(base)
    try:
        assert [v for v in STATUS_VIEWS if "q" in _fps(conn, v)] == ["archived"]
        got = all_jobs.counts(conn)
        assert got["researching"] == 0 and got["archived"] == 1
    finally:
        conn.close()


def _seed_queue_order(base: Path) -> None:
    """Row ids follow the order the rows are added: held1, line1, held2, line2."""
    _queued_job(base, "held1", hold="budget", stage_updated="2026-03-12 09:00:00")
    _queued_job(base, "line1", stage_updated="2026-03-01 09:00:00")
    _queued_job(base, "held2", hold="credit", stage_updated="2026-03-11 09:00:00")
    _queued_job(base, "line2", stage_updated="2026-03-10 09:00:00")
    for fp, when in (("run_old", "2026-03-02 09:00:00"), ("run_new", "2026-03-03 09:00:00")):
        seed_job(
            base, fingerprint=fp, stage="prep_in_progress", company=f"{fp} Co", title=f"{fp} role", stage_updated=when
        )


def test_researching_lists_running_then_in_line_then_held(base: Path) -> None:
    _seed_queue_order(base)
    conn = _conn(base)
    try:
        state = all_jobs.ListState.parse({"view": "researching"})
        kept = new_matches.kept_briefing_fingerprints(conn)
        expected = ["run_new", "run_old", "line1", "line2", "held1", "held2"]
        rows, _ = all_jobs.list_query(conn, state, kept, 0)
        assert [r["fingerprint"] for r in rows] == expected
        assert all_jobs.view_fingerprints(conn, state, kept, limit=20) == expected
        named = all_jobs.ListState.parse({"view": "researching", "sort": "changed"})
        by_change = ["held1", "held2", "line2", "run_new", "run_old", "line1"]
        rows, _ = all_jobs.list_query(conn, named, kept, 0)
        assert [r["fingerprint"] for r in rows] == by_change
        assert all_jobs.view_fingerprints(conn, named, kept, limit=20) == by_change
    finally:
        conn.close()


def test_the_queue_order_is_not_a_sort_in_the_menu() -> None:
    assert all_jobs.SORTS.keys() == {"best", "found", "posted", "company", "changed", "applied"}
    assert all_jobs.ListState.parse({"view": "researching"}).queue_order
    assert not all_jobs.ListState.parse({"view": "researching", "sort": "changed"}).queue_order
    assert not all_jobs.ListState.parse({"view": "all"}).queue_order


@pytest.mark.parametrize(
    ("waiting", "pill", "tone", "line"),
    [
        (queue_words.Waiting(None, 0), "Queued", "accent", "Starts next."),
        (queue_words.Waiting(None, 2), "Queued", "accent", "Starts after 2 others."),
        (queue_words.Waiting("budget", 0), "Waiting", "warn", "Waiting because your monthly budget ran out."),
        (queue_words.Waiting("credit", 0), "Waiting", "warn", "Waiting because your OpenRouter credit ran out."),
    ],
)
def test_a_queued_row_wears_its_queue_words(
    base: Path, waiting: queue_words.Waiting, pill: str, tone: str, line: str
) -> None:
    seed_job(base, fingerprint="q")
    row = _rv(base, "q", waiting=waiting)
    assert (row.pill, row.tone, row.queue_line, row.take_out) == (pill, tone, line, "Take out of the queue")


def test_a_queued_redo_of_a_passed_job_keeps_its_story(base: Path) -> None:
    seed_job(base, fingerprint="q", stage="rejected", stage_updated="2026-03-10 09:00:00")
    plain = _rv(base, "q")
    row = _rv(base, "q", waiting=queue_words.Waiting(None, 0))
    assert row.story == plain.story and row.story.startswith("You passed")
    assert row.pill == "Queued"
    assert (plain.queue_line, plain.take_out) == ("", "")


def test_an_archived_row_shows_no_queue_words(base: Path) -> None:
    seed_job(base, fingerprint="q", archived_at="2026-03-11T10:00:00+00:00")
    row = _rv(base, "q", view="archived", waiting=queue_words.Waiting(None, 0))
    assert (row.pill, row.queue_line, row.take_out) == ("Archived", "", "")


def test_a_job_already_researching_never_shows_as_queued(base: Path) -> None:
    """The queue is read apart from the list, so a job can start between the two reads."""
    seed_job(base, fingerprint="q", stage="prep_in_progress")
    row = _rv(base, "q", waiting=queue_words.Waiting(None, 0))
    assert (row.pill, row.queue_line, row.take_out) == ("Researching…", "", "")
