"""A secret that cannot go in an HTTP header is refused before any request, and
transport-error text never reaches a message, log line, response or traceback.

Every value here is synthetic. The marker strings stand in for a pasted key; each
test asserts the marker never comes back out.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import sqlite3
import traceback
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

OR_MARK = "sk-or-v1-TEST"
RAPID_MARK = "SYNTHRAPIDKEY"
GEMINI_MARK = "SYNTHGEMINIKEY"
WT_MARK = "SYNTHWTTOKEN"

_BAD_SUFFIXES = ["\nX", "\rX", "“", " X"]


def _bad(mark: str) -> list[str]:
    return [mark + s for s in _BAD_SUFFIXES]


def _header_errors(mark: str) -> list[Exception]:
    """What urllib/http.client raise when a header value is unusable: the text can hold the secret."""
    return [
        ValueError(f"Invalid header value b'Bearer {mark}\\nX'"),
        UnicodeEncodeError("latin-1", f"Bearer {mark}“", 0, 1, "ordinal not in range"),
        http.client.HTTPException(f"Bearer {mark}"),
    ]


def _chain_text(err: BaseException) -> str:
    return "".join(traceback.format_exception(err))


# Modules whose pipeline log lines (log_event, not `logging`) a test here can reach.
_LOG_EVENT_MODULES = [
    "findajob.llm.openrouter",
    "findajob.llm.tts",
    "findajob.onboarding.openrouter_smoke",
    "findajob.onboarding.rapidapi_smoke",
    "findajob.fetchers",
    "findajob.fetchers.adapters._keys",
]


@pytest.fixture(autouse=True)
def _no_marker_in_pipeline_log(monkeypatch):
    """Capture every log_event a test causes in the modules above; fail if a marker is in one."""
    events: list[tuple[str, dict]] = []
    for mod in _LOG_EVENT_MODULES:
        monkeypatch.setattr(f"{mod}.log_event", lambda e, **f: events.append((e, f)))
    yield events
    logged = repr(events)
    for mark in (OR_MARK, RAPID_MARK, GEMINI_MARK, WT_MARK):
        assert mark not in logged


def test_tree_under_test_is_this_worktree() -> None:
    import findajob

    assert Path(findajob.__file__).resolve().is_relative_to(Path(__file__).resolve().parents[1])


# ── the shared check ────────────────────────────────────────────────────


@pytest.mark.parametrize("value", ["sk-or-v1-abc123", "a", "!~", "tok_ABC-123.xyz"])
def test_printable_ascii_secret_is_sendable(value: str) -> None:
    from findajob.secret_header import is_sendable_secret

    assert is_sendable_secret(value) is True


@pytest.mark.parametrize("value", ["", "a b", "a\nb", "a\rb", "a\tb", "a“b", "aéb", "a\x00b", "a\x7fb"])
def test_unsendable_secret_is_refused(value: str) -> None:
    from findajob.secret_header import is_sendable_secret

    assert is_sendable_secret(value) is False


# ── OpenRouter: complete() and complete_stream() ────────────────────────


def _roles(tmp_path: Path) -> Path:
    roles = tmp_path / "roles"
    roles.mkdir()
    (roles / "r.md").write_text("---\nmodel: openrouter:foo/bar\n---\n")
    return roles


def _or_ok_body() -> bytes:
    return json.dumps(
        {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "cost": 0.0},
            "model": "foo/bar",
        }
    ).encode()


class _Resp:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self) -> bytes:
        return self._body


@pytest.mark.parametrize("key", _bad(OR_MARK))
def test_complete_refuses_unsendable_key_without_a_call(monkeypatch, tmp_path, caplog, key) -> None:
    from findajob.llm.openrouter import OpenRouterError, complete

    monkeypatch.setenv("OPENROUTER_API_KEY", key)
    with caplog.at_level(logging.DEBUG), patch("findajob.llm.openrouter.urllib.request.urlopen") as urlopen:
        with pytest.raises(OpenRouterError) as exc:
            complete(role="r", prompt="hi", roles_dir=_roles(tmp_path))
    urlopen.assert_not_called()
    assert exc.value.kind == "config"
    assert "Paste it again" in str(exc.value)
    assert OR_MARK not in _chain_text(exc.value)
    assert OR_MARK not in caplog.text


def test_complete_sends_a_clean_key(monkeypatch, tmp_path) -> None:
    from findajob.llm.openrouter import complete

    monkeypatch.setenv("OPENROUTER_API_KEY", OR_MARK + "abc")
    with patch("findajob.llm.openrouter.urllib.request.urlopen", return_value=_Resp(_or_ok_body())) as urlopen:
        assert complete(role="r", prompt="hi", roles_dir=_roles(tmp_path)).text == "ok"
    urlopen.assert_called_once()


@pytest.mark.parametrize("error", _header_errors(OR_MARK))
def test_complete_transport_error_text_never_surfaces(monkeypatch, tmp_path, caplog, error) -> None:
    from findajob.llm.openrouter import OpenRouterError, complete

    monkeypatch.setenv("OPENROUTER_API_KEY", OR_MARK + "abc")
    with caplog.at_level(logging.DEBUG), patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=error):
        with pytest.raises(OpenRouterError) as exc:
            complete(role="r", prompt="hi", roles_dir=_roles(tmp_path))
    assert exc.value.kind == "unknown"
    assert OR_MARK not in _chain_text(exc.value)
    assert OR_MARK not in caplog.text


@pytest.mark.parametrize("key", _bad(OR_MARK))
def test_stream_refuses_unsendable_key_without_a_call(monkeypatch, tmp_path, caplog, key) -> None:
    from findajob.llm.openrouter import OpenRouterError, complete_stream

    monkeypatch.setenv("OPENROUTER_API_KEY", key)
    with caplog.at_level(logging.DEBUG), patch("findajob.llm.openrouter.urllib.request.urlopen") as urlopen:
        with pytest.raises(OpenRouterError) as exc:
            list(complete_stream(role="r", prompt="hi", roles_dir=_roles(tmp_path)))
    urlopen.assert_not_called()
    assert exc.value.kind == "config"
    assert OR_MARK not in _chain_text(exc.value)
    assert OR_MARK not in caplog.text


@pytest.mark.parametrize("error", _header_errors(OR_MARK))
def test_stream_open_error_text_never_surfaces(monkeypatch, tmp_path, caplog, error) -> None:
    from findajob.llm.openrouter import complete_stream

    monkeypatch.setenv("OPENROUTER_API_KEY", OR_MARK + "abc")
    with caplog.at_level(logging.DEBUG), patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=error):
        chunks = list(complete_stream(role="r", prompt="hi", roles_dir=_roles(tmp_path)))
    errors = [c for c in chunks if c.get("type") == "error"]
    assert errors
    assert all(OR_MARK not in str(c) for c in chunks)
    assert OR_MARK not in caplog.text


# ── onboarding key checks ───────────────────────────────────────────────


@pytest.mark.parametrize("key", _bad(OR_MARK))
def test_openrouter_smoke_refuses_unsendable_key(caplog, key) -> None:
    from findajob.onboarding.openrouter_smoke import verify_openrouter_key

    with (
        caplog.at_level(logging.DEBUG),
        patch("findajob.onboarding.openrouter_smoke.urllib.request.urlopen") as urlopen,
    ):
        ok, msg = verify_openrouter_key(key)
    urlopen.assert_not_called()
    assert ok is False
    assert msg is not None
    assert msg.startswith("This key has a space, a line break or a curly quote in it, so findajob can't use it.")
    assert "openrouter.ai/settings/keys" in msg
    assert OR_MARK not in msg
    assert OR_MARK not in caplog.text


@pytest.mark.parametrize("error", _header_errors(OR_MARK))
def test_openrouter_smoke_transport_error_is_plain(caplog, error) -> None:
    from findajob.onboarding.openrouter_smoke import verify_openrouter_key

    with (
        caplog.at_level(logging.DEBUG),
        patch("findajob.onboarding.openrouter_smoke.urllib.request.urlopen", side_effect=error),
    ):
        ok, msg = verify_openrouter_key(OR_MARK + "abc")
    assert ok is False
    assert msg is not None
    assert msg.startswith("Couldn't check the key right now.")
    assert type(error).__name__ not in msg
    assert OR_MARK not in msg
    assert OR_MARK not in caplog.text


@pytest.mark.parametrize("key", _bad(RAPID_MARK))
def test_rapidapi_smoke_refuses_unsendable_key(caplog, key) -> None:
    from findajob.onboarding.rapidapi_smoke import verify_rapidapi_key

    with caplog.at_level(logging.DEBUG), patch("findajob.onboarding.rapidapi_smoke.urllib.request.urlopen") as urlopen:
        ok, msg = verify_rapidapi_key(key)
    urlopen.assert_not_called()
    assert ok is False
    assert msg is not None
    assert msg.startswith("This key has a space, a line break or a curly quote in it, so findajob can't use it.")
    assert "rapidapi.com/developer/security" in msg
    assert RAPID_MARK not in msg
    assert RAPID_MARK not in caplog.text


@pytest.mark.parametrize("error", _header_errors(RAPID_MARK))
def test_rapidapi_smoke_transport_error_is_plain(caplog, error) -> None:
    from findajob.onboarding.rapidapi_smoke import verify_rapidapi_key

    with (
        caplog.at_level(logging.DEBUG),
        patch("findajob.onboarding.rapidapi_smoke.urllib.request.urlopen", side_effect=error),
    ):
        ok, msg = verify_rapidapi_key(RAPID_MARK + "abc")
    assert ok is False
    assert msg is not None
    assert msg.startswith("Couldn't check the key right now.")
    assert type(error).__name__ not in msg
    assert RAPID_MARK not in msg
    assert RAPID_MARK not in caplog.text


@pytest.fixture
def onboarding_client(tmp_path: Path) -> TestClient:
    from findajob.db.migrate import apply_pending
    from findajob.web.app import create_app

    for d in ("data", "companies", "candidate_context", "config"):
        (tmp_path / d).mkdir()
    conn = sqlite3.connect(tmp_path / "data" / "pipeline.db")
    try:
        apply_pending(conn)
    finally:
        conn.close()
    app = create_app(
        companies_root=tmp_path / "companies",
        db_path=tmp_path / "data" / "pipeline.db",
        base_root=tmp_path,
    )
    return TestClient(app, follow_redirects=False)


@pytest.mark.parametrize("key", _bad(OR_MARK)[:3])
def test_onboarding_page_shows_plain_refusal_and_never_the_key(onboarding_client, key) -> None:
    with patch("findajob.onboarding.openrouter_smoke.urllib.request.urlopen") as urlopen:
        r = onboarding_client.post("/onboarding/keys", data={"openrouter_api_key": key})
    urlopen.assert_not_called()
    assert r.status_code == 400
    assert "so findajob can&#39;t use it" in r.text or "so findajob can't use it" in r.text
    assert OR_MARK not in r.text


# ── RapidAPI fetchers ───────────────────────────────────────────────────


@pytest.mark.parametrize("key", _bad(RAPID_MARK))
def test_rapidapi_key_resolver_refuses_unsendable_key(monkeypatch, caplog, key) -> None:
    from findajob.fetchers.adapters._keys import resolve_rapidapi_key

    events: list[tuple[str, dict]] = []
    monkeypatch.setattr("findajob.fetchers.adapters._keys.log_event", lambda e, **f: events.append((e, f)))
    monkeypatch.setenv("RAPIDAPI_KEY", key)
    monkeypatch.setenv("JOBS_API14_KEY", RAPID_MARK + "fallback")
    with caplog.at_level(logging.DEBUG):
        assert resolve_rapidapi_key("RAPIDAPI_KEY", "JOBS_API14_KEY") == ""
    assert [e for e, _ in events] == ["rapidapi_key_unusable"]
    assert events[0][1] == {"env_var": "RAPIDAPI_KEY"}
    assert RAPID_MARK not in caplog.text


def test_rapidapi_key_resolver_returns_a_clean_key(monkeypatch) -> None:
    from findajob.fetchers.adapters._keys import resolve_rapidapi_key

    monkeypatch.setenv("RAPIDAPI_KEY", f"  {RAPID_MARK}abc  ")
    assert resolve_rapidapi_key("RAPIDAPI_KEY", "JOBS_API14_KEY") == RAPID_MARK + "abc"


def test_linkedin_get_makes_no_call_with_unsendable_key(monkeypatch) -> None:
    import requests

    from findajob import fetchers

    monkeypatch.setenv("RAPIDAPI_KEY", RAPID_MARK + "\nX")
    monkeypatch.setattr(fetchers.time, "sleep", lambda _s: None)
    with patch.object(requests, "get") as get:
        assert fetchers.fetch_linkedin_job_data("123") == {"description": None, "company": None, "title": None}
    get.assert_not_called()


_ADAPTERS = [
    "findajob.fetchers.adapters.jobs_api14.JobsApi14Adapter",
    "findajob.fetchers.adapters.jobs_api14_bing.JobsApi14BingAdapter",
    "findajob.fetchers.adapters.jobs_api14_indeed.JobsApi14IndeedAdapter",
    "findajob.fetchers.adapters.jsearch.JSearchAdapter",
]


def _adapter(path: str):
    import importlib

    mod, _, cls = path.rpartition(".")
    return getattr(importlib.import_module(mod), cls)()


@pytest.mark.parametrize("path", _ADAPTERS)
def test_adapter_live_test_error_text_never_surfaces(monkeypatch, path) -> None:
    import requests

    adapter = _adapter(path)
    monkeypatch.setenv("RAPIDAPI_KEY", RAPID_MARK + "abc")
    monkeypatch.setenv("JSEARCH_API_KEY", RAPID_MARK + "abc")
    err = requests.exceptions.InvalidHeader(f"Invalid header value {RAPID_MARK}")
    events: list[dict] = []
    monkeypatch.setattr(f"{type(adapter).__module__}.log_event", lambda e, **f: events.append(f), raising=False)
    with patch.object(requests, "get", side_effect=err), patch.object(requests.Session, "get", side_effect=err):
        result = adapter.live_test(["q"])
    assert result.ok is False
    assert RAPID_MARK not in str(result)
    assert RAPID_MARK not in str(events)


@pytest.mark.parametrize("path", _ADAPTERS)
def test_adapter_fetch_makes_no_call_with_unsendable_key(monkeypatch, path) -> None:
    import requests

    adapter = _adapter(path)
    monkeypatch.setenv("RAPIDAPI_KEY", RAPID_MARK + "\nX")
    monkeypatch.delenv("JOBS_API14_KEY", raising=False)
    monkeypatch.delenv("JSEARCH_API_KEY", raising=False)
    with patch.object(requests, "get") as get:
        assert adapter.fetch(["q"]) == []
    get.assert_not_called()


@pytest.mark.parametrize("path", _ADAPTERS)
def test_adapter_fetch_error_text_never_surfaces(monkeypatch, path) -> None:
    import requests

    adapter = _adapter(path)
    mod = type(adapter).__module__
    monkeypatch.setenv("RAPIDAPI_KEY", RAPID_MARK + "abc")
    events: list[dict] = []
    monkeypatch.setattr(f"{mod}.log_event", lambda e, **f: events.append(f))
    monkeypatch.setattr(f"{mod}.time.sleep", lambda _s: None, raising=False)
    err = requests.exceptions.InvalidHeader(f"Invalid header value {RAPID_MARK}")
    with patch.object(requests, "get", side_effect=err):
        adapter.fetch(["q"])
    assert events
    assert RAPID_MARK not in str(events)


# ── Watchtower ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("token", _bad(WT_MARK))
def test_watchtower_refuses_unsendable_token_without_a_call(monkeypatch, token) -> None:
    from findajob.web import watchtower

    monkeypatch.setenv("FINDAJOB_WATCHTOWER_HTTP_URL", "http://watchtower:8080")
    monkeypatch.setenv("FINDAJOB_WATCHTOWER_HTTP_TOKEN", token)
    assert watchtower.watchtower_token_usable() is False
    with patch("findajob.web.watchtower.urllib.request.urlopen") as urlopen:
        assert watchtower.trigger_watchtower_update() is False
    urlopen.assert_not_called()


def test_watchtower_clean_token_is_usable(monkeypatch) -> None:
    from findajob.web import watchtower

    monkeypatch.setenv("FINDAJOB_WATCHTOWER_HTTP_URL", "http://watchtower:8080")
    monkeypatch.setenv("FINDAJOB_WATCHTOWER_HTTP_TOKEN", WT_MARK)
    assert watchtower.watchtower_token_usable() is True


@pytest.mark.parametrize("error", [*_header_errors(WT_MARK), http.client.RemoteDisconnected("closed")])
def test_watchtower_trigger_never_raises(monkeypatch, error) -> None:
    from findajob.web import watchtower

    monkeypatch.setenv("FINDAJOB_WATCHTOWER_HTTP_URL", "http://watchtower:8080")
    monkeypatch.setenv("FINDAJOB_WATCHTOWER_HTTP_TOKEN", WT_MARK)
    with patch("findajob.web.watchtower.urllib.request.urlopen", side_effect=error):
        assert watchtower.trigger_watchtower_update() is False


@pytest.fixture
def board_client(tmp_path: Path) -> TestClient:
    from findajob.onboarding import mark_complete
    from findajob.web.app import create_app
    from tests.conftest import init_test_db

    db = tmp_path / "pipeline.db"
    init_test_db(db)
    (tmp_path / "companies").mkdir()
    mark_complete(tmp_path)
    return TestClient(create_app(companies_root=tmp_path / "companies", db_path=db, base_root=tmp_path))


def test_update_now_with_unsendable_token_says_why(monkeypatch, board_client) -> None:
    monkeypatch.setenv("FINDAJOB_WATCHTOWER_HTTP_URL", "http://watchtower:8080")
    monkeypatch.setenv("FINDAJOB_WATCHTOWER_HTTP_TOKEN", WT_MARK + " X")
    from findajob.web import update_check

    # The result flash renders inside the update banner, which shows only when a newer release is known.
    banner = update_check.UpdateBanner(
        current="0.1.0", latest="0.2.0", substrate="docker", changelog_url="https://example.invalid/c"
    )
    monkeypatch.setattr(update_check, "update_banner_state", lambda *_a: banner)
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr("findajob.web.routes.update.log_event", lambda e, **f: events.append((e, f)))
    with patch("findajob.web.watchtower.urllib.request.urlopen") as urlopen:
        r = board_client.post("/update/now", follow_redirects=False)
        assert r.status_code == 303
        assert "update_bad_token=1" in r.headers["location"]
        page = board_client.get(r.headers["location"])
    urlopen.assert_not_called()
    text = _visible(page.text)
    # Whoever opens the dashboard may not run the server: plain words, no setting name, no command.
    assert (
        "Update not requested. This server's update token has a space, a line break or a curly quote in it, "
        "so findajob can't use it. Whoever runs findajob for you needs to set it again, or update by hand "
        "(see Updating)."
    ) in text
    assert 'href="/docs/operations/install-docker#updating"' in page.text
    assert "FINDAJOB_WATCHTOWER_HTTP_TOKEN" not in page.text
    assert WT_MARK not in page.text
    # The setting's name goes to the log for the operator.
    assert events == [("watchtower_token_unusable", {"env_var": "FINDAJOB_WATCHTOWER_HTTP_TOKEN"})]


# ── Gemini text-to-speech ───────────────────────────────────────────────


def _render(api_key: str):
    from findajob.llm.tts import _render_segment

    return _render_segment(
        "A: hi",
        speaker_a="A",
        speaker_b="B",
        voice_a="v1",
        voice_b="v2",
        model="m",
        api_key=api_key,
        timeout_s=5,
    )


@pytest.mark.parametrize("key", _bad(GEMINI_MARK))
def test_tts_refuses_unsendable_key_without_a_call(caplog, key) -> None:
    from findajob.llm.tts import GeminiTTSError

    with caplog.at_level(logging.DEBUG), patch("findajob.llm.tts.urllib.request.urlopen") as urlopen:
        with pytest.raises(GeminiTTSError) as exc:
            _render(key)
    urlopen.assert_not_called()
    assert "Paste it again" in str(exc.value)
    assert GEMINI_MARK not in _chain_text(exc.value)
    assert GEMINI_MARK not in caplog.text


@pytest.mark.parametrize("key", _bad(GEMINI_MARK))
def test_tts_env_key_refused(monkeypatch, key) -> None:
    from findajob.llm.tts import GeminiTTSError, _get_api_key

    monkeypatch.setenv("GEMINI_API_KEY", key)
    with pytest.raises(GeminiTTSError) as exc:
        _get_api_key()
    assert GEMINI_MARK not in _chain_text(exc.value)


@pytest.mark.parametrize("error", _header_errors(GEMINI_MARK))
def test_tts_transport_error_text_never_surfaces(error) -> None:
    from findajob.llm.tts import GeminiTTSError

    with patch("findajob.llm.tts.urllib.request.urlopen", side_effect=error):
        with pytest.raises(GeminiTTSError) as exc:
            _render(GEMINI_MARK + "abc")
    assert GEMINI_MARK not in _chain_text(exc.value)


def test_tts_unreadable_response_is_a_tts_error() -> None:
    from findajob.llm.tts import GeminiTTSError

    with patch("findajob.llm.tts.urllib.request.urlopen", return_value=_Resp(b"not json")):
        with pytest.raises(GeminiTTSError):
            _render(GEMINI_MARK + "abc")


# ── OpenRouter credit balance ───────────────────────────────────────────


@pytest.mark.parametrize("key", _bad(OR_MARK))
def test_credit_fetch_refuses_unsendable_key_without_a_call(monkeypatch, key) -> None:
    from findajob import openrouter_credits

    monkeypatch.setenv("OPENROUTER_API_KEY", key)
    openrouter_credits.reset_cache_for_tests()
    with patch("findajob.openrouter_credits.urllib.request.urlopen") as urlopen:
        assert openrouter_credits._fetch() == openrouter_credits.CreditLookup(status="unknown", info=None)
        openrouter_credits.reset_cache_for_tests()
        assert openrouter_credits.credit_remaining() is None
    urlopen.assert_not_called()
    openrouter_credits.reset_cache_for_tests()


@pytest.mark.parametrize("error", _header_errors(OR_MARK))
def test_credit_fetch_transport_error_is_none(monkeypatch, error) -> None:
    from findajob import openrouter_credits

    monkeypatch.setenv("OPENROUTER_API_KEY", OR_MARK + "abc")
    openrouter_credits.reset_cache_for_tests()
    with patch("findajob.openrouter_credits.urllib.request.urlopen", side_effect=error):
        assert openrouter_credits._fetch() == openrouter_credits.CreditLookup(status="unknown", info=None)
        openrouter_credits.reset_cache_for_tests()
        assert openrouter_credits.credit_remaining() is None
    openrouter_credits.reset_cache_for_tests()


# ── follow-ups: URL errors, LinkedIn get errors ─────────────────────────


@pytest.mark.parametrize("url", ["watchtower", "watchtower/api", "//watchtower:8080", "http://[bad"])
def test_watchtower_trigger_never_raises_on_a_bad_url(monkeypatch, url) -> None:
    from findajob.web import watchtower

    monkeypatch.setenv("FINDAJOB_WATCHTOWER_HTTP_URL", url)
    monkeypatch.setenv("FINDAJOB_WATCHTOWER_HTTP_TOKEN", WT_MARK)
    with patch("findajob.web.watchtower.urllib.request.urlopen") as urlopen:
        assert watchtower.trigger_watchtower_update() is False
    urlopen.assert_not_called()


def test_linkedin_get_error_text_never_surfaces(monkeypatch, _no_marker_in_pipeline_log) -> None:
    import requests

    from findajob import fetchers

    monkeypatch.setenv("RAPIDAPI_KEY", RAPID_MARK + "abc")
    monkeypatch.setattr(fetchers.time, "sleep", lambda _s: None)
    err = requests.exceptions.InvalidHeader(f"Invalid header value {RAPID_MARK}")
    with patch.object(requests, "get", side_effect=err):
        assert fetchers.fetch_linkedin_job_data("123") == {"description": None, "company": None, "title": None}
    assert [e for e, _ in _no_marker_in_pipeline_log] == ["linkedin_get_error"]


# ── Gemini: "configured" means a key that can be sent ───────────────────


def _visible(html: str) -> str:
    """Page text with tags removed, entities for quotes undone and whitespace collapsed."""
    import re

    return " ".join(re.sub(r"<[^>]+>", "", html).replace("&#39;", "'").split())


@pytest.fixture
def settings_client(onboarding_client, tmp_path: Path) -> TestClient:
    from findajob.onboarding import mark_complete

    mark_complete(tmp_path)
    return onboarding_client


_GEMINI_REFUSAL = (
    "This key has a space, a line break or a curly quote in it, so findajob can't use it. "
    "Copy it again from aistudio.google.com/apikey and paste it."
)


@pytest.mark.parametrize(("value", "usable"), [("k", True), (GEMINI_MARK, True), ("", False), ("k k", False)])
def test_gemini_key_usable(monkeypatch, value, usable) -> None:
    from findajob.llm.tts import gemini_key_usable

    monkeypatch.setenv("GEMINI_API_KEY", value)
    assert gemini_key_usable() is usable


@pytest.mark.parametrize("key", _bad(GEMINI_MARK))
def test_auto_podcast_skips_an_unusable_key(monkeypatch, key) -> None:
    from findajob.interview import orchestrator

    monkeypatch.setenv("GEMINI_API_KEY", key)
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(orchestrator, "log_event", lambda e, **f: events.append((e, f)))
    with patch.object(orchestrator, "generate_podcast_for_job") as gen:
        orchestrator._generate_podcast_if_configured(
            prep_folder="/x",
            company="Acme",
            title="Sr Ops",
            job_id="jid",
            jd_text="",
            briefing="",
            resume="",
            cover="",
            critique="",
            interview_prep="",
            cached_prefix="",
            conn=None,
        )
    gen.assert_not_called()
    assert events == [("podcast_skipped", {"job_id": "jid", "reason": "gemini_api_key_unusable"})]


@pytest.mark.parametrize("key", _bad(GEMINI_MARK))
def test_an_unusable_key_stops_before_the_scriptwriter_runs(monkeypatch, tmp_path, key) -> None:
    from findajob.interview import orchestrator
    from findajob.llm import model_resolver
    from findajob.llm.tts import GeminiTTSError

    monkeypatch.setenv("GEMINI_API_KEY", key)
    monkeypatch.setattr(model_resolver, "direct_model", lambda *_a, **_k: None)
    with patch.object(orchestrator, "run_role") as run_role:
        with pytest.raises(GeminiTTSError) as exc:
            orchestrator.generate_podcast_for_job(
                prep_folder=str(tmp_path),
                company="Acme",
                title="Sr Ops",
                job_id="jid",
                jd_text="JD",
                briefing="B",
                resume="R",
                cover="",
                critique="",
                interview_prep="P",
                cached_prefix="",
                podcast_format="brief",
            )
    run_role.assert_not_called()
    assert GEMINI_MARK not in _chain_text(exc.value)


@pytest.mark.parametrize("key", _bad(GEMINI_MARK))
def test_gemini_settings_refuses_an_unusable_key(settings_client, tmp_path, monkeypatch, key) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    r = settings_client.post("/settings/gemini/", data={"gemini_api_key": key})
    assert r.status_code == 303
    assert r.headers["location"] == "/settings/gemini/?unusable=1"
    env = tmp_path / "data" / ".env"
    assert not env.exists() or GEMINI_MARK not in env.read_text()
    assert "GEMINI_API_KEY" not in os.environ
    page = settings_client.get(r.headers["location"])
    assert _GEMINI_REFUSAL in _visible(page.text)
    assert "Podcast generation is now active" not in page.text
    assert GEMINI_MARK not in page.text


def test_gemini_settings_saves_a_clean_key(settings_client, tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    r = settings_client.post("/settings/gemini/", data={"gemini_api_key": GEMINI_MARK})
    assert r.headers["location"] == "/settings/gemini/?saved=1"
    assert f"GEMINI_API_KEY={GEMINI_MARK}" in (tmp_path / "data" / ".env").read_text()


@pytest.mark.parametrize("key", _bad(GEMINI_MARK))
def test_onboarding_refuses_an_unusable_gemini_key_before_any_check(onboarding_client, tmp_path, key) -> None:
    with patch("findajob.onboarding.openrouter_smoke.urllib.request.urlopen") as urlopen:
        r = onboarding_client.post(
            "/onboarding/keys", data={"openrouter_api_key": OR_MARK + "abc", "gemini_api_key": key}
        )
    urlopen.assert_not_called()
    assert r.status_code == 400
    assert _GEMINI_REFUSAL in _visible(r.text)
    assert GEMINI_MARK not in r.text
    env = tmp_path / "data" / ".env"
    assert not env.exists() or OR_MARK not in env.read_text()


def test_validate_gemini_format() -> None:
    from findajob.onboarding.key_validation import validate_gemini_format

    assert validate_gemini_format("") == (True, "")
    assert validate_gemini_format(f"  {GEMINI_MARK}  ") == (True, "")
    assert validate_gemini_format(GEMINI_MARK + " X") == (False, _GEMINI_REFUSAL)


def test_watchtower_trigger_never_raises_on_a_response_with_no_status(monkeypatch) -> None:
    from findajob.web import watchtower

    # urllib answers a data: URL locally (no network) with a response whose status is None.
    monkeypatch.setenv("FINDAJOB_WATCHTOWER_HTTP_URL", "data:,x")
    monkeypatch.setenv("FINDAJOB_WATCHTOWER_HTTP_TOKEN", WT_MARK)
    assert watchtower.trigger_watchtower_update() is False


def test_gemini_settings_warns_about_an_unusable_saved_key(settings_client, monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", GEMINI_MARK + " X")
    page = settings_client.get("/settings/gemini/")
    text = _visible(page.text)
    assert _GEMINI_REFUSAL in text
    # Not shown as active: no podcasts can be made with this key.
    assert "Active" not in text
    assert "Can't be used" in text
    assert "Podcast generation will run automatically" not in text
    assert GEMINI_MARK not in page.text


def test_gemini_settings_shows_no_warning_for_a_usable_key(settings_client, monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", GEMINI_MARK)
    text = _visible(settings_client.get("/settings/gemini/").text)
    assert "curly quote" not in text
    assert "Active" in text
    assert "Can't be used" not in text
