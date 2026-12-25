"""What the setup pages, the cap pages and the Models page say, with free mode on and off (#1430).

Model ids are fake (``vendorx/...``); nothing calls OpenRouter.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import findajob.paths
from findajob import audit
from findajob.llm import free_mode, model_resolver
from findajob.llm.model_resolver import FREE_MODE_REQUIRED_ROLES
from findajob.notifications import ntfy
from findajob.onboarding.injector import NO_NTFY_TOPIC, _parse_ntfy_topic_body
from findajob.web.app import create_app
from findajob.web.routes import settings_models
from findajob.web.routes.settings_models import Row, _still_paid_sentence
from tests.conftest import init_test_db

SID = "setup-session"
ROLE_PROMPT = Path(__file__).parent.parent / "config" / "roles" / "onboarding_interviewer.md"

INTERVIEW_FREE = (
    "Free models are on, so the interview costs nothing. If you reach the free daily limit, the interview "
    "pauses and you can go on the next day. After the interview, findajob looks for companies that fit you. "
    "That step uses a paid model, so it takes a little from your OpenRouter credit. With no credit, it's skipped."
)
CAP_FREE = (
    "Free models are on. The amounts below are worked out for paid models, so you should spend less than this. "
    "Some steps, such as company research and the cover letter, still use paid models and count towards the cap."
)
NEEDS_CODE = "OpenRouter can't send you back to this address, so it shows you a code to paste into findajob."
OFF_BUTTON = "Switch back to paid models"


def _words(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).replace("&#39;", "'").strip()


def _part(html: str, testid: str) -> str:
    m = re.search(rf'<(p|form)[^>]*data-testid="{testid}".*?</\1>', html, flags=re.S)
    return _words(m.group(0)) if m else ""


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("FINDAJOB_WEB_URL", raising=False)
    monkeypatch.setattr(findajob.paths, "BASE", str(tmp_path))
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(model_resolver, "FREE_MODE_FILENAME", "free_mode.yaml")
    monkeypatch.setattr(model_resolver, "OVERRIDES_FILENAME", "model_overrides.yaml")
    model_resolver._reset_event_memory()
    init_test_db(tmp_path / "pipeline.db")
    (tmp_path / "companies").mkdir()
    (tmp_path / "data").mkdir(exist_ok=True)
    roles = tmp_path / "config" / "roles"
    roles.mkdir(parents=True)
    for role in sorted(FREE_MODE_REQUIRED_ROLES):
        (roles / f"{role}.md").write_text("---\nmodel: openrouter:vendorx/paid-model\n---\nBODY\n")
    lines = ["free_models:"] + [f"  {role}: vendorx/model-a:free" for role in sorted(FREE_MODE_REQUIRED_ROLES)]
    (tmp_path / "config" / "free_models.yaml").write_text("\n".join(lines) + "\n")
    return tmp_path


def _client(base: Path, base_url: str = "http://localhost") -> TestClient:
    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app, base_url=base_url, follow_redirects=False)


@pytest.fixture()
def client(base: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-" + "a" * 40)
    return _client(base)


def _free(base: Path, on: bool = True) -> None:
    model_resolver.set_free_mode(on, config_dir=base / "config")


# ── the first setup page ─────────────────────────────────────────────────────


def test_the_interview_cost_follows_free_mode(client: TestClient, base: Path) -> None:
    paid = _part(client.get("/onboarding/").text, "interview-cost")
    assert "$3-6" in paid and "Free models" not in paid
    _free(base)
    assert _part(client.get("/onboarding/").text, "interview-cost") == INTERVIEW_FREE


def test_the_interview_is_not_called_free_when_its_model_is_paid(client: TestClient, base: Path) -> None:
    (base / "config" / "free_models.yaml").write_text("free_models:\n  job_scorer: vendorx/model-a:free\n")
    _free(base)
    assert not free_mode.launch_is_free("onboarding_interview", config_dir=base / "config")
    assert "$3-6" in _part(client.get("/onboarding/").text, "interview-cost")


def test_free_mode_can_be_turned_off_from_the_first_setup_page(client: TestClient, base: Path) -> None:
    assert OFF_BUTTON not in client.get("/onboarding/").text
    _free(base)
    page = client.get("/onboarding/").text
    assert _part(page, "free-mode-on") == f"Free models are on. {OFF_BUTTON}"
    form = re.search(r'<form[^>]*data-testid="free-mode-on".*?</form>', page, flags=re.S)
    assert form is not None
    assert 'action="/settings/free-mode/off"' in form.group(0) and 'name="next" value="onboarding"' in form.group(0)

    resp = client.post("/settings/free-mode/off", data={"next": "onboarding"})

    assert (resp.status_code, resp.headers["location"]) == (303, "/onboarding/")
    assert not model_resolver.free_mode_enabled(base / "config")
    assert OFF_BUTTON not in client.get("/onboarding/").text


def test_the_page_says_so_after_a_refused_key_too(client: TestClient, base: Path) -> None:
    _free(base)
    resp = client.post("/onboarding/keys", data={"openrouter_api_key": "not a key"})
    assert resp.status_code == 400
    assert _part(resp.text, "free-mode-on") == f"Free models are on. {OFF_BUTTON}"


@pytest.mark.parametrize(
    ("ago", "offered"),
    [
        (timedelta(minutes=5), True),
        (timedelta(hours=30), True),
        (timedelta(days=7, minutes=-10), True),
        (timedelta(days=7, minutes=10), False),
    ],
)
def test_an_interview_stopped_by_the_daily_limit_can_be_resumed_the_next_day(
    client: TestClient, base: Path, ago: timedelta, offered: bool
) -> None:
    _session(base, SID, ago)
    page = client.get("/onboarding/").text
    assert ('id="resume-banner"' in page) is offered
    if ago == timedelta(days=7, minutes=-10):
        assert "6 days ago" in page


def _session(
    base: Path, sid: str, ago: timedelta, *, finished: bool = False, blocks: str = "{}", chat: bool = True
) -> None:
    at = (datetime.now(UTC) - ago).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = sqlite3.connect(base / "pipeline.db")
    conn.execute(
        "INSERT INTO onboarding_sessions (id, history_json, captured_blocks_json, started_at, last_turn_at,"
        " completed_at) VALUES (?, ?, ?, ?, ?, ?)",
        (sid, '[{"role": "user", "content": "hi"}]' if chat else "[]", blocks, at, at, at if finished else None),
    )
    conn.commit()
    conn.close()


@pytest.mark.parametrize(("finished_ago", "offered"), [(timedelta(days=1), False), (timedelta(days=5), True)])
def test_an_old_interview_is_not_offered_after_a_newer_setup(
    client: TestClient, base: Path, finished_ago: timedelta, offered: bool
) -> None:
    _session(base, "left", timedelta(days=3))
    _session(base, "done", finished_ago, finished=True)
    assert ("/onboarding/interview/left" in client.get("/onboarding/").text) is offered


def test_a_new_interview_without_a_message_does_not_hide_the_old_one(client: TestClient, base: Path) -> None:
    _session(base, "left", timedelta(days=3))
    _session(base, "new", timedelta(minutes=1), chat=False)
    assert "/onboarding/interview/left" in client.get("/onboarding/").text


def test_start_does_not_reopen_an_interview_older_than_a_finished_setup(client: TestClient, base: Path) -> None:
    _session(base, "left", timedelta(hours=30))
    _session(base, "done", timedelta(hours=5), finished=True)
    resp = client.post("/onboarding/interview/start")
    assert resp.status_code == 303 and not resp.headers["location"].endswith("/left")


@pytest.mark.parametrize(("ago", "reused"), [(timedelta(hours=47), True), (timedelta(hours=49), False)])
def test_start_goes_on_with_yesterdays_interview(
    client: TestClient, base: Path, ago: timedelta, reused: bool
) -> None:
    _session(base, SID, ago)
    resp = client.post("/onboarding/interview/start")
    assert resp.status_code == 303
    assert (resp.headers["location"] == f"/onboarding/interview/{SID}") is reused


# ── Connect OpenRouter ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("address", "needs_code"),
    [
        ("http://findajob.example:8090", True),
        ("http://192.0.2.10:8090", True),
        ("http://localhost:8090", False),
        ("https://findajob.example", False),
    ],
)
def test_connect_goes_to_the_code_page_where_openrouter_cannot_return(
    base: Path, address: str, needs_code: bool
) -> None:
    page = _client(base, address).get("/onboarding/").text
    assert "Connect OpenRouter" in _words(page)
    assert ('action="/onboarding/openrouter/start"' in page) is not needs_code
    assert (NEEDS_CODE in _words(page)) is needs_code
    assert 'href="/onboarding/openrouter/paste"' in page
    assert ("Didn't come back here?" in _words(page)) is not needs_code


# ── the spending cap ─────────────────────────────────────────────────────────


def test_the_setup_cap_page_says_what_its_amounts_are_based_on(client: TestClient, base: Path) -> None:
    url = f"/onboarding/spend-ceiling/{SID}/"
    assert _part(client.get(url).text, "cap-basis").startswith("Formula: $17.00")
    _free(base)
    assert _part(client.get(url).text, "cap-basis") == CAP_FREE
    wrong = client.post(url, data={"ceiling_override": "abc"})
    assert wrong.status_code == 400
    assert _part(wrong.text, "cap-basis") == CAP_FREE


def test_the_settings_cap_page_says_it_too(client: TestClient, base: Path) -> None:
    from findajob.onboarding import mark_complete

    mark_complete(base)
    assert _part(client.get("/settings/spend-ceiling/").text, "cap-basis").startswith("Formula: $17.00")
    _free(base)
    assert _part(client.get("/settings/spend-ceiling/").text, "cap-basis") == CAP_FREE


# ── the Models page ──────────────────────────────────────────────────────────


def _row(role: str, label: str, *, paid: bool = True, model_unavailable: str = "") -> Row:
    return Row(
        role=role,
        group="other",
        estimate=settings_models.UseEstimate(usd=None, basis="none"),
        label=label,
        summary="",
        model_name="",
        is_override=False,
        cost_text="",
        warnings=[],
        message=None,
        panel=None,
        model_unavailable=model_unavailable,
        paid=paid,
    )


def test_the_models_page_names_the_steps_that_still_cost_money() -> None:
    rows = [
        _row("job_scorer", "Job scorer", paid=False),
        _row("company_researcher", "Company researcher"),
        _row("posting_formatter", "Posting tidier"),  # skipped in free mode, not paid for
        _row("network_analyst", "Network analyst"),  # a role file that nothing calls
        _row(settings_models.TTS_KEY, "Podcast voices", model_unavailable="unavailable"),
        _row("cover_letter_writer", "Cover letter writer"),
    ]
    assert _still_paid_sentence(rows) == (
        "Free models are on. These steps still use paid models: Company researcher, Cover letter writer. "
        "They don't run when your OpenRouter account has no credit."
    )
    assert _still_paid_sentence(rows[:1]) is None
    voices = _still_paid_sentence([_row(settings_models.TTS_KEY, "Podcast voices")]) or ""
    assert voices.endswith("has no credit. Google bills the podcast voices separately.")


def test_the_shipped_steps_are_named_as_the_docs_list_them() -> None:
    """With the shipped role files and free list: every paid step findajob starts, and no other."""
    config = ROLE_PROMPT.parent.parent
    free = model_resolver.load_free_models(config_dir=config)
    rows = [
        _row(role, model_resolver.role_info(role, config_dir=config).label, paid=role not in free)
        for role in model_resolver.choosable_roles(config_dir=config)
    ]
    said = _still_paid_sentence(rows) or ""
    named = said.split("paid models: ")[1].split(". They")[0].split(", ")
    assert sorted(named) == sorted(
        [
            "Company researcher",
            "Outreach drafter",
            "Cover letter writer",
            "Interview prep",
            "Study guide",
            "Flashcards",
            "Podcast script",
            "Company discovery",
            "Candidate-led briefing",
            "Speculative roles",
        ]
    )


def test_the_models_page_shows_the_sentence_only_in_free_mode(
    client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from findajob.onboarding import mark_complete

    mark_complete(base)
    monkeypatch.setattr(settings_models, "fetch_models", lambda *a, **k: None)
    (base / "config" / "free_models.yaml").write_text("free_models:\n  job_scorer: vendorx/model-a:free\n")
    assert _part(client.get("/settings/models/").text, "still-paid") == ""
    _free(base)
    said = _part(client.get("/settings/models/").text, "still-paid")
    assert said.startswith("Free models are on. These steps still use paid models: ")
    assert "Cover letter writer" in said.replace("_", " ") and "scorer" not in said.lower()


# ── which page is the last one ───────────────────────────────────────────────


def test_only_the_connections_page_calls_itself_the_last_step(client: TestClient) -> None:
    templates = Path(create_app.__code__.co_filename).parent / "templates"
    says_last = [
        str(p.relative_to(templates))
        for p in sorted(templates.rglob("*.html"))
        if re.search(r"last (setup )?step", p.read_text(encoding="utf-8"), re.IGNORECASE)
    ]
    assert says_last == ["onboarding_connections/index.html"]


# ── the timezone page ────────────────────────────────────────────────────────


def test_the_timezone_page_carries_the_interviews_zone(client: TestClient, base: Path) -> None:
    url = f"/onboarding/timezone/{SID}/"
    (base / "data" / "timezone").write_text("Europe/Berlin\n")  # what this page saved, not what the interview said
    assert 'data-interview-zone="' not in client.get(url).text  # no such interview: nothing to compare
    _session(base, SID, timedelta(minutes=5), blocks='{"timezone.txt": "Asia/Tokyo"}')
    page = client.get(url).text
    assert 'data-interview-zone="Asia/Tokyo"' in page
    assert (
        "Your browser says . In the interview you gave a place in Asia/Tokyo . Pick the one that's right."
        in _words(page)
    )  # the script fills in the browser's zone
    assert re.search(r'id="tz-differs" class="hidden"', page)
    assert "said !== zone" in page


# ── someone who doesn't want notifications ───────────────────────────────────


def test_the_name_the_interviewer_writes_for_no_notifications_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    rule = ROLE_PROMPT.read_text(encoding="utf-8").split("**If the user doesn't want notifications**", 1)[1]
    names = re.findall(r"with exactly `([^`]+)`", rule)
    assert names == [NO_NTFY_TOPIC]
    monkeypatch.setattr(ntfy, "load_env", lambda: {"NTFY_TOPIC": names[0]})
    ntfy._runtime.cache_clear()
    try:
        assert ntfy._runtime()["ntfy_topic"] == ""
    finally:
        ntfy._runtime.cache_clear()


@pytest.mark.parametrize(
    ("written", "topic"),
    [
        ("none", NO_NTFY_TOPIC),
        ("Disabled\n", NO_NTFY_TOPIC),
        (f"`{NO_NTFY_TOPIC}`", NO_NTFY_TOPIC),
        ("NTFY_TOPIC=off", NO_NTFY_TOPIC),
        ("`NTFY_TOPIC=off`", NO_NTFY_TOPIC),
        ("NTFY_TOPIC=`off`", NO_NTFY_TOPIC),
        ("NTFY_TOPIC=`findajob-jane-202604`", "findajob-jane-202604"),
        ('`"none"`', NO_NTFY_TOPIC),
        ("findajob-jane-202604", "findajob-jane-202604"),
        ("no-spam-please-4821", "no-spam-please-4821"),
        ("office-jobs", "office-jobs"),
    ],
)
def test_a_no_in_other_words_is_not_taken_as_a_topic(written: str, topic: str) -> None:
    assert _parse_ntfy_topic_body(written) == topic


def test_the_empty_notifications_page_points_to_a_guide_that_exists(client: TestClient, base: Path) -> None:
    from findajob.onboarding import mark_complete

    mark_complete(base)
    page = client.get("/notifications/").text
    assert "To get them on your phone too, findajob needs a notification topic." in _words(page)
    assert "NTFY_TOPIC" not in page
    link = "/docs/getting-started/notifications"
    assert f'href="{link}"' in page
    assert client.get(link).status_code == 200


def test_no_page_shows_the_stand_in_name(client: TestClient) -> None:
    web = Path(create_app.__code__.co_filename).parent
    shown = [p.name for p in web.rglob("*") if p.suffix in (".html", ".js", ".py") and "your-ntfy" in p.read_text()]
    assert shown == []
