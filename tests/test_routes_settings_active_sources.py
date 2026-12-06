"""Tests for GET + POST /settings/active-sources/ + dashboard banner (#603).

Covers:
- GET renders the registry as checkboxes, pre-checked from current state
- POST persists the selection atomically to config/active_sources.txt
- POST validates submitted names against REGISTERED_ADAPTERS
- Dashboard banner appears when file absent + no dismissed cookie
- Banner suppressed when file present OR cookie set

The settings route mirrors the established `/settings/reject-reasons/`
pattern (#490). Tests use the same fixture shape as
`tests/test_settings_reject_reasons.py`.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob.fetchers.adapters import registry
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from tests.conftest import init_test_db


@pytest.fixture
def active_sources_path(tmp_path: Path) -> Path:
    """Tmp location for config/active_sources.txt — file does NOT exist yet
    so tests can choose to write it or not. Routes resolve via
    `_active_sources_path()`; we monkeypatch that in `client` fixture."""
    return tmp_path / "config" / "active_sources.txt"


@pytest.fixture
def client(tmp_path: Path, active_sources_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    # Create config/ dir but leave active_sources.txt unwritten — tests opt in.
    active_sources_path.parent.mkdir(parents=True, exist_ok=True)

    # Point registry._active_sources_path() at our tmp file.
    monkeypatch.setattr(registry, "_active_sources_path", lambda: active_sources_path)
    # Point _onboarding_complete_path() at a tmp path that does not exist (#681) — without
    # this, tests run in the "active_sources.txt absent + sentinel present" cell on
    # any environment where BASE/data/.onboarding-complete exists, which would flip
    # several banner/render expectations. Tests for that cell write this file; the
    # mark_complete() call below writes the app's own sentinel, a different file.
    monkeypatch.setattr(registry, "_onboarding_complete_path", lambda: tmp_path / "registry-sentinel")

    # pipeline.db schema via production migration runner.
    db = tmp_path / "pipeline.db"
    init_test_db(db)

    companies = tmp_path / "companies"
    companies.mkdir()

    # Onboarding-complete sentinel must exist BEFORE create_app so the
    # _guard dependency lets settings routes through.
    mark_complete(tmp_path)

    return TestClient(
        create_app(companies_root=companies, db_path=db, base_root=tmp_path), headers={"HX-Request": "true"}
    )


# ───────────────────── GET /settings/active-sources/ ─────────────────────


def test_get_does_not_offer_retired_adapter(client: TestClient) -> None:
    """#1095: JSearch is retired, so it has no checkbox on the page."""
    response = client.get("/settings/active-sources/")
    assert response.status_code == 200
    assert 'value="jsearch"' not in response.text
    assert "JSearch" not in response.text


def test_get_renders_every_registered_adapter(client: TestClient) -> None:
    """GET shows one row per `REGISTERED_ADAPTERS` entry, including future
    adapters added after this PR — no hardcoded list."""
    resp = client.get("/settings/active-sources/")
    assert resp.status_code == 200
    for cls in registry.REGISTERED_ADAPTERS:
        assert cls.name in resp.text, f"adapter '{cls.name}' missing from settings page"
        assert cls.display_name in resp.text


