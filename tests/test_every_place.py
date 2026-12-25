"""Every place a board lists for a job (#1637).

The first place stays in ``jobs.location``, letter for letter, because the fingerprint is made from
it. The others go in ``jobs.other_locations``. The first half of this file is about the promise that
matters most: no job someone already has comes in again, and no stored row changes.
"""

from __future__ import annotations

import ast
import re
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from findajob import location_gate, places, scoring, title_rule_audit
from findajob.cleaning import fingerprint, loose_fingerprint
from findajob.db.migrate import apply_pending
from findajob.fetchers.adapters.ashby import AshbyAdapter
from findajob.fetchers.adapters.gem import GemAdapter
from findajob.fetchers.adapters.lever import LeverAdapter
from findajob.fetchers.adapters.workday_cxs import WorkdayCXSAdapter
from findajob.location_gate import parse_targets
from findajob.scorer_prefilter import passes_after_title, prefilter_score
from findajob.triage import null_score_retry
from tests.conftest import init_test_db
from tests.fixtures._historical_schema_shapes import _apply_files_through
from tests.job_page_seed import client_for, make_base, seed_job
from tests.plain_copy import assert_plain, visible_text
from tests.test_triage_title_rule_audit import GOOD, Harness

SRC = Path(places.__file__).parent
JD = "A usable description of the work. " * 10
STAGES = (
    "discovered",
    "scored",
    "manual_review",
    "prep_in_progress",
    "briefing_ready",
    "materials_drafted",
    "waitlisted",
    "applied",
    "response_received",
    "interview",
    "offer",
    "rejected",
    "not_selected",
    "withdrawn",
    "withdrawn_fallback",
)
STATES = (*STAGES, "archived", "hidden_by_title", "hidden_by_place", "remote_first")


# ── no stored job comes in again ───────────────────────────────────────────────


def _first_place(state: str) -> str:
    return "Remote" if state == "remote_first" else "London, UK"


def _listed(state: str, *, address: str = "", place: str | None = None) -> dict[str, Any]:
    """The board's row for the job stored in ``state``, now with two more places."""
    return {
        "title": f"Planner {state.replace('_', ' ')}",
        "company": "Example Corp",
        "location": _first_place(state) if place is None else place,
        "other_locations": ["New York, NY", "Paris, France"],
        "url": f"https://example.com/{state}{address}",
        "source": "ashby_json",
        "description": JD,
    }


