"""_nav.html partial highlights the current route."""

import re
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob.onboarding import mark_complete
from findajob.web import nav
from findajob.web.app import create_app


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    db = tmp_path / "pipeline.db"
    # Bootstrap the canonical schema via init_db.py rather than hand-rolling —
    # avoids drift when tables get added.
    subprocess.run(
        [sys.executable, "scripts/init_db.py", str(db)],
        check=True,
        cwd=Path(__file__).resolve().parent.parent,
    )
    companies = tmp_path / "companies"
    companies.mkdir()
    mark_complete(tmp_path)
    app = create_app(companies_root=companies, db_path=db, base_root=tmp_path)
    return TestClient(app)


def test_nav_present_on_the_classic_pages(client: TestClient) -> None:
    """The classic pages carry the one top bar: the three items and the Setup menu (#1406)."""
    r = client.get("/docs/")
    assert r.status_code == 200
    for href in ("/next/", "/jobs/", "/learned/", "/ingest/", "/config/", "/settings/reject-reasons/"):
        assert f'href="{href}"' in r.text, href
    for href in ("/spending/", "/tools/", "/docs/", "/about/"):
        assert f'href="{href}"' in r.text, href
    # The old labels are gone from the bar.
    labels = {" ".join(t.split()) for t in re.findall(r"<a [^>]*>(.*?)</a>", r.text.split("</nav>", 1)[0], flags=re.S)}
    assert not labels & {"Home", "Board", "Materials", "Ingest", "Config", "Docs"}
    assert {"Next steps", "All jobs", "Learned", "Add a job", "Help", "About"} <= labels


def test_materials_index_redirects_to_the_new_pages(client: TestClient) -> None:
    """/materials/ no longer renders a page of its own: it answers a 302 to the new pages (#1406)."""
    r = client.get("/materials/", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"].startswith("/jobs/")


def test_every_nav_link_resolves(client: TestClient) -> None:
    """Regression: every href in the top bar and the Setup menu returns 200, not 404.

    (Stats was removed from the top nav in the Tier-1 strip #1057 and the
    /stats/* routes were deleted in the Tier-2 teardown #1058.)
    """
    for item in nav.NAV_ITEMS:
        r = client.get(item.href, follow_redirects=False)
        assert r.status_code == 200, f"Nav link {item.href} returned {r.status_code}"
    for href, _label in nav.SETUP_ITEMS:
        r = client.get(href, follow_redirects=False)
        assert r.status_code == 200, f"Setup link {href} returned {r.status_code}"


@pytest.mark.parametrize(
    "path",
    ["/stats/", "/stats/funnel", "/stats/feedback", "/stats/scoring", "/stats/recall-audit"],
)
def test_stats_routes_removed(client: TestClient, path: str) -> None:
    """#1058: the Tier-2 teardown deleted the /stats/* router."""
    r = client.get(path)
    assert r.status_code == 404, f"{path} returned {r.status_code}"


def test_learned_is_marked_on_the_review_pages_and_all_jobs_on_the_list(client: TestClient) -> None:
    """The review pages belong to Learned, the job list to All jobs. A board page answers a 302."""

    def marked(path: str) -> list[str]:
        r = client.get(path)
        assert r.status_code == 200, f"{path} returned {r.status_code}"
        return re.findall(r'<a href="[^"]*" class="on" aria-current="page">([^<]*)</a>', r.text)

    for path in ("/board/score-check/", "/board/filter-proposals/", "/board/rejections-review/", "/learned/"):
        assert marked(path) == ["Learned"], path
    assert marked("/jobs/") == ["All jobs"]
    assert marked("/next/") == ["Next steps"]
    # A classic board page does not render at all: it answers a 302 to the new pages.
    classic = client.get("/board/dashboard", follow_redirects=False)
    assert classic.status_code == 302


def test_the_top_bar_shows_no_spend_chip_on_a_fresh_stack(client: TestClient) -> None:
    """The spend chip left the top bar (#1406): spending lives on /spending/ and in the Setup menu."""
    for path in ("/next/", "/docs/"):
        r = client.get(path)
        assert r.status_code == 200
        assert "nav-credits" not in r.text
        bar = re.search(r'<header class="ui-top">.*?</header>|<nav\b.*?</nav>', r.text, flags=re.S)
        assert bar and "this month" not in bar.group(0).lower()
