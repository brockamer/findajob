"""Next steps acts in place (#1406c): the return address and the notice after an action.

c1 pins the plumbing only: ``return_to`` gains the ``next`` name and ``next_url``, and ``/next/`` turns
``?done=`` and ``?action_error=`` into one fixed sentence. Any other value shows nothing and is never
echoed. Every job and host here is fictional.
"""

from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from findajob.web import job_actions, next_steps, return_to
from findajob.web.routes import rejections_review
from tests.job_page_seed import seed_job
from tests.test_web_next_steps import (  # noqa: F401  # fixtures are used by name
    _clock,
    _config,
    _credit,
    base,
    client,
)

# ruff: noqa: F811 - the imported fixtures are named again as test arguments

UPDATE_STARTED = "Update requested. findajob restarts in a minute or two."
UPDATE_FAILED = "The update didn't start. Use How to update instead."
PICK_JOB = "Choose the job this rejection was for."
EMAIL_MOVED = "That job isn't waiting on a reply any more, so findajob didn't record it. Reload the page."


class _Notices(HTMLParser):
    """The text of every element that carries ``class="job-notice"``."""

    def __init__(self) -> None:
        super().__init__()
        self.depth = 0
        self.found: list[tuple[str, str]] = []
        self._role = ""
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if self.depth == 0 and "job-notice" in (a.get("class") or "").split():
            self.depth = 1
            self._role = a.get("role") or ""
            self._text = []
        elif self.depth:
            self.depth += 1

    def handle_endtag(self, tag: str) -> None:
        if self.depth:
            self.depth -= 1
            if self.depth == 0:
                self.found.append((self._role, "".join(self._text).strip()))

    def handle_data(self, data: str) -> None:
        if self.depth:
            self._text.append(data)


def _notices(html: str) -> list[tuple[str, str]]:
    parser = _Notices()
    parser.feed(html)
    return parser.found


# ── return_to ─────────────────────────────────────────────────────────────────


def test_wants_next_is_true_only_for_the_exact_name() -> None:
    assert return_to.wants_next("next") is True
    for other in (None, "", "Next", "next ", "/next/", "https://example.org/next/", "decide", "job"):
        assert return_to.wants_next(other) is False


def test_next_url_is_the_fixed_path_plus_the_codes() -> None:
    assert return_to.NEXT == "next"
    assert return_to.NEXT_PATH == "/next/"
    assert return_to.next_url() == "/next/"
    assert return_to.next_url(done="update_started") == "/next/?done=update_started"
    assert return_to.next_url(error="email_moved") == "/next/?action_error=email_moved"
    both = urlsplit(return_to.next_url(done="a", error="b"))
    assert both.path == "/next/"
    assert parse_qs(both.query) == {"done": ["a"], "action_error": ["b"]}


def test_next_url_cannot_leave_the_path() -> None:
    url = return_to.next_url(done="x&y=1#//example.org", error="/\\example.org")
    parts = urlsplit(url)
    assert parts.path == "/next/"
    assert parts.netloc == ""
    assert parts.fragment == ""
    assert set(parse_qs(parts.query)) == {"done", "action_error"}
    assert parse_qs(parts.query)["done"] == ["x&y=1#//example.org"]


def test_the_route_module_uses_the_shared_path() -> None:
    from findajob.web.routes import next_steps as next_route

    assert next_route.NEXT_PATH == return_to.NEXT_PATH


# ── the sentence for a code ───────────────────────────────────────────────────


def test_page_notice_maps_only_the_fixed_codes() -> None:
    assert next_steps.page_notice("update_started", None) == UPDATE_STARTED
    assert next_steps.page_notice(None, "update_failed") == UPDATE_FAILED
    assert next_steps.page_notice(None, "email_moved") == EMAIL_MOVED
    assert next_steps.page_notice(None, "pick_job") == PICK_JOB
    assert next_steps.page_notice(None, "pick_job") == job_actions.notice("pick_job")


def test_page_notice_keeps_done_and_error_apart() -> None:
    # A code in the wrong parameter, and anything unknown, shows nothing.
    assert next_steps.page_notice("pick_job", None) == ""
    assert next_steps.page_notice("update_failed", None) == ""
    assert next_steps.page_notice(None, "update_started") == ""
    assert next_steps.page_notice("hidden", None) == ""
    assert next_steps.page_notice("notes_saved", None) == ""
    assert next_steps.page_notice("", "") == ""
    assert next_steps.page_notice(None, None) == ""
    assert next_steps.page_notice("<script>", "<script>") == ""


def test_the_moved_sentence_is_the_one_the_emails_answer_uses() -> None:
    assert next_steps.NOTICES["email_moved"] == rejections_review.EMAIL_MOVED


# ── the page ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("query", "role", "sentence"),
    [
        ("done=update_started", "status", UPDATE_STARTED),
        ("action_error=update_failed", "status", UPDATE_FAILED),
        ("action_error=email_moved", "status", EMAIL_MOVED),
        ("action_error=pick_job", "status", PICK_JOB),
    ],
)
def test_a_fixed_code_shows_its_sentence(client: TestClient, query: str, role: str, sentence: str) -> None:
    response = client.get(f"/next/?{query}")
    assert response.status_code == 200
    assert _notices(response.text) == [(role, sentence)]


@pytest.mark.parametrize(
    "query",
    [
        "done=%3Cscript%3Ealert(1)%3C/script%3E",
        "action_error=%3Cscript%3Ealert(1)%3C/script%3E",
        "done=pick_job",
        "action_error=update_started",
        "done=hidden",
        "done=",
        "action_error=",
        "done=UPDATE_STARTED",
        "done=update_started%20",
    ],
)
def test_anything_else_shows_nothing_and_is_never_echoed(client: TestClient, query: str) -> None:
    response = client.get(f"/next/?{query}")
    assert response.status_code == 200
    assert _notices(response.text) == []
    assert "<script>alert" not in response.text
    assert "alert(1)" not in response.text


def test_an_error_wins_over_a_done_code(client: TestClient) -> None:
    response = client.get("/next/?done=update_started&action_error=update_failed")
    assert _notices(response.text) == [("status", UPDATE_FAILED)]


def test_no_query_shows_no_notice(client: TestClient) -> None:
    assert _notices(client.get("/next/").text) == []


def test_the_notice_sits_outside_the_polled_body(base: Path, client: TestClient) -> None:
    """The poll replaces ``#next-body``, so a notice inside it would vanish ten seconds later."""
    seed_job(base, fingerprint="fp-one", company="Lakeside Supply", stage="scored")
    html = client.get("/next/?done=update_started").text
    assert UPDATE_STARTED in html
    assert html.index(UPDATE_STARTED) < html.index('id="next-body"')


def test_the_poll_fragment_never_carries_the_notice(client: TestClient) -> None:
    response = client.get("/next/steps?done=update_started", headers={"HX-Request": "true"})
    assert UPDATE_STARTED not in response.text
