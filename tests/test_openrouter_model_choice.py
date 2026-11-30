"""The transport sends the model the resolver picks (#1169).

Covers: an operator override reaches the wire and the result, the one call-time
config dir, the provider-pin rule with the data-collection deny block, and the
``model_unavailable`` event and once-a-day ntfy. Roles and ids are synthetic.
"""

from __future__ import annotations

import io
import json
import sqlite3
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from findajob.llm import openrouter
from findajob.llm.model_resolver import default_model
from findajob.llm.openrouter import OpenRouterError, complete, complete_stream
from findajob.paths import BASE
from tests.conftest import init_test_db
from tests.test_llm_openrouter import _ok_resp, _success_body
from tests.test_openrouter_stream import _FIXTURE_PATH, _FakeStreamResp

_DENY = {"data_collection": "deny"}


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch, real_override_file) -> Path:
    roles = tmp_path / "config" / "roles"
    roles.mkdir(parents=True)
    (roles / "r.md").write_text("---\nmodel: openrouter:anthropic/claude-test-one\nmax_tokens: 77\n---\nSYS\n")
    (roles / "resume_tailor.md").write_text("---\nmodel: openrouter:vendor-b/model-three\n---\nSYS\n")
    (roles / "other.md").write_text("---\nmodel: openrouter:vendor-b/model-two\n---\nSYS\n")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-test")
    monkeypatch.setattr("findajob.llm.openrouter.time.sleep", lambda _: None)
    return tmp_path / "config"


@pytest.fixture
def events(monkeypatch) -> list[tuple[str, dict]]:
    got: list[tuple[str, dict]] = []
    monkeypatch.setattr(openrouter, "log_event", lambda name, **kw: got.append((name, kw)))
    return got


def _override(cfg: Path, role: str, api_id: str) -> None:
    (cfg / "model_overrides.yaml").write_text(f"overrides:\n  {role}: {api_id}\n")


def _capture(captured: dict):
    def _fake(req, timeout=None):
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _ok_resp(_success_body())

    return _fake


# ── override reaches the wire ────────────────────────────────────────────


def test_complete_sends_override_model(cfg: Path) -> None:
    _override(cfg, "r", "vendor-c/chosen")
    captured: dict = {}
    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_capture(captured)):
        result = complete(role="r", prompt="hi", roles_dir=cfg / "roles")
    assert captured["body"]["model"] == "vendor-c/chosen"
    assert result.model == "openrouter:vendor-c/chosen"
    # The role file still supplies everything else.
    assert captured["body"]["max_tokens"] == 77
    assert captured["body"]["messages"][0] == {"role": "system", "content": "SYS"}


def test_complete_without_override_sends_the_default(cfg: Path) -> None:
    captured: dict = {}
    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_capture(captured)):
        result = complete(role="r", prompt="hi", roles_dir=cfg / "roles")
    assert captured["body"]["model"] == "anthropic/claude-test-one"
    assert result.model == "openrouter:anthropic/claude-test-one"


def test_model_kwarg_still_wins_over_the_override(cfg: Path) -> None:
    _override(cfg, "r", "vendor-c/chosen")
    captured: dict = {}
    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_capture(captured)):
        result = complete(role="r", prompt="hi", roles_dir=cfg / "roles", model="zzz/qq")
    assert captured["body"]["model"] == "zzz/qq"
    assert result.model == "openrouter:zzz/qq"


def test_complete_reads_role_and_overrides_from_the_default_config_dir(cfg: Path, monkeypatch) -> None:
    """No ``roles_dir``: one call-time dir (``$BASE/config``) serves the role file and the overrides."""
    monkeypatch.setattr("findajob.paths.BASE", str(cfg.parent))
    _override(cfg, "r", "vendor-c/chosen")
    captured: dict = {}
    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_capture(captured)):
        complete(role="r", prompt="hi")
    assert captured["body"]["model"] == "vendor-c/chosen"
    assert captured["body"]["max_tokens"] == 77


