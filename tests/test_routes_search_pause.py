"""The web switch for the search pause (#1467, Task 3): Settings page, Next steps banner, Resume.

Every string is pinned word for word against the plan's "What the user sees" table.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import search_pause
from findajob.web import job_story, pause_words
from findajob.web.routes import decide as decide_route
from findajob.web.routes import next_steps as next_route
from findajob.web.routes import settings_search_pause as pause_route
from tests.job_page_seed import client_for, make_base, seed_job
from tests.plain_copy import assert_plain, visible_text

SINCE = "2026-03-01T08:00:00+00:00"
DATE = "Mar 1"
WHEN = "tonight at 9:00 PM"
NOW = datetime(2026, 3, 20, 10, 0)

RUNNING_1 = (
    "Pause your search when you want a break or have found a job. While it is paused, findajob doesn't look for "
    "new jobs or new companies and doesn't send you reminders or summaries, so it spends nothing on its own."
)
RUNNING_2 = (
    "It still checks your email for rejections, and you can still research a job or prepare for an interview. "
    "Those still count toward your monthly budget."
)
RUNNING_3 = "A search that is already running finishes first."
FAILED = (
    "findajob couldn't resume your search. Try again in a minute. If it still doesn't work, "
    "tell whoever runs findajob for you."
)


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setenv("FINDAJOB_TRIAGE_SCHEDULE", "0 21 * * *")
    monkeypatch.setenv("FINDAJOB_TRIAGE_ENABLED", "true")
    monkeypatch.setattr(job_story, "today_local", lambda tz=None, now=None: date(2026, 3, 20))
    monkeypatch.setattr(pause_route, "_now", lambda: NOW)
    monkeypatch.setattr(next_route, "_now", lambda: NOW)
    monkeypatch.setattr(decide_route, "_now", lambda: NOW)
    monkeypatch.setattr(next_route, "is_currently_running", lambda slug, root: False)


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def client(base: Path) -> TestClient:
    c = client_for(base)
    c.follow_redirects = False
    return c


def _file(base: Path) -> Path:
    return base / "config" / "search_pause.json"


def _pause(base: Path, raw: str | None = None) -> None:
    _file(base).write_text(raw if raw is not None else json.dumps({"paused_since": SINCE}) + "\n", encoding="utf-8")


def _form(html: str, action: str) -> str | None:
    m = re.search(rf'<form[^>]*action="{re.escape(action)}".*?</form>', html, re.DOTALL)
    return m.group(0) if m else None


# ── the Settings page ──────────────────────────────────────────────────────────


def test_settings_page_running_shows_the_three_paragraphs_and_pause(client: TestClient) -> None:
    r = client.get("/settings/pause/")
    assert r.status_code == 200
    text = visible_text(r.text)
    assert "Pause your search" in text
    for words in (RUNNING_1, RUNNING_2, RUNNING_3):
        assert words in text
    form = _form(r.text, "/settings/pause/pause")
    assert form is not None and 'method="post"' in form and ">Pause search<" in form
    assert _form(r.text, "/settings/pause/resume") is None
    assert_plain(re.sub(r"<nav.*?</nav>", "", r.text, flags=re.DOTALL))  # the shared navs are not ours


def test_settings_nav_lists_the_page(client: TestClient) -> None:
    html = client.get("/settings/pause/").text
    assert re.search(r'<a href="/settings/pause/"[^>]*>\s*Pause search\s*</a>', html)


def test_post_pause_writes_the_file_and_the_page_then_shows_paused(client: TestClient, base: Path) -> None:
    r = client.post("/settings/pause/pause")
    assert r.status_code == 303 and r.headers["location"] == "/settings/pause/"
    assert search_pause.is_paused(base)
    html = client.get("/settings/pause/").text
    text = visible_text(html)
    today = date(2026, 3, 20)
    assert (
        f"Your search has been paused since {job_story.format_day(search_pause.state(base).since, today=today)}."
        in text
    )
    assert (
        f"findajob isn't looking for new jobs or sending you reminders. When you resume, the next search runs {WHEN}."
        in text
    )
    form = _form(html, "/settings/pause/resume")
    assert form is not None and ">Resume search<" in form
    assert _form(html, "/settings/pause/pause") is None
    assert RUNNING_1 not in text


def test_settings_page_paused_without_a_date_or_time(
    client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pause(base, raw="{not json")
    monkeypatch.setenv("FINDAJOB_TRIAGE_ENABLED", "false")
    text = visible_text(client.get("/settings/pause/").text)
    assert "Your search is paused." in text
    assert (
        "findajob isn't looking for new jobs or sending you reminders. "
        "When you resume, the search runs again at its usual time." in text
    )
    assert "since" not in text.split("Your search is paused.")[1].split("findajob isn't")[0]


def test_the_classic_settings_page_draws_resume_as_a_button(client: TestClient, base: Path) -> None:
    _pause(base)
    form = _form(client.get("/settings/pause/").text, "/settings/pause/resume")
    assert form is not None and "border-slate-300" in form and 'class="btn' not in form


def test_settings_page_resume_failed_shows_the_sentence(client: TestClient, base: Path) -> None:
    _pause(base)
    assert FAILED in visible_text(client.get("/settings/pause/?action_error=resume_failed").text)
    assert FAILED not in visible_text(client.get("/settings/pause/?action_error=bogus").text)
    assert "bogus" not in client.get("/settings/pause/?action_error=bogus").text


# ── Resume ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "location"),
    [
        ("settings", "/settings/pause/"),
        ("next", "/next/?done=search_resumed"),
        ("decide", "/decide/?done=search_resumed"),
        ("bogus", "/settings/pause/"),
        ("https://evil.example/", "/settings/pause/"),
        ("", "/settings/pause/"),
    ],
)
def test_resume_goes_to_its_target_and_deletes_the_file(
    client: TestClient, base: Path, value: str, location: str
) -> None:
    _pause(base)
    r = client.post("/settings/pause/resume", data={"next": value})
    assert r.status_code == 303 and r.headers["location"] == location
    assert not _file(base).exists()


def test_resume_with_no_next_and_when_not_paused(client: TestClient, base: Path) -> None:
    r = client.post("/settings/pause/resume", data={"next": "next"})
    assert r.status_code == 303 and r.headers["location"] == "/next/?done=search_resumed"


def test_resume_failed_redirects_with_the_error_code(
    client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pause(base)
    monkeypatch.setattr(pause_route.search_pause, "resume", lambda b=None: search_pause.ResumeResult("failed"))
    for value, location in (
        ("settings", "/settings/pause/?action_error=resume_failed"),
        ("next", "/next/?action_error=resume_failed"),
        ("decide", "/decide/?action_error=resume_failed"),
    ):
        r = client.post("/settings/pause/resume", data={"next": value})
        assert r.status_code == 303 and r.headers["location"] == location
    assert _file(base).exists()


def test_neither_post_echoes_request_input(client: TestClient) -> None:
    r = client.post("/settings/pause/resume", data={"next": "<script>x</script>"})
    assert "<script>x" not in r.text and "script" not in r.headers["location"]
    r = client.post("/settings/pause/pause", data={"next": "<script>x</script>"})
    assert "script" not in r.text and "script" not in r.headers["location"]


@pytest.mark.parametrize("path", ["/settings/pause/pause", "/settings/pause/resume"])
def test_a_cross_site_post_is_refused(client: TestClient, base: Path, path: str) -> None:
    _pause(base)
    r = client.post(path, headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    assert _file(base).exists()


def test_the_guard_redirects_before_onboarding_is_complete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from findajob import audit
    from tests.conftest import init_test_db

    init_test_db(tmp_path / "pipeline.db")
    (tmp_path / "companies").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "config").mkdir()
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    c = client_for(tmp_path)
    c.follow_redirects = False
    for r in (c.get("/settings/pause/"), c.post("/settings/pause/pause"), c.post("/settings/pause/resume")):
        assert r.status_code in (302, 303, 307) and "/onboarding" in r.headers["location"]
    assert not _file(tmp_path).exists()


# ── Next steps ─────────────────────────────────────────────────────────────────


def test_next_steps_banner_paused_shows_date_and_a_resume_form(client: TestClient, base: Path) -> None:
    _pause(base)
    html = client.get("/next/").text
    assert f"Search paused since {DATE}." in visible_text(html)
    form = _form(html, "/settings/pause/resume")
    assert form is not None and 'method="post"' in form and ">Resume search<" in form
    assert re.search(r'<input type="hidden" name="next" value="next">', form)
    assert html.index("Search paused since") < html.index('id="next-body"')


def test_next_steps_no_banner_when_not_paused(client: TestClient) -> None:
    html = client.get("/next/").text
    assert "Search paused" not in visible_text(html)
    assert _form(html, "/settings/pause/resume") is None


def test_next_steps_unreadable_file_shows_the_dateless_banner(client: TestClient, base: Path) -> None:
    _pause(base, raw="{not json")
    html = client.get("/next/").text
    assert "Search paused." in visible_text(html) and "Search paused since" not in visible_text(html)
    assert _form(html, "/settings/pause/resume") is not None


def test_next_steps_resumed_notice_with_when(client: TestClient) -> None:
    text = visible_text(client.get("/next/?done=search_resumed").text)
    assert f"Your search is back on. The next search runs {WHEN}." in text


def test_next_steps_resumed_notice_without_when(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINDAJOB_TRIAGE_ENABLED", "false")
    text = visible_text(client.get("/next/?done=search_resumed").text)
    assert "Your search is back on." in text and "The next search runs" not in text


def test_next_steps_resume_failed_notice(client: TestClient, base: Path) -> None:
    _pause(base)
    assert FAILED in visible_text(client.get("/next/?action_error=resume_failed").text)


# ── decide ─────────────────────────────────────────────────────────────────────


def test_decide_refusal_notice_comes_with_a_resume_form(client: TestClient, base: Path) -> None:
    _pause(base)
    html = client.get("/decide/?action_error=search_paused").text
    assert pause_words.REFUSED_DECK in visible_text(html)
    form = _form(html, "/settings/pause/resume")
    assert form is not None and ">Resume search<" in form
    assert re.search(r'<input type="hidden" name="next" value="decide">', form)


def test_decide_refusal_notice_has_no_resume_form_once_resumed(client: TestClient) -> None:
    html = client.get("/decide/?action_error=search_paused").text
    assert _form(html, "/settings/pause/resume") is None


def test_decide_paused_end_and_first_run_offer_resume(client: TestClient, base: Path) -> None:
    _pause(base)
    html = client.get("/decide/").text  # no job at all: the first run
    assert pause_words.FIRST_RUN in visible_text(html)
    form = _form(html, "/settings/pause/resume")
    assert form is not None and ">Resume search<" in form
    assert _form(html, "/board/trigger-triage") is None
    seed_job(base, fingerprint="rj", stage="rejected")
    html = client.get("/decide/").text
    assert pause_words.DECK_END in visible_text(html)
    assert _form(html, "/settings/pause/resume") is not None
    assert _form(html, "/board/trigger-triage") is None


def test_decide_resumed_and_failed_notices(client: TestClient, base: Path) -> None:
    assert f"Your search is back on. The next search runs {WHEN}." in visible_text(
        client.get("/decide/?done=search_resumed").text
    )
    _pause(base)
    assert FAILED in visible_text(client.get("/decide/?action_error=resume_failed").text)


def test_decide_unpaused_end_has_no_resume_form(client: TestClient, base: Path) -> None:
    seed_job(base, fingerprint="rj", stage="rejected")
    assert _form(client.get("/decide/").text, "/settings/pause/resume") is None


# ── The restore notice on Next steps ───────────────────────────────────────────


def test_restore_paused_notice_shows_only_while_paused(client: TestClient, base: Path) -> None:
    from findajob.web import pause_words

    assert pause_words.RESTORE_PAUSED not in visible_text(client.get("/next/?done=restore_paused").text)
    _pause(base)
    assert pause_words.RESTORE_PAUSED in visible_text(client.get("/next/?done=restore_paused").text)
    assert pause_words.RESTORE_RESUMED not in visible_text(client.get("/next/?done=restore_paused").text)


def test_restore_resumed_notice_shows_only_while_running(client: TestClient, base: Path) -> None:
    from findajob.web import pause_words

    assert pause_words.RESTORE_RESUMED in visible_text(client.get("/next/?done=restore_resumed").text)
    _pause(base)
    assert pause_words.RESTORE_RESUMED not in visible_text(client.get("/next/?done=restore_resumed").text)


def test_unknown_restore_token_shows_nothing(client: TestClient) -> None:
    from findajob.web import pause_words

    text = visible_text(client.get("/next/?done=restore_bogus").text)
    assert pause_words.RESTORE_PAUSED not in text and pause_words.RESTORE_RESUMED not in text
    assert "restore_bogus" not in client.get("/next/?done=restore_bogus").text


def test_page_notice_shows_no_restore_sentence_without_the_live_pause_state() -> None:
    from findajob.web import next_steps

    assert next_steps.page_notice("restore_resumed", None) == ""
    assert next_steps.page_notice("restore_paused", None) == ""
    assert next_steps.page_notice("restore_resumed", None, paused=False) == pause_words.RESTORE_RESUMED


# ── Task 3 review follow-ups ───────────────────────────────────────────────────

PAUSE_FAILED = (
    "findajob couldn't pause your search. Try again in a minute. If it still doesn't work, "
    "tell whoever runs findajob for you."
)


@pytest.fixture()
def logged(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict]]:
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(pause_route, "log_event", lambda name, **kw: calls.append((name, kw)))
    return calls


def test_pause_failing_on_a_directory_redirects_with_the_error(
    client: TestClient, base: Path, logged: list[tuple[str, dict]]
) -> None:
    _file(base).mkdir()
    r = client.post("/settings/pause/pause")
    assert r.status_code == 303 and r.headers["location"] == "/settings/pause/?action_error=pause_failed"
    assert logged == [("search_pause_failed", {"reason": "IsADirectoryError"})]


def test_pause_failing_on_an_unwritable_config_dir_shows_the_sentence(
    client: TestClient, base: Path, logged: list[tuple[str, dict]], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*a: object, **k: object) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr(search_pause, "write_private", boom)
    r = client.post("/settings/pause/pause")
    assert r.status_code == 303 and r.headers["location"] == "/settings/pause/?action_error=pause_failed"
    assert logged == [("search_pause_failed", {"reason": "PermissionError"})]
    assert not _file(base).exists()
    assert PAUSE_FAILED in visible_text(client.get("/settings/pause/?action_error=pause_failed").text)


def test_a_failing_log_call_does_not_fail_the_pause_answer(
    client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def bad(*a: object, **k: object) -> None:
        raise OSError("log unwritable")

    monkeypatch.setattr(pause_route, "log_event", bad)
    _file(base).mkdir()
    r = client.post("/settings/pause/pause")
    assert r.status_code == 303 and r.headers["location"].endswith("action_error=pause_failed")


def test_pause_failed_shows_only_while_not_paused(client: TestClient, base: Path) -> None:
    assert PAUSE_FAILED in visible_text(client.get("/settings/pause/?action_error=pause_failed").text)
    _pause(base)
    assert PAUSE_FAILED not in visible_text(client.get("/settings/pause/?action_error=pause_failed").text)


def test_resume_failed_shows_only_while_paused_on_every_page(client: TestClient, base: Path) -> None:
    for url in ("/settings/pause/", "/next/", "/decide/"):
        assert FAILED not in visible_text(client.get(f"{url}?action_error=resume_failed").text), url
    _pause(base)
    for url in ("/settings/pause/", "/next/", "/decide/"):
        assert FAILED in visible_text(client.get(f"{url}?action_error=resume_failed").text), url


def test_search_resumed_shows_only_while_not_paused(client: TestClient, base: Path) -> None:
    for url in ("/next/", "/decide/"):
        assert "Your search is back on." in visible_text(client.get(f"{url}?done=search_resumed").text), url
    _pause(base)
    for url in ("/next/", "/decide/"):
        assert "Your search is back on." not in visible_text(client.get(f"{url}?done=search_resumed").text), url


def test_decide_resume_failed_notice_has_the_resume_form_with_and_without_a_card(
    client: TestClient, base: Path
) -> None:
    _pause(base)
    html = client.get("/decide/?action_error=resume_failed").text  # no card: the paused first run
    form = _form(html, "/settings/pause/resume")
    assert form is not None and re.search(r'name="next" value="decide"', form)
    seed_job(base, fingerprint="g1", stage="scored", relevance_score=8)
    html = client.get("/decide/?action_error=resume_failed").text
    assert FAILED in visible_text(html)
    assert html.count('action="/settings/pause/resume"') == 1
    assert 'name="next" value="decide"' in html


# ── skip the job-alert emails from the pause (#1469) ───────────────────────────

BOX_LABEL = "Skip the job-alert emails that came in while paused"
BOX_EXPLAIN = (
    "Leave this ticked to start fresh from now. Untick it if you want findajob to also look at the alerts "
    "that came in while you were paused."
)
ALERTS_FAILED = "Search resumed, but the alerts from the pause could not be skipped. The next search will read them."
ADDRESS = "user@example.com"


@pytest.fixture()
def gmail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    from findajob import gmail_imap

    cfg = tmp_path / "gmail_cfg.json"
    cfg.write_text(
        json.dumps(
            {
                "_schema": 1,
                "address": ADDRESS,
                "app_password": "abcdabcdabcdabcd",
                "sender_allowlist": ["jobs@example.com"],
                "configured_at": "2026-01-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(gmail_imap, "GMAIL_CONFIG_PATH", str(cfg))
    return ADDRESS


@pytest.fixture(autouse=True)
def _floor_signature(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Record each ``write_floor`` call, then run the real writer so the file is the real format."""
    calls: list[dict[str, object]] = []
    real = pause_route.gmail_alert_floor.write_floor

    def spy(base: Path, *, now: datetime, address: str, paused_since: datetime) -> None:
        calls.append({"address": address, "paused_since": paused_since, "now": now})
        real(base, now=now, address=address, paused_since=paused_since)

    monkeypatch.setattr(pause_route.gmail_alert_floor, "write_floor", spy)
    return calls


