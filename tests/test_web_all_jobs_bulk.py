"""``POST /jobs/bulk`` (#1463, Task 5): one action over many jobs, from the view's own state.

Every job here is fictional. The route reads a plain form, never lets a request reach a job the view
does not show, and answers 303 to the same list with fixed, validated result parameters.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from findajob import actions, config_loader
from findajob.web import all_jobs, all_jobs_bulk, job_story
from tests.job_page_seed import client_for, make_base, make_folder, seed_job
from tests.plain_copy import assert_plain, visible_text


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setattr(job_story, "today_local", lambda tz=None, now=None: date(2026, 3, 12))


@pytest.fixture(autouse=True)
def _default_reasons(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", tmp_path / "config" / "reject_reasons.yaml")


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(actions.subprocess, "Popen", MagicMock())
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def client(base: Path) -> TestClient:
    return client_for(base)


def _post(client: TestClient, **fields: Any) -> Any:
    return client.post("/jobs/bulk", data=fields, follow_redirects=False)


def _count(base: Path, where: str) -> int:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM jobs WHERE {where}").fetchone()[0])  # noqa: S608
    finally:
        conn.close()


def _seed_many(base: Path, n: int, prefix: str = "w") -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        rows = [
            (
                f"id-{prefix}{i}",
                f"{prefix}{i}",
                f"Weak Role {i}",
                "Lakeside Supply",
                "scored",
                2,
                "2026-03-10T14:00:00+00:00",
                f"https://jobs.example.test/{prefix}{i}",
            )
            for i in range(n)
        ]
        conn.executemany(
            "INSERT INTO jobs (id, fingerprint, title, company, stage, relevance_score, created_at, url, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'greenhouse_json')",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every fingerprint that reaches one of the six gates."""
    calls: list[str] = []

    def wrap(name: str) -> None:
        real: Callable[..., Any] = getattr(actions, name)

        def inner(db: Any, fp: str, *a: Any, **k: Any) -> Any:
            calls.append(fp)
            return real(db, fp, *a, **k)

        monkeypatch.setattr(actions, name, inner)

    for gate in (
        "request_waitlist",
        "request_reject",
        "request_withdraw",
        "request_archive",
        "request_unarchive",
        "request_apply",
    ):
        wrap(gate)
    return calls


def test_a_mixed_batch_applies_the_rest_and_names_the_refused_job(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="a", title="Role A")
    seed_job(base, fingerprint="b", title="Role B", stage="applied")
    seed_job(base, fingerprint="c", title="Role C")
    r = _post(client, view="all", do="later", fp=["a", "b", "c"])
    assert r.status_code == 303
    assert r.headers["location"] == "/jobs/?view=all&bulk=later&bulk_n=2&bulk_skipped=1&bulk_skip=b"
    page = client.get(r.headers["location"])
    assert_plain(page.text)
    assert "Moved 2 jobs to Later. 1 skipped because it changed or findajob is working on it: Role B." in visible_text(
        page.text
    )


def test_an_already_there_job_is_counted_not_skipped(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="a", title="Role A")
    seed_job(base, fingerprint="w", title="Role W", stage="waitlisted")
    r = _post(client, view="all", do="later", fp=["a", "w"])
    assert r.headers["location"] == "/jobs/?view=all&bulk=later&bulk_n=1&bulk_already=1"
    assert "Moved 1 job to Later. 1 was already there." in visible_text(client.get(r.headers["location"]).text)


def test_a_skipped_title_is_escaped_in_the_result_line(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="a", title="<b>x</b>", stage="applied")
    r = _post(client, view="all", do="later", fp=["a"])
    html = client.get(r.headers["location"]).text
    assert "&lt;b&gt;x&lt;/b&gt;" in html
    assert "<b>x</b>" not in html


def _seen(client: TestClient, view: str = "weak") -> str:
    """The list digest the page hands to Select all."""
    tags = _tags(client.get(f"/jobs/?view={view}&show=").text)
    return next(a["value"] or "" for t, a in tags if t == "input" and a.get("name") == "seen")


def test_select_all_reaches_past_the_first_page(base: Path, client: TestClient) -> None:
    _seed_many(base, 60)
    r = _post(client, view="weak", all="1", seen=_seen(client), do="archive", confirmed="1")
    assert r.headers["location"] == "/jobs/?view=weak&bulk=archive&bulk_n=60"
    assert _count(base, "archived_at IS NOT NULL") == 60