@pytest.mark.parametrize(
    "text",
    [
        "overrides:\n  r: 2026-13-45\n",
        "overrides:\n  r: " + "9" * 4400 + "\n",
        "overrides: " + "[" * 1500 + "]" * 1500 + "\n",
    ],
    ids=["bad_date", "huge_int", "deep_nesting"],
)
def test_an_override_file_the_yaml_loader_chokes_on_still_sends_the_default(cfg: Path, text: str) -> None:
    (cfg / "model_overrides.yaml").write_text(text)
    captured: dict = {}
    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_capture(captured)):
        result = complete(role="r", prompt="hi", roles_dir=cfg / "roles")
    assert captured["body"]["model"] == "anthropic/claude-test-one"
    assert result.model == "openrouter:anthropic/claude-test-one"


def test_a_non_utf8_role_file_is_a_config_error_for_that_role_only(cfg: Path) -> None:
    (cfg / "roles" / "stray.md").write_bytes(b"---\nmodel: openrouter:v/m\n---\n\xff\xfe\x00")
    _override(cfg, "r", "vendor-c/chosen")
    with pytest.raises(OpenRouterError) as ei:
        complete(role="stray", prompt="hi", roles_dir=cfg / "roles")
    assert ei.value.kind == "config"
    captured: dict = {}
    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_capture(captured)):
        complete(role="r", prompt="hi", roles_dir=cfg / "roles")
    assert captured["body"]["model"] == "vendor-c/chosen"


def test_a_role_without_a_model_is_a_config_error(cfg: Path) -> None:
    (cfg / "roles" / "bare.md").write_text("---\nmax_tokens: 5\n---\n")
    with pytest.raises(OpenRouterError) as ei:
        complete(role="bare", prompt="hi", roles_dir=cfg / "roles")
    assert ei.value.kind == "config"
    assert ei.value.model is None


def test_complete_stream_sends_override_and_finish_reports_it(cfg: Path) -> None:
    _override(cfg, "r", "vendor-c/chosen")
    captured: dict = {}

    def _fake(req, timeout=None):
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _FakeStreamResp(_FIXTURE_PATH.read_bytes())

    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_fake):
        chunks = list(complete_stream(role="r", prompt="hi", roles_dir=cfg / "roles"))
    assert captured["body"]["model"] == "vendor-c/chosen"
    finish = [c for c in chunks if c["type"] == "finish"][0]
    assert finish["model"] == "openrouter:vendor-c/chosen"


# ── provider pin ─────────────────────────────────────────────────────────


def test_pin_dropped_for_non_matching_vendor(cfg: Path, events) -> None:
    _override(cfg, "r", "vendor-c/chosen")
    captured: dict = {}
    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_capture(captured)):
        complete(role="r", prompt="hi", pin_provider="anthropic", roles_dir=cfg / "roles")
    assert captured["body"]["provider"] == _DENY
    assert ("openrouter_pin_dropped", {"role": "r", "model": "vendor-c/chosen", "pin": "anthropic"}) in events


def test_pin_kept_for_matching_vendor(cfg: Path, events) -> None:
    captured: dict = {}
    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_capture(captured)):
        complete(role="r", prompt="hi", pin_provider="anthropic", roles_dir=cfg / "roles")
    assert captured["body"]["provider"] == {"only": ["anthropic"], "data_collection": "deny"}
    assert not [n for n, _ in events if n == "openrouter_pin_dropped"]


def test_pin_is_dropped_for_an_id_that_does_not_parse(cfg: Path, events) -> None:
    """An id the parser rejects has no vendor to match, so the pin cannot hold."""
    captured: dict = {}
    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_capture(captured)):
        complete(role="r", prompt="hi", pin_provider="anthropic", roles_dir=cfg / "roles", model="anthropic/x:batch")
    assert captured["body"]["provider"] == _DENY


