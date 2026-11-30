"""The transport in free mode: cap vs busy, D7, no credit, the call gate, reasoning and the fallback (#1355).

Ids are fake (``vendorx/...``). ``urlopen`` is patched with ``HTTPError``s that
carry headers, and ``findajob.openrouter_credits.check_key`` is patched so no
test reaches ``/api/v1/key``.
"""

from __future__ import annotations

import io
import json
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from findajob.llm import free_mode, model_resolver, openrouter
from findajob.llm.openrouter import FreeModelsPaused, OpenRouterError, complete, complete_stream
from findajob.openrouter_credits import KeyCheck, KeyInfo
from tests.conftest import init_test_db
from tests.test_llm_openrouter import _ok_resp, _success_body
from tests.test_openrouter_stream import _FIXTURE_PATH, _FakeStreamResp

_URLOPEN = "findajob.llm.openrouter.urllib.request.urlopen"
_CHECK_KEY = "findajob.openrouter_credits.check_key"
_DENY = {"data_collection": "deny"}
_UNAVAILABLE_BODY = '{"error": {"message": "No endpoints found for vendorx/model-a:free.", "code": 404}}'
_DATA_POLICY_BODY = json.dumps(
    {
        "error": {
            "message": "No endpoints found matching your data policy (Free model training).",
            "code": 404,
            "metadata": {"failed_routing_step": "Filter by Data Policy"},
        }
    }
)

ALPHA_FREE = "vendorx/model-a:free"  # free-mode, reasoning_off, no fallback
GAMMA_FREE = "vendorx/model-g:free"  # free-mode, has a fallback
GAMMA_FALLBACK = "vendorx/model-h:free"
BETA_OVERRIDE_FREE = "vendorx/model-b:free"  # an operator override, not free mode
EPS_FREE = "vendorx/model-e:free"  # free-mode, reasoning_off AND a fallback
EPS_FALLBACK = "vendorx/model-f:free"