@pytest.fixture()
def search(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Harness:
    """A search run over a database with one job in every state a user can leave one in."""
    h = Harness(tmp_path, monkeypatch)
    conn = sqlite3.connect(h.db)
    conn.execute("DELETE FROM jobs")
    for state in STATES:
        row = _listed(state)
        stage = state if state in STAGES else "scored"
        conn.execute(
            "INSERT INTO jobs (id, fingerprint, loose_fingerprint, url, title, company, location, source, "
            "raw_jd_text, stage, stage_updated, relevance_score, scored_by, archived_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'ashby_json', ?, ?, '2026-01-01T00:00:00', ?, ?, ?)",
            (
                state,
                fingerprint(row["title"], row["company"], row["location"]),
                loose_fingerprint(row["title"], row["company"]),
                row["url"],
                row["title"],
                row["company"],
                row["location"],
                JD,
                stage,
                {"hidden_by_title": 1, "hidden_by_place": 2}.get(state, 8),
                {"hidden_by_title": "prefilter_stage1", "hidden_by_place": "prefilter_location"}.get(state, "llm"),
                "2026-01-02T00:00:00" if state == "archived" else None,
            ),
        )
    conn.commit()
    conn.close()
    monkeypatch.setattr(h.orchestrator, "score_job", lambda *a, **kw: (dict(GOOD), 5, None))
    return h


def _jobs(h: Harness) -> list[tuple]:
    conn = sqlite3.connect(h.db)
    try:
        return conn.execute("SELECT * FROM jobs ORDER BY id").fetchall()
    finally:
        conn.close()


def _run(h: Harness, monkeypatch: pytest.MonkeyPatch, rows: list[dict]) -> None:
    adapter = SimpleNamespace(name="fake", fetch=lambda queries: rows)
    monkeypatch.setattr(h.orchestrator, "iter_configured_adapters", lambda: iter([adapter]))
    h.run()


@pytest.mark.parametrize("address", ["", "?posted=again"], ids=["same address", "new address"])
def test_a_search_adds_no_stored_job_again_and_changes_no_row(search, monkeypatch, address) -> None:
    before = _jobs(search)
    assert len(before) == len(STATES)
    _run(search, monkeypatch, [_listed(s, address=address) for s in STATES])
    assert _jobs(search) == before


def test_a_board_that_changes_its_first_place_adds_nothing_and_changes_no_row(search, monkeypatch) -> None:
    """The fingerprint then differs, as it did before #1637, and the address finds the stored job."""
    before = _jobs(search)
    _run(search, monkeypatch, [_listed(s, place="Paris, France") for s in STATES])
    assert _jobs(search) == before


def test_the_check_above_goes_red_when_the_place_text_gets_longer(search, monkeypatch) -> None:
    """The rejected design: with every place in ``location``, a job with a new address comes in again."""
    longer = "London, UK; New York, NY; Paris, France"
    _run(search, monkeypatch, [_listed(s, address="?posted=again", place=longer) for s in STATES])
    # Only the job whose stored place is broad ("Remote") is still recognised, by title and company.
    assert len(_jobs(search)) == 2 * len(STATES) - 1


def test_a_broad_first_place_still_matches_a_copy_from_another_source(search, monkeypatch) -> None:
    before = _jobs(search)
    _run(search, monkeypatch, [_listed("applied", address="?src=other", place="Remote")])
    assert _jobs(search) == before


def test_a_new_job_is_stored_with_its_other_places_and_the_same_fingerprint(search, monkeypatch) -> None:
    calls: list[tuple[tuple, dict]] = []

    def score(*args: Any, **kw: Any):
        calls.append((args, kw))
        return dict(GOOD), 5, None

    monkeypatch.setattr(search.orchestrator, "score_job", score)
    _run(search, monkeypatch, [_listed("brand_new")])
    conn = sqlite3.connect(search.db)
    [row] = conn.execute(
        "SELECT location, other_locations, fingerprint FROM jobs WHERE title = 'Planner brand new'"
    ).fetchall()
    conn.close()
    assert row == (
        "London, UK",
        "New York, NY\nParis, France",
        fingerprint("Planner brand new", "Example Corp", "London, UK"),
    )
    [(args, kw)] = calls
    assert args[2] == "London, UK" and kw == {"other_locations": "New York, NY\nParis, France"}


def test_a_broken_character_in_a_place_does_not_stop_the_search(search, monkeypatch) -> None:
    job = {**_listed("brand_new"), "other_locations": ["Paris \ud83d", "\ud83d", "New York, NY"]}
    _run(search, monkeypatch, [job])
    conn = sqlite3.connect(search.db)
    found = conn.execute("SELECT other_locations FROM jobs WHERE title = 'Planner brand new'").fetchall()
    conn.close()
    assert found == [("Paris\nNew York, NY",)]


def test_the_migration_leaves_every_stored_value_alone(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "old.db")
    _apply_files_through(conn, 34)
    for i, stage in enumerate(STAGES):
        conn.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, location, source, stage) "
            "VALUES (?, ?, 'https://example.com/x', 'Planner', 'Example Corp', 'London, UK', 'manual', ?)",
            (f"j{i}", f"fp{i}", stage),
        )
    conn.commit()
    names = [r[1] for r in conn.execute("PRAGMA table_info(jobs)")]
    before = conn.execute(f"SELECT {', '.join(names)} FROM jobs ORDER BY id").fetchall()
    apply_pending(conn)
    assert conn.execute(f"SELECT {', '.join(names)} FROM jobs ORDER BY id").fetchall() == before
    assert conn.execute("SELECT DISTINCT other_locations FROM jobs").fetchall() == [(None,)]
    conn.close()


def _function(path: str, name: str) -> str:
    source = (SRC / path).read_text()
    [node] = [n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.FunctionDef) and n.name == name]
    return ast.get_source_segment(source, node) or ""


def test_no_code_that_recognises_a_job_reads_the_other_places() -> None:
    for path in ("cleaning.py", "posting_checks.py", "ingest.py", "triage/company_waits.py", "speculative/approver.py"):
        assert "other_locations" not in (SRC / path).read_text(), path
    for name in ("_existing_job", "_buffer_duplicate", "_resolve_degenerate_linkedin_title"):
        assert "other_locations" not in _function("triage/orchestrator.py", name), name
    backfill = Path(__file__).parent.parent / "scripts" / "backfill_linkedin_titles.py"
    assert "other_locations" not in backfill.read_text()


