"""The About page (#1406): the version line, "What's new" and "Help"."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob.onboarding import mark_complete
from findajob.web import update_check
from findajob.web.app import create_app
from tests.conftest import init_test_db
from tests.plain_copy import assert_plain, visible_text


def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str | None = None) -> TestClient:
    if version is not None:
        monkeypatch.setattr("findajob.web.app.findajob_version", lambda: version)
    init_test_db(tmp_path / "pipeline.db")
    (tmp_path / "companies").mkdir()
    mark_complete(tmp_path)
    app = create_app(companies_root=tmp_path / "companies", db_path=tmp_path / "pipeline.db", base_root=tmp_path)
    return TestClient(app)


def _main(html: str) -> str:
    m = re.search(r"<main\b[^>]*>(.*?)</main>", html, flags=re.S)
    assert m
    return m.group(1)


def test_about_shows_the_running_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    r = _client(tmp_path, monkeypatch, "9.8.7").get("/about/")
    assert r.status_code == 200
    assert "<title>About findajob - findajob</title>" in r.text
    assert "<h1>About findajob</h1>" in r.text
    assert 'data-testid="app-version"' in r.text
    assert "findajob v9.8.7" in visible_text(r.text)
    assert "version unknown" not in r.text


@pytest.mark.parametrize("version", ["unknown", ""])
def test_about_says_unknown_plainly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    r = _client(tmp_path, monkeypatch, version).get("/about/")
    assert r.status_code == 200
    assert "findajob version unknown" in visible_text(r.text)
    assert "findajob vunknown" not in r.text and "findajob v " not in r.text


def test_whats_new_links_to_the_release_notes_for_this_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    r = _client(tmp_path, monkeypatch, "9.8.7").get("/about/")
    assert re.search(
        r'<a href="https://github\.com/brockamer/findajob/releases/tag/v9\.8\.7"[^>]*>What\'s new</a>',
        r.text.replace("&#39;", "'"),
    )


def test_whats_new_falls_back_to_all_releases_when_the_version_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = _client(tmp_path, monkeypatch, "unknown").get("/about/")
    assert 'href="https://github.com/brockamer/findajob/releases"' in r.text
    assert "/releases/tag/" not in r.text


def test_help_links_to_the_docs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    r = _client(tmp_path, monkeypatch, "9.8.7").get("/about/")
    main = _main(r.text)
    assert re.search(r'<a href="/docs/"[^>]*>Help</a>', main)


def test_about_says_nothing_else(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    r = _client(tmp_path, monkeypatch, "9.8.7").get("/about/")
    main = _main(r.text)
    words = " ".join(visible_text(main).split())
    assert words == "About findajob findajob v9.8.7 What's new Help"


@pytest.mark.parametrize("version", ["9.8.7", "unknown"])
def test_about_is_plain_language(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    assert_plain(_client(tmp_path, monkeypatch, version).get("/about/").text)


def test_about_is_behind_the_onboarding_guard(tmp_path: Path) -> None:
    init_test_db(tmp_path / "pipeline.db")
    (tmp_path / "companies").mkdir()
    app = create_app(companies_root=tmp_path / "companies", db_path=tmp_path / "pipeline.db", base_root=tmp_path)
    r = TestClient(app).get("/about/", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "/onboarding/"


def test_about_answers_get_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _client(tmp_path, monkeypatch).post("/about/").status_code == 405


@pytest.mark.parametrize(
    ("version", "url"),
    [
        ("0.42.0", "https://github.com/brockamer/findajob/releases/tag/v0.42.0"),
        ("v0.42.0", "https://github.com/brockamer/findajob/releases/tag/v0.42.0"),
        ("unknown", "https://github.com/brockamer/findajob/releases"),
        ("0.43.0-rc1", "https://github.com/brockamer/findajob/releases"),
        ("0.43.0.dev3", "https://github.com/brockamer/findajob/releases"),
        ("", "https://github.com/brockamer/findajob/releases"),
    ],
)
def test_release_notes_url(version: str, url: str) -> None:
    assert update_check.release_notes_url(version) == url


def test_release_notes_url_shares_the_base_of_the_changelog_url() -> None:
    assert update_check._CHANGELOG_URL.startswith(update_check._REPO_URL + "/")
    assert update_check.release_notes_url("1.2.3").startswith(update_check._REPO_URL + "/")