@pytest.fixture()
def no_gmail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from findajob import gmail_imap

    monkeypatch.setattr(gmail_imap, "GMAIL_CONFIG_PATH", str(tmp_path / "absent.json"))


def _floor(base: Path) -> Path:
    return base / "config" / "gmail_alert_floor.json"


def _ticked(client: TestClient, **extra: str) -> dict[str, str]:
    return {"next": "settings", "skip_alerts_asked": "1", "skip_alerts": "1", **extra}


def test_ticked_resume_writes_the_floor_for_this_mailbox(
    client: TestClient, base: Path, gmail: str, _floor_signature: list[dict[str, object]]
) -> None:
    _pause(base)
    r = client.post("/settings/pause/resume", data=_ticked(client))
    assert r.status_code == 303 and r.headers["location"] == "/settings/pause/"
    assert not search_pause.is_paused(base)
    assert _floor(base).exists()
    assert _floor_signature[0]["address"] == gmail
    assert _floor_signature[0]["paused_since"] == datetime.fromisoformat(SINCE)
    from findajob import gmail_alert_floor

    windows = gmail_alert_floor.read_floor(base, address=gmail)
    assert len(windows) == 1
    assert windows[0].skip_from == datetime.fromisoformat(SINCE)
    now = _floor_signature[0]["now"]
    assert isinstance(now, datetime)
    assert windows[0].skip_before == now.replace(microsecond=0)  # rounded down to INTERNALDATE's seconds


