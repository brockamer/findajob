"""The new-match queue (#1402, D1): one membership rule shared with the Dashboard and the Review tab."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob.prep.briefing import find_briefing
from findajob.web import new_matches
from findajob.web.app import create_app
from findajob.web.filters import registry as filter_registry
from findajob.web.filters.url import parse_filter_params
from findajob.web.routes import board
from tests.conftest import init_test_db
from tests.job_page_seed import make_base, make_folder, seed_job


@pytest.fixture
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


def _conn(base: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    return conn


def _seed_mixed(base: Path) -> None:
    """A database that holds every kind of row the queue must sort, keep out or put in a group."""

    # One distinct company and title per job, so no row is another's sibling by accident.
    def job(fp: str, n: int, **cols: object) -> str:
        return seed_job(base, fingerprint=fp, company=f"Harbor Freight Co-op {n}", title=f"Coordinator {n}", **cols)

    job("s9", 1, relevance_score=9)
    job("g7_old", 2, relevance_score=7, created_at="2026-03-05T10:00:00+00:00")
    job("g7_new", 3, relevance_score=7, created_at="2026-03-12T10:00:00+00:00")
    job("s6", 4, relevance_score=6)
    briefing = make_folder(base, "kept-briefing", {"briefing.md": "# Briefing\n"})
    job("brief8", 5, relevance_score=8, prep_folder_path=str(briefing))
    run8_id = job("run8", 6, relevance_score=8)
    # A scored 9 whose company and title match an applied sibling (the Dashboard's sibling rule).
    seed_job(base, fingerprint="sib9", company="Lakeside Supply", title="Operations Coordinator", relevance_score=9)
    seed_job(
        base, fingerprint="sib_applied", company="Lakeside Supply", title="Operations Coordinator", stage="applied"
    )
    job("check_old", 7, stage="manual_review", relevance_score=None, created_at="2026-03-01T10:00:00+00:00")
    job("check_new", 8, stage="manual_review", relevance_score=None, created_at="2026-03-09T10:00:00+00:00")
    job("wait", 9, stage="waitlisted")
    job("brief_ready", 10, stage="briefing_ready")
    job("disc", 11, stage="discovered", relevance_score=None)
    job("rej", 12, stage="rejected")
    conn = _conn(base)
    try:
        conn.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES (?, 'prep', 'running')", (run8_id,))
        conn.commit()
    finally:
        conn.close()


def test_queue_groups_and_order(base: Path) -> None:
    _seed_mixed(base)
    conn = _conn(base)
    try:
        items = new_matches.load_queue(conn)
    finally:
        conn.close()
    fps = [i.fingerprint for i in items]
    assert fps == ["s9", "g7_new", "g7_old", "check_new", "check_old"]
    assert "s6" not in fps  # Fair stays out
    assert "brief8" not in fps  # kept briefing
    assert "run8" not in fps  # prep running
    assert "sib9" not in fps  # Dashboard sibling rule
    for left_out in ("wait", "brief_ready", "disc", "rej", "sib_applied"):
        assert left_out not in fps
    assert [i.group for i in items] == ["match"] * 3 + ["check"] * 2
    assert items[0].relevance_score == 9
    assert items[-1].relevance_score is None
    assert items[0].title == "Coordinator 1"
    assert items[0].company == "Harbor Freight Co-op 1"
    assert items[0].stage == "scored"
    assert items[0].synthetic is False
    assert items[0].id == "id-s9"


def test_kept_briefing_is_decided_by_find_briefing(base: Path) -> None:
    """A folder that holds no briefing file does not keep the job out of the queue."""
    empty = make_folder(base, "no-briefing", {"notes.txt": "nothing here"})
    assert find_briefing(empty) is None
    seed_job(base, fingerprint="folder_only", relevance_score=8, prep_folder_path=str(empty))
    kept = make_folder(base, "has-briefing", {"briefing.md": "# Briefing\n"})
    assert find_briefing(kept) is not None
    seed_job(base, fingerprint="kept", company="Other Co", relevance_score=8, prep_folder_path=str(kept))
    conn = _conn(base)
    try:
        fps = [i.fingerprint for i in new_matches.load_queue(conn)]
    finally:
        conn.close()
    assert "folder_only" in fps
    assert "kept" not in fps


def test_matches_agree_with_the_dashboard(base: Path) -> None:
    _seed_mixed(base)
    conn = _conn(base)
    try:
        sql, params = board._dashboard_query(parse_filter_params(filter_registry.DASHBOARD_COLUMNS, {}))
        dash = [
            r["fingerprint"]
            for r in conn.execute(sql, params).fetchall()
            if r["stage"] == "scored"
            and r["prep_running"] == 0
            and not (r["prep_folder_path"] and find_briefing(r["prep_folder_path"]) is not None)
        ]
        matches = [i.fingerprint for i in new_matches.load_queue(conn) if i.group == "match"]
    finally:
        conn.close()
    assert matches  # the comparison is not vacuous
    assert set(matches) == set(dash)
    # The Dashboard has no tiebreaker, so only the distinct scores must agree: 9 first, both 7s after it.
    assert matches[0] == dash[0] == "s9"
    assert set(matches[1:]) == set(dash[1:]) == {"g7_new", "g7_old"}


def test_checks_agree_with_the_review_tab(base: Path) -> None:
    _seed_mixed(base)
    conn = _conn(base)
    try:
        sql, params = board._review_query(parse_filter_params(filter_registry.REVIEW_COLUMNS, {}))
        review = {r["fingerprint"] for r in conn.execute(sql, params).fetchall()}
        checks = {i.fingerprint for i in new_matches.load_queue(conn) if i.group == "check"}
    finally:
        conn.close()
    assert checks
    assert checks == review == {"check_new", "check_old"}


def test_board_uses_the_one_copy_of_each_rule() -> None:
    assert board._DASHBOARD_BASE_WHERE is new_matches.DASHBOARD_BASE_WHERE
    assert board._REVIEW_BASE_WHERE is new_matches.REVIEW_BASE_WHERE


def test_counts(base: Path) -> None:
    _seed_mixed(base)
    conn = _conn(base)
    try:
        items = new_matches.load_queue(conn)
    finally:
        conn.close()
    assert new_matches.counts(items) == (1, 2, 2)
    assert new_matches.counts([]) == (0, 0, 0)


def _hand_item(fp: str, score: int | None, group: str = "match") -> new_matches.QueueItem:
    return new_matches.QueueItem(
        fingerprint=fp,
        id=f"id-{fp}",
        title="Coordinator",
        company="Harbor Freight Co-op",
        relevance_score=score,
        stage="scored" if group == "match" else "manual_review",
        group=group,  # type: ignore[arg-type]
        synthetic=False,
    )


def test_counts_pin_the_strong_threshold() -> None:
    """A scored 8 is Strong and a scored 7 is Good (the match mark's own boundary)."""
    items = [_hand_item("eight", 8), _hand_item("seven", 7)]
    assert new_matches.counts(items) == (1, 1, 0)
    assert new_matches.counts([_hand_item("ten", 10)]) == (1, 0, 0)
    assert new_matches.counts([_hand_item("c", None, "check")]) == (0, 0, 1)


def test_strong_and_good_agree_with_the_match_mark(base: Path) -> None:
    """The queue's Strong and Good words are the ``match_mark`` macro's, at the same score."""
    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)

    def render(score: int) -> str:
        return app.state.templates.env.from_string(
            '{% from "ui/_components.html" import match_mark %}{{ match_mark(s) }}'
        ).render(s=score)

    strong = render(new_matches.STRONG_MIN)
    assert "Strong match" in strong
    assert "Good match" not in strong
    good = render(new_matches.STRONG_MIN - 1)
    assert "Good match" in good
    assert "Strong match" not in good
    # The lowest queue score is a Good match, the floor of the group.
    assert "Good match" in render(new_matches.DASHBOARD_SCORE_MIN)
    # counts() splits at the same boundary.
    at = _hand_item("at", new_matches.STRONG_MIN)
    below = _hand_item("below", new_matches.STRONG_MIN - 1)
    assert new_matches.counts([at]) == (1, 0, 0)
    assert new_matches.counts([below]) == (0, 1, 0)


