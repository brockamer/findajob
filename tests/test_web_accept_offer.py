"""The job page's "I accepted this offer" button, sheet and routes (#1468).

The gate's own order and refusals are pinned in ``test_actions_accept_offer.py``; these
tests cover what the page shows and what the two plain-form routes answer.
"""

from __future__ import annotations

import html as html_lib
import re
import sqlite3
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
from fastapi.testclient import TestClient

from findajob import actions, search_pause
from findajob.web import accept_offer
from findajob.web.all_jobs_bulk import LIST_CHANGED
from tests.job_page_seed import add_stage, make_base, seed_job
from tests.plain_copy import assert_plain, visible_text

BUTTON = "I accepted this offer"
UNACCEPT = "I didn't accept this offer"
ALL_TICKED = {"pause_search": "1", "withdraw": "1", "archive_waiting": "1"}


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def client(base: Path) -> TestClient:
    from findajob.web.app import create_app

    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app, follow_redirects=False)


def _q(base: Path, sql: str, *args: object) -> list[sqlite3.Row]:
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(sql, args).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def _offer(base: Path) -> None:
    seed_job(base, fingerprint="fp", stage="offer")


def _others(base: Path) -> None:
    """Two open applications and one job still waiting."""
    seed_job(base, fingerprint="app1", stage="applied", title="Dock Supervisor", company="Northwind Analytics")
    seed_job(base, fingerprint="app2", stage="interview", title="Route Planner", company="Harbor Goods")
    seed_job(base, fingerprint="wait1", stage="scored", title="Stock Clerk", company="Harbor Goods")


def _mark(base: Path, job_id: str = "id-fp") -> None:
    _q(
        base,
        "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_by) "
        "VALUES (?, 'offer_accepted', '0', '1', 'user')",
        job_id,
    )


def _accepted(base: Path) -> bool:
    conn = sqlite3.connect(base / "pipeline.db")
    try:
        return actions.offer_accepted(conn, "id-fp")
    finally:
        conn.close()


def _stage(base: Path, fp: str) -> str:
    return str(_q(base, "SELECT stage FROM jobs WHERE fingerprint=?", fp)[0]["stage"])


def _archived(base: Path, fp: str) -> bool:
    return _q(base, "SELECT archived_at FROM jobs WHERE fingerprint=?", fp)[0]["archived_at"] is not None


def _page(client: TestClient, query: str = "") -> str:
    r = client.get(f"/jobs/fp/{query}")
    assert r.status_code == 200, r.text[:300]
    return r.text


def _sheet(html: str) -> str:
    found = re.search(r'<dialog class="sheet" id="accept-offer".*?</dialog>', html, re.S)
    assert found, "no accept sheet"
    return found.group(0)


def _seen(client: TestClient) -> str:
    found = re.search(r'name="seen" value="([^"]*)"', _sheet(_page(client)))
    assert found
    return found.group(1)


def _box(sheet: str, name: str) -> str | None:
    found = re.search(rf'<input type="checkbox" name="{name}"[^>]*>', sheet)
    return found.group(0) if found else None


def _query(location: str) -> dict[str, str]:
    return dict(parse_qsl(urlsplit(location).query))


def _text(html: str) -> str:
    return " ".join(visible_text(html).split())


# ── button and sheet ─────────────────────────────────────────────────────────


def test_the_offer_page_has_the_accept_button_first_and_one_sheet(client: TestClient, base: Path) -> None:
    _offer(base)
    html = _page(client)
    block = html[html.index('id="actions"') : html.index("</section>", html.index('id="actions"'))]
    assert re.search(rf'<button class="btn primary"[^>]*data-sheet="accept-offer"[^>]*>{BUTTON}</button>', block)
    assert re.search(r'<button class="btn"[^>]*>Interview scheduled</button>', block)
    # The generic confirm sheet is not drawn for this button (F5).
    assert html.count('id="accept-offer"') == 1
    assert 'action="/jobs/fp/accepted?from=jobs"' in _sheet(html)
    assert_plain(html)


