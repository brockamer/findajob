"""The job page's way back to the list it was opened from (#1461, Task 1).

A job page opened from All jobs or from Next steps carries its origin in the query string
(``?from=jobs&<list pairs>`` or ``?from=next``). The page links back to that list, and every
form on the page posts to a URL that carries the same origin, so the link survives an action.
The origin is built only from the fixed names ``jobs`` / ``next`` and from values
``ListState.parse`` accepts: nothing a request sends is echoed into a URL.

Every job here is fictional.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
from fastapi.testclient import TestClient

from findajob import actions, config_loader
from findajob.web import all_jobs, return_to
from findajob.web.all_jobs import ListState
from findajob.web.return_to import (
    ALL_JOBS_ORIGIN,
    BACK_TO_ALL_JOBS,
    BACK_TO_NEXT,
    NEXT_ORIGIN,
    Origin,
    parse_fingerprint,
    result_pairs,
)
from tests.job_page_seed import make_base, seed_job
from tests.plain_copy import assert_plain


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    return make_base(tmp_path, monkeypatch)


@pytest.fixture(autouse=True)
def _default_reasons(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", tmp_path / "config" / "reject_reasons.yaml")


@pytest.fixture(autouse=True)
def _config_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_loader, "_RULES_PATH", tmp_path / "config" / "prefilter_rules.yaml")
    monkeypatch.setattr(config_loader, "_PROFILE_PATH", tmp_path / "candidate_context" / "profile.md")
    config_loader._reset_cache()


@pytest.fixture()
def popen_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    class _FakePopen:
        pid = 99999

        def __init__(self, args, **_kw):
            calls.append(args)

    monkeypatch.setattr(actions.subprocess, "Popen", _FakePopen)
    return calls


@pytest.fixture()
def client(base: Path, popen_calls: list[list[str]]) -> TestClient:
    from findajob.web.app import create_app

    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app, follow_redirects=False)


class _Page(HTMLParser):
    """Links, post forms (with their ``action``), and ``hx-post`` addresses of one page."""

    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []  # (href, link text)
        self.form_actions: list[str] = []
        self.hx_posts: list[str] = []
        self._href: str | None = None
        self._text = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "a" and a.get("href"):
            self._href = a["href"] or ""
            self._text = ""
        elif tag == "form" and a.get("method") == "post":
            self.form_actions.append(a.get("action") or "")
        if a.get("hx-post"):
            self.hx_posts.append(a["hx-post"] or "")

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._text += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._href is not None:
            self.links.append((self._href, self._text.strip()))
            self._href = None


def _page(html: str) -> _Page:
    parser = _Page()
    parser.feed(html)
    return parser


def _back_link(html: str) -> tuple[str, str] | None:
    """The one link whose text starts with "Back to"."""
    found = [(h, t) for h, t in _page(html).links if t.startswith("Back to")]
    assert len(found) <= 1, found
    return found[0] if found else None


def _query(url: str) -> list[tuple[str, str]]:
    return parse_qsl(urlsplit(url).query, keep_blank_values=True)


def _get(client: TestClient, url: str) -> str:
    response = client.get(url)
    assert response.status_code == 200, (url, response.status_code)
    assert_plain(response.text)
    return response.text


# ── the back link ──────────────────────────────────────────────────────────────


def test_from_all_jobs_the_page_links_back_to_the_list_with_its_filters(base: Path, client: TestClient) -> None:
    seed_job(base, stage="scored")
    html = _get(client, "/jobs/fp/?from=jobs&view=new&q=coordinator&sort=found")
    href, label = _back_link(html)  # type: ignore[misc]
    assert label == "Back to All jobs" == BACK_TO_ALL_JOBS
    assert urlsplit(href).path == "/jobs/"
    assert urlsplit(href).netloc == ""
    pairs = dict(_query(href))
    assert pairs["view"] == "new" and pairs["q"] == "coordinator"
    assert "from" not in pairs
    # The link restores the state the list had: parsing it gives the same state.
    assert ListState.parse(pairs) == ListState.parse({"view": "new", "q": "coordinator", "sort": "found"})


def test_from_next_steps_the_page_links_back_to_next_steps(base: Path, client: TestClient) -> None:
    seed_job(base, stage="scored")
    html = _get(client, "/jobs/fp/?from=next")
    assert _back_link(html) == ("/next/", "Back to Next steps")
    assert BACK_TO_NEXT == "Back to Next steps"


@pytest.mark.parametrize(
    "query",
    ["", "?from=", "?from=board", "?from=Next", "?from=JOBS", "?from=https://evil.example/", "?from=//evil.example"],
)
def test_an_unknown_origin_links_to_all_jobs(base: Path, client: TestClient, query: str) -> None:
    seed_job(base, stage="scored")
    html = _get(client, f"/jobs/fp/{query}")
    assert _back_link(html) == ("/jobs/", "Back to All jobs")
    # The forms carry the safe default origin, never the request's own value.
    actions_ = [a for a in _page(html).form_actions if a.startswith("/jobs/fp/")]
    assert actions_
    assert all(a.endswith("?from=jobs") for a in actions_), actions_
    assert "evil" not in html


def test_crafted_list_values_never_reach_another_host(base: Path, client: TestClient) -> None:
    seed_job(base, stage="scored")
    url = "/jobs/fp/?from=jobs&view=//evil.example&sort=x&q=a%0D%0ASet-Cookie:%20x=1&match=zzz&show=evil"
    html = _get(client, url)
    href, _ = _back_link(html)  # type: ignore[misc]
    assert urlsplit(href).netloc == ""
    assert urlsplit(href).path == "/jobs/"
    assert "\r" not in href and "\n" not in href
    assert "evil" not in html
    pairs = dict(_query(href))
    assert pairs["view"] == all_jobs.DEFAULT_VIEW
    assert "sort" not in pairs
    for form_action in _page(html).form_actions:
        assert "\r" not in form_action and "\n" not in form_action and "evil" not in form_action


def test_the_back_link_is_built_from_the_parsed_state(base: Path, client: TestClient) -> None:
    seed_job(base, stage="scored")
    html = _get(client, "/jobs/fp/?from=jobs&view=new&junk=1&view=all")
    href, _ = _back_link(html)  # type: ignore[misc]
    assert "junk" not in href


# ── every action keeps the origin ──────────────────────────────────────────────

ORIGIN = "from=jobs&view=new&q=coordinator"


def _own_forms(html: str) -> list[str]:
    """Every post form on the page that goes to this job's own routes (``/jobs/fp/…``)."""
    return [a for a in _page(html).form_actions if a.startswith("/jobs/fp/")]