def test_default_model_call_sends_the_deny(cfg: Path) -> None:
    """No override: the deny alone unpinned, the pin plus the deny when pinned (#1354)."""
    captured: dict = {}
    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_capture(captured)):
        complete(role="r", prompt="hi", roles_dir=cfg / "roles")
    assert captured["body"]["provider"] == _DENY
    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_capture(captured)):
        complete(role="r", prompt="hi", pin_provider="anthropic", roles_dir=cfg / "roles")
    assert captured["body"]["provider"] == {"only": ["anthropic"], "data_collection": "deny"}


def test_unpinned_override_sends_deny(cfg: Path) -> None:
    _override(cfg, "r", "vendor-c/chosen")
    captured: dict = {}
    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_capture(captured)):
        complete(role="r", prompt="hi", roles_dir=cfg / "roles")
    assert captured["body"]["provider"] == _DENY


def test_unpinned_free_override_sends_no_provider_block(cfg: Path, events) -> None:
    _override(cfg, "r", "vendor-c/chosen:free")
    captured: dict = {}
    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_capture(captured)):
        complete(role="r", prompt="hi", roles_dir=cfg / "roles")
    assert captured["body"]["model"] == "vendor-c/chosen:free"
    assert "provider" not in captured["body"]
    assert not [n for n, _ in events if n == "openrouter_pin_dropped"]


def test_pinned_role_overridden_to_same_vendor_keeps_only_and_gains_deny(cfg: Path, events) -> None:
    _override(cfg, "r", "anthropic/claude-other")
    captured: dict = {}
    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_capture(captured)):
        complete(role="r", prompt="hi", pin_provider="anthropic", roles_dir=cfg / "roles")
    assert captured["body"]["provider"] == {"only": ["anthropic"], "data_collection": "deny"}
    assert not [n for n, _ in events if n == "openrouter_pin_dropped"]


def test_pinned_role_overridden_to_a_free_id_of_another_vendor_drops_pin_and_sends_nothing(cfg: Path, events) -> None:
    _override(cfg, "r", "vendor-c/chosen:free")
    captured: dict = {}
    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_capture(captured)):
        complete(role="r", prompt="hi", pin_provider="anthropic", roles_dir=cfg / "roles")
    assert "provider" not in captured["body"]
    assert ("openrouter_pin_dropped", {"role": "r", "model": "vendor-c/chosen:free", "pin": "anthropic"}) in events


def test_model_kwarg_call_sends_the_deny(cfg: Path) -> None:
    """A ``model=`` keyword is not an override, so even a ``:free`` id there keeps the deny."""
    captured: dict = {}
    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_capture(captured)):
        complete(role="r", prompt="hi", roles_dir=cfg / "roles", model="zzz/qq")
    assert captured["body"]["provider"] == _DENY
    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_capture(captured)):
        complete(role="r", prompt="hi", roles_dir=cfg / "roles", model="anthropic/x", pin_provider="anthropic")
    assert captured["body"]["provider"] == {"only": ["anthropic"], "data_collection": "deny"}
    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_capture(captured)):
        complete(role="r", prompt="hi", roles_dir=cfg / "roles", model="zzz/qq:free")
    assert captured["body"]["provider"] == _DENY


def test_stream_pin_dropped_and_kept(cfg: Path, events) -> None:
    bodies: list[dict] = []

    def _fake(req, timeout=None):
        bodies.append(json.loads(req.data.decode("utf-8")))
        return _FakeStreamResp(_FIXTURE_PATH.read_bytes())

    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_fake):
        list(complete_stream(role="r", prompt="hi", pin_provider="anthropic", roles_dir=cfg / "roles"))
        _override(cfg, "r", "vendor-c/chosen")
        list(complete_stream(role="r", prompt="hi", pin_provider="anthropic", roles_dir=cfg / "roles"))
    assert bodies[0]["provider"] == {"only": ["anthropic"], "data_collection": "deny"}
    assert bodies[1]["provider"] == _DENY
    # An unpinned stream on the override also carries the deny.
    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_fake):
        list(complete_stream(role="r", prompt="hi", roles_dir=cfg / "roles"))
    assert bodies[2]["provider"] == _DENY
    assert [n for n, _ in events].count("openrouter_pin_dropped") == 1


