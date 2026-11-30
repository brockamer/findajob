"""Shared FreeModelsPaused exception, pause state file and resume text (#1355)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from findajob import openrouter_credits
from findajob.llm import free_mode
from findajob.llm.openrouter import FreeModelsPaused, LLMSpendCeilingExceeded, OpenRouterError

LA = "America/Los_Angeles"
LA_ZI = ZoneInfo(LA)


@pytest.fixture(autouse=True)
def _reset_unreadable_flag():
    free_mode._reset_unreadable_state()
    yield
    free_mode._reset_unreadable_state()


@pytest.fixture
def events(monkeypatch):
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(free_mode, "log_event", lambda name, **kw: seen.append((name, kw)))
    return seen


def _la(year, month, day, hour, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=LA_ZI)


def test_not_an_openrouter_error():
    assert not issubclass(FreeModelsPaused, OpenRouterError)
    assert not issubclass(FreeModelsPaused, LLMSpendCeilingExceeded)
    assert issubclass(FreeModelsPaused, Exception)


def test_exception_carries_fields():
    resume = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    exc = FreeModelsPaused(reason="daily_cap", role="scorer", resume_at=resume)
    assert exc.reason == "daily_cap"
    assert exc.role == "scorer"
    assert exc.resume_at == resume
    assert FreeModelsPaused(reason="busy", role="x").resume_at is None


def test_pause_file_path_is_under_data(tmp_path):
    assert free_mode.PAUSE_RELPATH == "data/free_mode_pause.json"
    resume = datetime.now(UTC) + timedelta(hours=1)
    free_mode.record_pause(resume, "scorer", base=tmp_path)
    assert (tmp_path / "data" / "free_mode_pause.json").is_file()


def test_record_then_active_round_trips(tmp_path):
    now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    resume = datetime(2026, 12, 2, 0, 0, tzinfo=UTC)
    free_mode.record_pause(resume, "scorer", base=tmp_path)
    pause = free_mode.active_pause(now, base=tmp_path)
    assert pause is not None
    assert pause.resume_at == resume
    assert pause.role == "scorer"


def test_pause_file_is_private(tmp_path):
    free_mode.record_pause(datetime.now(UTC) + timedelta(hours=1), "scorer", base=tmp_path)
    mode = (tmp_path / "data" / "free_mode_pause.json").stat().st_mode & 0o777
    assert mode == 0o600


def test_active_pause_clears_itself_at_resume(tmp_path):
    resume = datetime(2026, 12, 2, 0, 0, tzinfo=UTC)
    free_mode.record_pause(resume, "scorer", base=tmp_path)
    assert free_mode.active_pause(resume - timedelta(seconds=1), base=tmp_path) is not None
    assert free_mode.active_pause(resume, base=tmp_path) is None
    assert free_mode.active_pause(resume + timedelta(hours=1), base=tmp_path) is None


def test_no_file_reads_as_none(tmp_path):
    assert free_mode.active_pause(base=tmp_path) is None


def test_clear_pause(tmp_path):
    free_mode.record_pause(datetime.now(UTC) + timedelta(hours=1), "scorer", base=tmp_path)
    free_mode.clear_pause(base=tmp_path)
    assert free_mode.active_pause(base=tmp_path) is None
    free_mode.clear_pause(base=tmp_path)  # idempotent


def test_default_base_is_paths_base(tmp_path, monkeypatch):
    monkeypatch.setattr("findajob.paths.BASE", str(tmp_path))
    free_mode.record_pause(datetime.now(UTC) + timedelta(hours=1), "scorer")
    assert (tmp_path / "data" / "free_mode_pause.json").is_file()
    assert free_mode.active_pause() is not None
    free_mode.clear_pause()
    assert free_mode.active_pause() is None


@pytest.mark.parametrize(
    "content",
    [
        b"not json{",
        b"[]",
        b'{"resume_at": "garbage"}',
        b'{"role": "x"}',
        b"",
        b"\xff\xfe\x80 not utf-8",
        b'{"resume_at": "9999-12-31T23:59:59-01:00", "role": "x"}',
    ],
    ids=["not-json", "not-object", "bad-resume", "no-resume", "empty", "non-utf8", "overflow-resume"],
)
def test_corrupt_file_reads_as_no_pause(tmp_path, events, content):
    path = tmp_path / "data" / "free_mode_pause.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(content)
    assert free_mode.active_pause(base=tmp_path) is None
    assert [e[0] for e in events] == ["free_mode_pause_unreadable"]


def test_corrupt_file_emits_once(tmp_path, events):
    path = tmp_path / "data" / "free_mode_pause.json"
    path.parent.mkdir(parents=True)
    path.write_text("not json{")
    for _ in range(3):
        assert free_mode.active_pause(base=tmp_path) is None
    assert len(events) == 1


def test_corrupt_file_event_has_no_file_content(tmp_path, events):
    path = tmp_path / "data" / "free_mode_pause.json"
    path.parent.mkdir(parents=True)
    path.write_text("SECRET-LOOKING-CONTENT{")
    free_mode.active_pause(base=tmp_path)
    assert "SECRET-LOOKING-CONTENT" not in json.dumps(events)


def test_next_utc_midnight():
    assert free_mode.next_utc_midnight(datetime(2026, 12, 1, 10, 30, tzinfo=UTC)) == datetime(2026, 12, 2, tzinfo=UTC)
    assert free_mode.next_utc_midnight(datetime(2026, 12, 1, 0, 0, tzinfo=UTC)) == datetime(2026, 12, 2, tzinfo=UTC)
    # A non-UTC aware "now" is converted first.
    # 17:00 LA is already Dec 2 01:00 UTC, so the next UTC midnight is Dec 3.
    assert free_mode.next_utc_midnight(_la(2026, 12, 1, 17)) == datetime(2026, 12, 3, tzinfo=UTC)
    assert free_mode.next_utc_midnight(_la(2026, 12, 1, 15)) == datetime(2026, 12, 2, tzinfo=UTC)


def test_daily_cap_same_day_text():
    now = _la(2026, 12, 1, 10)
    exc = FreeModelsPaused(reason="daily_cap", role="scorer", resume_at=_la(2026, 12, 1, 16))
    text = free_mode.message_for(exc, now=now, tz=LA)
    assert text == (
        "findajob has used today's free requests and will continue at 4:00 PM, "
        "or you can switch back to paid models now."
    )
    assert "tomorrow" not in text


def test_daily_cap_next_day_text():
    now = _la(2026, 12, 1, 10)
    exc = FreeModelsPaused(reason="daily_cap", role="scorer", resume_at=_la(2026, 12, 2, 16))
    text = free_mode.message_for(exc, now=now, tz=LA)
    assert "will continue tomorrow at 4:00 PM, or you can" in text


def test_resume_after_local_midnight_same_utc_day_says_tomorrow():
    # 2026-12-01 20:00 LA = 2026-12-02 04:00 UTC; resume 2026-12-02 00:30 LA... pick a case
    # where local dates differ but UTC dates are equal: now 2026-12-01 17:00 LA (01:00 UTC
    # on the 2nd), resume 2026-12-02 00:30 LA (08:30 UTC on the 2nd).
    now = _la(2026, 12, 1, 17)
    resume = _la(2026, 12, 2, 0, 30)
    assert now.astimezone(UTC).date() == resume.astimezone(UTC).date()
    exc = FreeModelsPaused(reason="daily_cap", role="scorer", resume_at=resume)
    text = free_mode.message_for(exc, now=now, tz=LA)
    assert "tomorrow at 12:30 AM" in text


def test_time_has_no_leading_zero_and_handles_noon_and_midnight():
    now = _la(2026, 12, 1, 6)
    noon = free_mode.message_for(
        FreeModelsPaused(reason="daily_cap", role="r", resume_at=_la(2026, 12, 1, 12)), now=now, tz=LA
    )
    assert "continue at 12:00 PM," in noon
    morning = free_mode.message_for(
        FreeModelsPaused(reason="daily_cap", role="r", resume_at=_la(2026, 12, 1, 9, 5)), now=now, tz=LA
    )
    assert "continue at 9:05 AM," in morning


def test_utc_resume_is_shown_in_instance_timezone():
    # Resume at 00:00 UTC Dec 2 = 4:00 PM Dec 1 in LA (winter, UTC-8).
    now = _la(2026, 12, 1, 10)
    exc = FreeModelsPaused(reason="daily_cap", role="r", resume_at=datetime(2026, 12, 2, 0, 0, tzinfo=UTC))
    assert "continue at 4:00 PM," in free_mode.message_for(exc, now=now, tz=LA)


def test_default_tz_comes_from_timeutil(monkeypatch):
    monkeypatch.setenv("TZ", LA)
    now = _la(2026, 12, 1, 10)
    exc = FreeModelsPaused(reason="daily_cap", role="r", resume_at=datetime(2026, 12, 2, 0, 0, tzinfo=UTC))
    assert "continue at 4:00 PM," in free_mode.message_for(exc, now=now)


def test_daily_cap_without_resume_falls_back_to_next_utc_midnight():
    now = _la(2026, 12, 1, 10)
    text = free_mode.message_for(FreeModelsPaused(reason="daily_cap", role="r"), now=now, tz=LA)
    assert "continue at 4:00 PM," in text


def test_message_for_pause_object(tmp_path):
    resume = _la(2026, 12, 1, 16)
    free_mode.record_pause(resume, "scorer", base=tmp_path)
    pause = free_mode.active_pause(_la(2026, 12, 1, 10), base=tmp_path)
    assert pause is not None
    assert "continue at 4:00 PM," in free_mode.message_for(pause, now=_la(2026, 12, 1, 10), tz=LA)


def test_model_unavailable_text():
    exc = FreeModelsPaused(reason="model_unavailable", role="r")
    assert free_mode.message_for(exc) == (
        "A free model findajob uses isn't available right now. Switch back to paid models, or try again later."
    )
    assert free_mode.message_for(exc) == free_mode.MODEL_UNAVAILABLE_SENTENCE


def test_busy_text():
    exc = FreeModelsPaused(reason="busy", role="r")
    assert free_mode.message_for(exc) == (
        "Free models are busy right now, so nothing was lost. Try again in a few minutes."
    )
    assert free_mode.message_for(exc) == free_mode.BUSY_SENTENCE


def test_no_credit_text_is_the_d6_sentence():
    exc = FreeModelsPaused(reason="no_credit", role="r")
    assert free_mode.message_for(exc) == "This step needs paid models. Add credit on OpenRouter to use it."
    assert free_mode.message_for(exc) == free_mode.D6_SENTENCE
    assert free_mode.message_for("d6") == free_mode.D6_SENTENCE


def test_unknown_reason_raises():
    with pytest.raises(ValueError):
        free_mode.message_for(FreeModelsPaused(reason="nonsense", role="r"))


# ── final-review fixes: the pause file and its log paths never raise ─────────


def _boom(*_a, **_kw):
    raise OSError(28, "No space left on device")


def _cap_429(reset_ms: int) -> OpenRouterError:
    return OpenRouterError(
        "rate limited",
        kind="http",
        status_code=429,
        rate_limit_remaining="0",
        rate_limit_reset=str(reset_ms),
    )


def _key_says_cap(monkeypatch):
    info = openrouter_credits.KeyInfo(is_free_tier=False, free_daily_remaining=0, free_daily_limit=1000)
    monkeypatch.setattr(
        free_mode.openrouter_credits, "check_key", lambda _k: openrouter_credits.KeyCheck(status="ok", info=info)
    )


def test_classify_free_429_survives_a_full_disk(monkeypatch):
    _key_says_cap(monkeypatch)
    monkeypatch.setattr(free_mode, "record_pause", _boom)
    monkeypatch.setattr(free_mode, "log_event", _boom)
    now = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
    out = free_mode.classify_free_429(
        _cap_429(int(datetime(2026, 12, 1, tzinfo=UTC).timestamp() * 1000)), "k", "scorer", now=now
    )
    assert out.reason == "daily_cap"
    assert out.role == "scorer"


def test_check_call_gate_survives_a_failing_unreadable_log(tmp_path, monkeypatch):
    path = tmp_path / "data" / "free_mode_pause.json"
    path.parent.mkdir(parents=True)
    path.write_text("not json{")
    monkeypatch.setattr(free_mode, "log_event", _boom)
    monkeypatch.setattr("findajob.paths.BASE", str(tmp_path))
    free_mode.check_call_gate("scorer", "vendorx/model-a:free")  # raises nothing


def test_far_future_reset_header_resumes_at_next_utc_midnight(monkeypatch, tmp_path):
    _key_says_cap(monkeypatch)
    monkeypatch.setattr(free_mode, "log_event", lambda *a, **k: None)
    saved = []
    monkeypatch.setattr(free_mode, "record_pause", lambda resume_at, role, **kw: saved.append(resume_at))
    now = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
    far = int((now + timedelta(days=4000)).timestamp() * 1000)
    out = free_mode.classify_free_429(_cap_429(far), "k", "scorer", now=now)
    assert out.reason == "daily_cap"
    assert out.resume_at == datetime(2026, 12, 1, tzinfo=UTC)
    assert saved == [datetime(2026, 12, 1, tzinfo=UTC)]


def test_normal_reset_header_is_kept(monkeypatch):
    _key_says_cap(monkeypatch)
    monkeypatch.setattr(free_mode, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(free_mode, "record_pause", lambda *a, **k: None)
    now = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
    reset = now + timedelta(hours=5)
    out = free_mode.classify_free_429(_cap_429(int(reset.timestamp() * 1000)), "k", "scorer", now=now)
    assert out.resume_at == reset


def test_stored_far_future_resume_reads_as_no_pause(tmp_path, events):
    path = tmp_path / "data" / "free_mode_pause.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"resume_at": "9999-12-31T00:00:00+00:00", "role": "scorer"}\n')
    assert free_mode.active_pause(base=tmp_path) is None
    assert [e[0] for e in events] == ["free_mode_pause_unreadable"]
    assert free_mode.active_pause(base=tmp_path) is None
    assert len(events) == 1


def test_stored_resume_just_under_25_hours_is_kept(tmp_path):
    now = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
    free_mode.record_pause(now + timedelta(hours=24), "scorer", base=tmp_path)
    pause = free_mode.active_pause(now, base=tmp_path)
    assert pause is not None and pause.resume_at == now + timedelta(hours=24)


def test_deeply_nested_file_reads_as_no_pause(tmp_path, events):
    path = tmp_path / "data" / "free_mode_pause.json"
    path.parent.mkdir(parents=True)
    path.write_text("[" * 200_000)
    assert free_mode.active_pause(base=tmp_path) is None
    assert [e[0] for e in events] == ["free_mode_pause_unreadable"]