@pytest.mark.parametrize("stage", ["scored", "briefing_ready", "materials_drafted", "applied", "interview", "offer"])
def test_every_form_on_the_page_carries_the_origin(base: Path, client: TestClient, stage: str) -> None:
    seed_job(base, stage=stage)
    html = _get(client, f"/jobs/fp/?{ORIGIN}")
    forms = _own_forms(html)
    assert forms
    for form_action in forms:
        pairs = _query(form_action)
        assert pairs[0] == ("from", "jobs"), form_action
        assert ("view", "new") in pairs and ("q", "coordinator") in pairs, form_action


@pytest.mark.parametrize("stage", ["rejected", "waitlisted", "not_selected", "withdrawn"])
def test_the_forms_of_a_closed_job_carry_the_origin(base: Path, client: TestClient, stage: str) -> None:
    seed_job(base, stage=stage, reject_reason="Not a good fit")
    html = _get(client, f"/jobs/fp/?{ORIGIN}")
    forms = _own_forms(html)
    assert forms
    assert all(("from", "jobs") in _query(f) and ("view", "new") in _query(f) for f in forms), forms


def test_the_redo_the_prep_pack_sheet_carries_the_origin(base: Path, client: TestClient) -> None:
    seed_job(base, stage="interview")
    redo = [a for a in _own_forms(_get(client, f"/jobs/fp/?{ORIGIN}")) if "/interview" in a]
    assert len(redo) == 1 and ("from", "jobs") in _query(redo[0])