def test_select_all_over_the_cap_changes_nothing(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_many(base, 501)
    calls = spy(monkeypatch)
    r = _post(client, view="weak", all="1", seen=_seen(client), do="archive", confirmed="1")
    assert r.headers["location"] == "/jobs/?view=weak&bulk=over"
    assert calls == []
    text = visible_text(client.get(r.headers["location"]).text)
    assert "You can change up to 500 jobs at once. Narrow the view and try again." in text


def test_more_than_500_ticked_or_1200_fields_is_over_the_cap_not_a_400(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = spy(monkeypatch)
    for n in (501, 1200):
        r = _post(client, view="all", do="archive", confirmed="1", fp=[f"f{i}" for i in range(n)])
        assert (r.status_code, r.headers["location"]) == (303, "/jobs/?view=all&bulk=over")
    assert calls == []


def test_more_fields_than_the_page_can_send_is_a_400(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = spy(monkeypatch)
    r = _post(client, view="all", do="archive", confirmed="1", fp=[f"f{i}" for i in range(5200)])
    assert r.status_code == 400
    assert calls == []


def test_a_crafted_list_never_reaches_a_gate_outside_the_view(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_job(base, fingerprint="a", relevance_score=2)
    seed_job(base, fingerprint="b", relevance_score=2)
    seed_job(base, fingerprint="x", stage="applied", relevance_score=2)
    seed_job(base, fingerprint="z", relevance_score=2, archived_at="2026-03-11T10:00:00+00:00")
    calls = spy(monkeypatch)
    r = _post(client, view="weak", do="archive", fp=["a", "a", "x", "z", "nope", "../x", "q" * 65, "b"])
    assert sorted(calls) == ["a", "b"]
    loc = r.headers["location"]
    assert "bulk_n=2" in loc and "bulk_skipped=2" in loc


@pytest.mark.parametrize(
    "fields",
    [
        {"view": "later", "do": "later"},
        {"view": "researching", "do": "archive"},
        {"view": "archived", "do": "archive"},
        {"view": "applied", "reason": "Not relevant"},
        {"view": "bogus", "do": "archive", "all": "1", "confirmed": "1"},
        {"view": "bogus", "do": "later"},
        {"view": "all"},
        {"view": "all", "do": "later", "reason": "Other"},
        {"view": "all", "do": "pass"},
        {"view": "all", "reason": "Not a real reason"},
        {"view": "all", "reason": ""},
        {"view": "weak", "all": "1", "do": "archive"},
    ],
)
def test_requests_the_page_cannot_send_are_refused_with_no_write(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch, fields: dict[str, str]
) -> None:
    _seed_many(base, 60, "a")
    seed_job(base, fingerprint="a")
    calls = spy(monkeypatch)
    assert _post(client, fp=["a"], **fields).status_code == 400
    assert calls == []


def test_a_pass_of_two_needs_a_confirm_and_one_does_not(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="a")
    seed_job(base, fingerprint="b")
    r = _post(client, view="all", reason="Not relevant", fp=["a"])
    assert (r.status_code, r.headers["location"]) == (303, "/jobs/?view=all&bulk=pass&bulk_n=1")
    assert _post(client, view="all", reason="Not relevant", fp=["a", "b"]).status_code == 400
    r = _post(client, view="all", reason="Not relevant", fp=["a", "b"], confirmed="1")
    assert r.status_code == 303 and "bulk_n=" in r.headers["location"]


def test_the_pass_reason_must_be_one_of_the_users_current_chips(base: Path, client: TestClient, tmp_path: Path) -> None:
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "reject_reasons.yaml").write_text("reasons:\n  - Not relevant\n  - Too far\n")
    seed_job(base, fingerprint="a")
    assert _post(client, view="all", reason="Geography", fp=["a"]).status_code == 400
    assert _post(client, view="all", reason="Too far", fp=["a"]).status_code == 303


def test_the_list_keeps_its_view_search_filters_and_sort(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="a", title="Porter Role", relevance_score=2)
    r = _post(
        client, view="weak", q="porter", sort="company", match="weak", show="pay", rows="compact", do="later", fp=["a"]
    )
    expected = "/jobs/?view=weak&q=porter&sort=company&match=weak&show=pay&rows=compact&bulk=later"
    assert r.headers["location"].startswith(expected)


def test_the_result_survives_the_cold_load_redirect(base: Path, client: TestClient) -> None:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        all_jobs.save_display(conn, "all", ("pay",), "")
    finally:
        conn.close()
    r = client.get("/jobs/?view=all&bulk=later&bulk_n=2&bulk_skipped=1&bulk_skip=b", follow_redirects=False)
    assert r.headers["location"] == "/jobs/?view=all&show=pay&bulk=later&bulk_n=2&bulk_skipped=1&bulk_skip=b"


def test_a_crafted_result_echoes_nothing(client: TestClient) -> None:
    html = client.get("/jobs/?view=all&show=&bulk=later&bulk_n=1&bulk_skipped=1&bulk_skip=%3Cscript%3E").text
    assert "<script>" not in html
    assert "script" not in visible_text(html)
    assert "Moved 1 job to Later." in visible_text(html)


def test_a_locked_batch_reports_the_jobs_it_did_not_try(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    for fp in "abc":
        seed_job(base, fingerprint=fp)
    monkeypatch.setattr(
        actions,
        "request_bulk",
        lambda db, action, fps, reason=None: actions.BulkResult(changed=("a",), not_tried=("b", "c")),
    )
    r = _post(client, view="all", do="later", fp=["a", "b", "c"])
    assert r.headers["location"].endswith("&bulk=later&bulk_n=1&bulk_busy=2")


def test_post_jobs_bulk_is_not_captured_by_a_job_route(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="bulk")
    assert _post(client, view="all", do="later", fp=["bulk"]).status_code == 303


# ── The tick boxes, the bar and the confirm (Task 6) ───────────────────────────

HX = {"HX-Request": "true"}


class _Tags(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.depth = 0
        self.max_form_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))
        if tag == "form":
            self.depth += 1
            self.max_form_depth = max(self.max_form_depth, self.depth)

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self.depth -= 1


def _tags(html: str) -> list[tuple[str, dict[str, str | None]]]:
    parser = _Tags()
    parser.feed(html)
    return parser.tags


def _max_form_depth(html: str) -> int:
    parser = _Tags()
    parser.feed(html)
    return parser.max_form_depth


def _seed_each_view(base: Path) -> None:
    seed_job(base, fingerprint="s9", title="Dock Supervisor", relevance_score=9, created_at="2026-03-10T14:00:00+00:00")
    seed_job(base, fingerprint="fa", title="Stock Clerk", relevance_score=5)
    seed_job(base, fingerprint="wk", title="Night Porter", relevance_score=3)
    seed_job(base, fingerprint="ap", title="Yard Lead", stage="applied", stage_updated="2026-03-08 09:00:00")
    seed_job(
        base, fingerprint="ip", title="Forklift Trainer", stage="prep_in_progress", stage_updated="2026-03-11 09:00:00"
    )
    seed_job(base, fingerprint="lt", title="Route Planner", stage="waitlisted", stage_updated="2026-03-09 09:00:00")
    seed_job(base, fingerprint="ar", title="Gate Guard", archived_at="2026-03-01T10:00:00+00:00")
    seed_job(
        base, fingerprint="bk", title="Backup Role", stage="withdrawn_fallback", stage_updated="2026-03-07 09:00:00"
    )
    seed_job(base, fingerprint="ck", title="Check Role", stage="manual_review", relevance_score=None)
    seed_job(base, fingerprint="rd", title="Ready Role", stage="briefing_ready", stage_updated="2026-03-06 09:00:00")
    seed_job(base, fingerprint="iv", title="Interview Role", stage="interview", stage_updated="2026-03-05 09:00:00")
    seed_job(base, fingerprint="of", title="Offer Role", stage="offer", stage_updated="2026-03-05 09:00:00")
    seed_job(base, fingerprint="tp", title="Theypassed Role", stage="not_selected", stage_updated="2026-03-04 09:00:00")
    seed_job(base, fingerprint="wd", title="Withdrew Role", stage="withdrawn", stage_updated="2026-03-04 09:00:00")
    seed_job(base, fingerprint="yp", title="Youpassed Role", stage="rejected", stage_updated="2026-03-04 09:00:00")


@pytest.mark.parametrize("view", sorted(all_jobs.VIEW_IDS))
def test_each_view_offers_exactly_its_actions(base: Path, client: TestClient, view: str) -> None:
    _seed_each_view(base)
    html = client.get(f"/jobs/?view={view}&show=").text
    tags = _tags(html)
    dos = sorted(a["value"] or "" for t, a in tags if t == "button" and a.get("name") == "do" and "data-confirm" in a)
    has_pass = any(t == "button" and a.get("name") == "reason" and "data-confirm" in a for t, a in tags)
    offered = all_jobs_bulk.VIEW_ACTIONS[view]
    page_has_rows = any(t == "input" and a.get("name") == "fp" for t, a in tags)
    if not offered:
        assert any(t == "a" and (a.get("class") or "") == "jtitle" for t, a in tags), view  # the view is seeded
    if not offered:
        assert dos == [] and not has_pass
    else:
        assert page_has_rows, view
        assert dos == sorted(x for x in offered if x != "pass") and has_pass == ("pass" in offered)


def test_researching_shows_no_tick_boxes_and_no_bar(base: Path, client: TestClient) -> None:
    _seed_each_view(base)
    html = client.get("/jobs/?view=researching&show=").text
    assert 'id="bulk-form"' not in html and 'name="fp"' not in html


def test_every_row_has_a_box_for_the_bulk_form_named_for_screen_readers(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="a", title="Role A")
    tags = _tags(client.get("/jobs/?view=all&show=").text)
    box = next(a for t, a in tags if t == "input" and a.get("name") == "fp")
    assert (box["type"], box["value"], box["form"]) == ("checkbox", "a", "bulk-form")
    assert box["aria-labelledby"] == "bulk-select-word jt-a"
    assert any(t == "a" and a.get("id") == "jt-a" for t, a in tags)
    assert any(t == "span" and a.get("id") == "bulk-select-word" for t, a in tags)


def test_show_more_rows_carry_the_same_box(base: Path, client: TestClient) -> None:
    _seed_many(base, 51)
    frag = client.get("/jobs/rows?view=weak&show=&offset=50", headers=HX).text
    box = next(a for t, a in _tags(frag) if t == "input" and a.get("name") == "fp")
    assert box["form"] == "bulk-form" and (box["aria-labelledby"] or "").startswith("bulk-select-word jt-")


def test_the_bulk_form_is_not_nested_and_does_not_hold_the_list(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="ar", title="Gate Guard", archived_at="2026-03-01T10:00:00+00:00")
    html = client.get("/jobs/?view=archived&show=").text
    assert _max_form_depth(html) == 1
    start = html.index('id="bulk-form"')
    form = html[start : html.index("</form>", start)]
    assert 'class="jlist"' not in form


def test_the_form_carries_the_list_state_and_the_confirm_rule(base: Path, client: TestClient) -> None:
    _seed_many(base, 3)
    html = client.get("/jobs/?view=weak&q=weak&sort=company&show=pay").text
    start = html.index('id="bulk-form"')
    chunk = html[html.rindex("<form", 0, start) : html.index("</form>", start)]
    tags = _tags(chunk)
    hidden = [(a["name"], a["value"]) for t, a in tags if t == "input" and a.get("type") == "hidden"]
    assert hidden == [("view", "weak"), ("q", "weak"), ("sort", "company"), ("show", "pay"), ("confirmed", "")]
    attrs = tags[0][1]
    assert attrs["method"] == "post" and attrs["action"] == "/jobs/bulk"
    assert attrs["data-confirm-over"] == "10" and attrs["data-confirm-pass"] == "2"
    assert attrs["data-view-total"] == "3"


def test_select_all_in_this_view_shows_only_when_more_rows_exist(base: Path, client: TestClient) -> None:
    _seed_many(base, 60)
    html = client.get("/jobs/?view=weak&show=").text
    text = visible_text(html)
    assert "Select all shown" in text and "Select all 60 in this view" in text
    assert any(t == "input" and a.get("name") == "all" and a.get("value") == "1" for t, a in _tags(html))


def test_select_all_in_this_view_is_hidden_on_one_page(base: Path, client: TestClient) -> None:
    _seed_many(base, 50)
    text = visible_text(client.get("/jobs/?view=weak&show=").text)
    assert "Select all shown" in text and "in this view" not in text


def test_each_action_button_carries_its_approved_confirm_sentence(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="a", title="Role A")
    html = client.get("/jobs/?view=all&show=").text
    tags = _tags(html)
    by_do = {a["value"]: a.get("data-confirm") for t, a in tags if t == "button" and a.get("name") == "do"}
    assert by_do["later"] == "Move {n} jobs to Later?"
    assert by_do["archive"] == "Archive {n} jobs? You can bring them back from Archived."
    chips = [a for t, a in tags if t == "button" and a.get("name") == "reason"]
    assert chips and all(
        a["data-confirm"] == 'Pass on {n} jobs as "{reason}"? findajob learns from each one.' for a in chips
    )
    dialog = html[html.index('id="bulk-confirm"') :]
    assert "Yes, do it" in dialog and "Cancel" in dialog
    assert html.index('id="bulk-confirm"') > html.index('class="jlist"')


def test_the_bar_says_how_many_are_selected_and_offers_clear(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="a", title="Role A")
    text = visible_text(client.get("/jobs/?view=all&show=").text)
    assert "0 selected" in text and "Clear" in text and "Pass ▾" in text
    seed_job(base, fingerprint="p", title="Role P", stage="applied")
    assert "I withdrew" in visible_text(client.get("/jobs/?view=applied&show=").text)
    seed_job(base, fingerprint="ar", title="Gate Guard", archived_at="2026-03-01T10:00:00+00:00")
    archived = _tags(client.get("/jobs/?view=archived&show=").text)
    assert any(
        t == "button" and a.get("name") == "do" and a.get("value") == "unarchive" and "data-confirm" in a
        for t, a in archived
    )


def test_the_bar_follows_the_views_action_order(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="a", title="Role A")
    tags = _tags(client.get("/jobs/?view=all&show=").text)
    order = []
    for t, a in tags:
        if t == "button" and "data-confirm" in a:
            order.append("pass" if a.get("name") == "reason" else a.get("value"))
    seen = [x for i, x in enumerate(order) if x not in order[:i]]
    assert seen == ["applied", "later", "pass", "archive"]


def _feedback_rows(base: Path) -> int:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        return int(conn.execute("SELECT COUNT(*) FROM feedback_log").fetchone()[0])
    finally:
        conn.close()


def test_select_all_pass_after_a_job_joined_the_view_changes_nothing(base: Path, client: TestClient) -> None:
    _seed_many(base, 60)
    seen = _seen(client)
    _seed_many(base, 1, prefix="late")
    before = _feedback_rows(base)
    r = _post(client, view="weak", all="1", seen=seen, reason="Not relevant", confirmed="1")
    assert r.headers["location"] == "/jobs/?view=weak&bulk=changed"
    assert _count(base, "stage = 'rejected'") == 0 and _feedback_rows(base) == before
    text = visible_text(client.get(r.headers["location"]).text)
    assert "Nothing was done. The list has changed since you opened it. Check it and try again." in text


def test_select_all_pass_with_an_unchanged_list_goes_through(base: Path, client: TestClient) -> None:
    _seed_many(base, 60)
    r = _post(client, view="weak", all="1", seen=_seen(client), reason="Not relevant", confirmed="1")
    assert r.headers["location"] == "/jobs/?view=weak&bulk=pass&bulk_n=60"
    assert _count(base, "stage = 'rejected'") == 60


@pytest.mark.parametrize("seen", [None, "", "0123456789abcdef"])
def test_select_all_with_a_missing_or_crafted_seen_changes_nothing(
    base: Path, client: TestClient, seen: str | None
) -> None:
    _seed_many(base, 60)
    fields: dict[str, Any] = {"view": "weak", "all": "1", "reason": "Not relevant", "confirmed": "1"}
    if seen is not None:
        fields["seen"] = seen
    r = _post(client, **fields)
    assert r.headers["location"] == "/jobs/?view=weak&bulk=changed"
    assert _count(base, "stage = 'rejected'") == 0


def test_the_bar_starts_hidden_until_the_script_shows_it(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="a", title="Role A")
    tags = _tags(client.get("/jobs/?view=all&show=").text)
    assert any(t == "div" and "data-bulk-bar" in a and "hidden" in a for t, a in tags)


# ── "I applied" (#1560) ─────────────────────────────────────────────────────────


def _stage_of(base: Path, fp: str) -> str:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        return str(conn.execute("SELECT stage FROM jobs WHERE fingerprint=?", (fp,)).fetchone()[0])
    finally:
        conn.close()


def test_applied_on_all_marks_only_jobs_whose_page_offers_i_applied(
    base: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A drafted job and a scored job with a kept briefing go through; a new job (no briefing) and an
    interviewing job are skipped and named; an applied job is "already there". The new job never reaches
    the gate, which would accept a scored job."""
    from findajob.web.routes import all_jobs as route

    monkeypatch.setattr(route, "kept_briefing_fingerprints", lambda db: frozenset({"kb"}))
    seed_job(base, fingerprint="md", title="Drafted Role", stage="materials_drafted")
    seed_job(base, fingerprint="kb", title="Kept Role", stage="scored")
    seed_job(base, fingerprint="nw", title="New Role", stage="scored")
    seed_job(base, fingerprint="iv", title="Interview Role", stage="interview")
    seed_job(base, fingerprint="ap", title="Applied Role", stage="applied")
    calls = spy(monkeypatch)
    r = _post(client, view="all", do="applied", fp=["md", "kb", "nw", "iv", "ap"])
    assert r.status_code == 303
    assert "nw" not in calls
    assert [_stage_of(base, f) for f in ("md", "kb", "nw", "iv", "ap")] == [
        "applied",
        "applied",
        "scored",
        "interview",
        "applied",
    ]
    assert _count(base, "fingerprint IN ('md','kb') AND stage='applied'") == 2
    monkeypatch.undo()
    page = visible_text(client.get(r.headers["location"]).text)
    assert "Marked 2 jobs as applied. 1 was already there. 2 skipped because they can't be marked as applied" in page
    assert "New Role" in page.split("right now:")[1] and "Interview Role" in page.split("right now:")[1]


def test_applied_on_ready_marks_the_ticked_jobs_with_todays_date(base: Path, client: TestClient) -> None:
    seed_job(base, fingerprint="a", title="Role A", stage="briefing_ready")
    seed_job(base, fingerprint="b", title="Role B", stage="materials_drafted")
    r = _post(client, view="ready", do="applied", fp=["a", "b"])
    assert r.headers["location"] == "/jobs/?view=ready&bulk=applied&bulk_n=2"
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        rows = conn.execute(
            "SELECT job_id, date(changed_at) = date('now') FROM audit_log "
            "WHERE field_changed='stage' AND new_value='applied' ORDER BY job_id"
        ).fetchall()
    finally:
        conn.close()
    assert rows == [("id-a", 1), ("id-b", 1)]
    page = client.get(r.headers["location"]).text
    assert_plain(page)
    assert "Marked 2 jobs as applied." in visible_text(page)


def test_applied_on_all_marks_a_waiting_job_whose_page_offers_it(base: Path, client: TestClient) -> None:
    """#1523: a job in the prep queue keeps its "I applied", and marking it takes its row out."""
    kept = make_folder(base, "kept-briefing", {"briefing.md": "# Briefing\n"})
    seed_job(base, fingerprint="br", title="Briefed Role", stage="briefing_ready")
    seed_job(base, fingerprint="md", title="Drafted Role", stage="materials_drafted")
    seed_job(base, fingerprint="kb", title="Kept Role", stage="scored", prep_folder_path=str(kept))
    seed_job(base, fingerprint="nw", title="New Role", stage="scored")
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        conn.executemany(
            "INSERT INTO prep_queue (job_id, action) VALUES (?, ?)",
            [("id-br", "write"), ("id-md", "redo"), ("id-kb", "redo"), ("id-nw", "research")],
        )
        conn.commit()
    finally:
        conn.close()

    r = _post(client, view="all", do="applied", fp=["br", "md", "kb", "nw"])

    assert r.status_code == 303
    assert [_stage_of(base, f) for f in ("br", "md", "kb", "nw")] == ["applied", "applied", "applied", "scored"]
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        assert conn.execute("SELECT job_id FROM prep_queue").fetchall() == [("id-nw",)]
    finally:
        conn.close()
    page = visible_text(client.get(r.headers["location"]).text)
    assert "Marked 3 jobs as applied." in page
    assert "New Role" in page.split("right now:")[1]


@pytest.mark.parametrize("view", ["new", "fair", "weak", "check", "later", "applied", "archived"])
def test_applied_is_refused_where_the_view_does_not_offer_it(base: Path, client: TestClient, view: str) -> None:
    seed_job(base, fingerprint="a", title="Role A", stage="materials_drafted")
    assert _post(client, view=view, do="applied", fp=["a"]).status_code == 400
    assert _stage_of(base, "a") == "materials_drafted"
