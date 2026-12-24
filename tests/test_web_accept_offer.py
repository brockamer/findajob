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

import findajob.web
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


# ── the result card and the celebration ──────────────────────────────────────

_STATIC = Path(findajob.web.__file__).parent / "static"


def _card(html: str) -> str | None:
    """From the card's opening tag to the end of the actions block."""
    start = html.find('<div class="accept-card')
    if start < 0:
        return None
    section = html[start : html.index("</section>", start)]
    return section.split("<!-- /accept-card -->")[0]


def _accept(client: TestClient, base: Path, **data: str) -> str:
    """Post the sheet and return the page the redirect lands on."""
    r = client.post("/jobs/fp/accepted", data={**ALL_TICKED, "seen": _seen(client), **data})
    assert r.status_code == 303
    location = r.headers["location"]
    return _page(client, "?" + urlsplit(location).query)


def test_the_card_shows_each_line_its_links_and_the_celebration(client: TestClient, base: Path) -> None:
    _offer(base)
    _others(base)
    html = _accept(client, base)
    card = _card(html)
    assert card
    text = _text(card)
    for words in (
        accept_offer.RESULT_TITLE,
        accept_offer.PAUSED_NOW,
        "Marked 2 applications as Withdrew.",
        "Archived 1 waiting job.",
    ):
        assert words in text, words
    batch = _q(base, "SELECT archive_batch FROM jobs WHERE fingerprint='wait1'")[0]["archive_batch"]
    assert f'action="/settings/archive-old/undo/{batch}"' in card and accept_offer.UNDO_SWEEP_BUTTON in text
    assert 'href="/settings/pause/"' in card and accept_offer.RESUME_LINK in text
    assert 'href="/jobs/?view=withdrew"' in card and accept_offer.WITHDRAWN_LINK in text
    pieces = re.search(r'<div class="confetti" aria-hidden="true">(.*?)</div>', card, re.S)
    assert pieces and pieces.group(1).count("<span></span>") == 14
    # The card is the first thing in the actions block, and the badge is on the page.
    assert html.index('id="actions"') < html.index('class="accept-card') < html.index('class="job-buttons"')
    assert accept_offer.BADGE in visible_text(html)
    assert_plain(html)


def test_the_card_names_a_refused_job(client: TestClient, base: Path) -> None:
    _offer(base)
    _others(base)
    _q(base, "INSERT INTO background_tasks (job_id, kind, status) VALUES ('id-app1', 'prep', 'running')")
    text = _text(_card(_accept(client, base)) or "")
    assert "1 application was left alone" in text and "Dock Supervisor." in text
    assert _stage(base, "app1") == "applied"


def test_no_card_for_a_job_that_is_not_accepted(client: TestClient, base: Path) -> None:
    _offer(base)
    html = _page(client, "?done=accepted&acc_pause=done&acc_n=2")
    assert _card(html) is None and accept_offer.RESULT_TITLE not in html and "confetti" not in html


@pytest.mark.parametrize(
    "query",
    [
        "?done=accepted&acc_pause=<b>&acc_n=1",
        "?done=accepted&acc_pause=done&acc_n=lots",
        "?done=accepted&acc_pause=done&acc_n=1&acc_sweep=<script>",
        "?done=accepted&acc_pause=done&acc_n=1&acc_skip=<i>",
        "?done=accepted&acc_pause=done&acc_n=1&acc_unmarked=maybe",
    ],
)
def test_crafted_values_show_nothing(client: TestClient, base: Path, query: str) -> None:
    _offer(base)
    _mark(base)
    html = _page(client, query)
    assert _card(html) is None
    for raw in ("<b>", "<script>alert", "<i>", "lots", "maybe"):
        assert raw not in visible_text(html)


def test_a_card_for_an_unmarked_offer_has_no_title_and_no_celebration(client: TestClient, base: Path) -> None:
    _offer(base)
    search_pause.pause(base)
    html = _page(client, "?done=accepted&acc_pause=done&acc_n=0&acc_unmarked=busy")
    card = _card(html)
    assert card and accept_offer.UNMARKED_BUSY in _text(card) and accept_offer.PAUSED_NOW in _text(card)
    assert "confetti" not in html and "<h2" not in card
    assert_plain(html)


def _css_block(css: str, start: int) -> str:
    """The ``{…}`` block that starts at or after ``start``, braces matched."""
    open_at = css.index("{", start)
    depth = 0
    for i in range(open_at, len(css)):
        depth += {"{": 1, "}": -1}.get(css[i], 0)
        if depth == 0:
            return css[open_at : i + 1]
    raise AssertionError("unbalanced braces")