def test_the_hide_and_different_job_sheets_carry_the_origin(base: Path, client: TestClient) -> None:
    seed_job(base, stage="scored")
    hide = [a for a in _own_forms(_get(client, f"/jobs/fp/?{ORIGIN}")) if "/hide-like-this" in a]
    assert len(hide) == 2  # the title form and the describe form
    assert all(("from", "jobs") in _query(a) for a in hide)
    seed_job(base, fingerprint="gone", stage="not_selected", reject_reason="Position filled")
    html = _get(client, f"/jobs/gone/?{ORIGIN}")
    moved = [a for a in _page(html).form_actions if "/different-job" in a]
    assert moved and all(("from", "jobs") in _query(a) for a in moved)


def test_the_applied_toast_undo_carries_the_origin(base: Path, client: TestClient) -> None:
    seed_job(base, stage="materials_drafted")
    post = client.post(f"/jobs/fp/applied?{ORIGIN}")
    assert post.status_code == 303
    html = _get(client, post.headers["location"].split("#")[0])
    posts = [p for p in _page(html).hx_posts if p.startswith("/jobs/fp/undo-applied")]
    assert len(posts) == 1
    assert ("from", "jobs") in _query(posts[0]) and ("view", "new") in _query(posts[0])


def test_the_notes_form_carries_the_origin(base: Path, client: TestClient) -> None:
    seed_job(base, stage="scored")
    html = _get(client, f"/jobs/fp/?{ORIGIN}")
    notes = [a for a in _own_forms(html) if "/notes" in a]
    assert notes and ("from", "jobs") in _query(notes[0])
    saved = client.post(f"/jobs/fp/notes?{ORIGIN}", data={"notes": "call on Monday"})
    assert saved.status_code == 303
    path_query, _, fragment = saved.headers["location"].partition("#")
    assert fragment == "notes"
    assert path_query.startswith("/jobs/fp/?")
    assert ("from", "jobs") in _query(path_query) and ("done", "notes_saved") in _query(path_query)


def test_from_next_the_forms_carry_from_next(base: Path, client: TestClient) -> None:
    seed_job(base, stage="scored")
    html = _get(client, "/jobs/fp/?from=next")
    forms = _own_forms(html)
    assert forms and all(a.endswith("?from=next") for a in forms), forms


# ── what a post answers ────────────────────────────────────────────────────────


def test_a_refused_action_keeps_the_origin_in_the_answer(base: Path, client: TestClient) -> None:
    seed_job(base, stage="applied")
    r = client.post("/jobs/fp/research?from=jobs&view=new")
    assert r.status_code == 303
    assert r.headers["location"] == "/jobs/fp/?from=jobs&view=new&action_error=stale#actions"


def test_the_link_survives_one_action(base: Path, client: TestClient) -> None:
    seed_job(base, stage="applied")
    r = client.post("/jobs/fp/research?from=jobs&view=new")
    html = _get(client, r.headers["location"].split("#")[0])
    href, label = _back_link(html)  # type: ignore[misc]
    assert label == "Back to All jobs"
    assert dict(_query(href))["view"] == "new"
    assert all(("from", "jobs") in _query(a) for a in _own_forms(html))


def test_a_done_action_keeps_the_origin_in_the_answer(base: Path, client: TestClient) -> None:
    seed_job(base, stage="materials_drafted")
    r = client.post("/jobs/fp/applied?from=jobs&view=new")
    assert r.headers["location"] == "/jobs/fp/?from=jobs&view=new&done=applied#actions"


def test_from_next_an_action_answers_with_from_next(base: Path, client: TestClient) -> None:
    seed_job(base, stage="applied")
    r = client.post("/jobs/fp/research?from=next")
    assert r.headers["location"] == "/jobs/fp/?from=next&action_error=stale#actions"