# ── deny on every shipped default (#1354) ────────────────────────────────

_SHIPPED_ROLES_DIR = Path(BASE) / "config" / "roles"
_SHIPPED_ROLES = sorted(p.stem for p in _SHIPPED_ROLES_DIR.glob("*.md"))


def test_the_shipped_role_list_is_not_empty() -> None:
    """Guards the parametrized test below against a path change that would collect zero cases."""
    assert len(_SHIPPED_ROLES) >= 10


@pytest.mark.parametrize("pin", [None, "anthropic"])
@pytest.mark.parametrize("role", _SHIPPED_ROLES)
def test_every_shipped_default_role_sends_the_deny(role: str, pin: str | None, monkeypatch, events) -> None:
    """Each role on its shipped model, pinned or not, on both transports, carries the deny.

    The overrides file is absent (conftest autouse), so every call is on the default.
    """
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-test")
    bodies: list[dict] = []

    def _fake_complete(req, timeout=None):
        bodies.append(json.loads(req.data.decode("utf-8")))
        return _ok_resp(_success_body())

    def _fake_stream(req, timeout=None):
        bodies.append(json.loads(req.data.decode("utf-8")))
        return _FakeStreamResp(_FIXTURE_PATH.read_bytes())

    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_fake_complete):
        complete(role=role, prompt="hi", pin_provider=pin, roles_dir=_SHIPPED_ROLES_DIR)
    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_fake_stream):
        list(complete_stream(role=role, prompt="hi", pin_provider=pin, roles_dir=_SHIPPED_ROLES_DIR))

    shipped = default_model(role, config_dir=_SHIPPED_ROLES_DIR.parent)
    assert len(bodies) == 2
    for body in bodies:
        assert body["model"] == shipped  # on the shipped default, not an override
        assert body["provider"]["data_collection"] == "deny"


# ── model_unavailable ────────────────────────────────────────────────────


def _http_error(code: int, body: str) -> HTTPError:
    return HTTPError(
        url="https://openrouter.ai/api/v1/chat/completions",
        code=code,
        msg="error",
        hdrs=None,  # type: ignore[arg-type]
        fp=io.BytesIO(body.encode("utf-8")),
    )


@pytest.fixture
def notify_db(tmp_path: Path, monkeypatch) -> Path:
    """A real notifications table, with no ntfy topic so nothing is posted."""
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    monkeypatch.setattr("findajob.notifications.ntfy.DB_PATH", str(db))
    # No topic, whatever the developer's data/.env holds: ``_runtime`` is cached and reads that file.
    monkeypatch.setattr("findajob.notifications.ntfy._runtime", lambda: {"ntfy_topic": "", "web_base_url": ""})
    openrouter._reset_unavailable_memory()
    yield db
    openrouter._reset_unavailable_memory()


def _notifications(db: Path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT kind, title, body FROM notifications ORDER BY id").fetchall()
    finally:
        conn.close()


# The two bodies OpenRouter really sent (captured 2026-11-29), verbatim apart from the account id.
_REAL_INVALID_ID_400 = (
    '{"error": {"message": "findajob-probe/no-such-model-1169 is not a valid model ID", "code": 400}, '
    '"user_id": "<redacted>"}'
)
_REAL_DATA_POLICY_404 = (
    '{"error": {"message": "No endpoints found matching your data policy (Free model training). '
    'Configure: https://openrouter.ai/settings/privacy", "code": 404, "metadata": {"routing_funnel": '
    '[{"step": "Initial Endpoints", "endpoint_count": 1}], "failed_routing_step": "Filter by Data Policy"}}}'
)

_NO_ENDPOINTS = '{"error":{"message":"No endpoints found matching your data policy","code":404}}'


def test_model_unavailable_event_fires_once_per_call_not_per_attempt(cfg: Path, events, notify_db: Path) -> None:
    attempts = []

    def _boom(req, timeout=None):
        attempts.append(1)
        raise _http_error(404, _NO_ENDPOINTS)

    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_boom):
        with pytest.raises(OpenRouterError) as ei:
            complete(role="r", prompt="hi", roles_dir=cfg / "roles")
    assert len(attempts) == openrouter.DEFAULT_MAX_ATTEMPTS
    assert ei.value.model == "openrouter:anthropic/claude-test-one"
    assert [kw for n, kw in events if n == "model_unavailable"] == [
        {"role": "r", "model": "openrouter:anthropic/claude-test-one"}
    ]


