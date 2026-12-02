"""Next steps is linked from one page only: decide's "← Done for now" (#1404, Task 5).

Every job here is fictional. ``/next/`` stays out of the nav, the landing page and every old page
until #1406. The one link to it goes from the decide deck, one new page to another.
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import config_loader
from findajob.web import update_check
from findajob.web.routes import next_steps as next_route
from tests.job_page_seed import client_for, make_base, seed_job


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setattr(next_route, "_now", lambda: datetime(2026, 3, 20, 9, 0))
    monkeypatch.setattr(update_check, "update_banner_state", lambda request, background_tasks: None)


@pytest.fixture(autouse=True)
def _default_reasons(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", tmp_path / "config" / "reject_reasons.yaml")


@pytest.fixture(autouse=True)
def _config_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The rules file and the profile are tmp paths, so no test reads the checkout's own."""
    monkeypatch.setattr(config_loader, "_RULES_PATH", tmp_path / "config" / "prefilter_rules.yaml")
    monkeypatch.setattr(config_loader, "_PROFILE_PATH", tmp_path / "candidate_context" / "profile.md")
    config_loader._reset_cache()


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def client(base: Path) -> TestClient:
    seed_job(
        base,
        fingerprint="s9",
        title="Dock Lead",
        company="Harbor Freight Co-op",
        relevance_score=9,
        created_at="2026-03-18T14:00:00+00:00",
    )
    seed_job(base, fingerprint="g7", title="Inventory Planner", company="Lakeside Supply", relevance_score=7)
    return client_for(base)


# Any way a page can point at Next steps: a link, a poll or a form, with either quote.
_POINTS_AT_NEXT = re.compile(r"""(href|hx-get|action)=["']/next(/|["'?])""")


@pytest.mark.parametrize("path", ["/", "/board/dashboard", "/board/review", "/jobs/", "/jobs/s9/", "/ui/", "/tools/"])
def test_no_old_page_links_to_next_steps(client: TestClient, path: str) -> None:
    r = client.get(path, follow_redirects=True)
    assert r.status_code == 200, path
    assert "</html>" in r.text, path  # a whole page, not an empty body
    assert not _POINTS_AT_NEXT.search(r.text), path


def test_only_the_decide_deck_links_to_next_steps(client: TestClient) -> None:
    r = client.get("/decide/")
    assert r.status_code == 200
    assert 'href="/next/"' in r.text
    assert _POINTS_AT_NEXT.search(r.text)  # the check above catches the spelling the deck uses
    assert client.get("/next/").status_code == 200  # the link goes somewhere
    assert 'href="/"' not in r.text.split("<main", 1)[1].split("</main>", 1)[0]


def test_the_nav_entry_still_points_at_the_old_home() -> None:
    shell = Path(__file__).resolve().parents[1] / "src" / "findajob" / "web" / "templates" / "ui" / "base.html"
    source = shell.read_text(encoding="utf-8")
    assert '("/", "Next steps", "/"),' in source
    assert "/next/" not in source