# ── what is stored ─────────────────────────────────────────────────────────────


def test_pack_drops_blanks_repeats_and_the_first_place() -> None:
    others = ["London, UK", " new york,  NY ", "", None, 7, "New York, NY", "Paris\nFrance", "LONDON, uk"]
    assert places.pack("London, UK", others) == "new york, NY\nParis France"
    assert places.pack("London, UK", ["London, UK"]) is None
    assert places.pack("London, UK", []) is None


def test_pack_caps_how_many_and_how_long() -> None:
    packed = places.pack("London", [f"{i} " + "x" * 500 for i in range(300)])
    kept = places.unpack(packed)
    assert len(kept) == places.MAX_OTHER_PLACES == 200
    assert max(len(p) for p in kept) == places.MAX_PLACE_LENGTH == 200
    assert places.is_cut(packed)


def test_a_full_list_that_fits_is_not_cut() -> None:
    names = [f"Town {i}" for i in range(places.MAX_OTHER_PLACES)]
    exact = places.pack("London", names)
    assert places.unpack(exact) == tuple(names) and not places.is_cut(exact)
    assert places.summary("London", exact) == "London and 200 more places"
    # A repeat or a blank after the last kept place leaves nothing out.
    assert not places.is_cut(places.pack("London", [*names, "Town 1", "", "London"]))
    longer = places.pack("London", [*names, "One more town"])
    assert places.is_cut(longer)
    assert places.summary("London", longer) == "London and more than 200 more places"
    assert places.others_text("London", longer).endswith("Town 199; and more")


def test_a_place_that_became_the_first_is_not_shown_twice() -> None:
    """Adding a stored job again by hand rewrites ``location`` only."""
    assert places.summary("New York, NY", "New York, NY\nParis, France") == "New York, NY and 1 more place"
    assert places.others_text("New York, NY", "New York, NY\nParis, France") == "Paris, France"


def test_summary_words() -> None:
    assert places.summary("London, UK", None) == "London, UK"
    assert places.summary("London, UK", "Paris, France") == "London, UK and 1 more place"
    assert places.summary("London, UK", "Paris, France\nNew York, NY") == "London, UK and 2 more places"
    assert places.summary("", "Paris, France\nNew York, NY") == "Paris, France and 1 more place"
    assert places.summary(None, None) == ""


# ── the four readers ───────────────────────────────────────────────────────────


@pytest.fixture()
def feeds(tmp_path: Path):
    def write(url: str) -> str:
        path = tmp_path / "feed_urls.txt"
        path.write_text(url + "\n")
        return str(path)

    return write


def _response(payload: object) -> MagicMock:
    response = MagicMock(status_code=200, headers={}, history=[])
    response.json.return_value = payload
    return response


def _both(row: dict) -> tuple[str, str | None]:
    return row["location"], places.pack(row["location"], row["other_locations"])


def _ashby(feeds, posting: dict) -> dict:
    answer = _response({"jobs": [{"title": "Planner", "jobUrl": "https://jobs.ashbyhq.com/acme/1", **posting}]})
    with patch("findajob.fetchers.adapters.ashby.requests.get", return_value=answer):
        [row] = AshbyAdapter(feed_urls_path=feeds("https://jobs.ashbyhq.com/acme")).fetch([])
    return row


def _lever(feeds, categories: dict) -> dict:
    answer = _response([{"text": "Planner", "hostedUrl": "https://jobs.lever.co/acme/1", "categories": categories}])
    with patch("findajob.fetchers.adapters.lever.requests.get", return_value=answer):
        [row] = LeverAdapter(feed_urls_path=feeds("https://jobs.lever.co/acme")).fetch([])
    return row