@pytest.mark.parametrize(
    "code,body",
    [
        (404, _NO_ENDPOINTS),
        (404, '{"error":{"message":"No endpoints found for vendor/model"}}'),
        (400, '{"error":{"message":"vendor/model is not a valid model ID"}}'),
    ],
)
def test_unavailable_bodies_are_recognised(cfg: Path, events, notify_db: Path, code: int, body: str) -> None:
    with patch(
        "findajob.llm.openrouter.urllib.request.urlopen", side_effect=lambda r, timeout=None: _raise(code, body)
    ):
        with pytest.raises(OpenRouterError):
            complete(role="r", prompt="hi", roles_dir=cfg / "roles")
    assert [n for n, _ in events].count("model_unavailable") == 1


@pytest.mark.parametrize(
    "code,body", [(400, _REAL_INVALID_ID_400), (404, _REAL_DATA_POLICY_404)], ids=["invalid_id", "data_policy"]
)
def test_the_two_real_openrouter_bodies_set_model_unavailable(
    cfg: Path, events, notify_db: Path, code: int, body: str
) -> None:
    with patch(
        "findajob.llm.openrouter.urllib.request.urlopen", side_effect=lambda r, timeout=None: _raise(code, body)
    ):
        with pytest.raises(OpenRouterError) as ei:
            complete(role="r", prompt="hi", roles_dir=cfg / "roles")
    assert ei.value.status_code == code
    assert ei.value.model_unavailable is True
    assert [n for n, _ in events].count("model_unavailable") == 1


@pytest.mark.parametrize(
    "code,body",
    [
        (404, "Not Found"),
        (404, '{"error": {"message": "Not Found", "code": 404}}'),
        (400, '{"error": {"message": "The requested model is not available in your region"}}'),  # no loose match
    ],
)
def test_other_404s_and_400s_are_not_flagged_unavailable(
    cfg: Path, events, notify_db: Path, code: int, body: str
) -> None:
    with patch(
        "findajob.llm.openrouter.urllib.request.urlopen", side_effect=lambda r, timeout=None: _raise(code, body)
    ):
        with pytest.raises(OpenRouterError) as ei:
            complete(role="r", prompt="hi", roles_dir=cfg / "roles")
    assert ei.value.model_unavailable is False
    assert not [n for n, _ in events if n == "model_unavailable"]
    assert _notifications(notify_db) == []


# ── account data stays out of error text (N-B) ───────────────────────────

_FAKE_USER = "user_2Zfake123"
_REAL_400_WITH_ACCOUNT = _REAL_INVALID_ID_400.replace("<redacted>", _FAKE_USER)


def _failure(cfg: Path, code: int, body: str) -> OpenRouterError:
    with patch(
        "findajob.llm.openrouter.urllib.request.urlopen", side_effect=lambda r, timeout=None: _raise(code, body)
    ):
        with pytest.raises(OpenRouterError) as ei:
            complete(role="r", prompt="hi", roles_dir=cfg / "roles")
    return ei.value


def test_the_error_text_drops_the_account_id_and_keeps_the_reason(cfg: Path, events, notify_db: Path) -> None:
    err = _failure(cfg, 400, _REAL_400_WITH_ACCOUNT)
    assert _FAKE_USER not in str(err)
    assert "is not a valid model ID" in str(err)
    assert err.model_unavailable is True
    assert _FAKE_USER not in repr(events)
    assert _FAKE_USER not in repr(_notifications(notify_db))