def _checked_adapters(html: str) -> set[str]:
    """Parse rendered HTML and return the set of adapter names whose
    `<input name="adapter" value="...">` checkbox has `checked` set."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    checked = set()
    for box in soup.find_all("input", attrs={"type": "checkbox", "name": "adapter"}):
        if box.has_attr("checked"):
            checked.add(box["value"])
    return checked


def test_get_pre_checks_default_when_file_absent(client: TestClient, active_sources_path: Path) -> None:
    """When config/active_sources.txt doesn't exist, the page pre-checks
    every adapter in `_DEFAULT_ACTIVE_SOURCES`."""
    assert not active_sources_path.exists()
    resp = client.get("/settings/active-sources/")
    assert resp.status_code == 200
    checked = _checked_adapters(resp.text)
    assert checked == set(registry._DEFAULT_ACTIVE_SOURCES)


def test_get_pre_checks_custom_set_when_file_present(client: TestClient, active_sources_path: Path) -> None:
    """When the file exists, only the listed names are pre-checked — the
    explicit file overrides the default."""
    active_sources_path.write_text("jobs-api14\nashby\n")
    resp = client.get("/settings/active-sources/")
    assert resp.status_code == 200
    checked = _checked_adapters(resp.text)
    assert checked == {"jobs-api14", "ashby"}


def test_get_renders_per_adapter_configured_badge(client: TestClient) -> None:
    """Every adapter row shows a Fetchable / Not configured badge."""
    resp = client.get("/settings/active-sources/")
    assert resp.status_code == 200
    body = resp.text
    # At least one of these badge phrases must appear (most adapters will
    # be Not configured in a test env without env vars / config files set).
    assert "Fetchable" in body or "Not configured" in body, "is_configured badge missing from settings page"


# ───────────────────── POST /settings/active-sources/ ─────────────────────


def test_post_writes_selected_adapters_to_file(client: TestClient, active_sources_path: Path) -> None:
    """Submitted checkbox set is persisted to active_sources.txt."""
    resp = client.post(
        "/settings/active-sources/",
        data={"adapter": ["jobs-api14", "greenhouse"]},
    )
    assert resp.status_code == 200
    assert "Saved" in resp.text
    assert active_sources_path.exists()
    body = active_sources_path.read_text()
    assert "jobs-api14" in body
    assert "greenhouse" in body
    # Other adapter names must NOT appear (write replaces the file entirely).
    assert "ashby" not in body
    assert "gmail" not in body


def test_post_round_trips_through_read_active_sources(client: TestClient, active_sources_path: Path) -> None:
    """File written by the route parses cleanly via `_read_active_sources`.
    Lockstep regression: prevents drift between the writer's format and
    the reader's expectations."""
    client.post("/settings/active-sources/", data={"adapter": ["jobs-api14", "lever"]})
    parsed = registry._read_active_sources(active_sources_path)
    assert set(parsed) == {"jobs-api14", "lever"}


def test_post_validates_adapter_names_against_registry(client: TestClient, active_sources_path: Path) -> None:
    """Submitted name not in REGISTERED_ADAPTERS → 400 error, file unchanged."""
    active_sources_path.write_text("jobs-api14\n")
    original = active_sources_path.read_text()
    resp = client.post(
        "/settings/active-sources/",
        data={"adapter": ["jobs-api14", "made-up-adapter"]},
    )
    # HTMX error partials return 200 with error message (matches reject-reasons pattern).
    assert resp.status_code == 200
    assert "Could not save" in resp.text or "Unknown adapter" in resp.text
    assert "made-up-adapter" in resp.text  # error message names the offending value
    assert active_sources_path.read_text() == original  # File untouched


NOTHING_TICKED = "Nothing is ticked, so findajob isn't looking for new jobs."


def _notice(html: str) -> bool:
    from bs4 import BeautifulSoup

    return BeautifulSoup(html, "html.parser").find(attrs={"data-testid": "no-sources-notice"}) is not None


def test_post_empty_selection_searches_nothing(client: TestClient, active_sources_path: Path) -> None:
    """Empty checkbox set → header-only file, which reads as an empty list (#1472), never the
    defaults; no paid source is switched on, and the page then shows no box ticked."""
    resp = client.post("/settings/active-sources/", data=[])
    assert resp.status_code == 200
    assert "Saved" in resp.text
    assert active_sources_path.exists()
    assert [ln for ln in active_sources_path.read_text().splitlines() if not ln.startswith("#")] == []
    parsed = registry._read_active_sources(active_sources_path)
    assert parsed == []
    assert not set(parsed) & set(registry._DEFAULT_ACTIVE_SOURCES)
    page = client.get("/settings/active-sources/")
    assert _checked_adapters(page.text) == set()