def _workday(feeds, info: dict) -> dict:
    listed = {"title": "Planner", "externalPath": "/job/x/Planner_1", "locationsText": "3 Locations"}
    lists = [_response({"jobPostings": [listed], "total": 1}), _response({"jobPostings": [], "total": 1})]
    module = "findajob.fetchers.adapters.workday_cxs"
    with (
        patch(f"{module}.requests.post", side_effect=lists),
        patch(f"{module}.requests.get", return_value=_response({"jobPostingInfo": {"title": "Planner", **info}})),
        patch(f"{module}.time.sleep"),
    ):
        [row] = WorkdayCXSAdapter(feed_urls_path=feeds("https://acme.wd5.myworkdayjobs.com/Careers")).fetch([])
    return row


def _gem(feeds, locations: list) -> dict:
    listing = {
        "oatsExternalJobPostings": {"jobPostings": [{"extId": "a1", "title": "Planner", "locations": []}]},
        "jobBoardExternal": {"teamDisplayName": "Acme"},
    }
    detail = {"oatsExternalJobPosting": {"title": "Planner", "locations": locations}}
    module = "findajob.fetchers.adapters.gem"
    with (
        patch(f"{module}.requests.post", side_effect=[_response([{"data": listing}]), _response([{"data": detail}])]),
        patch(f"{module}.time.sleep"),
    ):
        [row] = GemAdapter(feed_urls_path=feeds("https://jobs.gem.com/acme")).fetch([])
    return row


def test_ashby_gives_every_place(feeds) -> None:
    second = [{"location": "New York, NY", "address": {}}, {"location": {"name": "Paris, France"}}]
    row = _ashby(feeds, {"location": "London, UK", "secondaryLocations": second})
    assert _both(row) == ("London, UK", "New York, NY\nParis, France")


def test_lever_gives_every_place_and_not_the_main_one_twice(feeds) -> None:
    row = _lever(feeds, {"location": "London, UK", "allLocations": ["New York, NY", "London, UK"]})
    assert _both(row) == ("London, UK", "New York, NY")


def test_workday_gives_every_place(feeds) -> None:
    row = _workday(feeds, {"location": "London, UK", "additionalLocations": ["New York, NY", "Paris, France"]})
    assert _both(row) == ("London, UK", "New York, NY\nParis, France")


def test_gem_gives_every_place(feeds) -> None:
    row = _gem(feeds, [{"city": "London"}, {"name": "New York, NY"}, {"city": "Paris", "isRemote": True}])
    assert _both(row) == ("London", "New York, NY\nRemote")


@pytest.mark.parametrize("odd", [None, "New York, NY", 5, {"location": "x"}, [None, 5, {"location": None}]])
def test_an_odd_answer_gives_no_other_place_and_loses_no_job(feeds, odd) -> None:
    assert _both(_ashby(feeds, {"location": "London, UK", "secondaryLocations": odd})) == ("London, UK", None)
    assert _both(_lever(feeds, {"location": "London, UK", "allLocations": odd})) == ("London, UK", None)
    assert _both(_workday(feeds, {"location": "London, UK", "additionalLocations": odd})) == ("London, UK", None)


@pytest.mark.parametrize("odd", ["Paris", 5, [None, "Paris"], [None, {"city": "London"}]])
def test_an_odd_gem_answer_loses_no_job(feeds, odd) -> None:
    has_london = isinstance(odd, list) and isinstance(odd[-1], dict)
    assert _both(_gem(feeds, odd)) == ("London" if has_london else "", None)


# ── the location check ─────────────────────────────────────────────────────────