def test_the_cost_log_row_and_failure_event_drop_the_account_id(
    cfg: Path, tmp_path: Path, monkeypatch, notify_db: Path
) -> None:
    from findajob.llm import role_runner

    err = _failure(cfg, 400, _REAL_400_WITH_ACCOUNT)
    err.cost_usd, err.prompt_tokens = 0.001, 5  # as a billed failure carries them, so a row is written
    logged: list[tuple[str, dict]] = []
    monkeypatch.setattr(role_runner, "log_event", lambda name, **kw: logged.append((name, kw)))

    def _complete(**_kw):
        raise err

    monkeypatch.setattr(role_runner, "complete", _complete)
    db = tmp_path / "cost.db"
    init_test_db(db)
    conn = sqlite3.connect(db)
    try:
        assert role_runner.run_role("r", "hi", conn=conn) == ""
        rows = conn.execute("SELECT error_message FROM cost_log").fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    assert "is not a valid model ID" in rows[0][0]
    assert _FAKE_USER not in rows[0][0]
    assert _FAKE_USER not in repr(logged)


def test_the_stream_error_text_drops_the_account_id(cfg: Path, notify_db: Path) -> None:
    def _boom(req, timeout=None):
        raise _http_error(400, _REAL_400_WITH_ACCOUNT)

    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_boom):
        chunks = list(complete_stream(role="r", prompt="hi", roles_dir=cfg / "roles"))
    assert chunks[-1]["type"] == "error"
    assert _FAKE_USER not in chunks[-1]["message"]
    assert "is not a valid model ID" in chunks[-1]["message"]


@pytest.mark.parametrize(
    "body",
    [
        '{"error": "bad", "user_id": "user_2Zfake123"}',  # error is a string
        "<html>gateway said user_id=user_2Zfake123 and more</html>",  # not JSON
        'not json at all, "user_id": "user_2Zfake123", sk-or-v1-abcdef0123456789',  # key-shaped token too
        "x" * 190 + ' "user_id": "user_2Zfake123"',  # the cut would land inside the pair
        '{"error": {"message": "boom for user_id: user_2Zfake123", "code": 418}}',  # in the message itself
    ],
)
def test_error_excerpt_redacts_before_cutting(body: str) -> None:
    out = openrouter.error_excerpt(body)
    assert _FAKE_USER not in out
    assert "user_2Zfake" not in out
    assert "sk-or-" not in out
    assert "0123456789" not in out
    assert len(out) <= 200


_ODD_ACCOUNT_VALUE = "acct9fake77"


@pytest.mark.parametrize(
    "body",
    [
        '{"x": 1, "end_user_id": "acct9fake77"}',  # JSON without error.message, prefixed key
        '{"detail": "nope", "account": {"id": "acct9fake77"}}',  # JSON, nested account object
        '{"error": {"code": 500}, "x_account_id": "acct9fake77"}',  # error object without a message
        "gateway: end_user_id=acct9fake77; x_account_id: acct9fake77",  # not JSON, prefixed keys
    ],
)
def test_error_excerpt_drops_account_values_the_user_pattern_misses(body: str) -> None:
    """A JSON body never falls back to its whole text, and a prefixed key still matches."""
    out = openrouter.error_excerpt(body)
    assert _ODD_ACCOUNT_VALUE not in out
    assert len(out) <= 200


def test_error_excerpt_keeps_the_message_and_code_of_a_json_error() -> None:
    assert openrouter.error_excerpt(_REAL_400_WITH_ACCOUNT) == (
        "findajob-probe/no-such-model-1169 is not a valid model ID (code 400)"
    )


def _raise(code: int, body: str):
    raise _http_error(code, body)