def test_post_empty_selection_drops_unsearched_name_and_searches_nothing(
    client: TestClient, active_sources_path: Path
) -> None:
    """A list that holds only a name with no successor: an empty save drops it and the
    result is `[]`, not the defaults (#1472)."""
    active_sources_path.write_text("some-retired-name\n")
    assert "some-retired-name" not in registry.RETIRED_SUCCESSORS
    client.post("/settings/active-sources/", data=[])
    assert registry._read_active_sources(active_sources_path) == []
    assert "some-retired-name" not in active_sources_path.read_text()


def test_post_empty_selection_keeps_retired_name_with_successor_and_adds_nothing_paid(
    client: TestClient, active_sources_path: Path
) -> None:
    """A retired name with a successor stays in the file (#1460) so triage can swap it; an
    empty save adds nothing else, so no default source is switched on (#1472)."""
    active_sources_path.write_text("jsearch\n")
    client.post("/settings/active-sources/", data=[])
    parsed = registry._read_active_sources(active_sources_path)
    assert parsed == ["jsearch"]
    assert not set(parsed) & set(registry._DEFAULT_ACTIVE_SOURCES)
    assert _checked_adapters(client.get("/settings/active-sources/").text) == set()


def test_get_shows_nothing_ticked_line_for_a_header_only_file(client: TestClient, active_sources_path: Path) -> None:
    active_sources_path.write_text("# header only\n")
    resp = client.get("/settings/active-sources/")
    assert _checked_adapters(resp.text) == set()
    assert _notice(resp.text)
    assert NOTHING_TICKED in resp.text


def test_absent_file_after_onboarding_ticks_nothing_and_shows_the_line(
    client: TestClient, active_sources_path: Path, tmp_path: Path
) -> None:
    """The user picked none in onboarding before #1488 (no file): the page shows what is searched, not the defaults."""
    (tmp_path / "registry-sentinel").write_text("ok")
    assert not active_sources_path.exists()
    resp = client.get("/settings/active-sources/")
    assert _checked_adapters(resp.text) == set()
    assert "Currently using defaults" not in resp.text
    assert _notice(resp.text)
    assert NOTHING_TICKED in resp.text


def test_save_with_no_change_after_onboarding_switches_no_paid_source_on(
    client: TestClient, active_sources_path: Path, tmp_path: Path
) -> None:
    (tmp_path / "registry-sentinel").write_text("ok")
    page = client.get("/settings/active-sources/")
    ticked = sorted(_checked_adapters(page.text))
    resp = client.post("/settings/active-sources/", data={"adapter": ticked} if ticked else [])
    assert resp.status_code == 200
    assert [ln for ln in active_sources_path.read_text().splitlines() if not ln.startswith("#")] == []
    parsed = registry._read_active_sources(active_sources_path)
    assert parsed == []
    assert not set(parsed) & set(registry._DEFAULT_ACTIVE_SOURCES)


def test_absent_file_before_onboarding_ticks_defaults_with_the_note_and_no_line(
    client: TestClient, active_sources_path: Path
) -> None:
    assert not active_sources_path.exists()
    resp = client.get("/settings/active-sources/")
    assert _checked_adapters(resp.text) == set(registry._DEFAULT_ACTIVE_SOURCES)
    assert "Currently using defaults" in resp.text
    assert not _notice(resp.text)


def test_a_present_file_never_shows_the_defaults_note(client: TestClient, active_sources_path: Path) -> None:
    active_sources_path.write_text("# header only\n")
    assert "Currently using defaults" not in client.get("/settings/active-sources/").text


@pytest.mark.parametrize("listed", ["jobs-apl4\n", "jsearch\n"])
def test_get_shows_nothing_ticked_line_for_a_file_of_only_unsearched_names(
    client: TestClient, active_sources_path: Path, listed: str
) -> None:
    """A typo-only or retired-only file searches nothing, and no box is ticked (#1472)."""
    active_sources_path.write_text(listed)
    resp = client.get("/settings/active-sources/")
    assert _checked_adapters(resp.text) == set()
    assert _notice(resp.text)
    assert NOTHING_TICKED in resp.text


