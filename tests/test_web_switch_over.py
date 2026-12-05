"""Old board and materials pages redirect to the redesigned pages (#1406, Task d1).

Every request here is made with ``follow_redirects=False`` so the status and the exact ``Location``
are what is asserted. Every job is fictional. ``FINDAJOB_CLASSIC_PAGES=1`` is the rollback switch
(the ``classic_pages`` marker sets it); the default, which every other test sees, is redirects on.
"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.conftest import init_test_db
from tests.job_page_seed import client_for, make_base, make_folder, seed_job

FP = "fp-switch"
FOLDER = "Lakeside_Supply_Operations_Coordinator"
HX = {"HX-Request": "true"}

# (old page, exact Location): the whole redirect table of the plan, one row each.
REDIRECTS = [
    ("/", "/next/"),
    ("/board/dashboard", "/jobs/?view=new"),
    ("/board/applied", "/jobs/?view=applied"),
    ("/board/review", "/jobs/?view=check"),
    ("/board/waitlist", "/jobs/?view=later"),
    ("/board/fallback", "/jobs/?view=backup"),
    ("/board/rejected", "/jobs/?view=you-passed"),
    ("/board/not-selected", "/jobs/?view=they-passed"),
    ("/board/archive", "/jobs/?view=all"),
    ("/materials/", "/jobs/?view=ready"),
    (f"/materials/{FP}", f"/jobs/{FP}/"),
]


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    base = make_base(tmp_path, monkeypatch)
    make_folder(base, FOLDER, {"resume.md": "# Resume\n"})
    seed_job(base, fingerprint=FP, prep_folder_path=str(base / "companies" / FOLDER))
    return base


@pytest.fixture()
def client(base: Path) -> TestClient:
    return client_for(base)


@pytest.mark.parametrize(("old", "location"), REDIRECTS)
def test_old_page_redirects_with_302_and_exact_location(client: TestClient, old: str, location: str) -> None:
    response = client.get(old, follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == location
    # The redirect answers instead of the page: no page body behind it.
    assert "<html" not in response.text.lower()


def test_fingerprint_is_quoted_into_the_job_page_address(client: TestClient) -> None:
    response = client.get("/materials/a%20b", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/jobs/a%20b/"
    assert "a b" not in response.headers["location"]


def test_query_string_is_never_reflected(client: TestClient) -> None:
    response = client.get("/board/dashboard?view=evil&next=https://example.org", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/jobs/?view=new"
    assert "evil" not in response.headers["location"]
    assert "example.org" not in response.headers["location"]


@pytest.mark.parametrize("old", [old for old, _ in REDIRECTS])
def test_every_redirect_drops_the_query_string(client: TestClient, old: str) -> None:
    response = client.get(f"{old}?q=zzz&next=https://example.org", follow_redirects=False)
    assert response.status_code == 302
    assert "zzz" not in response.headers["location"]
    assert "example.org" not in response.headers["location"]
    assert "q=" not in response.headers["location"]


# Kept routes answer as before: a fragment, a file, a page the new pages still link to.
KEPT = [
    "/board/dashboard/rows",
    "/board/applied/rows",
    "/board/archive/rows",
    "/board/review/rows",
    "/board/waitlist/rows",
    "/board/fallback/rows",
    "/board/rejected/rows",
    "/board/not-selected/rows",
    f"/materials/{FP}/resume.md",
    f"/jobs/{FP}/jd",
    "/board/score-check/",
    "/board/filter-proposals/",
    "/board/rejections-review/",
]


@pytest.mark.parametrize("path", KEPT)
def test_kept_routes_are_not_redirected(client: TestClient, path: str) -> None:
    response = client.get(path, follow_redirects=False, headers=HX)
    assert response.status_code == 200
    assert "location" not in response.headers


def test_a_file_whose_name_holds_an_encoded_slash_stays_on_the_file_route(client: TestClient) -> None:
    """``%2F`` in the fingerprint segment routes to the kept file route, not to a job-page redirect."""
    response = client.get("/materials/a%2Fb", follow_redirects=False)
    assert response.status_code == 404  # file route: fingerprint "a", file "b", no such job
    assert "location" not in response.headers


def test_posts_under_board_are_untouched(client: TestClient) -> None:
    response = client.post(
        f"/board/jobs/{FP}/notes", data={"notes": "kept", "event_type": "blur"}, headers={"HX-Request": "true"}
    )
    assert response.status_code == 200
    assert "location" not in response.headers
    assert 'name="notes"' in response.text


def test_post_on_a_moved_router_is_untouched(client: TestClient) -> None:
    """``/board/{tab}/reset-view`` sits on a router that carries the redirect dependency."""
    response = client.post("/board/dashboard/reset-view", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/board/dashboard"
    assert not response.headers["location"].startswith("/jobs/")


def test_anonymous_request_gets_401_before_any_redirect(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINDAJOB_AUTH_USER", "admin")
    monkeypatch.setenv("FINDAJOB_AUTH_PASS", "correct-horse-9")
    client = client_for(base)
    anonymous = client.get("/board/dashboard", follow_redirects=False)
    assert anonymous.status_code == 401
    assert "location" not in anonymous.headers
    basic = base64.b64encode(b"admin:correct-horse-9").decode()
    signed_in = client.get("/board/dashboard", follow_redirects=False, headers={"Authorization": f"Basic {basic}"})
    assert signed_in.status_code == 302
    assert signed_in.headers["location"] == "/jobs/?view=new"


def test_fresh_stack_goes_to_onboarding_not_to_a_new_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    init_test_db(tmp_path / "pipeline.db")
    (tmp_path / "companies").mkdir()
    client = client_for(tmp_path)
    for old in ("/", "/board/dashboard", "/materials/", f"/materials/{FP}"):
        response = client.get(old, follow_redirects=False)
        assert response.status_code == 307, old
        assert response.headers["location"] == "/onboarding/", old


# The title only the old page carries, and the page its redirect lands on.
CLASSIC_TITLES = {
    "/": "findajob — pipeline",
    "/board/dashboard": "Dashboard — findajob",
    "/materials/": "findajob — materials",
    f"/materials/{FP}": "Lakeside Supply — Operations Coordinator",
}


@pytest.mark.parametrize("old", list(CLASSIC_TITLES))
def test_classic_pages_switch_renders_the_old_page(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, old: str
) -> None:
    redirected = client.get(old)  # production default: followed to the new page
    assert f"<title>{CLASSIC_TITLES[old]}</title>" not in redirected.text
    monkeypatch.setenv("FINDAJOB_CLASSIC_PAGES", "1")
    response = client.get(old, follow_redirects=False)
    assert response.status_code == 200
    assert "location" not in response.headers
    assert f"<title>{CLASSIC_TITLES[old]}</title>" in response.text


@pytest.mark.parametrize("value", ["", "0", "true", "yes"])
def test_only_one_turns_the_switch_on(client: TestClient, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("FINDAJOB_CLASSIC_PAGES", value)
    assert client.get("/board/dashboard", follow_redirects=False).status_code == 302


@pytest.mark.classic_pages
def test_the_marker_turns_the_switch_on(client: TestClient) -> None:
    assert client.get("/board/dashboard", follow_redirects=False).status_code == 200


def test_without_the_marker_the_switch_is_off(client: TestClient) -> None:
    assert client.get("/board/dashboard", follow_redirects=False).status_code == 302


# --- #1406 d3: a boosted click from an old page into a new page loads it in full -------------------

BOOSTED = {"HX-Request": "true", "HX-Boosted": "true"}
# Pages of the new shell, one per router family the safety net covers.
NEW_PAGES = ["/next/", "/jobs/", "/board/filter-proposals/"]


@pytest.mark.parametrize("path", NEW_PAGES)
def test_boosted_get_into_a_new_page_answers_hx_redirect(client: TestClient, path: str) -> None:
    response = client.get(path, headers=BOOSTED, follow_redirects=False)
    assert response.status_code == 200
    assert response.text == ""
    assert response.headers["hx-redirect"] == path


def test_boosted_redirect_keeps_the_query(client: TestClient) -> None:
    response = client.get("/jobs/?view=applied", headers=BOOSTED, follow_redirects=False)
    assert response.status_code == 200
    assert response.text == ""
    assert response.headers["hx-redirect"] == "/jobs/?view=applied"


def test_boosted_redirect_holds_in_classic_mode_too(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINDAJOB_CLASSIC_PAGES", "1")
    response = client.get("/next/", headers=BOOSTED, follow_redirects=False)
    assert response.status_code == 200
    assert response.text == ""
    assert response.headers["hx-redirect"] == "/next/"


@pytest.mark.parametrize("path", ["/next/steps", "/jobs/rows"])
def test_plain_fragments_are_not_redirected(client: TestClient, path: str) -> None:
    response = client.get(path, headers=HX, follow_redirects=False)
    assert response.status_code == 200
    assert "hx-redirect" not in response.headers
    assert response.text != ""


def test_plain_get_of_a_new_page_renders_it(client: TestClient) -> None:
    response = client.get("/next/", follow_redirects=False)
    assert response.status_code == 200
    assert "hx-redirect" not in response.headers
    assert "<html" in response.text.lower()


def test_boosted_post_on_a_new_page_router_is_not_turned_into_hx_redirect(client: TestClient) -> None:
    """Only a GET reloads: a boosted POST to a covered router answers as it always did."""
    response = client.post(
        "/jobs/view-prefs", data={"view": "new", "do": "reset"}, headers=BOOSTED, follow_redirects=False
    )
    assert response.status_code == 303
    assert "hx-redirect" not in response.headers
    assert response.headers["location"].startswith("/jobs/")


def test_boosted_get_that_is_not_true_is_untouched(client: TestClient) -> None:
    response = client.get("/next/", headers={"HX-Request": "true", "HX-Boosted": "false"}, follow_redirects=False)
    assert response.status_code == 200
    assert "hx-redirect" not in response.headers


def test_boosted_get_of_an_old_page_is_still_a_redirect_not_a_reload(client: TestClient) -> None:
    """The old pages keep their own answer: the 302 of d1. The followed GET reloads in full (next test)."""
    response = client.get("/board/dashboard", headers=BOOSTED, follow_redirects=False)
    assert response.status_code == 302
    assert "hx-redirect" not in response.headers


def test_a_boosted_redirect_into_a_new_page_ends_in_a_full_load(client: TestClient) -> None:
    """The browser follows the 302 with the same headers, so the new page answers HX-Redirect, not a body."""
    response = client.get("/board/dashboard", headers=BOOSTED, follow_redirects=True)
    assert response.status_code == 200
    assert response.headers["hx-redirect"] == "/jobs/?view=new"
    assert response.text == ""
    assert response.headers["cache-control"] == "no-store"


def test_full_page_location_collapses_a_leading_double_slash() -> None:
    from starlette.requests import Request

    from findajob.web.switch_over import NeedsFullPage, full_page_only

    scope = {
        "type": "http",
        "method": "GET",
        "path": "//x",
        "query_string": b"a=1",
        "headers": [(b"hx-boosted", b"true")],
    }
    with pytest.raises(NeedsFullPage) as caught:
        full_page_only(Request(scope))
    assert caught.value.location == "/x?a=1"


def test_full_page_location_keeps_the_path_percent_encoded() -> None:
    """A decoded path could carry a literal ?, # or a non-latin-1 character into the header."""
    from starlette.requests import Request

    from findajob.web.switch_over import NeedsFullPage, full_page_only

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/jobs/\u20ac?#/",
        "raw_path": b"/jobs/%E2%82%AC%3F%23/",
        "query_string": b"",
        "headers": [(b"hx-boosted", b"true")],
    }
    with pytest.raises(NeedsFullPage) as caught:
        full_page_only(Request(scope))
    assert caught.value.location == "/jobs/%E2%82%AC%3F%23/"
