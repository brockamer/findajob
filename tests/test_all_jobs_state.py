"""The All jobs list state (#1403, D2 and D6): URL params, search, filters, sort, paging and counts."""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

import pytest

from findajob.web import all_jobs, new_matches
from findajob.web.all_jobs import ListState
from findajob.web.filters import registry
from tests.job_page_seed import add_stage, make_base, seed_job


@pytest.fixture
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


def _conn(base: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    return conn


def _fps(base: Path, state: ListState, *, offset: int = 0) -> list[str]:
    """The fingerprints one page of the list holds, in order."""
    conn = _conn(base)
    try:
        rows, _ = all_jobs.list_query(conn, state, new_matches.kept_briefing_fingerprints(conn), offset)
        return [r["fingerprint"] for r in rows]
    finally:
        conn.close()


def _parse(**params: str) -> ListState:
    return ListState.parse(params)


# ── Round trip ────────────────────────────────────────────────────────────────


def test_a_full_state_round_trips_to_canonical_params_in_a_fixed_order() -> None:
    scrambled = {
        "rows": "compact",
        "show": "pay,people",
        "closed": "1",
        "docs": "1",
        "people": "1",
        "applied_to": "2026-11-30",
        "applied_from": "2026-11-01",
        "found_to": "2026-11-29",
        "found_from": "2026-11-02",
        "remote": "Hybrid,Remote",
        "match": "fair,strong",
        "sort": "company",
        "q": "dock",
        "view": "applied",
    }
    state = ListState.parse(scrambled)
    expected = (
        "/jobs/?view=applied&q=dock&sort=company&match=strong,fair&remote=Remote,Hybrid"
        "&found_from=2026-11-02&found_to=2026-11-29&applied_from=2026-11-01&applied_to=2026-11-30"
        "&people=1&docs=1&closed=1&show=pay,people&rows=compact"
    )
    assert state.url() == expected
    # Parsing the canonical form again gives the same state and the same URL.
    again = ListState.parse(dict(p.split("=", 1) for p in expected.split("?", 1)[1].split("&")))
    assert again == state
    assert again.url() == expected


def test_the_default_state_is_all_and_its_url_names_the_view_only() -> None:
    state = ListState.parse({})
    assert state.view == "all"
    assert state.url() == "/jobs/?view=all"
    assert state.show is None  # absent: the saved choice (or none) applies, decided by the route


def test_show_present_but_empty_means_none_and_differs_from_absent() -> None:
    absent, empty = ListState.parse({}), ListState.parse({"show": ""})
    assert absent.show is None
    assert empty.show == ()
    assert "show" not in absent.url()
    assert empty.url().endswith("&show=")


@pytest.mark.parametrize(
    ("params", "field", "value"),
    [
        ({"view": "nope"}, "view", "all"),
        ({"sort": "random"}, "sort", None),
        ({"show": "pay,evil"}, "show", ("pay",)),
        ({"rows": "tiny"}, "rows", ""),
        ({"q": "x" * 300}, "q", ""),
        ({"found_to": "2026-13-99x"}, "found_to", ""),
        ({"found_to": "2026-13-99"}, "found_to", ""),
        ({"found_from": "2026-02-30"}, "found_from", ""),
        ({"people": "yes"}, "people", False),
        ({"docs": "true"}, "docs", False),
        ({"closed": "yes"}, "closed", False),
        ({"match": "huge"}, "match", ()),
        ({"remote": "Moon"}, "remote", ()),
    ],
)
def test_an_unknown_or_malformed_value_is_dropped(params: dict[str, str], field: str, value: object) -> None:
    state = ListState.parse(params)
    assert getattr(state, field) == value
    # Dropped means absent from the canonical URL too.
    key = next(iter(params))
    if key != "view":
        assert f"{key}=" not in state.url() or key == "show"


def test_valid_values_survive_parsing() -> None:
    state = ListState.parse({"q": "  dock  ", "found_to": "2026-11-30", "people": "1", "rows": "compact"})
    assert state.q == "dock"
    assert state.found_to == "2026-11-30"
    assert state.people is True
    assert state.rows == "compact"
    assert ListState.parse({"q": "x" * 200}).q == "x" * 200


def test_the_state_is_frozen_and_hashable() -> None:
    state = ListState.parse({"match": "fair"})
    with pytest.raises(AttributeError):
        state.view = "new"  # type: ignore[misc]
    assert hash(state) == hash(ListState.parse({"match": "fair"}))


def test_the_filter_specs_are_not_a_board_tab_and_are_not_sortable() -> None:
    assert {s.name for s in registry.ALL_JOBS_FILTERS} == {"match", "remote", "found", "applied"}
    assert not any(s.sortable for s in registry.ALL_JOBS_FILTERS)
    assert registry.ALL_JOBS_FILTERS not in registry.STORAGE_TAB_COLUMNS.values()
    assert "jobs" not in registry.STORAGE_TAB_COLUMNS


# ── Search ────────────────────────────────────────────────────────────────────


def test_search_escapes_percent_so_it_is_not_a_wildcard(base: Path) -> None:
    seed_job(base, fingerprint="pct", title="Dock Lead 50% remote", company="Lakeside Supply")
    seed_job(base, fingerprint="plain", title="Dock Lead 501 remote", company="Lakeside Supply")
    seed_job(base, fingerprint="other", title="Planner", company="Harbor Freight Co-op")
    assert _fps(base, _parse(q="50%")) == ["pct"]


def test_search_escapes_underscore_and_backslash(base: Path) -> None:
    seed_job(base, fingerprint="us", title="Lead a_b", company="Lakeside Supply")
    seed_job(base, fingerprint="any", title="Lead axb", company="Lakeside Supply")
    seed_job(base, fingerprint="bs", title="Lead a\\b", company="Lakeside Supply")
    assert _fps(base, _parse(q="a_b")) == ["us"]
    assert _fps(base, _parse(q="a\\b")) == ["bs"]


def test_search_matches_title_company_location_and_your_notes(base: Path) -> None:
    seed_job(base, fingerprint="t", title="Zebra Planner", company="C1", location="L1", user_notes="")
    seed_job(base, fingerprint="c", title="T2", company="Zebra Freight", location="L2", user_notes="")
    seed_job(base, fingerprint="l", title="T3", company="C3", location="Zebra Falls", user_notes="")
    seed_job(base, fingerprint="n", title="T4", company="C4", location="L4", user_notes="met a ZEBRA fan")
    seed_job(base, fingerprint="none", title="T5", company="C5", location="L5", user_notes="")
    assert sorted(_fps(base, _parse(q="zebra"))) == ["c", "l", "n", "t"]
    assert "none" not in _fps(base, _parse(q="zebra"))


def test_search_does_not_look_at_ai_notes_or_the_posting(base: Path) -> None:
    seed_job(base, fingerprint="ai", title="T1", company="C1", ai_notes="mentions zebra", raw_jd_text="plain")
    seed_job(base, fingerprint="jd", title="T2", company="C2", ai_notes="plain", raw_jd_text="we like zebra here")
    seed_job(base, fingerprint="hit", title="Zebra", company="C3")
    assert _fps(base, _parse(q="zebra")) == ["hit"]


# ── Filters ───────────────────────────────────────────────────────────────────


def test_found_to_includes_that_whole_day_in_both_timestamp_formats(base: Path) -> None:
    seed_job(base, fingerprint="late_t", created_at="2026-11-30T23:10:00")
    seed_job(base, fingerprint="early_sp", created_at="2026-11-30 08:00:00")
    seed_job(base, fingerprint="next", created_at="2026-12-01T00:05:00")
    assert sorted(_fps(base, _parse(found_to="2026-11-30"))) == ["early_sp", "late_t"]
    assert _fps(base, _parse(found_from="2026-12-01")) == ["next"]
    assert sorted(_fps(base, _parse(found_from="2026-11-30", found_to="2026-11-30"))) == ["early_sp", "late_t"]


def test_applied_dates_use_the_first_audit_row_into_applied_interview_or_offer(base: Path) -> None:
    first = seed_job(base, fingerprint="a_first", stage="interview")
    add_stage(base, first, "applied", at="2026-11-10 09:00:00", old="materials_drafted")
    add_stage(base, first, "interview", at="2026-11-25 09:00:00", old="applied")
    via_interview = seed_job(base, fingerprint="a_int", stage="interview")
    add_stage(base, via_interview, "interview", at="2026-11-20 09:00:00", old="scored")
    never = seed_job(base, fingerprint="never", stage="scored")
    add_stage(base, never, "scored", at="2026-11-12 09:00:00", old="enriched")
    got = _fps(base, _parse(applied_from="2026-11-15"))
    assert got == ["a_int"]  # a_first applied 11-10 (its later interview row is not the first)
    assert "a_first" not in got and "never" not in got
    assert sorted(_fps(base, _parse(applied_to="2026-11-30"))) == ["a_first", "a_int"]
    assert "never" not in _fps(base, _parse(applied_to="2026-11-30"))


def test_match_band_fair_keeps_five_and_six_only(base: Path) -> None:
    for fp, score in (("s9", 9), ("s8", 8), ("s7", 7), ("s6", 6), ("s5", 5), ("s4", 4), ("snull", None)):
        seed_job(base, fingerprint=fp, relevance_score=score)
    assert sorted(_fps(base, _parse(match="fair"))) == ["s5", "s6"]
    assert sorted(_fps(base, _parse(match="strong"))) == ["s8", "s9"]
    assert _fps(base, _parse(match="good")) == ["s7"]
    assert sorted(_fps(base, _parse(match="weak"))) == ["s4", "snull"]
    assert sorted(_fps(base, _parse(match="good,fair"))) == ["s5", "s6", "s7"]


def test_remote_filter_matches_the_stored_status(base: Path) -> None:
    seed_job(base, fingerprint="hy", remote_status="Hybrid")
    seed_job(base, fingerprint="re", remote_status="Remote")
    seed_job(base, fingerprint="on", remote_status="On-site")
    assert _fps(base, _parse(remote="Hybrid")) == ["hy"]
    assert sorted(_fps(base, _parse(remote="Hybrid,Remote"))) == ["hy", "re"]


def test_people_drops_rows_with_no_known_contacts(base: Path) -> None:
    seed_job(base, fingerprint="known", known_contacts="Pat Example (Lakeside Supply)")
    seed_job(base, fingerprint="empty", known_contacts="")
    seed_job(base, fingerprint="nul", known_contacts=None)
    assert _fps(base, _parse(people="1")) == ["known"]
    assert sorted(_fps(base, _parse())) == ["empty", "known", "nul"]


def test_docs_keeps_rows_with_a_folder_or_a_speculative_folder(base: Path) -> None:
    seed_job(base, fingerprint="folder", prep_folder_path="companies/a")
    seed_job(base, fingerprint="spec", speculative_briefing_folder="companies/b")
    seed_job(base, fingerprint="blank", prep_folder_path="", speculative_briefing_folder="")
    seed_job(base, fingerprint="nul")
    assert sorted(_fps(base, _parse(docs="1"))) == ["folder", "spec"]


def test_filters_combine_with_the_chip_and_the_duplicate_rule(base: Path) -> None:
    seed_job(base, fingerprint="w_hit", relevance_score=3, remote_status="Remote")
    seed_job(base, fingerprint="w_miss", relevance_score=3, remote_status="Hybrid")
    seed_job(base, fingerprint="f_hit", relevance_score=6, remote_status="Remote")
    seed_job(base, fingerprint="dupe", relevance_score=3, remote_status="Remote", dupe_of="id-w_hit")
    assert _fps(base, _parse(view="weak", remote="Remote")) == ["w_hit"]
    assert sorted(_fps(base, _parse(remote="Remote"))) == ["f_hit", "w_hit"]


# ── Sort ──────────────────────────────────────────────────────────────────────


def test_every_sort_is_total_and_ends_on_the_id(base: Path) -> None:
    for fp in ("t1", "t2", "t3"):
        seed_job(
            base,
            fingerprint=fp,
            company="Lakeside Supply",
            title="Same Title",
            relevance_score=7,
            created_at="2026-11-01T10:00:00",
            stage_updated="2026-11-02 10:00:00",
        )
    for sort in all_jobs.SORTS:
        state = _parse(sort=sort)
        first, second = _fps(base, state), _fps(base, state)
        assert first == second
        assert first == ["t3", "t2", "t1"], sort  # the id (id-t<N>) is the last key, descending
    assert all_jobs.SORTS.keys() == {"best", "found", "posted", "company", "changed", "applied"}


def test_best_puts_null_scores_last(base: Path) -> None:
    seed_job(base, fingerprint="nul", relevance_score=None, created_at="2026-11-05T10:00:00")
    seed_job(base, fingerprint="lo", relevance_score=3, created_at="2026-11-01T10:00:00")
    seed_job(base, fingerprint="hi", relevance_score=9, created_at="2026-11-02T10:00:00")
    assert _fps(base, _parse(sort="best")) == ["hi", "lo", "nul"]


def test_applied_puts_never_applied_last(base: Path) -> None:
    old = seed_job(base, fingerprint="old", stage="applied")
    add_stage(base, old, "applied", at="2026-10-01 09:00:00", old="scored")
    new = seed_job(base, fingerprint="new", stage="applied")
    add_stage(base, new, "applied", at="2026-11-01 09:00:00", old="scored")
    seed_job(base, fingerprint="never", stage="scored")
    assert _fps(base, _parse(sort="applied")) == ["new", "old", "never"]


def test_found_and_company_and_changed_orders(base: Path) -> None:
    seed_job(
        base, fingerprint="b", company="beta Co", created_at="2026-11-02T10:00:00", stage_updated="2026-11-09 10:00:00"
    )
    seed_job(base, fingerprint="a", company="  Alpha Co", created_at="2026-11-03 10:00:00", stage_updated=None)
    seed_job(
        base, fingerprint="c", company="Gamma Co", created_at="2026-11-01T10:00:00", stage_updated="2026-11-04 10:00:00"
    )
    assert _fps(base, _parse(sort="found")) == ["a", "b", "c"]
    assert _fps(base, _parse(sort="company")) == ["a", "b", "c"]
    # a: no stage_updated, so its found date (11-03) stands in; b: 11-09; c: 11-04.
    assert _fps(base, _parse(sort="changed")) == ["b", "c", "a"]


def test_the_default_sort_per_view_follows_d2() -> None:
    expect = {
        "best": ["new", "fair", "weak"],
        "found": ["check", "all", "archived"],
        "changed": ["ready", "researching", "later", "backup", "you-passed", "they-passed", "withdrew"],
        "applied": ["applied", "interviewing", "offer"],
    }
    for sort, views in expect.items():
        for view in views:
            assert ListState.parse({"view": view}).effective_sort == sort, view
    assert {v for vs in expect.values() for v in vs} == {v.id for v in all_jobs.VIEWS}
    assert ListState.parse({"view": "new", "sort": "company"}).effective_sort == "company"


def test_with_no_sort_a_view_uses_its_default_order(base: Path) -> None:
    seed_job(base, fingerprint="lo_new", relevance_score=5, created_at="2026-11-09T10:00:00")
    seed_job(base, fingerprint="hi_old", relevance_score=6, created_at="2026-11-01T10:00:00")
    assert _fps(base, _parse(view="fair")) == ["hi_old", "lo_new"]  # best first
    assert _fps(base, _parse(view="fair", sort="found")) == ["lo_new", "hi_old"]


# ── Paging ────────────────────────────────────────────────────────────────────


def _seed_many(base: Path, n: int) -> None:
    for i in range(n):
        seed_job(base, fingerprint=f"p{i:03d}", title=f"Coordinator {i}", created_at=f"2026-11-01T10:{i % 60:02d}:00")


def test_a_51st_matching_row_gives_a_full_page_and_has_more(base: Path) -> None:
    _seed_many(base, 51)
    conn = _conn(base)
    try:
        rows, has_more = all_jobs.list_query(conn, _parse(), frozenset(), 0)
        assert len(rows) == 50
        assert has_more is True
        rows2, more2 = all_jobs.list_query(conn, _parse(), frozenset(), 50)
        assert len(rows2) == 1
        assert more2 is False
        assert {r["fingerprint"] for r in rows}.isdisjoint(r["fingerprint"] for r in rows2)
    finally:
        conn.close()


def test_exactly_fifty_rows_have_no_more(base: Path) -> None:
    _seed_many(base, 50)
    conn = _conn(base)
    try:
        rows, has_more = all_jobs.list_query(conn, _parse(), frozenset(), 0)
        assert len(rows) == 50
        assert has_more is False
    finally:
        conn.close()


def test_a_row_carries_what_the_row_model_reads_and_not_the_posting(base: Path) -> None:
    job = seed_job(base, fingerprint="one", stage="applied", raw_jd_text="x" * 123)
    add_stage(base, job, "applied", at="2026-11-10 09:00:00", old="scored")
    conn = _conn(base)
    try:
        rows, _ = all_jobs.list_query(conn, _parse(), frozenset(), 0)
    finally:
        conn.close()
    row = rows[0]
    assert row["jd_len"] == 123
    assert row["applied_at"] == "2026-11-10 09:00:00"
    assert row["set_aside"] == 0
    assert "raw_jd_text" not in row.keys()
    assert {"fingerprint", "id", "title", "company", "stage", "relevance_score", "synthetic", "dupe_of"} <= set(
        row.keys()
    )


# ── Counts honour the state ───────────────────────────────────────────────────


def test_counts_honour_the_search_and_filters_but_not_the_view(base: Path) -> None:
    seed_job(base, fingerprint="w_dock", title="Dock Lead", relevance_score=3)
    seed_job(base, fingerprint="w_plan", title="Planner", relevance_score=3)
    seed_job(base, fingerprint="f_dock", title="Dock Planner", relevance_score=6)
    seed_job(base, fingerprint="a_dock", title="Dock Clerk", stage="withdrawn")
    conn = _conn(base)
    try:
        everything = all_jobs.counts(conn)
        searched = all_jobs.counts(conn, _parse(q="dock"))
        searched_in_view = all_jobs.counts(conn, _parse(q="dock", view="weak"))
        filtered = all_jobs.counts(conn, _parse(match="fair"))
    finally:
        conn.close()
    assert everything["all"] == 4 and everything["weak"] == 2
    assert searched["all"] == 3
    assert searched["weak"] == 1
    assert searched["fair"] == 1
    assert searched["withdrew"] == 1
    assert searched == searched_in_view  # the chip's own view does not narrow the counts
    assert filtered["all"] == 1 and filtered["fair"] == 1
    assert filtered["weak"] == 0


def test_counts_without_a_state_are_unchanged(base: Path) -> None:
    seed_job(base, fingerprint="one", relevance_score=3)
    conn = _conn(base)
    try:
        assert all_jobs.counts(conn) == all_jobs.counts(conn, None)
        assert all_jobs.counts(conn, _parse())["all"] == 1
    finally:
        conn.close()


# ── Editing a state: the links the page builds (#1403, Task 5) ─────────────────

_FULL = {
    "view": "applied",
    "q": "dock",
    "sort": "company",
    "match": "strong,fair",
    "remote": "Remote,Hybrid",
    "found_from": "2026-11-02",
    "found_to": "2026-11-29",
    "applied_from": "2026-11-01",
    "applied_to": "2026-11-30",
    "people": "1",
    "docs": "1",
    "closed": "1",
    "show": "pay,people",
    "rows": "compact",
}


def test_pairs_are_the_urls_params_in_canonical_order() -> None:
    state = ListState.parse(_FULL)
    assert [k for k, _ in state.pairs()] == list(_FULL)
    assert dict(state.pairs()) == {**_FULL, "people": "1", "docs": "1"}
    assert ListState().pairs() == [("view", "all")]


def test_with_changes_only_the_named_fields() -> None:
    state = ListState.parse({"view": "all", "q": "dock", "show": "pay"})
    moved = state.with_(view="new")
    assert moved.url() == "/jobs/?view=new&q=dock&show=pay"
    assert state.view == "all"  # frozen: the original is untouched
    assert state.with_(sort="company").url() == "/jobs/?view=all&q=dock&sort=company&show=pay"


@pytest.mark.parametrize(
    ("key", "gone"),
    [
        ("q", "q=dock"),
        ("match", "match=strong,fair"),
        ("remote", "remote=Remote,Hybrid"),
        ("found_from", "found_from=2026-11-02"),
        ("found_to", "found_to=2026-11-29"),
        ("applied_from", "applied_from=2026-11-01"),
        ("applied_to", "applied_to=2026-11-30"),
        ("people", "people=1"),
        ("docs", "docs=1"),
        ("closed", "closed=1"),
    ],
)
def test_without_drops_only_its_own_key(key: str, gone: str) -> None:
    state = ListState.parse(_FULL)
    other = {p for p in state.url().split("?", 1)[1].split("&")} - {gone}
    result = state.without(key)
    assert gone not in result.url()
    assert set(result.url().split("?", 1)[1].split("&")) == other


def test_without_one_pick_keeps_the_other_picks() -> None:
    state = ListState.parse({"match": "strong,good,weak", "remote": "Remote,Hybrid"})
    assert state.without("match", "good").match == ("strong", "weak")
    assert state.without("match", "good").remote == ("Remote", "Hybrid")
    assert state.without("remote", "Remote").remote == ("Hybrid",)
    assert state.without("match", "strong").without("match", "good").without("match", "weak").match == ()


def test_cleared_drops_the_search_and_filters_and_keeps_the_view_the_row_choices_and_nothing_else() -> None:
    state = ListState.parse(_FULL)
    assert state.cleared().url() == "/jobs/?view=applied&show=pay,people&rows=compact"
    # A show the URL never named stays unnamed (the saved choice still applies).
    assert ListState.parse({"view": "new", "q": "x"}).cleared().url() == "/jobs/?view=new"
    assert ListState.parse({"view": "new", "q": "x", "show": ""}).cleared().url() == "/jobs/?view=new&show="


def test_active_filters_name_each_filter_in_words_with_its_removal() -> None:
    state = ListState.parse(
        {
            "q": "dock",
            "match": "strong,weak",
            "remote": "Hybrid",
            "found_from": "2026-03-03",
            "found_to": "2026-03-09",
            "applied_from": "2026-03-04",
            "applied_to": "2026-03-10",
            "people": "1",
            "docs": "1",
            "closed": "1",
            "sort": "company",
            "show": "pay",
        }
    )
    active = all_jobs.active_filters(state, today=date(2026, 3, 12))
    assert [label for label, _ in active] == [
        "Search: dock",
        "Strong match",
        "Weak match",
        "Hybrid",
        "Found from Mar 3",
        "Found until Mar 9",
        "Applied from Mar 4",
        "Applied until Mar 10",
        "People you know",
        "Has documents",
        "Posting closed",
    ]
    by_label = dict(active)
    # Each removal link lacks only its own filter; sort and show stay.
    assert "q=dock" not in by_label["Search: dock"].url()
    assert "match=weak" in by_label["Strong match"].url()
    assert "strong" not in by_label["Strong match"].url()
    assert "sort=company" in by_label["Strong match"].url()
    assert "show=pay" in by_label["Strong match"].url()
    assert ListState().with_(view="all").url() == "/jobs/?view=all"
    assert all_jobs.active_filters(ListState(), today=date(2026, 3, 12)) == []
    # A date from another year names the year, as everywhere else.
    old = all_jobs.active_filters(ListState.parse({"found_from": "2025-12-30"}), today=date(2026, 3, 12))
    assert [label for label, _ in old] == ["Found from Dec 30, 2025"]