def test_resume_without_a_pause_date_writes_no_floor_and_shows_the_sentence(
    client: TestClient, base: Path, gmail: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(pause_route, "log_event", lambda name, **kw: events.append((name, kw)))
    _pause(base, raw="{not json")
    r = client.post("/settings/pause/resume", data=_ticked(client, next="next"))
    assert r.headers["location"] == "/next/?done=alerts_not_skipped"
    assert not search_pause.is_paused(base) and not _floor(base).exists()
    assert ("gmail_alert_floor_failed", {"reason": "no_pause_date"}) in events
    assert ALERTS_FAILED in visible_text(client.get(r.headers["location"]).text)


def test_floor_value_error_keeps_the_search_resumed(
    client: TestClient, base: Path, gmail: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def bad(*a: object, **k: object) -> None:
        raise ValueError("naive")

    monkeypatch.setattr(pause_route.gmail_alert_floor, "write_floor", bad)
    _pause(base)
    r = client.post("/settings/pause/resume", data=_ticked(client))
    assert r.headers["location"] == "/settings/pause/?done=alerts_not_skipped"
    assert not search_pause.is_paused(base)


def test_unticked_resume_writes_nothing_and_keeps_an_old_floor(client: TestClient, base: Path, gmail: str) -> None:
    _pause(base)
    r = client.post("/settings/pause/resume", data={"next": "settings", "skip_alerts_asked": "1"})
    assert r.status_code == 303 and not _floor(base).exists()
    _floor(base).write_text('{"skip_before": "2026-01-01T00:00:00+00:00", "mailbox": "x"}\n', encoding="utf-8")
    _pause(base)
    client.post("/settings/pause/resume", data={"next": "settings", "skip_alerts_asked": "1"})
    assert _floor(base).read_text(encoding="utf-8").startswith('{"skip_before": "2026-01-01')


def test_a_post_without_the_asked_field_writes_nothing(client: TestClient, base: Path, gmail: str) -> None:
    _pause(base)
    client.post("/settings/pause/resume", data={"next": "settings", "skip_alerts": "1"})
    assert not _floor(base).exists()


def test_not_paused_and_failed_resume_write_nothing(
    client: TestClient, base: Path, gmail: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = client.post("/settings/pause/resume", data=_ticked(client))  # not paused
    assert not _floor(base).exists()
    assert r.headers["location"] == "/settings/pause/"  # the plain answer, never the failure sentence
    _pause(base)
    monkeypatch.setattr(pause_route.search_pause, "resume", lambda b=None: search_pause.ResumeResult("failed"))
    r = client.post("/settings/pause/resume", data=_ticked(client))
    assert "resume_failed" in r.headers["location"] and not _floor(base).exists()


def test_no_gmail_config_writes_nothing_and_shows_no_box(client: TestClient, base: Path, no_gmail: None) -> None:
    _pause(base)
    assert BOX_LABEL not in visible_text(client.get("/settings/pause/").text)
    client.post("/settings/pause/resume", data=_ticked(client))
    assert not search_pause.is_paused(base) and not _floor(base).exists()


def test_floor_write_failure_keeps_the_search_resumed_and_shows_the_sentence_on_each_page(
    client: TestClient, base: Path, gmail: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*a: object, **k: object) -> None:
        raise PermissionError("denied")

    events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(pause_route, "log_event", lambda name, **kw: events.append((name, kw)))
    monkeypatch.setattr(pause_route.gmail_alert_floor, "write_floor", boom)
    for where, prefix in (("settings", "/settings/pause/"), ("next", "/next/"), ("decide", "/decide/")):
        _pause(base)
        r = client.post("/settings/pause/resume", data=_ticked(client, next=where))
        assert r.status_code == 303 and not search_pause.is_paused(base)
        assert r.headers["location"] == f"{prefix}?done=alerts_not_skipped"
        assert ALERTS_FAILED in visible_text(client.get(r.headers["location"]).text)
    assert ("gmail_alert_floor_failed", {"reason": "PermissionError"}) in events
    assert all("error" not in kw for _, kw in events)
    # Shown only while the search is running.
    _pause(base)
    for url in ("/settings/pause/", "/next/", "/decide/"):
        assert ALERTS_FAILED not in visible_text(client.get(f"{url}?done=alerts_not_skipped").text)


def test_the_box_renders_ticked_on_every_resume_page_with_gmail(client: TestClient, base: Path, gmail: str) -> None:
    _pause(base)
    pages = ("/settings/pause/", "/next/", "/decide/")  # decide: no job, so the paused first run
    for url in pages:
        html = client.get(url).text
        form = _form(html, "/settings/pause/resume")
        assert form is not None, url
        assert BOX_LABEL in visible_text(form)
        assert re.search(r'<input[^>]*type="checkbox"[^>]*name="skip_alerts"[^>]*checked', form), url
        assert re.search(r'<input[^>]*name="skip_alerts_asked"[^>]*value="1"', form), url
        assert (BOX_EXPLAIN in visible_text(html)) == (url == "/settings/pause/"), url
    html = client.get("/decide/?action_error=search_paused").text  # the refused-deck notice's Resume
    assert BOX_LABEL in visible_text(_form(html, "/settings/pause/resume") or "")


def test_the_box_is_absent_on_every_resume_page_without_gmail(client: TestClient, base: Path, no_gmail: None) -> None:
    _pause(base)
    for url in ("/settings/pause/", "/next/", "/decide/", "/decide/?action_error=search_paused"):
        form = _form(client.get(url).text, "/settings/pause/resume")
        assert form is not None and "skip_alerts" not in form and BOX_LABEL not in form, url


@pytest.mark.parametrize("value", ["0", "on", "yes"])
def test_only_the_value_1_counts_as_ticked(client: TestClient, base: Path, gmail: str, value: str) -> None:
    _pause(base)
    client.post("/settings/pause/resume", data=_ticked(client, skip_alerts=value))
    assert not search_pause.is_paused(base) and not _floor(base).exists()


@pytest.mark.parametrize("body", ["[]", '"x"', "not json"])
def test_a_damaged_gmail_config_shows_no_box_and_never_breaks_a_page(
    client: TestClient, base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    from findajob import gmail_imap

    cfg = tmp_path / "damaged_gmail.json"
    cfg.write_text(body, encoding="utf-8")
    monkeypatch.setattr(gmail_imap, "GMAIL_CONFIG_PATH", str(cfg))
    _pause(base)
    for url in ("/next/", "/decide/", "/settings/pause/"):
        r = client.get(url)
        assert r.status_code == 200, url
        assert BOX_LABEL not in visible_text(r.text), url
    r = client.post("/settings/pause/resume", data=_ticked(client))
    assert r.status_code == 303
    assert not search_pause.is_paused(base) and not _floor(base).exists()


def test_a_running_search_never_asks_for_the_skip_box(
    client: TestClient, base: Path, gmail: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[int] = []

    def counting() -> str:
        reads.append(1)
        return gmail

    monkeypatch.setattr(pause_route, "_gmail_address", counting)
    for url in ("/next/", "/decide/", "/settings/pause/"):
        assert client.get(url).status_code == 200, url
    assert reads == []


def test_a_failed_log_line_after_a_written_window_is_not_reported_as_a_failure(
    client: TestClient, base: Path, gmail: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from findajob import gmail_alert_floor

    def boom(*a: object, **k: object) -> None:
        raise OSError("log disk full")

    monkeypatch.setattr(gmail_alert_floor, "log_event", boom)
    _pause(base)
    r = client.post("/settings/pause/resume", data=_ticked(client))
    assert r.headers["location"] == "/settings/pause/"
    assert len(gmail_alert_floor.read_floor(base, address=gmail)) == 1