def test_get_shows_no_nothing_ticked_line_for_one_registered_name_beside_a_typo(
    client: TestClient, active_sources_path: Path
) -> None:
    active_sources_path.write_text("jobs-apl4\ngreenhouse\n")
    resp = client.get("/settings/active-sources/")
    assert not _notice(resp.text)


def test_get_shows_no_nothing_ticked_line_when_file_absent_or_has_names(
    client: TestClient, active_sources_path: Path
) -> None:
    assert not active_sources_path.exists()
    absent = client.get("/settings/active-sources/")
    assert not _notice(absent.text)
    assert NOTHING_TICKED not in absent.text
    active_sources_path.write_text("greenhouse\n")
    named = client.get("/settings/active-sources/")
    assert not _notice(named.text)
    assert NOTHING_TICKED not in named.text


def test_post_atomic_write_via_tmp_rename(
    client: TestClient, active_sources_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Save uses tmp + rename so a crash mid-write doesn't truncate the file.

    Verified by patching os.replace and asserting both that the .tmp file was
    created AND that the rename target is the canonical path.
    """
    import os

    rename_calls: list[tuple[str, str]] = []
    real_replace = os.replace

    def _spy_replace(src: str, dst: str) -> None:
        rename_calls.append((str(src), str(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _spy_replace)
    client.post("/settings/active-sources/", data={"adapter": "jobs-api14"})

    assert rename_calls, "atomic write must use os.replace (tmp + rename)"
    src, dst = rename_calls[0]
    assert dst == str(active_sources_path)
    assert src.endswith(".tmp") or "tmp" in src.split("/")[-1]


# ───────────────────── Dashboard banner ─────────────────────


@pytest.mark.classic_pages
def test_dashboard_banner_appears_when_file_absent(client: TestClient, active_sources_path: Path) -> None:
    """Stack using default adapter selection → banner surfaces on dashboard."""
    assert not active_sources_path.exists()
    resp = client.get("/board/dashboard")
    assert resp.status_code == 200
    # The banner copy mentions the settings page so operators can navigate.
    assert "/settings/active-sources/" in resp.text
    # And mentions "default adapter selection" or similar phrasing.
    assert "default" in resp.text.lower()


@pytest.mark.classic_pages
def test_dashboard_banner_suppressed_when_file_present(client: TestClient, active_sources_path: Path) -> None:
    """File exists → operator made an explicit choice → banner suppressed."""
    active_sources_path.write_text("jobs-api14\n")
    resp = client.get("/board/dashboard")
    assert resp.status_code == 200
    # No prompt to /settings/active-sources/ on the dashboard once configured.
    # (The settings page itself remains accessible via direct nav.)
    body = resp.text
    # Look for the specific banner phrase, not the path in general (which
    # could appear in nav/footer in future).
    assert "default adapter selection" not in body.lower()


@pytest.mark.classic_pages
def test_dashboard_banner_suppressed_when_dismissed_cookie_set(client: TestClient, active_sources_path: Path) -> None:
    """Operator clicked 'Don't show again' → cookie suppresses even when file absent."""
    assert not active_sources_path.exists()
    resp = client.get(
        "/board/dashboard",
        cookies={"active_sources_banner_dismissed": "1"},
    )
    assert resp.status_code == 200
    assert "default adapter selection" not in resp.text.lower()


# ───────────────────── After-swap line (#1460) ─────────────────────


def _swap_lines(html: str) -> list[str]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    return [p.get_text(" ", strip=True) for p in soup.find_all(attrs={"data-testid": "swap-notice"})]


def _record(tmp_path: Path, changed_by: str, summary: str | None) -> None:
    import sqlite3

    with sqlite3.connect(tmp_path / "pipeline.db") as conn:
        conn.execute(
            "INSERT INTO config_changes (lever, changed_by, change_summary) VALUES ('active_sources', ?, ?)",
            (changed_by, summary),
        )


def test_after_a_swap_the_page_says_so_in_one_line(client: TestClient, active_sources_path: Path, tmp_path) -> None:
    active_sources_path.write_text("jobs-api14\ngreenhouse\n")
    _record(tmp_path, registry.REPLACED_BY, "Replaced retired source jsearch with jobs-api14")
    html = client.get("/settings/active-sources/").text
    assert _swap_lines(html) == [
        "Google Jobs search has shut down, so findajob now searches LinkedIn instead. Nothing for you to do."
    ]
    assert "jobs-api14" in _checked_adapters(html)


def test_the_line_goes_after_a_later_change(client: TestClient, active_sources_path: Path, tmp_path) -> None:
    active_sources_path.write_text("greenhouse\n")
    _record(tmp_path, registry.REPLACED_BY, "Replaced retired source jsearch with jobs-api14")
    _record(tmp_path, "manual", None)
    assert _swap_lines(client.get("/settings/active-sources/").text) == []


def test_user_is_not_asked_to_act_on_a_stale_or_unknown_name(client: TestClient, active_sources_path: Path) -> None:
    """A retired name the swap could not replace, or a typo, goes to the operator's
    health check; the page shows the user nothing about it (#1460)."""
    active_sources_path.write_text("jsearch\njobs-apl4\ngreenhouse\n")
    html = client.get("/settings/active-sources/").text
    assert _swap_lines(html) == []
    assert "Google Jobs" not in html
    assert "jobs-apl4" not in html
    assert active_sources_path.read_text() == "jsearch\njobs-apl4\ngreenhouse\n"


def test_save_keeps_a_retired_source_triage_has_not_swapped(client: TestClient, active_sources_path: Path) -> None:
    """Advisor finding: the page writes only registered names; dropping jsearch
    before triage could swap it would end the swap and the operator's WARN."""
    active_sources_path.write_text("jsearch\ngreenhouse\n")
    resp = client.post("/settings/active-sources/", data={"adapter": ["greenhouse"]})
    assert resp.status_code == 200
    assert registry.listed_sources(active_sources_path) == ["greenhouse", "jsearch"]


def test_save_drops_the_retired_source_when_its_successor_is_ticked(
    client: TestClient, active_sources_path: Path
) -> None:
    active_sources_path.write_text("jsearch\ngreenhouse\n")
    client.post("/settings/active-sources/", data={"adapter": ["jobs-api14", "greenhouse"]})
    assert registry.listed_sources(active_sources_path) == ["jobs-api14", "greenhouse"]


def test_save_with_only_a_retired_source_is_not_the_default_list(client: TestClient, active_sources_path: Path) -> None:
    active_sources_path.write_text("jsearch\n")
    client.post("/settings/active-sources/", data={})
    assert registry.listed_sources(active_sources_path) == ["jsearch"]
    assert "jobs-api14" not in registry._read_active_sources(active_sources_path)


def test_save_writes_while_holding_the_shared_lock(client: TestClient, active_sources_path: Path, monkeypatch) -> None:
    """Fable finding: prove the lock is held during the write, not just taken."""
    import fcntl

    lock_file = active_sources_path.with_name("." + active_sources_path.name + ".lock")
    held: list[bool] = []
    real_write = registry._write_active_sources

    def write_and_probe(names, path=None):
        with open(lock_file) as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                held.append(True)
            else:
                fcntl.flock(probe, fcntl.LOCK_UN)
                held.append(False)
        real_write(names, path)

    monkeypatch.setattr(registry, "_write_active_sources", write_and_probe)
    client.post("/settings/active-sources/", data={"adapter": ["greenhouse"]})
    assert held == [True]
    assert registry.listed_sources(active_sources_path) == ["greenhouse"]


def test_save_goes_ahead_when_the_lock_cannot_be_taken(
    client: TestClient, active_sources_path: Path, monkeypatch
) -> None:
    def no_lock(_path=None):
        raise PermissionError("no lock")

    monkeypatch.setattr(registry, "active_sources_lock", no_lock)
    resp = client.post("/settings/active-sources/", data={"adapter": ["greenhouse"]})
    assert "Could not write file" not in resp.text
    assert registry.listed_sources(active_sources_path) == ["greenhouse"]
