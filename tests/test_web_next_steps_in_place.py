"""Next steps acts in place (#1406c): the return address and the notice after an action.

c1 pins the plumbing only: ``return_to`` gains the ``next`` name and ``next_url``, and ``/next/`` turns
``?done=`` and ``?action_error=`` into one fixed sentence. Any other value shows nothing and is never
echoed. Every job and host here is fictional.
"""

from __future__ import annotations

import sqlite3
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from findajob.web import job_actions, next_steps, rejection_words, return_to, rule_button_words, watchtower
from findajob.web.routes import filter_proposals, rejections_review
from tests.job_page_seed import add_stage, seed_job
from tests.plain_copy import visible_text
from tests.test_web_next_steps import (  # noqa: F401  # fixtures are used by name
    _anchors,
    _clock,
    _config,
    _credit,
    _email,
    _page,
    _proposal,
    _sql,
    _tags,
    base,
    client,
)

# ruff: noqa: F811 - the imported fixtures are named again as test arguments

UPDATE_STARTED = "Update requested. findajob restarts in a minute or two."
UPDATE_FAILED = "The update didn't start. Use How to update instead."
PICK_JOB = "Choose the job this rejection was for."
NEEDS_CONFIRM = (
    "This rule would also hide some good matches you haven't looked at yet. "
    "Choose Hide them to see them first; nothing is hidden until you confirm."
)
STALE = "That job changed since the page loaded, so findajob didn't do it. The list below is up to date."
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
    assert next_steps.page_notice(None, "stale") == STALE
    assert job_actions.notice("stale") != STALE  # the job page keeps its own sentence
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


def test_the_moved_sentence_has_one_copy() -> None:
    assert next_steps.NOTICES["email_moved"] is rejection_words.EMAIL_MOVED
    assert rejections_review.EMAIL_MOVED is rejection_words.EMAIL_MOVED