def test_queue_stages_are_what_load_queue_returns(base: Path) -> None:
    _seed_mixed(base)
    conn = _conn(base)
    try:
        items = new_matches.load_queue(conn)
    finally:
        conn.close()
    assert new_matches.QUEUE_STAGES == ("scored", "manual_review")
    assert items
    assert {i.stage for i in items} == set(new_matches.QUEUE_STAGES)


def test_load_queue_with_kept_given_skips_the_disk_check(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_mixed(base)
    conn = _conn(base)
    try:
        kept = new_matches.kept_briefing_fingerprints(conn)
        expected = new_matches.load_queue(conn)

        def boom(db: sqlite3.Connection) -> frozenset[str]:
            raise AssertionError("kept_briefing_fingerprints must not run when kept is given")

        monkeypatch.setattr(new_matches, "kept_briefing_fingerprints", boom)
        assert new_matches.load_queue(conn, kept=kept) == expected
        with pytest.raises(AssertionError):
            new_matches.load_queue(conn)  # without kept it still reads it
        # An empty set is a given value: nothing is dropped as kept, and nothing is read from disk.
        everything = new_matches.load_queue(conn, kept=frozenset())
    finally:
        conn.close()
    assert "brief8" not in {i.fingerprint for i in expected}
    assert "brief8" in {i.fingerprint for i in everything}


def test_an_archived_job_is_in_neither_decide_group(base: Path) -> None:
    """#1465: an archived scored 8 and an archived manual_review row are not dealt as cards."""
    _seed_mixed(base)
    seed_job(
        base,
        fingerprint="arch_s8",
        company="Archive Co 1",
        title="Archivist 1",
        relevance_score=8,
        archived_at="2026-03-11T10:00:00+00:00",
    )
    seed_job(
        base,
        fingerprint="arch_check",
        company="Archive Co 2",
        title="Archivist 2",
        stage="manual_review",
        relevance_score=None,
        archived_at="2026-03-11T10:00:00+00:00",
    )
    conn = _conn(base)
    try:
        items = new_matches.load_queue(conn)
        fps = [i.fingerprint for i in items]
        sql, params = board._dashboard_query(parse_filter_params(filter_registry.DASHBOARD_COLUMNS, {}))
        dash = {r["fingerprint"] for r in conn.execute(sql, params).fetchall()}
        sql, params = board._review_query(parse_filter_params(filter_registry.REVIEW_COLUMNS, {}))
        review = {r["fingerprint"] for r in conn.execute(sql, params).fetchall()}
    finally:
        conn.close()
    assert fps == ["s9", "g7_new", "g7_old", "check_new", "check_old"]
    assert new_matches.counts(items) == (1, 2, 2)
    assert not {"arch_s8", "arch_check"} & (dash | review)
    assert new_matches.NOT_ARCHIVED_SQL == "jobs.archived_at IS NULL"


def test_a_queued_job_is_in_neither_decide_group(base: Path) -> None:
    """#1523: a job that waits to be prepped leaves the deck, in line or held."""
    scored = seed_job(base, fingerprint="q_scored", company="Queue Co 1", title="Planner 1", relevance_score=9)
    review = seed_job(base, fingerprint="q_review", company="Queue Co 2", title="Planner 2", stage="manual_review")
    held = seed_job(base, fingerprint="q_held", company="Queue Co 3", title="Planner 3", relevance_score=8)
    seed_job(base, fingerprint="free", company="Queue Co 4", title="Planner 4", relevance_score=8)
    conn = _conn(base)
    try:
        conn.executemany(
            "INSERT INTO prep_queue (job_id, action, hold_reason) VALUES (?, 'research', ?)",
            [(scored, None), (review, None), (held, "budget")],
        )
        conn.commit()
        assert [i.fingerprint for i in new_matches.load_queue(conn)] == ["free"]
    finally:
        conn.close()


# ── the rule the Dashboard, decide mode and All jobs share: you already applied to this job (#1427) ──


@pytest.mark.parametrize("closed_stage", ["applied", "interview", "offer", "not_selected"])
def test_which_matches_an_earlier_application_hides(tmp_path: Path, closed_stage: str) -> None:
    """Case and spaces at the ends do not matter. A blank company equals a blank one, as it always has, and a
    job at another stage hides nothing. A ``NOT IN`` rewrite would hide every match once one key is NULL."""
    path = tmp_path / "pipeline.db"
    init_test_db(path)
    c = sqlite3.connect(path)
    try:
        # The table refuses a NULL company or title today. The rule must hold without that help.
        c.execute("CREATE TEMP TABLE jobs AS SELECT * FROM main.jobs")
        c.executemany(
            "INSERT INTO temp.jobs (id, title, company, stage) VALUES (?, ?, ?, ?)",
            [
                ("past-1", "Dock Lead", "Harbor Goods", closed_stage),
                ("past-2", "Dock Clerk", "", closed_stage),
                ("past-3", "Dock Lead", None, closed_stage),
                ("past-4", None, "Lakeside Supply", closed_stage),
                ("past-5", "Dock Porter", "Harbor Goods", "withdrawn"),
                ("hidden-same", "Dock Lead", "Harbor Goods", "scored"),
                ("hidden-case-and-spaces", " dock LEAD ", "HARBOR goods  ", "scored"),
                ("hidden-blank-company", "Dock Clerk", "  ", "scored"),
                ("other-title", "Dock Clerk", "Harbor Goods", "scored"),
                ("other-company", "Dock Lead", "Lakeside Supply", "scored"),
                ("null-company", "Dock Lead", None, "scored"),
                ("null-title", None, "Lakeside Supply", "scored"),
                ("withdrawn-only", "Dock Porter", "Harbor Goods", "scored"),
            ],
        )
        shown = {r[0] for r in c.execute(f"SELECT id FROM jobs WHERE {new_matches.DASHBOARD_BASE_WHERE}")}
    finally:
        c.close()
    assert shown == {"other-title", "other-company", "null-company", "null-title", "withdrawn-only"}