def test_the_animation_exists_only_where_motion_is_allowed() -> None:
    css = (_STATIC / "ui.css").read_text(encoding="utf-8")
    media = "@media (prefers-reduced-motion: no-preference)"
    block = _css_block(css, css.index(media))
    assert "@keyframes confetti-fall" in block and "animation: confetti-fall 2s" in block
    rest = css.replace(block, "")
    assert "confetti-fall" not in rest and "animation-delay" not in rest
    # Without that query the pieces are not drawn at all.
    assert re.search(r"\n\.confetti \{\s*display: none;\s*\}", rest)
    assert "pointer-events: none" in block
    assert re.search(r"\.accept-card \{[^}]*overflow: hidden", css)


def test_the_page_script_strips_every_result_parameter(client: TestClient) -> None:
    js = client.get("/static/job_page.js").text
    assert "name.indexOf('acc_') === 0" in js and "'done'" in js and "'action_error'" in js


# ── the whole flow and its undos ─────────────────────────────────────────────


def _parts(base: Path) -> dict[str, object]:
    """Everything the flow can change, one entry per part an undo can give back."""
    return {
        "paused": search_pause.state(base).paused,
        "accepted": _accepted(base),
        "offer": _stage(base, "fp"),
        "app1": _stage(base, "app1"),
        "app2": _stage(base, "app2"),
        "wait1_archived": _archived(base, "wait1"),
    }


def test_one_run_from_offer_to_accepted_and_each_undo_restores_only_its_part(client: TestClient, base: Path) -> None:
    _offer(base)
    _others(base)
    before = _parts(base)

    card = _card(_accept(client, base)) or ""
    expected: dict[str, object] = {
        "paused": True,
        "accepted": True,
        "offer": "offer",
        "app1": "withdrawn",
        "app2": "withdrawn",
        "wait1_archived": True,
    }
    assert _parts(base) == expected
    sweep_undo = re.search(r'action="(/settings/archive-old/undo/[^"]+)"', card)
    assert sweep_undo

    def undo(url: str, **changed: object) -> None:
        assert client.post(url).status_code == 303, url
        expected.update(changed)
        assert _parts(base) == expected, url

    undo("/settings/pause/resume", paused=False)
    undo(sweep_undo.group(1), wait1_archived=False)
    # Each withdrawn job goes back to the stage it came from.
    undo("/jobs/app1/undo-withdrew", app1="applied")
    undo("/jobs/app2/undo-withdrew", app2="interview")
    undo("/jobs/fp/not-accepted", accepted=False)

    assert expected == before
    assert BUTTON in visible_text(_page(client))


# ── waiting preps (#1523) ────────────────────────────────────────────────────


def _queue(base: Path, fp: str, hold: str | None = None) -> None:
    seed_job(base, fingerprint=fp, stage="scored")
    _q(base, "INSERT INTO prep_queue (job_id, action, hold_reason) VALUES (?, 'research', ?)", f"id-{fp}", hold)


def test_the_sheet_says_nothing_about_an_empty_queue(client: TestClient, base: Path) -> None:
    _offer(base)
    assert "in the queue" not in _text(_sheet(_page(client)))


@pytest.mark.parametrize(
    ("holds", "sentence"),
    [
        ((None,), "1 job in the queue won't start. It goes back to how it was, and nothing you made is deleted."),
        (
            (None, "credit"),
            "2 jobs in the queue won't start. They go back to how they were, and nothing you made is deleted.",
        ),
    ],
)
def test_the_sheet_says_how_many_queued_jobs_will_not_start(
    client: TestClient, base: Path, holds: tuple[str | None, ...], sentence: str
) -> None:
    _offer(base)
    for i, hold in enumerate(holds):
        _queue(base, f"q{i}", hold)
    sheet = _sheet(_page(client))
    assert sentence in _text(sheet)
    assert sheet.index("in the queue") < sheet.index(accept_offer.YES_BUTTON)
    assert_plain(sheet)


def test_accepting_from_the_page_empties_the_queue(client: TestClient, base: Path) -> None:
    _offer(base)
    _queue(base, "q0")
    r = client.post("/jobs/fp/accepted", data={"seen": _seen(client)})
    assert r.status_code == 303 and _query(r.headers["location"])["done"] == "accepted"
    assert _q(base, "SELECT job_id FROM prep_queue") == []
    assert _stage(base, "q0") == "scored"
