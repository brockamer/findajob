"""With no places listed, the free location check uses the place the searches use: the US (#1475).

It runs only while the searches surely run in the US, and the page for the places file asks the check
itself, so it never claims a check that is off.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from findajob import location_gate, scoring, search_settings
from findajob.fetchers.adapters import _locations
from findajob.location_gate import load_targets
from findajob.paths import load_env
from findajob.scorer_prefilter import passes_after_title, prefilter_score
from tests.conftest import init_test_db
from tests.plain_copy import assert_plain, visible_text

# The agreed words, written out so a change to one of them fails here.
RUNS = (
    "No places are listed, so findajob looks for jobs across the whole United States. Jobs that are clearly in "
    "another country go under Weak matches in All jobs, and judging them costs nothing. To look somewhere else, "
    "list your places here, one per line. If you want jobs from every country, ask the person who runs your "
    "findajob to turn the location check off."
)
NOT_RUNNING = "No places listed. List the places where you can work, one per line."
JOB_NOTE = "This job is outside the United States, which findajob uses because no places are listed."

JD = "Coordinate weekly deliveries across two warehouses and lead the operations team. " * 8
PAGE = "/config/files/config/target_locations.txt"


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("config", "data", "companies"):
        (tmp_path / name).mkdir()
    monkeypatch.setattr(location_gate, "_TARGET_LOCATIONS_PATH", tmp_path / "config" / "target_locations.txt")
    monkeypatch.setattr(search_settings, "_SETTINGS_PATH", tmp_path / "config" / "search_settings.yaml")
    search_settings._reset_cache()
    return tmp_path


def _write(name: str, text: str) -> Callable[[Path], None]:
    def write(base: Path) -> None:
        (base / name).write_text(text)

    return write


EMPTY: dict[str, Callable[[Path], None]] = {
    "no file": lambda base: None,
    "empty file": _write("config/target_locations.txt", ""),
    "only comments": _write("config/target_locations.txt", "# where I can work\n\n  # Remote\n"),
}
OFF: dict[str, Callable[[Path], None]] = {
    "another country": _write("config/search_settings.yaml", "search:\n  country: de\n"),
    "unreadable settings": _write("config/search_settings.yaml", "search: [unclosed\n"),
    "a wrongly written country": _write("config/search_settings.yaml", "search:\n  country: Germany\n"),
}
no_places = pytest.mark.parametrize("empty", EMPTY.values(), ids=EMPTY)


# ── the check ────────────────────────────────────────────────────────────────


@no_places
@pytest.mark.parametrize("location", ["Singapore", "Berlin, Germany", "Remote - India", "Toronto, Canada", "EMEA"])
def test_a_job_in_another_country_is_judged_for_free(base: Path, empty: Callable[[Path], None], location: str) -> None:
    empty(base)
    result, reason = prefilter_score("Product Manager", "Acme", True, location=location)
    assert result is not None
    assert (result["relevance_score"], result["score_flag_reason"], result["scored_by"]) == (
        2,
        "location_mismatch",
        "prefilter_location",
    )
    assert result["strengths_alignment"] == JOB_NOTE
    assert reason is not None and reason.endswith(
        "outside the United States, which findajob uses because no places are listed"
    )
    assert passes_after_title("Acme", location) is False


@no_places
@pytest.mark.parametrize(
    "location", ["Austin, TX", "California", "United States", "Remote", "Dublin", "See posting", "", "Worldwide"]
)
def test_us_and_unknown_places_go_on_to_the_model(base: Path, empty: Callable[[Path], None], location: str) -> None:
    empty(base)
    assert prefilter_score("Product Manager", "Acme", True, location=location) == (None, None)


MIXED = [
    "San Francisco or London, United Kingdom",
    "Vancouver, Canada / Springfield",
    "NYC / Toronto, Canada",
    "Springfield and Berlin, Germany",
    "Springfield & Berlin, Germany",
    "Berlin, Germany; Springfield",
    "Berlin, Germany | Springfield",
    "Berlin, Germany\nSpringfield",
    "London, United Kingdom + 2 more",
    "London, United Kingdom, Springfield",
    "Springfield or London, United Kingdom",
    # A clear US city, whatever separates it from the foreign place.
    "San Francisco, London, UK",
    "Seattle - Vancouver, Canada",
    "SF (or London, UK)",
    "St. Louis, London, UK",
    "Saint Louis, London, UK",
    "S.F., London, UK",
    "N.Y.C. - London, UK",
    "San Francisco Bay Area, London, UK",
    "Greater Chicago Area, Toronto, Canada",
    "New York or London, UK",
    "Austin, TX; London, UK",
]


@pytest.mark.parametrize("location", MIXED)
def test_a_job_that_may_also_be_in_the_us_goes_on_to_the_model(base: Path, location: str) -> None:
    assert prefilter_score("Product Manager", "Acme", True, location=location) == (None, None)


@pytest.mark.parametrize(
    "location",
    [
        "Remote / Canada",
        "Hybrid - Berlin, Germany",
        "On-site or Remote, Germany",
        "Berlin, Germany; Paris, France",
        "Germany, Berlin",
        "India - Bangalore",
        "Toronto, Ontario, Canada",
        "Bengaluru, Karnataka, India",
        "Portland, Dorset, United Kingdom",
        "Isfahan, Iran",
        "Shenzhen, Greater Bay Area, China",
        "Phoenix, Mauritius",
        "San Antonio, Chile",
        "Cambridge, England, United Kingdom",
        "London, England, United Kingdom (Hybrid)",
        "Seoul, South Korea",
    ],
)
def test_a_job_only_in_other_countries_does_not(base: Path, location: str) -> None:
    result, _ = prefilter_score("Product Manager", "Acme", True, location=location)
    assert result is not None and result["scored_by"] == "prefilter_location"


def test_listed_places_judge_a_mixed_posting_as_before(base: Path) -> None:
    (base / "config" / "target_locations.txt").write_text("United States\n")
    for location in ("Vancouver, Canada / Springfield", "San Francisco, London, UK"):
        result, _ = prefilter_score("Product Manager", "Acme", True, location=location)
        assert result is not None and result["scored_by"] == "prefilter_location"


@pytest.mark.parametrize("off", OFF.values(), ids=OFF)
def test_the_check_stays_off(base: Path, off: Callable[[Path], None]) -> None:
    off(base)
    assert load_targets() is None
    assert prefilter_score("Product Manager", "Acme", True, location="Berlin, Germany") == (None, None)


def test_the_switch_turns_it_off(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINDAJOB_LOCATION_GATE", "off")
    assert load_targets() is None


@pytest.mark.parametrize("off", OFF.values(), ids=OFF)
def test_listed_places_are_checked_whatever_the_search_country(base: Path, off: Callable[[Path], None]) -> None:
    off(base)
    (base / "config" / "target_locations.txt").write_text("Denver, CO\n")
    targets = load_targets()
    assert targets is not None and targets.assumed is False


def test_the_searches_and_the_check_share_one_default(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_locations, "BASE", str(base))
    targets = load_targets()
    assert targets is not None
    assert _locations.read_target_locations() == list(targets.lines) == ["United States"]
    assert _locations.DEFAULT_TARGETS == location_gate.DEFAULT_TARGETS


@no_places
def test_the_model_reads_the_same_words_as_before(
    base: Path, empty: Callable[[Path], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    empty(base)
    sent: dict[str, str] = {}

    def complete(**kwargs: str) -> SimpleNamespace:
        sent.update(kwargs)
        raise RuntimeError("stop here")

    monkeypatch.setattr(scoring, "complete", complete)
    try:
        scoring.score_job("Product Manager", "Acme", "Boulder, CO", JD, "PROFILE TEXT")
    except RuntimeError:
        pass
    assert sent["cached_prefix"] == "CANDIDATE PROFILE:\nPROFILE TEXT\n\n\n---\n\n"
    assert sent["prompt"] == (
        "Evaluate this job posting for the candidate described above.\n"
        "Job: Product Manager at Acme\n"
        "Location: Boulder, CO\n"
        f"JD:\n{JD[:6000]}"
    )


# ── a whole search run ───────────────────────────────────────────────────────


def test_a_run_judges_the_new_job_and_leaves_the_judged_one(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from findajob.triage import orchestrator

    def posting(n: int) -> dict[str, str]:
        return {
            "title": f"Product Manager {n}",
            "company": f"Acme {n}",
            "location": "Berlin, Germany",
            "url": f"https://example.com/job{n}",
            "source": "manual",
        }

    class _Adapter:
        name = "fake"

        def fetch(self, _queries: list[str]) -> list[dict[str, str]]:
            return [posting(1), posting(2)]

    db = base / "pipeline.db"
    init_test_db(db)
    (base / "data" / ".onboarding-complete").write_text("2026-01-01T00:00:00Z\n")
    (base / "profile.md").write_text("Test candidate profile.\n")
    old = posting(1)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, location, source, stage, relevance_score, "
            "scored_by, strengths_alignment, raw_jd_text) "
            "VALUES ('old', 'old', ?, ?, ?, ?, 'manual', 'scored', 8, 'llm', 'A strong fit.', ?)",
            (old["url"], old["title"], old["company"], old["location"], JD),
        )
    monkeypatch.setattr(orchestrator, "BASE", str(base))
    monkeypatch.setattr(orchestrator, "DB_PATH", str(db))
    monkeypatch.setattr(orchestrator, "PROFILE_PATH", str(base / "profile.md"))
    monkeypatch.setattr(orchestrator, "iter_configured_adapters", lambda: iter([_Adapter()]))
    monkeypatch.setattr(orchestrator, "fetch_jd", lambda job: JD)
    monkeypatch.setattr(orchestrator, "find_contacts", lambda company: [])

    def no_model(**_kwargs: object) -> None:
        raise AssertionError("a job in another country must not reach the model")

    monkeypatch.setattr(scoring, "complete", no_model)

    orchestrator.main()

    with sqlite3.connect(db) as conn:
        rows = conn.execute(
            "SELECT title, stage, relevance_score, scored_by, strengths_alignment FROM jobs ORDER BY title"
        ).fetchall()
        spent = conn.execute("SELECT SUM(cost_usd) FROM cost_log WHERE operation='score'").fetchone()[0]
    assert rows == [
        ("Product Manager 1", "scored", 8, "llm", "A strong fit."),
        ("Product Manager 2", "scored", 2, "prefilter_location", JOB_NOTE),
    ]
    assert spent == 0


# ── the page ─────────────────────────────────────────────────────────────────


@pytest.fixture()
def client(base: Path) -> TestClient:
    from findajob.onboarding import mark_complete
    from findajob.web.app import create_app

    init_test_db(base / "pipeline.db")
    mark_complete(base)
    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app, headers={"HX-Request": "true"})


def _page(client: TestClient) -> str:
    answer = client.get(PAGE)
    assert answer.status_code == 200
    return visible_text(answer.text)


@no_places
def test_the_page_says_the_check_runs(client: TestClient, base: Path, empty: Callable[[Path], None]) -> None:
    empty(base)
    text = _page(client)
    assert RUNS in text
    assert NOT_RUNNING not in text


OFF_ON_THE_PAGE = {**OFF, "the switch in the settings file": _write("data/.env", "FINDAJOB_LOCATION_GATE=off\n")}


@pytest.mark.parametrize("off", OFF_ON_THE_PAGE.values(), ids=OFF_ON_THE_PAGE)
def test_the_page_claims_no_check_that_is_off(client: TestClient, base: Path, off: Callable[[Path], None]) -> None:
    """The settings file changed after this process started: the next search reads it, so the page does too."""
    off(base)
    text = _page(client)
    assert NOT_RUNNING in text
    assert "United States" not in text


def test_the_page_follows_the_switch_of_its_own_process(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINDAJOB_LOCATION_GATE", "off")
    assert NOT_RUNNING in _page(client)


@pytest.mark.parametrize(
    ("process", "file", "expected"),
    [("off", "on", RUNS), ("off", "", RUNS), ("on", "off", NOT_RUNNING), ("off", None, NOT_RUNNING)],
)
def test_the_settings_file_wins_over_the_process_as_in_a_search(
    client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch, process: str, file: str | None, expected: str
) -> None:
    monkeypatch.setenv("FINDAJOB_LOCATION_GATE", process)
    env = base / "data" / ".env"
    env.write_text("NTFY_TOPIC=\n" if file is None else f"FINDAJOB_LOCATION_GATE={file}\n")
    assert expected in _page(client)
    monkeypatch.setattr(os, "environ", dict(os.environ))
    load_env(str(env))  # what a search does first
    assert (load_targets() is not None) is (expected == RUNS)


def test_a_settings_file_that_cannot_be_read_claims_nothing(client: TestClient, base: Path) -> None:
    (base / "data" / ".env").write_bytes(b"FINDAJOB_LOCATION_GATE=\xff\n")
    assert NOT_RUNNING in _page(client)


def test_the_page_says_nothing_when_places_are_listed(client: TestClient, base: Path) -> None:
    (base / "config" / "target_locations.txt").write_text("Denver, CO\n")
    text = _page(client)
    assert "No places" not in text


def test_another_file_has_no_note(client: TestClient) -> None:
    assert "places-note" not in client.get("/config/files/config/jsearch_queries.txt").text
    saved = client.post("/config/files/config/jsearch_queries.txt", data={"content": "operations manager\n"})
    assert saved.status_code == 200
    assert "places-note" not in saved.text


def test_saving_changes_the_note_at_once(client: TestClient) -> None:
    listed = client.post(PAGE, data={"content": "Denver, CO\n"}).text
    assert 'id="places-note" hx-swap-oob="true"' in listed
    assert "No places" not in listed
    emptied = client.post(PAGE, data={"content": "# none\n"}).text
    assert RUNS in visible_text(emptied)


@pytest.mark.parametrize("words", [RUNS, NOT_RUNNING, JOB_NOTE])
def test_the_words_are_plain(words: str) -> None:
    assert_plain(words)


def test_the_page_uses_the_names_the_app_shows() -> None:
    from findajob.web.all_jobs import VIEWS
    from findajob.web.nav import NAV_ITEMS

    assert "Weak matches" in {view.label for view in VIEWS}
    assert "All jobs" in {item.label for item in NAV_ITEMS}