@pytest.mark.parametrize(
    "code,body",
    [(404, '{"error":{"message":"Not found"}}'), (400, '{"error":{"message":"bad json"}}')],
)
def test_other_http_errors_are_not_model_unavailable(cfg: Path, events, notify_db: Path, code: int, body: str) -> None:
    with patch(
        "findajob.llm.openrouter.urllib.request.urlopen", side_effect=lambda r, timeout=None: _raise(code, body)
    ):
        with pytest.raises(OpenRouterError):
            complete(role="r", prompt="hi", roles_dir=cfg / "roles")
    assert not [n for n, _ in events if n == "model_unavailable"]
    assert _notifications(notify_db) == []


def test_ntfy_once_per_role_per_day(cfg: Path, notify_db: Path) -> None:
    def _boom(req, timeout=None):
        raise _http_error(404, _NO_ENDPOINTS)

    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_boom):
        for _ in range(3):
            with pytest.raises(OpenRouterError):
                complete(role="r", prompt="hi", roles_dir=cfg / "roles")
        rows = _notifications(notify_db)
        assert len(rows) == 1
        assert rows[0]["kind"] == "model_unavailable"
        # Another role gets its own notification.
        with pytest.raises(OpenRouterError):
            complete(role="other", prompt="hi", roles_dir=cfg / "roles")
    assert len(_notifications(notify_db)) == 2


def test_ntfy_survives_a_new_process(cfg: Path, notify_db: Path) -> None:
    """The once-a-day memory is the notifications table, not only this process."""

    def _boom(req, timeout=None):
        raise _http_error(404, _NO_ENDPOINTS)

    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_boom):
        with pytest.raises(OpenRouterError):
            complete(role="r", prompt="hi", roles_dir=cfg / "roles")
        openrouter._reset_unavailable_memory()  # a fresh process
        with pytest.raises(OpenRouterError):
            complete(role="r", prompt="hi", roles_dir=cfg / "roles")
    assert len(_notifications(notify_db)) == 1


def test_ntfy_text_names_the_role_and_points_to_settings(cfg: Path, notify_db: Path) -> None:
    def _boom(req, timeout=None):
        raise _http_error(404, _NO_ENDPOINTS)

    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_boom):
        with pytest.raises(OpenRouterError):
            complete(role="resume_tailor", prompt="a job title and employer", roles_dir=cfg / "roles")
    row = _notifications(notify_db)[0]
    text = f"{row['title']} {row['body']}"
    assert "resume tailor" in row["title"]
    assert "unavailable" in text.lower()
    assert "Settings" in text and "Models" in text
    assert "a job title" not in text


_GENERIC_TEXT = "The model chosen for {name} can't be used right now. Pick another in Settings › Models."
_PRIVACY_TEXT = (
    "findajob can't use the model for {name} right now: none of its providers keeps what you send private. "
    "Pick another in Settings › Models."
)


@pytest.mark.parametrize(
    "code,body,template,data_policy",
    [
        (400, _REAL_INVALID_ID_400, _GENERIC_TEXT, False),
        (404, _REAL_DATA_POLICY_404, _PRIVACY_TEXT, True),
        # The message phrase alone also marks the data-policy case (no metadata in the body).
        (404, _NO_ENDPOINTS, _PRIVACY_TEXT, True),
        # A 404 about no endpoints for another reason is the generic case.
        (404, '{"error":{"message":"No endpoints found for vendor/model"}}', _GENERIC_TEXT, False),
    ],
    ids=["invalid_id", "data_policy_real", "data_policy_phrase", "no_endpoints_other"],
)
def test_ntfy_text_by_case_uses_the_label_and_never_the_model_id(
    cfg: Path, events, notify_db: Path, code: int, body: str, template: str, data_policy: bool
) -> None:
    (cfg / "roles" / "r.md").write_text(
        "---\nmodel: openrouter:anthropic/claude-test-one\nlabel: Résumé helper\n---\nSYS\n"
    )
    err = _failure(cfg, code, body)
    assert err.data_policy is data_policy
    row = _notifications(notify_db)[0]
    assert row["title"] == "Model unavailable: Résumé helper"
    assert row["body"] == template.format(name="Résumé helper")
    for text in (row["title"], row["body"]):
        assert "claude-test-one" not in text
        assert "anthropic" not in text
    # The event keeps the model.
    assert [kw for n, kw in events if n == "model_unavailable"] == [
        {"role": "r", "model": "openrouter:anthropic/claude-test-one"}
    ]


