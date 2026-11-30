"""The free-mode pause banner (#1355).

While the free daily limit has paused work, every page shows the cap sentence
with a "Switch back to paid models" button (a plain form POST to
``/settings/free-mode/off``). Once the pause ends, or with none recorded, the
banner is gone. The resume time is shown in the stack's timezone (``TZ``).
"""

from __future__ import annotations

import html as htmllib
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from findajob.llm import free_mode, model_resolver
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from tests.conftest import init_test_db

CAP_PREFIX = "findajob has used today's free requests and will continue"
OFF_BUTTON = "Switch back to paid models"
PAGE = "/settings/free-mode/"


@pytest.fixture()
def base(tmp_path: Path) -> Path:
    init_test_db(tmp_path / "pipeline.db")
    (tmp_path / "companies").mkdir()
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "config").mkdir(exist_ok=True)
    mark_complete(tmp_path)
    return tmp_path


@pytest.fixture()
def client(base: Path) -> TestClient:
    return TestClient(create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base))


def _free_mode_on(base: Path) -> None:
    model_resolver.set_free_mode(True, config_dir=base / "config")


def _visible(markup: str) -> str:
    markup = re.sub(r"<(script|style)\b.*?</\1>", "", markup, flags=re.S)
    return " ".join(htmllib.unescape(re.sub(r"<[^>]+>", " ", markup)).split())


def _banner(markup: str) -> str | None:
    m = re.search(r'<div id="free-mode-banner".*?</form>\s*</div>', markup, flags=re.S)
    return m.group(0) if m else None


def test_no_pause_no_banner(client: TestClient) -> None:
    page = client.get(PAGE).text
    assert _banner(page) is None
    assert CAP_PREFIX not in _visible(page)


def test_a_pause_shows_the_cap_sentence_and_the_switch_back_button(
    client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    resume = (datetime.now(UTC) + timedelta(hours=3)).replace(second=0, microsecond=0)
    _free_mode_on(base)
    free_mode.record_pause(resume, "job_scorer", base=base)

    banner = _banner(client.get(PAGE).text)
    assert banner is not None
    text = _visible(banner)
    assert text.startswith(CAP_PREFIX)
    pause = free_mode.active_pause(base=base)
    assert pause is not None
    assert free_mode.message_for(pause) in text
    # The resume time is the stack's local time, not UTC.
    local = resume.astimezone(ZoneInfo("America/Los_Angeles"))
    hour = local.hour % 12 or 12
    assert f"{hour}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}" in text

    form = re.search(r"<form [^>]*>", banner)
    assert form is not None
    assert 'method="post"' in form.group(0)
    assert 'action="/settings/free-mode/off"' in form.group(0)
    assert OFF_BUTTON in text


def test_the_banner_is_gone_after_the_resume_time(client: TestClient, base: Path) -> None:
    _free_mode_on(base)
    free_mode.record_pause(datetime.now(UTC) - timedelta(minutes=1), "job_scorer", base=base)
    page = client.get(PAGE).text
    assert _banner(page) is None
    assert CAP_PREFIX not in _visible(page)


def test_switching_back_clears_the_banner(client: TestClient, base: Path) -> None:
    _free_mode_on(base)
    free_mode.record_pause(datetime.now(UTC) + timedelta(hours=3), "job_scorer", base=base)
    assert _banner(client.get(PAGE).text) is not None
    resp = client.post("/settings/free-mode/off", follow_redirects=False)
    assert resp.status_code == 303
    assert _banner(client.get(PAGE).text) is None


def test_the_banner_reads_the_apps_own_base(client: TestClient, base: Path, tmp_path_factory) -> None:
    """A pause under another BASE is not this instance's pause."""
    _free_mode_on(base)
    other = tmp_path_factory.mktemp("other")
    (other / "data").mkdir()
    free_mode.record_pause(datetime.now(UTC) + timedelta(hours=3), "job_scorer", base=other)
    assert _banner(client.get(PAGE).text) is None


def test_a_pause_with_free_mode_off_shows_no_banner(client: TestClient, base: Path) -> None:
    """With free mode off the pause came from the operator's own :free override; the button can't undo that."""
    free_mode.record_pause(datetime.now(UTC) + timedelta(hours=3), "job_scorer", base=base)
    assert free_mode.active_pause(base=base) is not None
    page = client.get(PAGE).text
    assert _banner(page) is None
    assert CAP_PREFIX not in _visible(page)


def _next_value(banner: str) -> str:
    m = re.search(r'<input type="hidden" name="next" value="([^"]*)"', banner)
    assert m is not None
    return m.group(1)


def test_the_banner_returns_to_the_models_page_outside_onboarding(client: TestClient, base: Path) -> None:
    _free_mode_on(base)
    free_mode.record_pause(datetime.now(UTC) + timedelta(hours=3), "job_scorer", base=base)
    banner = _banner(client.get(PAGE).text)
    assert banner is not None
    assert _next_value(banner) == "models"


def test_the_banner_returns_to_onboarding_from_an_onboarding_page(client: TestClient, base: Path) -> None:
    _free_mode_on(base)
    free_mode.record_pause(datetime.now(UTC) + timedelta(hours=3), "job_scorer", base=base)
    resp = client.get("/onboarding/")
    assert resp.status_code == 200
    banner = _banner(resp.text)
    assert banner is not None
    assert _next_value(banner) == "onboarding"