def test_the_sheet_has_three_ticked_boxes_with_counts_and_names(client: TestClient, base: Path) -> None:
    _offer(base)
    _others(base)
    sheet = _sheet(_page(client))
    for name in ALL_TICKED:
        box = _box(sheet, name)
        assert box and " checked" in box and 'value="1"' in box, name
        assert "disabled" not in box
    text = _text(sheet)
    for words in (
        accept_offer.SHEET_INTRO,
        accept_offer.PAUSE_LABEL,
        accept_offer.PAUSE_HELP,
        "Mark my 2 other open applications as Withdrew",
        accept_offer.WITHDRAW_HELP,
        accept_offer.SHOW_THEM,
        "Archive the 1 job still waiting",
        accept_offer.ARCHIVE_HELP,
    ):
        assert words in text, words
    listed = [_text(item) for item in re.findall(r"<li>.*?</li>", sheet, re.S)]
    assert len(listed) == 2
    for title, company, status in (
        ("Dock Supervisor", "Northwind Analytics", "Applied"),
        ("Route Planner", "Harbor Goods", "Interviewing"),
    ):
        assert any(title in item and company in item and status in item for item in listed), title
    # The names come before the final button.
    assert sheet.index("Route Planner") < sheet.index(accept_offer.YES_BUTTON)
    assert_plain(sheet)


def test_cancel_is_its_own_dialog_form_outside_the_main_form(client: TestClient, base: Path) -> None:
    _offer(base)
    sheet = _sheet(_page(client))
    main = re.search(r'<form[^>]*method="post".*?</form>', sheet, re.S)
    assert main and accept_offer.CANCEL_BUTTON not in main.group(0)
    assert re.search(r'<form[^>]*method="dialog"[^>]*>\s*<button[^>]*>Cancel</button>', sheet)


def test_the_form_guards_a_second_submit_and_nothing_is_disabled_without_scripts(
    client: TestClient, base: Path
) -> None:
    _offer(base)
    sheet = _sheet(_page(client))
    assert 'x-data="{ sent: false }"' in sheet
    assert "if (sent) $event.preventDefault(); sent = true" in sheet
    assert '@pageshow.window="sent = false"' in sheet and ':inert="sent"' in sheet
    assert "setTimeout" not in sheet
    assert not re.search(r"\sdisabled\b", sheet) and not re.search(r"\sinert\b", sheet)


def test_the_sheet_when_the_search_is_already_paused(client: TestClient, base: Path) -> None:
    _offer(base)
    search_pause.pause(base)
    sheet = _sheet(_page(client))
    assert _box(sheet, "pause_search") is None
    assert accept_offer.ALREADY_PAUSED in _text(sheet)


def test_the_sheet_with_no_other_application_and_no_waiting_job(client: TestClient, base: Path) -> None:
    _offer(base)
    sheet = _sheet(_page(client))
    assert _box(sheet, "withdraw") is None and _box(sheet, "archive_waiting") is None
    text = _text(sheet)
    assert accept_offer.NO_APPLICATIONS in text and accept_offer.NOTHING_WAITING in text
    assert accept_offer.SHOW_THEM not in text


@pytest.mark.parametrize("stage", ["applied", "interview", "scored"])
def test_no_accept_button_or_sheet_off_offer(client: TestClient, base: Path, stage: str) -> None:
    seed_job(base, stage=stage)
    html = _page(client)
    assert 'id="accept-offer"' not in html and BUTTON not in visible_text(html)


def test_an_archived_offer_has_no_accept_button(client: TestClient, base: Path) -> None:
    seed_job(base, stage="offer", archived_at="2026-03-11T10:00:00+00:00")
    assert 'id="accept-offer"' not in _page(client)


def test_an_accepted_offer_offers_only_to_take_it_back(client: TestClient, base: Path) -> None:
    _offer(base)
    _mark(base)
    html = _page(client)
    assert 'id="accept-offer"' not in html
    assert re.search(
        r'action="/jobs/fp/not-accepted\?from=jobs"[^>]*>\s*<button class="btn ghost"[^>]*>'
        + html_lib.escape(UNACCEPT).replace("&#x27;", "&#39;"),
        html,
    )
    assert UNACCEPT in visible_text(html)


# ── POST /accepted ───────────────────────────────────────────────────────────


def test_accept_with_everything_ticked(client: TestClient, base: Path) -> None:
    _offer(base)
    _others(base)
    r = client.post("/jobs/fp/accepted?from=jobs&view=offer", data={**ALL_TICKED, "seen": _seen(client)})
    assert r.status_code == 303
    location = r.headers["location"]
    assert location.startswith("/jobs/fp/?") and location.endswith("#actions")
    query = _query(location)
    assert query["from"] == "jobs" and query["view"] == "offer"  # the origin is kept
    assert query["done"] == "accepted" and query["acc_pause"] == "done" and query["acc_n"] == "2"
    assert actions.SWEEP_BATCH_RE.match(query["acc_sweep"])
    # The pause file is under the app's own base directory.
    assert search_pause.state(base).paused
    assert _stage(base, "app1") == "withdrawn" and _stage(base, "app2") == "withdrawn"
    assert _archived(base, "wait1") and _accepted(base)