def test_ntfy_text_falls_back_to_the_role_name_without_a_label(cfg: Path, notify_db: Path) -> None:
    with patch(
        "findajob.llm.openrouter.urllib.request.urlopen",
        side_effect=lambda r, timeout=None: _raise(404, _REAL_DATA_POLICY_404),
    ):
        with pytest.raises(OpenRouterError):
            complete(role="resume_tailor", prompt="hi", roles_dir=cfg / "roles")
    row = _notifications(notify_db)[0]
    assert row["title"] == "Model unavailable: resume tailor"
    assert row["body"] == _PRIVACY_TEXT.format(name="resume tailor")


def test_ntfy_dedupe_is_per_role_per_day_when_the_title_is_the_label(cfg: Path, notify_db: Path) -> None:
    (cfg / "roles" / "r.md").write_text(
        "---\nmodel: openrouter:anthropic/claude-test-one\nlabel: Helper one\n---\nSYS\n"
    )
    (cfg / "roles" / "other.md").write_text("---\nmodel: openrouter:vendor-b/model-two\nlabel: Helper two\n---\nSYS\n")
    with patch(
        "findajob.llm.openrouter.urllib.request.urlopen",
        side_effect=lambda r, timeout=None: _raise(404, _REAL_DATA_POLICY_404),
    ):
        for role in ("r", "r", "other"):
            with pytest.raises(OpenRouterError):
                complete(role=role, prompt="hi", roles_dir=cfg / "roles")
        openrouter._reset_unavailable_memory()  # a new process: the table is the memory
        with pytest.raises(OpenRouterError):
            complete(role="r", prompt="hi", roles_dir=cfg / "roles")
    assert [r["title"] for r in _notifications(notify_db)] == [
        "Model unavailable: Helper one",
        "Model unavailable: Helper two",
    ]


def test_a_notification_failure_never_masks_the_api_error(cfg: Path, events, monkeypatch) -> None:
    monkeypatch.setattr("findajob.notifications.ntfy.DB_PATH", "/nonexistent-dir/x.db")
    openrouter._reset_unavailable_memory()

    def _boom(req, timeout=None):
        raise _http_error(404, _NO_ENDPOINTS)

    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_boom):
        with pytest.raises(OpenRouterError) as ei:
            complete(role="r", prompt="hi", roles_dir=cfg / "roles")
    assert ei.value.status_code == 404


def test_stream_emits_model_unavailable_after_the_last_attempt(cfg: Path, events, notify_db: Path) -> None:
    attempts = []

    def _boom(req, timeout=None):
        attempts.append(1)
        raise _http_error(404, _NO_ENDPOINTS)

    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_boom):
        chunks = list(complete_stream(role="r", prompt="hi", roles_dir=cfg / "roles"))
    assert len(attempts) == openrouter.DEFAULT_MAX_ATTEMPTS
    assert chunks[-1]["type"] == "error"
    assert [n for n, _ in events].count("model_unavailable") == 1
    assert len(_notifications(notify_db)) == 1


def test_a_failed_first_notification_does_not_mute_the_day(cfg: Path, notify_db: Path, monkeypatch) -> None:
    """The once-a-day key is remembered only after ``send`` returns."""
    import findajob.notifications.ntfy as ntfy

    real_send = ntfy.send
    calls: list[int] = []

    def _flaky(**kw):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("db locked")
        return real_send(**kw)

    monkeypatch.setattr(ntfy, "send", _flaky)

    def _boom(req, timeout=None):
        raise _http_error(404, _NO_ENDPOINTS)

    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_boom):
        for _ in range(2):
            with pytest.raises(OpenRouterError):
                complete(role="r", prompt="hi", roles_dir=cfg / "roles")
    assert len(calls) == 2
    assert len(_notifications(notify_db)) == 1