def test_a_post_with_no_valid_origin_answers_as_before(base: Path, client: TestClient) -> None:
    seed_job(base, stage="applied")
    for query in ("", "?from=", "?from=board", "?from=https://evil.example/", "?view=new", "?from=JOBS"):
        r = client.post(f"/jobs/fp/research{query}")
        assert (r.status_code, r.headers["location"]) == (303, "/jobs/fp/?action_error=stale#actions"), query


def test_crafted_origin_on_a_post_never_leaves_the_job_page(base: Path, client: TestClient) -> None:
    seed_job(base, stage="applied")
    r = client.post("/jobs/fp/research?from=jobs&view=//evil.example&q=a%0D%0Ab&sort=x")
    location = r.headers["location"]
    assert (r.status_code, urlsplit(location).netloc, urlsplit(location).path) == (303, "", "/jobs/fp/")
    assert "\r" not in location and "\n" not in location
    assert "evil" not in location


def test_the_decide_and_next_answers_are_unchanged_by_an_origin(base: Path, client: TestClient) -> None:
    seed_job(base, stage="applied")
    on_next = client.post("/jobs/fp/pass?from=jobs&view=new", data={"next": "next", "reason": "Other"})
    assert on_next.headers["location"] == "/next/?action_error=stale"
    seed_job(base, fingerprint="d1", stage="applied")
    decided = client.post("/jobs/d1/pass?from=jobs&view=new", data={"next": "decide", "reason": "Other"})
    assert decided.headers["location"].startswith("/decide/")


def test_undo_applied_redirect_carries_the_origin(base: Path, client: TestClient) -> None:
    seed_job(base, stage="materials_drafted")
    client.post("/jobs/fp/applied")
    r = client.post("/jobs/fp/undo-applied?from=jobs&view=new", headers={"HX-Request": "true"})
    assert r.status_code == 200
    assert r.headers["HX-Redirect"] == "/jobs/fp/?from=jobs&view=new#actions"


# ── the links that open a job page ─────────────────────────────────────────────


def test_all_jobs_rows_open_the_job_with_the_list_state(base: Path, client: TestClient) -> None:
    seed_job(base, stage="scored")
    html = _get(client, "/jobs/?view=all&q=coordinator&show=&rows=")
    rows = [h for h, _ in _page(html).links if h.startswith("/jobs/fp/")]
    assert len(rows) == 1
    pairs = _query(rows[0])
    assert pairs[0] == ("from", "jobs")
    assert dict(pairs)["view"] == "all" and dict(pairs)["q"] == "coordinator"


def test_show_more_rows_carry_the_list_state_too(base: Path, client: TestClient) -> None:
    for i in range(all_jobs.PAGE_SIZE + 2):
        seed_job(base, fingerprint=f"j{i:03d}", stage="scored", title=f"Coordinator {i}")
    html = client.get(
        "/jobs/rows?view=all&sort=found&show=&rows=&offset=" + str(all_jobs.PAGE_SIZE), headers={"HX-Request": "true"}
    ).text
    rows = [h for h, _ in _page(html).links if h.startswith("/jobs/j")]
    assert rows
    for href in rows:
        assert ("from", "jobs") in _query(href) and ("sort", "found") in _query(href), href


def test_next_steps_open_links_carry_from_next(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="rd", stage="briefing_ready")
    html = _get(client, "/next/")
    opened = [h for h, _ in _page(html).links if h.startswith("/jobs/rd/")]
    assert opened
    assert all(h.endswith("?from=next") for h in opened), opened


# ── return_to units ────────────────────────────────────────────────────────────


def test_origin_query_and_names() -> None:
    assert NEXT_ORIGIN.query() == "?from=next"
    assert ALL_JOBS_ORIGIN.query() == "?from=jobs"
    origin = Origin("jobs", (("view", "new"), ("q", "a&b=c d")))
    assert origin.query() == "?from=jobs&view=new&q=a%26b%3Dc+d"
    assert origin.pairs() == [("from", "jobs"), ("view", "new"), ("q", "a&b=c d")]
    assert origin.back_label == BACK_TO_ALL_JOBS
    assert NEXT_ORIGIN.back_label == BACK_TO_NEXT