# ── fixtures and helpers ─────────────────────────────────────────────────


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch, real_override_file) -> Path:
    """``tmp/config`` with free mode on.

    ``alpha`` and ``gamma`` have vetted free ids (``alpha`` sends reasoning off,
    ``gamma`` has a fallback). ``beta`` and ``delta`` are paid; ``beta`` may get
    an override to an explicit ``:free`` id.
    """
    config = tmp_path / "config"
    roles = config / "roles"
    roles.mkdir(parents=True)
    for role in ("alpha", "beta", "gamma", "delta", "epsilon"):
        (roles / f"{role}.md").write_text("---\nmodel: openrouter:vendorx/paid-model\n---\nSYS\n")
    (config / model_resolver.FREE_MODELS_FILENAME).write_text(
        "free_models:\n"
        f"  alpha: {ALPHA_FREE}\n"
        f"  gamma: {GAMMA_FREE}\n"
        f"  epsilon: {EPS_FREE}\n"
        "fallbacks:\n"
        f"  gamma: {GAMMA_FALLBACK}\n"
        f"  epsilon: {EPS_FALLBACK}\n"
        "reasoning_off: [alpha, epsilon]\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(model_resolver, "FREE_MODE_FILENAME", "free_mode.yaml")
    (config / "free_mode.yaml").write_text("enabled: true\n", encoding="utf-8")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-test")
    monkeypatch.setattr("findajob.llm.openrouter.time.sleep", lambda _: None)
    return config


@pytest.fixture
def events(monkeypatch) -> list[tuple[str, dict]]:
    got: list[tuple[str, dict]] = []
    monkeypatch.setattr(openrouter, "log_event", lambda name, **kw: got.append((name, kw)))
    return got


@pytest.fixture
def notify_db(tmp_path: Path, monkeypatch) -> Path:
    """A real notifications table, with no ntfy topic so nothing is posted."""
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    monkeypatch.setattr("findajob.notifications.ntfy.DB_PATH", str(db))
    monkeypatch.setattr("findajob.notifications.ntfy._runtime", lambda: {"ntfy_topic": "", "web_base_url": ""})
    openrouter._reset_unavailable_memory()
    yield db
    openrouter._reset_unavailable_memory()


def _headers(**fields: str) -> Message:
    msg = Message()
    for name, value in fields.items():
        msg[name.replace("_", "-")] = value
    return msg


def _http_error(code: int, body: str = "", headers: Message | None = None) -> HTTPError:
    return HTTPError(
        url="https://openrouter.ai/api/v1/chat/completions",
        code=code,
        msg="error",
        hdrs=headers,  # type: ignore[arg-type]
        fp=io.BytesIO(body.encode("utf-8")),
    )


def _ms_from_now(seconds: float) -> str:
    return str(int((time.time() + seconds) * 1000))


def _key(remaining: int | None, status: str = "ok") -> KeyCheck:
    if status != "ok":
        return KeyCheck(status=status, info=None)  # type: ignore[arg-type]
    return KeyCheck(status="ok", info=KeyInfo(is_free_tier=False, free_daily_remaining=remaining, free_daily_limit=50))


class _Wire:
    """A fake ``urlopen`` that records each request body.

    Answers with ``by_model[model]`` when the request's model is listed, else
    ``answer``. Each is a callable returning a response or an exception to raise.
    """

    def __init__(self, answer: Callable[[], object], by_model: dict[str, Callable[[], object]] | None = None) -> None:
        self.answer = answer
        self.by_model = by_model or {}
        self.bodies: list[dict] = []

    def __call__(self, req, timeout=None):
        body = json.loads(req.data.decode("utf-8"))
        self.bodies.append(body)
        result = self.by_model.get(body["model"], self.answer)()
        if isinstance(result, BaseException):
            raise result
        return result

    @property
    def models(self) -> list[str]:
        return [b["model"] for b in self.bodies]


def _err(code: int, body: str = "", headers: Message | None = None) -> Callable[[], HTTPError]:
    return lambda: _http_error(code, body, headers)


def _ok_complete() -> Callable[[], object]:
    return lambda: _ok_resp(_success_body())


def _ok_stream() -> Callable[[], object]:
    return lambda: _FakeStreamResp(_FIXTURE_PATH.read_bytes())


def _ok(transport: str) -> Callable[[], object]:
    return _ok_complete() if transport == "complete" else _ok_stream()


def _call(transport: str, role: str, cfg: Path, **kw: object) -> object:
    """Run one call on ``transport``; return the result (complete) or the chunk list (stream)."""
    if transport == "complete":
        return complete(role=role, prompt="hi", roles_dir=cfg / "roles", **kw)  # type: ignore[arg-type]
    return list(complete_stream(role=role, prompt="hi", roles_dir=cfg / "roles", **kw))  # type: ignore[arg-type]


def _pause_file() -> Path:
    return free_mode._pause_path(None)


TRANSPORTS = ["complete", "stream"]


# ── 1–5: cap vs busy on a :free call ────────────────────────────────────


def test_01_cap_by_key_endpoint_uses_reset_header_and_retries_first(cfg: Path, events) -> None:
    reset = _ms_from_now(3 * 3600)
    wire = _Wire(_err(429, headers=_headers(X_RateLimit_Remaining="0", X_RateLimit_Reset=reset)))
    with patch(_URLOPEN, side_effect=wire), patch(_CHECK_KEY, return_value=_key(0)) as ck:
        with pytest.raises(FreeModelsPaused) as ei:
            _call("complete", "alpha", cfg, api_key="  sk-or-v1-test\n")
    assert ei.value.reason == "daily_cap"
    assert ei.value.role == "alpha"
    assert ei.value.resume_at == datetime.fromtimestamp(int(reset) / 1000, UTC)
    assert len(wire.bodies) == 3  # the existing retry ran first
    ck.assert_called_once_with("sk-or-v1-test")
    pause = free_mode.active_pause()
    assert pause is not None and pause.resume_at == ei.value.resume_at
    paused = [kw for n, kw in events if n == "free_mode_paused"]
    assert paused and paused[0]["reason"] == "daily_cap" and paused[0]["role"] == "alpha"
    assert "sk-or" not in json.dumps(paused, default=str)


def test_02_cap_without_reset_header_resumes_at_next_utc_midnight(cfg: Path) -> None:
    wire = _Wire(_err(429))
    with patch(_URLOPEN, side_effect=wire), patch(_CHECK_KEY, return_value=_key(0)):
        with pytest.raises(FreeModelsPaused) as ei:
            _call("complete", "alpha", cfg)
    assert ei.value.reason == "daily_cap"
    assert ei.value.resume_at == free_mode.next_utc_midnight(datetime.now(UTC))
    assert free_mode.active_pause() is not None


def test_02b_cap_by_key_with_a_reset_within_a_minute_resumes_at_midnight(cfg: Path) -> None:
    """A reset that close is the per-minute window, not the daily one: resume at the next 00:00 UTC."""
    wire = _Wire(_err(429, headers=_headers(X_RateLimit_Remaining="0", X_RateLimit_Reset=_ms_from_now(30))))
    with patch(_URLOPEN, side_effect=wire), patch(_CHECK_KEY, return_value=_key(0)):
        with pytest.raises(FreeModelsPaused) as ei:
            _call("complete", "alpha", cfg)
    assert ei.value.reason == "daily_cap"
    assert ei.value.resume_at == free_mode.next_utc_midnight(datetime.now(UTC))
    pause = free_mode.active_pause()
    assert pause is not None and pause.resume_at == ei.value.resume_at


def test_03_key_unknown_and_reset_within_a_minute_is_busy_with_no_pause(cfg: Path, events) -> None:
    wire = _Wire(_err(429, headers=_headers(X_RateLimit_Remaining="0", X_RateLimit_Reset=_ms_from_now(30))))
    with patch(_URLOPEN, side_effect=wire), patch(_CHECK_KEY, return_value=_key(None, status="unknown")):
        with pytest.raises(FreeModelsPaused) as ei:
            _call("complete", "alpha", cfg)
    assert ei.value.reason == "busy"
    assert ei.value.resume_at is None
    assert not _pause_file().exists()
    assert [kw for n, kw in events if n == "free_mode_busy"] == [{"role": "alpha"}]


def test_04_key_unknown_and_reset_hours_away_is_the_daily_cap(cfg: Path) -> None:
    reset = _ms_from_now(3 * 3600)
    wire = _Wire(_err(429, headers=_headers(X_RateLimit_Remaining="0", X_RateLimit_Reset=reset)))
    with patch(_URLOPEN, side_effect=wire), patch(_CHECK_KEY, return_value=_key(None, status="unknown")):
        with pytest.raises(FreeModelsPaused) as ei:
            _call("complete", "alpha", cfg)
    assert ei.value.reason == "daily_cap"
    assert ei.value.resume_at == datetime.fromtimestamp(int(reset) / 1000, UTC)
    assert free_mode.active_pause() is not None


def test_05_no_headers_and_requests_left_is_busy(cfg: Path) -> None:
    wire = _Wire(_err(429))
    with patch(_URLOPEN, side_effect=wire), patch(_CHECK_KEY, return_value=_key(5)):
        with pytest.raises(FreeModelsPaused) as ei:
            _call("complete", "alpha", cfg)
    assert ei.value.reason == "busy"
    assert not _pause_file().exists()


# ── 6–7: D7, a vetted free id that is gone ──────────────────────────────


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_06_free_mode_id_unavailable_pauses_and_still_notes_it(cfg: Path, events, notify_db, transport) -> None:
    wire = _Wire(_err(404, _UNAVAILABLE_BODY))
    with patch(_URLOPEN, side_effect=wire), patch(_CHECK_KEY) as ck:
        with pytest.raises(FreeModelsPaused) as ei:
            _call(transport, "alpha", cfg)
    assert ei.value.reason == "model_unavailable"
    assert ei.value.role == "alpha"
    assert ("model_unavailable", {"role": "alpha", "model": f"openrouter:{ALPHA_FREE}"}) in events
    assert not _pause_file().exists()
    ck.assert_not_called()


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_07_override_free_id_unavailable_behaves_as_today(cfg: Path, notify_db, transport) -> None:
    (cfg / "model_overrides.yaml").write_text(f"overrides:\n  beta: {BETA_OVERRIDE_FREE}\n")
    wire = _Wire(_err(404, _UNAVAILABLE_BODY))
    with patch(_URLOPEN, side_effect=wire):
        if transport == "complete":
            with pytest.raises(OpenRouterError) as ei:
                _call(transport, "beta", cfg)
            assert ei.value.model_unavailable
        else:
            chunks = _call(transport, "beta", cfg)
            assert isinstance(chunks, list) and chunks[-1]["type"] == "error"
    assert set(wire.models) == {BETA_OVERRIDE_FREE}  # no fallback, no other id


# ── 8–9: the call-level pause gate ──────────────────────────────────────


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_08_active_pause_stops_a_free_call_before_any_request(cfg: Path, transport) -> None:
    resume = datetime.now(UTC) + timedelta(hours=2)
    free_mode.record_pause(resume, "alpha")
    wire = _Wire(_ok(transport))
    with patch(_URLOPEN, side_effect=wire):
        with pytest.raises(FreeModelsPaused) as ei:
            _call(transport, "alpha", cfg)
    assert ei.value.reason == "daily_cap"
    assert ei.value.resume_at == resume
    assert wire.bodies == []


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_09_active_pause_lets_a_paid_call_through(cfg: Path, transport) -> None:
    free_mode.record_pause(datetime.now(UTC) + timedelta(hours=2), "alpha")
    wire = _Wire(_ok(transport))
    with patch(_URLOPEN, side_effect=wire):
        _call(transport, "beta", cfg)
    assert wire.models == ["vendorx/paid-model"]


# ── 10: the data-collection deny ────────────────────────────────────────


def test_10_deny_is_skipped_only_for_free_mode_and_override_free_ids(cfg: Path) -> None:
    wire = _Wire(_ok_complete())
    with patch(_URLOPEN, side_effect=wire):
        _call("complete", "alpha", cfg)  # free mode
        _call("complete", "beta", cfg)  # paid default
        _call("complete", "beta", cfg, model=BETA_OVERRIDE_FREE)  # a model= keyword :free id
    free_body, default_body, kwarg_body = wire.bodies
    assert free_body["model"] == ALPHA_FREE
    assert "provider" not in free_body
    assert default_body["provider"] == _DENY
    assert kwarg_body["model"] == BETA_OVERRIDE_FREE
    assert kwarg_body["provider"] == _DENY


def test_10b_provider_block_unit() -> None:
    assert openrouter._provider_block("r", ALPHA_FREE, None, deny_optional=True) is None
    assert openrouter._provider_block("r", ALPHA_FREE, None, deny_optional=False) == _DENY
    assert openrouter._provider_block("r", "vendorx/paid", None, deny_optional=True) == _DENY


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_10c_stream_free_mode_id_has_no_deny(cfg: Path, transport) -> None:
    wire = _Wire(_ok(transport))
    with patch(_URLOPEN, side_effect=wire):
        _call(transport, "gamma", cfg)
    assert "provider" not in wire.bodies[0]


# ── 11: the stream raises the pause, it does not yield it ───────────────


def test_11_stream_daily_cap_raises_from_the_generator(cfg: Path) -> None:
    wire = _Wire(_err(429))
    with patch(_URLOPEN, side_effect=wire), patch(_CHECK_KEY, return_value=_key(0)):
        gen = complete_stream(role="alpha", prompt="hi", roles_dir=cfg / "roles")
        with pytest.raises(FreeModelsPaused) as ei:
            next(gen)
    assert ei.value.reason == "daily_cap"
    assert len(wire.bodies) == 3
    assert free_mode.active_pause() is not None


def test_11b_stream_busy_raises_too(cfg: Path) -> None:
    wire = _Wire(_err(429))
    with patch(_URLOPEN, side_effect=wire), patch(_CHECK_KEY, return_value=_key(9)):
        with pytest.raises(FreeModelsPaused) as ei:
            list(complete_stream(role="alpha", prompt="hi", roles_dir=cfg / "roles"))
    assert ei.value.reason == "busy"


# ── 12: a paid role's 429 is unchanged ──────────────────────────────────


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_12_paid_429_behaves_as_today(cfg: Path, transport) -> None:
    wire = _Wire(_err(429, headers=_headers(X_RateLimit_Remaining="0", X_RateLimit_Reset=_ms_from_now(3 * 3600))))
    with patch(_URLOPEN, side_effect=wire), patch(_CHECK_KEY) as ck:
        if transport == "complete":
            with pytest.raises(OpenRouterError) as ei:
                _call(transport, "beta", cfg)
            assert ei.value.kind == "rate_limit"
        else:
            chunks = _call(transport, "beta", cfg)
            assert isinstance(chunks, list) and chunks == [
                {"type": "error", "kind": "rate_limit", "message": "OpenRouter rate-limited (429)."}
            ]
    assert len(wire.bodies) == 3
    ck.assert_not_called()
    assert not _pause_file().exists()


def test_12b_429_carries_the_rate_limit_headers(cfg: Path) -> None:
    reset = _ms_from_now(60)
    wire = _Wire(_err(429, headers=_headers(X_RateLimit_Remaining="3", X_RateLimit_Reset=reset)))
    with patch(_URLOPEN, side_effect=wire), pytest.raises(OpenRouterError) as ei:
        _call("complete", "beta", cfg)
    assert ei.value.rate_limit_remaining == "3"
    assert ei.value.rate_limit_reset == reset


def test_12c_429_with_no_headers_object_still_maps(cfg: Path) -> None:
    wire = _Wire(_err(429))  # hdrs=None
    with patch(_URLOPEN, side_effect=wire), pytest.raises(OpenRouterError) as ei:
        _call("complete", "beta", cfg)
    assert ei.value.kind == "rate_limit"
    assert ei.value.rate_limit_remaining is None and ei.value.rate_limit_reset is None


def test_12d_model_kwarg_free_id_still_gets_cap_detection(cfg: Path) -> None:
    wire = _Wire(_err(429))
    with patch(_URLOPEN, side_effect=wire), patch(_CHECK_KEY, return_value=_key(0)):
        with pytest.raises(FreeModelsPaused) as ei:
            _call("complete", "beta", cfg, model=BETA_OVERRIDE_FREE)
    assert ei.value.reason == "daily_cap"


# ── 13: R1, a 402 while free mode is on ─────────────────────────────────


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("role", ["alpha", "beta"])
def test_13_402_in_free_mode_is_no_credit(cfg: Path, events, transport, role) -> None:
    wire = _Wire(_err(402))
    with patch(_URLOPEN, side_effect=wire):
        with pytest.raises(FreeModelsPaused) as ei:
            _call(transport, role, cfg)
    assert ei.value.reason == "no_credit"
    assert ei.value.role == role
    assert len(wire.bodies) == 1
    assert not _pause_file().exists()
    assert [kw["reason"] for n, kw in events if n == "free_mode_paused"] == ["no_credit"]


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_13b_402_with_free_mode_off_is_unchanged(cfg: Path, transport) -> None:
    (cfg / "free_mode.yaml").write_text("enabled: false\n", encoding="utf-8")
    wire = _Wire(_err(402))
    with patch(_URLOPEN, side_effect=wire):
        if transport == "complete":
            with pytest.raises(OpenRouterError) as ei:
                _call(transport, "beta", cfg)
            assert ei.value.kind == "payment"
        else:
            chunks = _call(transport, "beta", cfg)
            assert isinstance(chunks, list) and chunks[-1]["kind"] == "payment"


# ── 14: a data-policy refusal on a free-mode id ─────────────────────────


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_14_data_policy_refusal_on_free_mode_id_is_d7(cfg: Path, notify_db, transport) -> None:
    wire = _Wire(_err(404, _DATA_POLICY_BODY))
    with patch(_URLOPEN, side_effect=wire):
        with pytest.raises(FreeModelsPaused) as ei:
            _call(transport, "alpha", cfg)
    assert ei.value.reason == "model_unavailable"
    assert not _pause_file().exists()


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_14b_data_policy_refusal_on_override_free_id_is_unchanged(cfg: Path, notify_db, transport) -> None:
    (cfg / "model_overrides.yaml").write_text(f"overrides:\n  beta: {BETA_OVERRIDE_FREE}\n")
    wire = _Wire(_err(404, _DATA_POLICY_BODY))
    with patch(_URLOPEN, side_effect=wire):
        if transport == "complete":
            with pytest.raises(OpenRouterError) as ei:
                _call(transport, "beta", cfg)
            assert ei.value.data_policy
        else:
            chunks = _call(transport, "beta", cfg)
            assert isinstance(chunks, list) and chunks[-1]["type"] == "error"


# ── 15–17: the reasoning switch ─────────────────────────────────────────


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_15_flagged_free_mode_role_sends_reasoning_off(cfg: Path, transport) -> None:
    wire = _Wire(_ok(transport))
    with patch(_URLOPEN, side_effect=wire):
        _call(transport, "alpha", cfg)
    assert wire.bodies[0]["reasoning"] == {"enabled": False}


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_16_unflagged_free_mode_role_sends_no_reasoning(cfg: Path, transport) -> None:
    wire = _Wire(_ok(transport))
    with patch(_URLOPEN, side_effect=wire):
        _call(transport, "gamma", cfg)
    assert wire.models == [GAMMA_FREE]
    assert "reasoning" not in wire.bodies[0]


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_17_override_free_id_sends_no_reasoning(cfg: Path, transport) -> None:
    # alpha is flagged reasoning_off, but with free mode off its override is the operator's own.
    (cfg / "free_mode.yaml").write_text("enabled: false\n", encoding="utf-8")
    (cfg / "model_overrides.yaml").write_text(f"overrides:\n  alpha: {BETA_OVERRIDE_FREE}\n")
    wire = _Wire(_ok(transport))
    with patch(_URLOPEN, side_effect=wire):
        _call(transport, "alpha", cfg)
    assert wire.models == [BETA_OVERRIDE_FREE]
    assert "reasoning" not in wire.bodies[0]
    assert "provider" not in wire.bodies[0]


def test_17b_default_id_sends_no_reasoning(cfg: Path) -> None:
    wire = _Wire(_ok_complete())
    with patch(_URLOPEN, side_effect=wire):
        _call("complete", "delta", cfg)
    assert "reasoning" not in wire.bodies[0]


# ── 18–20: one free→free fallback ───────────────────────────────────────


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("body", [_UNAVAILABLE_BODY, _DATA_POLICY_BODY], ids=["gone", "data_policy"])
def test_18_fallback_succeeds(cfg: Path, events, notify_db, transport, body) -> None:
    wire = _Wire(_err(404, body), by_model={GAMMA_FALLBACK: _ok(transport)})
    with patch(_URLOPEN, side_effect=wire):
        out = _call(transport, "gamma", cfg)
    assert wire.models == [GAMMA_FREE] * 3 + [GAMMA_FALLBACK]  # the primary keeps today's retries
    assert "provider" not in wire.bodies[-1]
    log_id = f"openrouter:{GAMMA_FALLBACK}"
    if transport == "complete":
        assert out.model == log_id  # type: ignore[attr-defined]
    else:
        assert isinstance(out, list) and out[-1]["type"] == "finish" and out[-1]["model"] == log_id
    assert ("model_unavailable", {"role": "gamma", "model": f"openrouter:{GAMMA_FREE}"}) in events
    assert not [n for n, _ in events if n == "free_mode_paused"]
    assert not _pause_file().exists()


def test_18b_fallback_cost_row_names_the_fallback(cfg: Path, notify_db, monkeypatch) -> None:
    from findajob.llm.role_runner import run_role

    monkeypatch.setattr("findajob.paths.BASE", str(cfg.parent))
    wire = _Wire(_err(404, _UNAVAILABLE_BODY), by_model={GAMMA_FALLBACK: _ok_complete()})
    conn = sqlite3.connect(notify_db)
    try:
        with patch(_URLOPEN, side_effect=wire):
            text = run_role("gamma", "hi", conn=conn)
        rows = conn.execute("SELECT model FROM cost_log WHERE operation = 'gamma'").fetchall()
    finally:
        conn.close()
    assert text == "ok"
    assert rows == [(f"openrouter:{GAMMA_FALLBACK}",)]


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_19_fallback_also_unavailable_pauses(cfg: Path, events, notify_db, transport) -> None:
    wire = _Wire(_err(404, _UNAVAILABLE_BODY))
    with patch(_URLOPEN, side_effect=wire):
        with pytest.raises(FreeModelsPaused) as ei:
            _call(transport, "gamma", cfg)
    assert ei.value.reason == "model_unavailable"
    assert wire.models == [GAMMA_FREE] * 3 + [GAMMA_FALLBACK] * 3  # exactly one fallback, then the pause
    assert ("model_unavailable", {"role": "gamma", "model": f"openrouter:{GAMMA_FALLBACK}"}) in events
    assert not _pause_file().exists()


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize(("remaining", "reason"), [(7, "busy"), (0, "daily_cap")])
def test_20_a_429_on_the_primary_never_falls_back(cfg: Path, transport, remaining, reason) -> None:
    wire = _Wire(_err(429))
    with patch(_URLOPEN, side_effect=wire), patch(_CHECK_KEY, return_value=_key(remaining)):
        with pytest.raises(FreeModelsPaused) as ei:
            _call(transport, "gamma", cfg)
    assert ei.value.reason == reason
    assert wire.models == [GAMMA_FREE] * 3


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_20b_fallback_keeps_the_payload_rules(cfg: Path, notify_db, transport) -> None:
    wire = _Wire(_err(404, _UNAVAILABLE_BODY), by_model={EPS_FALLBACK: _ok(transport)})
    with patch(_URLOPEN, side_effect=wire):
        _call(transport, "epsilon", cfg)
    assert wire.models[-1] == EPS_FALLBACK
    for body in wire.bodies:
        assert body["reasoning"] == {"enabled": False}
        assert "provider" not in body


def test_20c_model_kwarg_on_a_free_mode_role_gets_no_free_mode_handling(cfg: Path, notify_db) -> None:
    """``model=`` bypasses free mode: no reasoning off, no D7, no fallback (the role is flagged and has one)."""
    wire = _Wire(_ok_complete())
    with patch(_URLOPEN, side_effect=wire):
        _call("complete", "epsilon", cfg, model=EPS_FREE)
    assert "reasoning" not in wire.bodies[0]
    assert wire.bodies[0]["provider"] == _DENY
    wire = _Wire(_err(404, _UNAVAILABLE_BODY))
    with patch(_URLOPEN, side_effect=wire), pytest.raises(OpenRouterError) as ei:
        _call("complete", "epsilon", cfg, model=EPS_FREE)
    assert ei.value.model_unavailable
    assert set(wire.models) == {EPS_FREE}


# ── invariants ──────────────────────────────────────────────────────────


def test_free_mode_off_reads_no_free_list(cfg: Path, monkeypatch) -> None:
    """With free mode off, a paid call never opens free_models.yaml."""
    (cfg / "free_mode.yaml").write_text("enabled: false\n", encoding="utf-8")
    # A list that would report itself unreadable if anything opened it.
    (cfg / model_resolver.FREE_MODELS_FILENAME).write_text("free_models: [: bad\n", encoding="utf-8")
    seen: list[str] = []
    monkeypatch.setattr(model_resolver, "log_event", lambda name, **kw: seen.append(name))
    wire = _Wire(_ok_complete())
    with patch(_URLOPEN, side_effect=wire):
        _call("complete", "alpha", cfg)
        _call("complete", "beta", cfg)
    assert seen == []


def test_free_mode_reexports_required_roles() -> None:
    assert free_mode.FREE_MODE_REQUIRED_ROLES is model_resolver.FREE_MODE_REQUIRED_ROLES


def test_openrouter_does_not_import_free_mode_at_module_level() -> None:
    src = Path(openrouter.__file__).read_text(encoding="utf-8")
    top_level = [line for line in src.splitlines() if line.startswith(("import ", "from "))]
    assert not [line for line in top_level if "free_mode" in line]