# ── the page ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("query", "role", "sentence"),
    [
        ("done=update_started", "status", UPDATE_STARTED),
        ("action_error=update_failed", "status", UPDATE_FAILED),
        ("action_error=email_moved", "status", EMAIL_MOVED),
        ("action_error=pick_job", "status", PICK_JOB),
        ("action_error=stale", "status", STALE),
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


# ── the buttons that act in place (#1406c) ────────────────────────────────────

HX = {"HX-Request": "true"}
NEXT = {"next": "next"}


class _Forms(HTMLParser):
    """Every ``<form>`` as ``(action, hidden fields, visible button texts)``, and every ``<dialog>`` id."""

    def __init__(self) -> None:
        super().__init__()
        self.forms: list[tuple[str, dict[str, str], list[str]]] = []
        self.dialogs: list[str] = []
        self._form: tuple[str, dict[str, str], list[str]] | None = None
        self._button = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "form" and a.get("method") == "post":
            self._form = (a.get("action") or "", {}, [])
        elif tag == "dialog":
            self.dialogs.append(a.get("id") or "")
        elif tag == "input" and self._form is not None and a.get("type") == "hidden":
            self._form[1][a.get("name") or ""] = a.get("value") or ""
        elif tag == "button" and self._form is not None:
            self._button = True
            self._form[2].append("")

    def handle_data(self, data: str) -> None:
        if self._button and self._form is not None:
            self._form[2][-1] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "button":
            self._button = False
        elif tag == "form" and self._form is not None:
            self.forms.append(self._form)
            self._form = None


def _forms(html: str) -> _Forms:
    parser = _Forms()
    parser.feed(html)
    return parser


def _forms_to(html: str, action: str) -> list[tuple[dict[str, str], list[str]]]:
    return [(fields, labels) for act, fields, labels in _forms(html).forms if act == action]


def _post(client: TestClient, url: str, data: dict[str, str] | None = None, *, hx: bool = False) -> object:
    return client.post(url, data=data or {}, headers=HX if hx else {}, follow_redirects=False)


def _stage(base: Path, fingerprint: str) -> str:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        return str(conn.execute("SELECT stage FROM jobs WHERE fingerprint = ?", (fingerprint,)).fetchone()[0])
    finally:
        conn.close()


def _one(base: Path, sql: str, *params: object) -> object:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        return conn.execute(sql, params).fetchone()[0]
    finally:
        conn.close()


def _where(response: object) -> str:
    return str(response.headers["location"])  # type: ignore[attr-defined]


def _reasons() -> tuple[str, ...]:
    from findajob import config_loader

    return job_actions.pass_reason_chips(list(config_loader.load_reject_reasons()[0]))


# Family 1: Pass on a research done card ─────────────────────────────────────


def test_a_research_done_card_has_a_pass_sheet_of_the_users_reasons(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="rd", stage="briefing_ready", company="Riverbend Goods")
    html = _page(client)
    reasons = _reasons()
    assert reasons
    forms = _forms_to(html, "/jobs/rd/pass")
    assert [labels for _, labels in forms] == [[r] for r in reasons]
    for fields, _ in forms:
        assert fields["next"] == "next"
        assert fields["reason"] in reasons
    assert "Why pass?" in html
    assert 'data-sheet="sheet-research_done-rd-2"' in html
    assert "sheet-research_done-rd-2" in _forms(html).dialogs


def test_pass_in_place_goes_back_to_next_steps_and_passes_the_job(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="rd", stage="briefing_ready")
    reason = _reasons()[0]
    response = _post(client, "/jobs/rd/pass", {**NEXT, "reason": reason})
    assert response.status_code == 303  # type: ignore[attr-defined]
    assert _where(response) == "/next/"
    assert _stage(base, "rd") == "rejected"
    assert _one(base, "SELECT COUNT(*) FROM feedback_log") == 1


def test_pass_in_place_refused_comes_back_with_the_fixed_code(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="ap", stage="applied")
    response = _post(client, "/jobs/ap/pass", {**NEXT, "reason": "Not relevant"})
    assert response.status_code == 303  # type: ignore[attr-defined]
    assert _where(response) == "/next/?action_error=stale"
    assert _stage(base, "ap") == "applied"
    # The notice is the page's own words, not the job page's "Here's where it is now".
    assert _notices(client.get(_where(response)).text) == [("status", STALE)]
    assert "Here's where it is now" not in client.get(_where(response)).text


def test_pass_with_html_or_another_next_is_answered_as_before(base: Path, client: TestClient) -> None:
    for i, (next_value, hx, expected) in enumerate(
        [
            ("next", True, "/jobs/f0/?action_error=stale#actions"),
            ("", False, "/jobs/f1/?action_error=stale#actions"),
            ("job", False, "/jobs/f2/?action_error=stale#actions"),
            ("Next", False, "/jobs/f3/?action_error=stale#actions"),
            ("https://example.org/next/", False, "/jobs/f4/?action_error=stale#actions"),
            ("/next/", False, "/jobs/f5/?action_error=stale#actions"),
        ]
    ):
        seed_job(base, fingerprint=f"f{i}", stage="applied")
        data = {"reason": "Not relevant", "next": next_value}
        response = _post(client, f"/jobs/f{i}/pass", data, hx=hx)
        assert response.status_code == 303, next_value  # type: ignore[attr-defined]
        assert _where(response) == expected, next_value


def test_pass_with_html_still_changes_the_state_as_before(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="rd", stage="briefing_ready")
    response = _post(client, "/jobs/rd/pass", {**NEXT, "reason": _reasons()[0]}, hx=True)
    assert _where(response) == "/jobs/rd/#actions"
    assert _stage(base, "rd") == "rejected"


def test_pass_with_next_decide_still_goes_to_the_deck(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="sc", stage="scored")
    response = _post(client, "/jobs/sc/pass", {"next": "decide", "reason": _reasons()[0], "n": "0"})
    assert _where(response).startswith("/decide/")


def test_the_other_job_routes_ignore_next_next_as_before(base: Path, client: TestClient) -> None:
    """Research, Later and "Hide jobs like this" are not Next steps buttons: ``next=next`` is an unknown name there."""
    seed_job(base, fingerprint="ap", stage="applied")  # both gates refuse it (stale): no prep is started
    routes = {
        "research": {},
        "later": {},
        "hide-like-this": {"choice": "nonsense"},  # a fixed refusal, nothing is written
    }
    for route, data in routes.items():
        url = f"/jobs/ap/{route}"
        expected = _where(_post(client, url, {**data, "next": ""}))
        assert expected.startswith("/jobs/ap/"), route
        for hx in (False, True):
            response = _post(client, url, {**data, **NEXT}, hx=hx)
            assert response.status_code == 303, (route, hx)  # type: ignore[attr-defined]
            assert _where(response) == expected, (route, hx)
    assert _stage(base, "ap") == "applied"


# Family 2: They passed on a no-reply card ───────────────────────────────────


def _no_reply_job(base: Path, fingerprint: str = "ap") -> None:
    job_id = seed_job(
        base, fingerprint=fingerprint, stage="applied", company="Riverbend Goods", stage_updated="2026-03-15 12:00:00"
    )
    add_stage(base, job_id, "applied", at="2026-03-15 12:00:00", old="materials_drafted")


def test_a_no_reply_card_has_they_passed(base: Path, client: TestClient) -> None:
    _no_reply_job(base)
    html = _page(client)
    assert _forms_to(html, "/jobs/ap/they-passed") == [({"next": "next"}, ["They passed"])]


def test_they_passed_in_place_goes_back_to_next_steps(base: Path, client: TestClient) -> None:
    _no_reply_job(base)
    response = _post(client, "/jobs/ap/they-passed", NEXT)
    assert response.status_code == 303  # type: ignore[attr-defined]
    assert _where(response) == "/next/"
    assert _stage(base, "ap") == "not_selected"


def test_they_passed_refused_comes_back_with_the_fixed_code(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="sc", stage="scored")
    response = _post(client, "/jobs/sc/they-passed", NEXT)
    assert _where(response) == "/next/?action_error=stale"
    assert _stage(base, "sc") == "scored"
    assert _notices(client.get(_where(response)).text) == [("status", STALE)]


def test_they_passed_with_html_or_another_next_is_answered_as_before(base: Path, client: TestClient) -> None:
    _no_reply_job(base, "a1")
    response = _post(client, "/jobs/a1/they-passed", NEXT, hx=True)
    assert _where(response) == "/jobs/a1/#actions"
    assert _stage(base, "a1") == "not_selected"
    for i, next_value in enumerate(["", "job", "decide", "Next", "https://example.org/next/"]):
        _no_reply_job(base, f"b{i}")
        response = _post(client, f"/jobs/b{i}/they-passed", {"next": next_value})
        assert _where(response) == f"/jobs/b{i}/#actions", next_value


# Family 3: the email card ───────────────────────────────────────────────────


def _matched_email(base: Path, n: int = 1, stage: str = "applied") -> str:
    job_id = seed_job(base, fingerprint=f"m{n}", stage=stage, company="Riverbend Goods", title="Office Manager")
    _sql(
        base,
        "INSERT INTO rejection_suggestions (gmail_message_id, received_at, detected_at, sender, subject, "
        "body_excerpt, extracted_company, matched_job_id, match_status, confidence, suggested_reason, user_action) "
        "VALUES (?, '2026-03-20 10:00:00', '2026-03-21 10:00:00', 'hr@example.org', 'Your application', "
        "'We went another way.', 'Riverbend Goods', ?, 'exact', 'high', 'company_rejection', 'pending')",
        f"mm{n}",
        job_id,
    )
    return job_id


def _sid(base: Path) -> int:
    return int(_one(base, "SELECT id FROM rejection_suggestions ORDER BY id DESC LIMIT 1"))  # type: ignore[call-overload]


def _action(base: Path, sid: int) -> str:
    return str(_one(base, "SELECT user_action FROM rejection_suggestions WHERE id = ?", sid))


def test_a_matched_email_card_has_yes_no_and_a_job_sheet(base: Path, client: TestClient) -> None:
    _matched_email(base)
    seed_job(base, fingerprint="other", stage="interview", company="Lakeside Supply", title="Planner")
    sid = _sid(base)
    html = _page(client)
    base_url = f"/board/rejections-review/{sid}"
    assert _forms_to(html, f"{base_url}/confirm") == [({"next": "next"}, ["Yes, it's a rejection"])]
    assert _forms_to(html, f"{base_url}/dismiss") == [({"next": "next"}, ["No"])]
    assert _forms_to(html, f"{base_url}/elsewhere") == [({"next": "next"}, ["Applied outside findajob"])]
    [(fields, labels)] = _forms_to(html, f"{base_url}/reattribute")
    assert fields == {"next": "next"}
    assert labels == ["Record rejection"]
    assert "Different job\u2026" in html
    assert "Which job is this about?" in html
    assert "Planner at Lakeside Supply" in html
    assert "Office Manager at Riverbend Goods" in html


def test_an_unmatched_email_card_has_no_yes(base: Path, client: TestClient) -> None:
    _email(base, 1)
    sid = _sid(base)
    html = _page(client)
    assert _forms_to(html, f"/board/rejections-review/{sid}/confirm") == []
    assert len(_forms_to(html, f"/board/rejections-review/{sid}/dismiss")) == 1
    assert _forms_to(html, f"/board/rejections-review/{sid}/elsewhere") == [
        ({"next": "next"}, ["Applied outside findajob"])
    ]
    assert "No jobs are waiting on a reply, so there is nothing to choose." in html


def test_confirm_in_place(base: Path, client: TestClient) -> None:
    _matched_email(base)
    sid = _sid(base)
    response = _post(client, f"/board/rejections-review/{sid}/confirm", NEXT)
    assert response.status_code == 303  # type: ignore[attr-defined]
    assert _where(response) == "/next/"
    assert _stage(base, "m1") == "not_selected"
    assert _action(base, sid) != "pending"


def test_dismiss_in_place(base: Path, client: TestClient) -> None:
    _matched_email(base)
    sid = _sid(base)
    response = _post(client, f"/board/rejections-review/{sid}/dismiss", NEXT)
    assert _where(response) == "/next/"
    assert _action(base, sid) == "dismissed"
    assert _stage(base, "m1") == "applied"


def test_elsewhere_in_place(base: Path, client: TestClient) -> None:
    # #1558: a real rejection for a job findajob does not track. The email leaves; no job changes.
    _matched_email(base)
    sid = _sid(base)
    response = _post(client, f"/board/rejections-review/{sid}/elsewhere", NEXT)
    assert _where(response) == "/next/"
    assert _action(base, sid) == "elsewhere"
    assert _stage(base, "m1") == "applied"


def test_reattribute_in_place(base: Path, client: TestClient) -> None:
    _matched_email(base)
    other = seed_job(base, fingerprint="other", stage="interview", company="Lakeside Supply")
    sid = _sid(base)
    response = _post(client, f"/board/rejections-review/{sid}/reattribute", {**NEXT, "job_id": other})
    assert _where(response) == "/next/"
    assert _stage(base, "other") == "not_selected"
    assert _stage(base, "m1") == "applied"
    assert _action(base, sid) != "pending"


def test_a_refused_email_answer_in_place_carries_the_fixed_code(base: Path, client: TestClient) -> None:
    _matched_email(base)
    outreach = seed_job(base, fingerprint="out", stage="applied", synthetic=1)
    scored = seed_job(base, fingerprint="sc", stage="scored")
    sid = _sid(base)
    wrong_target = _post(client, f"/board/rejections-review/{sid}/reattribute", {**NEXT, "job_id": outreach})
    assert _where(wrong_target) == "/next/?action_error=pick_job"
    wrong_stage = _post(client, f"/board/rejections-review/{sid}/reattribute", {**NEXT, "job_id": scored})
    assert _where(wrong_stage) == "/next/?action_error=email_moved"
    missing = _post(client, f"/board/rejections-review/{sid}/reattribute", {**NEXT, "job_id": "no-such-job"})
    assert _where(missing) == "/next/?action_error=pick_job"
    _sql(base, "UPDATE jobs SET stage = 'scored' WHERE fingerprint = 'm1'")
    moved = _post(client, f"/board/rejections-review/{sid}/confirm", NEXT)
    assert _where(moved) == "/next/?action_error=email_moved"
    assert _action(base, sid) == "pending"
    for url in (_where(wrong_target), _where(moved)):
        assert _notices(client.get(url).text)


def test_a_missing_suggestion_is_still_a_404_in_place(client: TestClient) -> None:
    assert _post(client, "/board/rejections-review/999/confirm", NEXT).status_code == 404  # type: ignore[attr-defined]


def test_email_answers_with_html_or_another_next_are_answered_as_before(base: Path, client: TestClient) -> None:
    _matched_email(base)
    sid = _sid(base)
    url = f"/board/rejections-review/{sid}"
    for next_value in ("", "decide", "Next", "https://example.org/next/"):
        response = _post(client, f"{url}/dismiss", {"next": next_value})
        assert _where(response) == "/board/rejections-review/", next_value
    hx = _post(client, f"{url}/dismiss", NEXT, hx=True)
    assert hx.status_code == 200  # type: ignore[attr-defined]
    assert hx.text == ""  # type: ignore[attr-defined]
    # The plain 409 stays plain for a refusal without ``next=next`` and for HTMX.
    _sql(base, "UPDATE rejection_suggestions SET user_action = 'pending'")
    _sql(base, "UPDATE jobs SET stage = 'scored' WHERE fingerprint = 'm1'")
    for kwargs in ({"data": {}}, {"data": NEXT, "headers": HX}, {"data": {"next": "decide"}}):
        refused = client.post(f"{url}/confirm", follow_redirects=False, **kwargs)  # type: ignore[arg-type]
        assert refused.status_code == 409
        assert refused.json()["detail"] == rejection_words.EMAIL_MOVED
    assert _post(client, f"{url}/confirm", {"next": "Next"}).status_code == 409  # type: ignore[attr-defined]


def test_a_confirm_with_html_keeps_its_empty_answer(base: Path, client: TestClient) -> None:
    _matched_email(base)
    sid = _sid(base)
    response = _post(client, f"/board/rejections-review/{sid}/confirm", NEXT, hx=True)
    assert response.status_code == 200  # type: ignore[attr-defined]
    assert _stage(base, "m1") == "not_selected"


# Family 4 (route side): rules ───────────────────────────────────────────────


def _proposal_id(base: Path) -> int:
    return int(_one(base, "SELECT id FROM filter_proposals ORDER BY id DESC LIMIT 1"))  # type: ignore[call-overload]


def _status(base: Path, pid: int) -> str:
    return str(_one(base, "SELECT status FROM filter_proposals WHERE id = ?", pid))


def _set_danger(base: Path, pid: int, danger: int) -> None:
    _sql(base, "UPDATE filter_proposals SET preview_danger_count = ? WHERE id = ?", danger, pid)


def test_a_rule_card_hides_or_skips_in_place_with_no_pattern_in_the_page(base: Path, client: TestClient) -> None:
    _proposal(base, 1)
    pid = _proposal_id(base)
    html = _page(client)
    assert _forms_to(html, f"/board/filter-proposals/{pid}/apply") == [({"next": "next"}, ["Hide them"])]
    assert _forms_to(html, f"/board/filter-proposals/{pid}/skip") == [({"next": "next"}, ["No, keep showing them"])]
    assert "Hide jobs with \u201cwarehouse associate1\u201d in the title?" in visible_text(html)
    assert "\\b" not in html
    assert "/board/filter-proposals/" not in [a.get("href") for t, a in _tags(html) if t == "a"]


def test_the_hide_them_form_applies_the_stored_pattern_and_the_card_leaves(base: Path, client: TestClient) -> None:
    _proposal(base, 1)
    pid = _proposal_id(base)
    stored = str(_one(base, "SELECT pattern FROM filter_proposals WHERE id = ?", pid))
    [(fields, _)] = _forms_to(_page(client), f"/board/filter-proposals/{pid}/apply")
    response = _post(client, f"/board/filter-proposals/{pid}/apply", fields)
    assert _where(response) == f"/next/?done=rule_hidden&rule={pid}"
    assert _status(base, pid) == "applied"
    assert str(_one(base, "SELECT pattern FROM filter_proposals WHERE id = ?", pid)) == stored
    assert "findajob suggests" not in visible_text(_page(client))


def test_the_skip_form_skips_and_the_card_leaves(base: Path, client: TestClient) -> None:
    _proposal(base, 1)
    pid = _proposal_id(base)
    [(fields, _)] = _forms_to(_page(client), f"/board/filter-proposals/{pid}/skip")
    assert _where(_post(client, f"/board/filter-proposals/{pid}/skip", fields)) == "/next/?done=rule_skipped"
    assert _status(base, pid) == "skipped"
    assert "findajob suggests" not in visible_text(_page(client))


def test_a_rule_card_with_danger_shows_have_a_look_and_no_hide_them(base: Path, client: TestClient) -> None:
    _proposal(base, 1)
    pid = _proposal_id(base)
    _set_danger(base, pid, 2)
    html = _page(client)
    assert _forms_to(html, f"/board/filter-proposals/{pid}/apply") == []
    assert _forms_to(html, f"/board/filter-proposals/{pid}/skip") == []
    text = visible_text(html)
    assert "No, keep showing them" not in text  # the line still says what Hide them does; only the button is gone
    look = [a for a, label in _anchors(html) if label == "Have a look"]
    assert [a["href"] for a in look] == ["/board/filter-proposals/"]


def test_a_rule_card_reads_the_danger_count_of_each_rule(base: Path, client: TestClient) -> None:
    _proposal(base, 1)
    safe = _proposal_id(base)
    _proposal(base, 2)
    risky = _proposal_id(base)
    _set_danger(base, risky, 1)
    html = _page(client)
    assert len(_forms_to(html, f"/board/filter-proposals/{safe}/apply")) == 1
    assert _forms_to(html, f"/board/filter-proposals/{risky}/apply") == []
    assert [label for _, label in _anchors(html) if label == "Have a look"] == ["Have a look"]


def test_the_words_of_a_rule_card_are_the_rules_page_words(base: Path) -> None:
    assert next_steps.HIDE_THEM is rule_button_words.HIDE_THEM
    assert filter_proposals.HIDE_THEM is rule_button_words.HIDE_THEM
    assert next_steps.SKIP is rule_button_words.SKIP
    assert filter_proposals.SKIP is rule_button_words.SKIP


def test_apply_in_place_goes_back_to_next_steps_with_the_stored_pattern(base: Path, client: TestClient) -> None:
    _proposal(base, 1)
    pid = _proposal_id(base)
    stored = str(_one(base, "SELECT pattern FROM filter_proposals WHERE id = ?", pid))
    response = _post(client, f"/board/filter-proposals/{pid}/apply", NEXT)
    assert response.status_code == 303  # type: ignore[attr-defined]
    assert _where(response) == f"/next/?done=rule_hidden&rule={pid}"
    assert _status(base, pid) == "applied"
    assert str(_one(base, "SELECT pattern FROM filter_proposals WHERE id = ?", pid)) == stored


def test_apply_in_place_never_bypasses_the_danger_confirm(base: Path, client: TestClient) -> None:
    _proposal(base, 1)
    pid = _proposal_id(base)
    seed_job(base, fingerprint="d1", title="Warehouse Associate1 Lead", stage="scored", relevance_score=9)
    for data in (NEXT, {**NEXT, "confirm": "1"}):
        response = _post(client, f"/board/filter-proposals/{pid}/apply", data)
        assert response.status_code == 303  # type: ignore[attr-defined]
        assert _where(response) == "/board/filter-proposals/?action_error=needs_confirm"
        assert _status(base, pid) == "pending"
        # The rules page says why the rule is still waiting (M3); Learned stays silent for the code.
        assert _notices(client.get(_where(response)).text) == [("status", NEEDS_CONFIRM)]
        assert "Choose Hide them to see them first" not in client.get("/learned/?action_error=needs_confirm").text
    assert _one(base, "SELECT relevance_score FROM jobs WHERE fingerprint = 'd1'") == 9


def test_apply_in_place_with_a_bad_pattern_goes_to_the_rules_page(base: Path, client: TestClient) -> None:
    _sql(base, "INSERT INTO filter_proposals (pattern, pattern_norm, status) VALUES ('(', 'bad', 'pending')")
    pid = _proposal_id(base)
    response = _post(client, f"/board/filter-proposals/{pid}/apply", NEXT)
    assert _where(response) == "/board/filter-proposals/"
    assert _status(base, pid) == "pending"


def test_apply_in_place_for_a_decided_rule_still_answers_next_steps(base: Path, client: TestClient) -> None:
    _proposal(base, 1)
    pid = _proposal_id(base)
    _sql(base, "UPDATE filter_proposals SET status = 'skipped' WHERE id = ?", pid)
    assert _where(_post(client, f"/board/filter-proposals/{pid}/apply", NEXT)) == "/next/"
    assert _status(base, pid) == "skipped"


def test_skip_in_place(base: Path, client: TestClient) -> None:
    _proposal(base, 1)
    pid = _proposal_id(base)
    response = _post(client, f"/board/filter-proposals/{pid}/skip", NEXT)
    assert response.status_code == 303  # type: ignore[attr-defined]
    assert _where(response) == "/next/?done=rule_skipped"
    assert _status(base, pid) == "skipped"


def test_rule_answers_with_html_or_another_next_are_answered_as_before(base: Path, client: TestClient) -> None:
    for i, next_value in enumerate(["", "decide", "Next", "https://example.org/next/", "rules"]):
        _proposal(base, i)
        pid = _proposal_id(base)
        response = _post(client, f"/board/filter-proposals/{pid}/skip", {"next": next_value})
        assert _where(response) == "/board/filter-proposals/", next_value
        assert _status(base, pid) == "skipped"
    _proposal(base, 9)
    pid = _proposal_id(base)
    hx = _post(client, f"/board/filter-proposals/{pid}/apply", NEXT, hx=True)
    assert hx.status_code == 200  # type: ignore[attr-defined]
    assert hx.text == ""  # type: ignore[attr-defined]
    assert _status(base, pid) == "applied"
    _proposal(base, 10)
    pid = _proposal_id(base)
    seed_job(base, fingerprint="d2", title="Warehouse Associate10 Lead", stage="scored", relevance_score=9)
    confirm = _post(client, f"/board/filter-proposals/{pid}/apply", NEXT, hx=True)
    assert confirm.status_code == 200  # type: ignore[attr-defined]
    assert 'name="confirm" value="1"' in confirm.text  # type: ignore[attr-defined]
    assert _status(base, pid) == "pending"


# Family 5: Update now ───────────────────────────────────────────────────────


@pytest.fixture()
def banner(monkeypatch: pytest.MonkeyPatch) -> None:
    """A new version is available (the page's update card shows)."""
    from findajob.web import update_check

    monkeypatch.setattr(
        update_check,
        "update_banner_state",
        lambda request, background_tasks: update_check.UpdateBanner(
            current="0.42.0", latest="0.43.0", substrate="docker", changelog_url="https://example.org/changelog"
        ),
    )


def _can_update(monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    monkeypatch.setattr(watchtower, "watchtower_button_enabled", lambda: enabled)
    monkeypatch.setattr(watchtower, "watchtower_token_usable", lambda: enabled)


def test_the_update_card_has_update_now_only_when_the_trigger_is_set_up(
    client: TestClient, banner: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _can_update(monkeypatch, True)
    html = _page(client)
    assert _forms_to(html, "/update/now") == [({"next": "next"}, ["Update now"])]
    assert "How to update" in html
    _can_update(monkeypatch, False)
    html = _page(client)
    assert _forms_to(html, "/update/now") == []
    assert "Update now" not in html
    assert "How to update" in html


def test_a_token_that_cannot_be_sent_gets_no_update_now_button(
    client: TestClient, banner: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The trigger is set up but its token cannot go in a header: the button could only fail."""
    monkeypatch.setattr(watchtower, "watchtower_button_enabled", lambda: True)
    monkeypatch.setattr(watchtower, "watchtower_token_usable", lambda: False)
    html = _page(client)
    assert _forms_to(html, "/update/now") == []
    assert "Update now" not in html
    assert "How to update" in html


def test_update_now_in_place_answers_started(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    _can_update(monkeypatch, True)
    monkeypatch.setattr(watchtower, "watchtower_token_usable", lambda: True)
    monkeypatch.setattr(watchtower, "trigger_watchtower_update", lambda: True)
    response = _post(client, "/update/now", NEXT)
    assert response.status_code == 303  # type: ignore[attr-defined]
    assert _where(response) == "/next/?done=update_started"
    assert _notices(client.get(_where(response)).text) == [("status", UPDATE_STARTED)]


def test_update_now_in_place_answers_failed(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    _can_update(monkeypatch, True)
    monkeypatch.setattr(watchtower, "watchtower_token_usable", lambda: True)
    monkeypatch.setattr(watchtower, "trigger_watchtower_update", lambda: False)
    assert _where(_post(client, "/update/now", NEXT)) == "/next/?action_error=update_failed"
    # A token that cannot be sent fails the same way, and the trigger is not called.
    monkeypatch.setattr(watchtower, "watchtower_token_usable", lambda: False)
    monkeypatch.setattr(watchtower, "trigger_watchtower_update", lambda: pytest.fail("called"))
    assert _where(_post(client, "/update/now", NEXT)) == "/next/?action_error=update_failed"


def test_update_now_with_html_or_another_next_lands_on_next_steps_too(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """The old dashboard banner is gone, so every answer lands on Next steps, whatever ``next`` says."""
    _can_update(monkeypatch, True)
    monkeypatch.setattr(watchtower, "watchtower_token_usable", lambda: True)
    monkeypatch.setattr(watchtower, "trigger_watchtower_update", lambda: True)
    assert _where(_post(client, "/update/now")) == "/next/?done=update_started"
    assert _where(_post(client, "/update/now", NEXT, hx=True)) == "/next/?done=update_started"
    for other in ("decide", "Next", "https://example.org/next/"):
        assert _where(_post(client, "/update/now", {"next": other})) == "/next/?done=update_started"
    monkeypatch.setattr(watchtower, "trigger_watchtower_update", lambda: False)
    assert _where(_post(client, "/update/now")) == "/next/?action_error=update_failed"
    monkeypatch.setattr(watchtower, "watchtower_token_usable", lambda: False)
    assert _where(_post(client, "/update/now")) == "/next/?action_error=update_failed"


# The poll and the inventory ─────────────────────────────────────────────────


def test_the_poll_waits_while_a_sheet_is_open(base: Path, client: TestClient) -> None:
    job_id = seed_job(base, fingerprint="rs", stage="prep_in_progress")
    _sql(base, "INSERT INTO background_tasks (job_id, kind, status) VALUES (?, 'prep', 'running')", job_id)
    html = _page(client)
    trigger = "every 10s [document.visibilityState === 'visible' && !document.querySelector('#next-body dialog[open]')]"
    assert f'hx-trigger="{trigger}"' in html


def test_no_route_is_added_under_next(client: TestClient) -> None:
    routes = {(m, r.path) for r in client.app.routes for m in getattr(r, "methods", ()) if r.path.startswith("/next")}  # type: ignore[attr-defined]
    assert routes == {("GET", "/next/"), ("GET", "/next/steps")}


# ── the confirmation after Hide them, and the skip and undo notices (#1559) ───

HIDDEN = "Done. findajob hides jobs with \u201cwarehouse associate1\u201d in the title now and any new ones it finds."
SKIPPED = "OK, findajob will keep showing them. It will ask again only if you pass on more jobs like these."
UNDONE = "Rule undone. Those jobs are back."


def _hide(base: Path, client: TestClient) -> int:
    _proposal(base, 1)
    pid = _proposal_id(base)
    [(fields, _)] = _forms_to(_page(client), f"/board/filter-proposals/{pid}/apply")
    _post(client, f"/board/filter-proposals/{pid}/apply", fields)
    assert _status(base, pid) == "applied"
    return pid


def test_next_url_keeps_a_rule_id_only_with_done_and_only_a_positive_int() -> None:
    assert return_to.next_url(done="rule_hidden", rule=7) == "/next/?done=rule_hidden&rule=7"
    assert return_to.next_url(rule=7) == "/next/"
    assert return_to.next_url(done="rule_hidden", rule=0) == "/next/?done=rule_hidden"
    assert return_to.next_url(done="rule_hidden", rule=-3) == "/next/?done=rule_hidden"
    assert return_to.next_url(done="rule_hidden", rule=return_to.MAX_RULE_ID + 1) == "/next/?done=rule_hidden"


def test_the_notice_after_hide_them_has_the_words_and_an_undo_form(base: Path, client: TestClient) -> None:
    pid = _hide(base, client)
    html = client.get(f"/next/?done=rule_hidden&rule={pid}").text
    assert HIDDEN in " ".join(visible_text(html).split())
    assert _forms_to(html, f"/board/filter-proposals/{pid}/revert") == [({"next": "next"}, ["Undo"])]
    assert "\\b" not in html


def test_undo_in_the_notice_comes_back_to_next_steps_and_a_reload_shows_nothing(base: Path, client: TestClient) -> None:
    pid = _hide(base, client)
    response = _post(client, f"/board/filter-proposals/{pid}/revert", {"next": "next"})
    assert _where(response) == "/next/?done=rule_undone"
    assert _status(base, pid) == "reverted"
    assert UNDONE in visible_text(client.get("/next/?done=rule_undone").text)
    assert HIDDEN not in " ".join(visible_text(client.get(f"/next/?done=rule_hidden&rule={pid}").text).split())


def test_undo_of_a_rule_that_is_gone_says_so_on_next_steps(base: Path, client: TestClient) -> None:
    pid = _hide(base, client)
    _post(client, f"/board/filter-proposals/{pid}/revert", {"next": "next"})
    again = _post(client, f"/board/filter-proposals/{pid}/revert", {"next": "next"})
    assert _where(again) == "/next/?action_error=rule_gone"
    assert "That rule was already undone." in visible_text(client.get(_where(again)).text)


def test_the_skip_notice_says_when_it_will_ask_again(base: Path, client: TestClient) -> None:
    _proposal(base, 1)
    pid = _proposal_id(base)
    _post(client, f"/board/filter-proposals/{pid}/skip", {"next": "next"})
    assert SKIPPED in visible_text(client.get("/next/?done=rule_skipped").text)


@pytest.mark.parametrize("rule", ["", "abc", "0", "-1", "99999", "1.5", "1 OR 1", "99999999999"])
def test_a_missing_bad_or_unapplied_rule_id_shows_no_confirmation(base: Path, client: TestClient, rule: str) -> None:
    _proposal(base, 1)  # pending, never applied
    assert "Undo" not in visible_text(client.get(f"/next/?done=rule_hidden&rule={rule}").text)


def test_a_pending_rule_id_does_not_confirm_a_hide(base: Path, client: TestClient) -> None:
    _proposal(base, 1)
    pid = _proposal_id(base)
    assert "Undo" not in visible_text(client.get(f"/next/?done=rule_hidden&rule={pid}").text)


def test_apply_from_the_page_without_a_next_name_keeps_the_old_answer(base: Path, client: TestClient) -> None:
    _proposal(base, 1)
    pid = _proposal_id(base)
    assert _where(_post(client, f"/board/filter-proposals/{pid}/apply")) == "/board/filter-proposals/"


def test_a_second_hide_them_on_a_decided_rule_goes_to_plain_next_steps(base: Path, client: TestClient) -> None:
    pid = _hide(base, client)
    assert _where(_post(client, f"/board/filter-proposals/{pid}/apply", {"next": "next"})) == "/next/"