def test_origin_list_url() -> None:
    assert NEXT_ORIGIN.list_url() == "/next/"
    assert ALL_JOBS_ORIGIN.list_url() == "/jobs/"
    origin = Origin("jobs", (("view", "new"), ("q", "x y")))
    assert origin.list_url() == "/jobs/?view=new&q=x+y"
    assert origin.list_url(done="later", job="fp-1") == "/jobs/?view=new&q=x+y&done=later&job=fp-1"
    assert ALL_JOBS_ORIGIN.list_url(done="passed", job="fp-1") == "/jobs/?done=passed&job=fp-1"
    assert NEXT_ORIGIN.list_url(done="later", job="fp-1") == "/next/?done=later&job=fp-1"


def test_origin_list_url_drops_a_bad_job_or_a_done_that_is_not_a_list_result() -> None:
    origin = Origin("jobs", (("view", "new"),))
    for job in ("../x", "a" * 65, "", "a b", "a/b", "x\r\ny"):
        assert origin.list_url(done="later", job=job) == "/jobs/?view=new"
        assert NEXT_ORIGIN.list_url(done="later", job=job) == "/next/?done=later"
    assert origin.list_url(done="applied", job="fp-1") == "/jobs/?view=new"


def test_result_pairs() -> None:
    assert result_pairs("later", "fp-1") == [("done", "later"), ("job", "fp-1")]
    for done in (return_to.LATER, return_to.PASSED, return_to.THEY_PASSED, return_to.WITHDREW):
        assert done in return_to.LIST_DONE
        assert result_pairs(done, "ok_1") == [("done", done), ("job", "ok_1")]
    assert result_pairs("applied", "fp-1") == []
    assert result_pairs(None, "fp-1") == []
    assert result_pairs("later", None) == []
    assert result_pairs("later", "../x") == []
    assert result_pairs("later\r\nx", "fp-1") == []


def test_parse_fingerprint() -> None:
    assert parse_fingerprint("abc-DEF_09") == "abc-DEF_09"
    assert parse_fingerprint("a" * 64) == "a" * 64
    for bad in ("", None, "../x", "a/b", "a" * 65, "a b", "x\n", "é"):
        assert parse_fingerprint(bad) is None, bad


def test_next_url_job_is_kept_only_when_valid() -> None:
    assert return_to.next_url(done="later", job="fp-1") == "/next/?done=later&job=fp-1"
    assert return_to.next_url(done="later", job="../x") == "/next/?done=later"
    assert return_to.next_url(error="stale", job="fp-1") == "/next/?action_error=stale"
    assert return_to.next_url() == "/next/"
    assert return_to.next_url(done="later") == "/next/?done=later"


def test_origin_from_reads_only_the_allow_listed_names() -> None:
    assert all_jobs.origin_from({}) is None
    assert all_jobs.origin_from({"from": "board"}) is None
    assert all_jobs.origin_from({"from": "next"}) == NEXT_ORIGIN
    origin = all_jobs.origin_from({"from": "jobs", "view": "//evil", "junk": "1", "q": "hi"})
    assert origin is not None and origin.name == "jobs"
    assert origin.list_pairs == (("view", all_jobs.DEFAULT_VIEW), ("q", "hi"))


def test_return_to_still_imports_nothing_from_findajob() -> None:
    source = Path(return_to.__file__).read_text()
    assert not re.search(r"^\s*(from|import)\s+findajob", source, re.M)


def test_the_origin_survives_a_cold_load_of_a_job_row(base: Path) -> None:
    """The row's job page URL parses back to the list state the row was shown in."""
    state = ListState.parse({"view": "new", "q": "x", "match": "good,strong", "sort": "found"})
    origin = Origin("jobs", tuple(state.pairs()))
    href = "/jobs/fp/" + origin.query()
    back = all_jobs.origin_from(dict(_query(href)))
    assert back is not None
    assert ListState.parse(dict(back.list_pairs)) == state