@pytest.mark.parametrize("unticked", ["pause_search", "withdraw", "archive_waiting"])
def test_each_box_can_be_unticked_on_its_own(client: TestClient, base: Path, unticked: str) -> None:
    _offer(base)
    _others(base)
    data = {**ALL_TICKED, "seen": _seen(client)}
    del data[unticked]
    r = client.post("/jobs/fp/accepted", data=data)
    assert r.status_code == 303 and _query(r.headers["location"])["done"] == "accepted"
    assert search_pause.state(base).paused is (unticked != "pause_search")
    assert _stage(base, "app1") == ("applied" if unticked == "withdraw" else "withdrawn")
    assert _archived(base, "wait1") is (unticked != "archive_waiting")


def test_a_second_accept_says_it_was_already_done(client: TestClient, base: Path) -> None:
    _offer(base)
    _mark(base)
    r = client.post("/jobs/fp/accepted", data=ALL_TICKED)
    query = _query(r.headers["location"])
    assert r.status_code == 303 and query == {"done": "offer_already_accepted"}
    assert not search_pause.state(base).paused
    assert accept_offer.ALREADY_ACCEPTED in _text(_page(client, "?done=offer_already_accepted"))


def test_accept_on_an_unknown_job_is_404(client: TestClient, base: Path) -> None:
    assert client.post("/jobs/nope/accepted", data=ALL_TICKED).status_code == 404


def test_accept_off_offer_is_stale(client: TestClient, base: Path) -> None:
    seed_job(base, stage="interview")
    r = client.post("/jobs/fp/accepted", data=ALL_TICKED)
    assert r.status_code == 303 and _query(r.headers["location"]) == {"action_error": "stale"}
    assert not search_pause.state(base).paused


def test_a_changed_list_does_nothing_and_says_so(client: TestClient, base: Path) -> None:
    _offer(base)
    _others(base)
    r = client.post("/jobs/fp/accepted", data={**ALL_TICKED, "seen": "old"})
    assert r.status_code == 303 and _query(r.headers["location"]) == {"action_error": "list_changed"}
    assert not search_pause.state(base).paused and _stage(base, "app1") == "applied" and not _accepted(base)
    html = _page(client, "?action_error=list_changed")
    assert LIST_CHANGED in _text(html)
    assert_plain(html)


def test_a_locked_database_is_save_busy(client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _offer(base)
    monkeypatch.setattr(actions, "request_accept_offer", lambda *a, **k: actions.AcceptResult("busy"))
    r = client.post("/jobs/fp/accepted", data=ALL_TICKED)
    assert r.status_code == 303 and _query(r.headers["location"]) == {"action_error": "save_busy"}


@pytest.mark.parametrize(("outcome", "unmarked"), [("busy", "busy"), ("wrong_stage", "moved")])
def test_steps_that_ran_are_reported_even_when_the_offer_was_not_marked(
    client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, unmarked: str
) -> None:
    _offer(base)
    result = actions.AcceptResult(outcome, pause="done")  # type: ignore[arg-type]
    monkeypatch.setattr(actions, "request_accept_offer", lambda *a, **k: result)
    r = client.post("/jobs/fp/accepted", data=ALL_TICKED)
    query = _query(r.headers["location"])
    assert r.status_code == 303 and query["done"] == "accepted" and query["acc_unmarked"] == unmarked
    assert "action_error" not in query


# ── POST /not-accepted ───────────────────────────────────────────────────────


def test_taking_it_back_clears_the_mark_only(client: TestClient, base: Path) -> None:
    _offer(base)
    add_stage(base, "id-fp", "offer", old="interview")
    _mark(base)
    search_pause.pause(base)
    r = client.post("/jobs/fp/not-accepted?from=jobs")
    assert r.status_code == 303
    query = _query(r.headers["location"])
    assert query["from"] == "jobs" and query["done"] == "offer_unaccepted"
    assert not _accepted(base) and search_pause.state(base).paused
    html = _page(client, "?done=offer_unaccepted")
    assert accept_offer.REMOVED in _text(html) and BUTTON in visible_text(html)
    assert_plain(html)


def test_taking_back_twice_shows_no_notice(client: TestClient, base: Path) -> None:
    _offer(base)
    r = client.post("/jobs/fp/not-accepted")
    assert r.status_code == 303 and _query(r.headers["location"]) == {}


def test_taking_back_refusals(client: TestClient, base: Path) -> None:
    seed_job(base, stage="applied")
    assert client.post("/jobs/nope/not-accepted").status_code == 404
    r = client.post("/jobs/fp/not-accepted")
    assert _query(r.headers["location"]) == {"action_error": "stale"}
