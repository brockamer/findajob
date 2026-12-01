"""The All jobs chips (#1403, D1): one stored condition per chip, the partition and the counts."""

from __future__ import annotations

import itertools
import sqlite3
from pathlib import Path

import pytest

from findajob.web import all_jobs, job_actions, job_story, new_matches
from tests.job_page_seed import add_stage, make_base, make_folder, seed_job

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