@pytest.fixture()
def new_york(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    listed = tmp_path / "target_locations.txt"
    listed.write_text("New York, NY\n")
    monkeypatch.setattr(location_gate, "_TARGET_LOCATIONS_PATH", listed)
    monkeypatch.delenv("FINDAJOB_LOCATION_GATE", raising=False)
    assert parse_targets(["New York, NY"]) is not None


@pytest.mark.parametrize(
    ("others", "hidden"),
    [
        ("", True),
        ("Paris, France", True),
        ("Paris, France\nBerlin, Germany", True),
        ("Paris, France\nNew York, NY", False),
        ("Bangalore - Remote", False),  # a place the check cannot place passes, as a first place does
    ],
)
def test_a_job_is_hidden_only_when_no_place_passes(new_york, others: str, hidden: bool) -> None:
    result, _ = prefilter_score("Planner", "Acme", True, location="London, UK", other_locations=others)
    assert (result is not None) is hidden
    if result is not None:
        assert (result["relevance_score"], result["scored_by"]) == (2, "prefilter_location")
    assert passes_after_title("Acme", "London, UK", others) is not hidden


STATES_AWAY = [f"Town {i}, AL" for i in range(300)]


@pytest.mark.parametrize("at", [34, 199, 200, 299], ids=lambda n: f"number {n + 1}")
def test_a_long_list_never_hides_a_fitting_place(new_york, at: int) -> None:
    listed = [*STATES_AWAY[:at], "New York, NY", *STATES_AWAY[at:299]]
    stored = places.pack("London, UK", listed) or ""
    assert prefilter_score("Planner", "Acme", True, location="London, UK", other_locations=stored) == (None, None)


@pytest.mark.parametrize("at", [34, 199], ids=lambda n: f"number {n + 1}")
def test_a_fitting_place_in_a_full_list_is_read(new_york, at: int) -> None:
    stored = places.pack("London, UK", [*STATES_AWAY[:at], "New York, NY", *STATES_AWAY[at:199]]) or ""
    assert not places.is_cut(stored)
    assert prefilter_score("Planner", "Acme", True, location="London, UK", other_locations=stored) == (None, None)


def test_a_boards_own_and_more_counts_as_a_cut_list(new_york) -> None:
    stored = places.pack("London, UK", ["…"]) or ""
    assert prefilter_score("Planner", "Acme", True, location="London, UK", other_locations=stored) == (None, None)
    assert (places.others_text("London, UK", stored), places.summary("London, UK", stored)) == ("", "London, UK")
    assert (
        places.others_text("London, UK", places.pack("London, UK", ["…", "Paris, France"])) == "Paris, France; and more"
    )


def test_a_fitting_place_in_a_name_that_was_cut_does_not_hide_the_job(new_york) -> None:
    stored = places.pack("London, UK", ["; ".join(["Paris, France"] * 20) + "; New York, NY"]) or ""
    assert "New York" not in stored
    assert prefilter_score("Planner", "Acme", True, location="London, UK", other_locations=stored) == (None, None)


def test_forty_places_of_which_none_fits_still_hide_the_job(new_york) -> None:
    stored = places.pack("London, UK", STATES_AWAY[:40]) or ""
    result, _ = prefilter_score("Planner", "Acme", True, location="London, UK", other_locations=stored)
    assert result is not None and result["scored_by"] == "prefilter_location"


def test_another_place_never_hides_a_job_whose_first_place_passes(new_york) -> None:
    found = prefilter_score("Planner", "Acme", True, location="New York, NY", other_locations="Paris, France")
    assert found == (None, None)


# ── the model sees every place ─────────────────────────────────────────────────


@pytest.fixture()
def prompts(new_york, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The text of each call the model gets. The call then fails, which is enough here."""
    sent: list[str] = []

    def complete(**kw: Any):
        sent.append(kw["prompt"])
        raise scoring.OpenRouterError("stop", kind="network")

    monkeypatch.setattr(scoring, "complete", complete)
    monkeypatch.setattr(scoring, "log_event", lambda *a, **kw: None)
    return sent


OTHERS = "Paris, France\nNew York, NY"
LINE = "Location: London, UK\nOther locations for this job: Paris, France; New York, NY\nJD:\n"


def test_the_model_sees_every_place(prompts) -> None:
    scoring.score_job("Planner", "Acme", "London, UK", JD, "profile", other_locations=OTHERS)
    scoring.score_job_llm("Planner", "Acme", "London, UK", JD, "profile", other_locations=OTHERS)
    assert len(prompts) == 2 and all(LINE in p for p in prompts)


def test_a_job_with_one_place_sends_the_same_text_as_before(prompts) -> None:
    scoring.score_job("Planner", "Acme", "New York, NY", JD, "profile")
    assert prompts == [
        "Evaluate this job posting for the candidate described above.\n"
        f"Job: Planner at Acme\nLocation: New York, NY\nJD:\n{JD[:6000]}"
    ]


def _db_with_one_job(tmp_path: Path, **columns: object) -> Path:
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    values = {
        "id": "j1",
        "fingerprint": "fp1",
        "url": "https://example.com/1",
        "title": "Planner",
        "company": "Acme",
        "location": "London, UK",
        "other_locations": OTHERS,
        "source": "ashby_json",
        "raw_jd_text": JD,
        **columns,
    }
    conn = sqlite3.connect(db)
    conn.execute(f"INSERT INTO jobs ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", (*values.values(),))
    conn.commit()
    conn.close()
    return db


def test_the_retry_of_a_failed_score_sends_every_place(prompts, tmp_path) -> None:
    conn = sqlite3.connect(_db_with_one_job(tmp_path, stage="manual_review", stage_updated="2999-01-01T00:00:00+00:00"))
    conn.row_factory = sqlite3.Row
    null_score_retry.score_null_manual_review_rows(conn, "profile")
    conn.close()
    assert len(prompts) == 1 and LINE in prompts[0]


def test_the_rescore_script_sends_every_place(prompts, tmp_path, monkeypatch) -> None:
    from scripts import rescore_all

    db = _db_with_one_job(tmp_path, stage="scored", scored_by="llm", relevance_score=6)
    profile = tmp_path / "profile.md"
    profile.write_text("profile")
    monkeypatch.setattr(rescore_all, "DB_PATH", str(db))
    monkeypatch.setattr(rescore_all, "PROFILE_PATH", str(profile))
    monkeypatch.setattr(sys, "argv", ["rescore_all.py"])
    rescore_all.main()
    assert len(prompts) == 1 and LINE in prompts[0]


def test_the_title_rule_check_picks_a_job_by_every_place(new_york, tmp_path) -> None:
    conn = sqlite3.connect(_db_with_one_job(tmp_path, stage="scored", scored_by="prefilter_stage1", relevance_score=1))
    [cand] = title_rule_audit.find_candidates(conn, ["j1"], [("other", "planner")], [])
    assert (cand.location, cand.other_locations) == ("London, UK", OTHERS)
    conn.execute("UPDATE jobs SET other_locations = 'Paris, France'")
    assert title_rule_audit.find_candidates(conn, ["j1"], [("other", "planner")], []) == []
    conn.close()


def test_the_title_rule_check_passes_the_places_to_the_model() -> None:
    assert "other_locations=cand.other_locations" in _function("title_rule_audit.py", "run_audit")


# ── the pages ──────────────────────────────────────────────────────────────────


ALL_JOBS = "/jobs/?show=place"  # the Location line on All jobs is off until the user picks it


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


def _seed(base: Path, others: str | None, **kw: object) -> None:
    seed_job(base, fingerprint="fp1", location="London, UK", raw_jd_text=JD, **kw)
    conn = sqlite3.connect(base / "pipeline.db")
    conn.execute("UPDATE jobs SET other_locations = ? WHERE fingerprint = 'fp1'", (others,))
    conn.commit()
    conn.close()


def test_the_pages_say_how_many_places(base: Path) -> None:
    _seed(base, "New York, NY\nParis, France")
    client = client_for(base)
    for url in (ALL_JOBS, "/decide/", "/jobs/fp1/"):
        html = client.get(url).text
        assert_plain(html)
        assert "London, UK and 2 more places" in visible_text(html), url
        assert ("Also open in: New York, NY; Paris, France" in visible_text(html)) is (url == "/jobs/fp1/")


def test_a_job_with_one_place_looks_as_before(base: Path) -> None:
    _seed(base, None)
    client = client_for(base)
    for url in (ALL_JOBS, "/decide/", "/jobs/fp1/"):
        text = visible_text(client.get(url).text)
        assert "London, UK" in text and "more place" not in text and "Also open in" not in text, url


def test_search_finds_a_job_by_another_place(base: Path) -> None:
    _seed(base, "New York, NY\nParis, France")
    client = client_for(base)
    assert "/jobs/fp1/" in client.get("/jobs/?q=paris").text
    assert "/jobs/fp1/" not in client.get("/jobs/?q=berlin").text


def test_a_place_from_a_board_is_escaped(base: Path) -> None:
    seed_job(base, fingerprint="fp1", location="", raw_jd_text=JD)
    conn = sqlite3.connect(base / "pipeline.db")
    conn.execute("UPDATE jobs SET other_locations = '<script>alert(1)</script>' || char(10) || '<b>Paris</b>'")
    conn.commit()
    conn.close()
    client = client_for(base)
    for url in (ALL_JOBS, "/decide/", "/jobs/fp1/"):
        html = client.get(url).text
        assert "&lt;script&gt;alert(1)" in html, url
        assert not re.search(r"<script>alert|<b>Paris", html), url
