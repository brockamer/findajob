"""Tests for findajob.onboarding.openrouter_smoke (#328).

Verify_openrouter_key returns user-friendly error strings for every failure
mode and never raises. Tests stub urllib.request.urlopen at the module level
so no real network calls happen.
"""

from __future__ import annotations

import io
import json
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import pytest

from findajob.llm.openrouter import error_excerpt
from findajob.onboarding.openrouter_smoke import verify_openrouter_key


def _ok_response(body: dict) -> io.BytesIO:
    """Build a fake urlopen() context-manager-compatible response."""

    class _Resp:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            return self._payload

    return _Resp(json.dumps(body).encode("utf-8"))  # type: ignore[return-value]


def test_empty_key_returns_false_with_friendly_message() -> None:
    ok, err = verify_openrouter_key("")
    assert ok is False
    assert err is not None
    assert "empty" in err.lower()


def test_whitespace_only_key_returns_false() -> None:
    ok, err = verify_openrouter_key("   \t\n  ")
    assert ok is False
    assert err is not None


def test_successful_call_returns_true_none() -> None:
    fake_body = {"id": "abc", "choices": [{"message": {"content": "hi"}}]}
    with patch(
        "findajob.onboarding.openrouter_smoke.urllib.request.urlopen",
        return_value=_ok_response(fake_body),
    ):
        ok, err = verify_openrouter_key("sk-or-v1-good")
    assert ok is True
    assert err is None


def test_401_returns_user_friendly_unauthorized_message() -> None:
    err_resp = HTTPError("u", 401, "Unauthorized", {}, fp=io.BytesIO(b'{"error": "bad key"}'))  # type: ignore[arg-type]
    with patch(
        "findajob.onboarding.openrouter_smoke.urllib.request.urlopen",
        side_effect=err_resp,
    ):
        ok, err = verify_openrouter_key("sk-or-v1-bad")
    assert ok is False
    assert err is not None
    assert "401" in err
    assert "Unauthorized" in err or "rejected" in err.lower()


def test_402_returns_payment_required_message() -> None:
    err_resp = HTTPError("u", 402, "Payment Required", {}, fp=io.BytesIO(b'{"error": "no credit"}'))  # type: ignore[arg-type]
    with patch(
        "findajob.onboarding.openrouter_smoke.urllib.request.urlopen",
        side_effect=err_resp,
    ):
        ok, err = verify_openrouter_key("sk-or-v1-no-credit")
    assert ok is False
    assert err is not None
    assert "402" in err or "credit" in err.lower() or "Payment" in err


def test_429_returns_rate_limit_message() -> None:
    err_resp = HTTPError("u", 429, "Too Many Requests", {}, fp=io.BytesIO(b""))  # type: ignore[arg-type]
    with patch(
        "findajob.onboarding.openrouter_smoke.urllib.request.urlopen",
        side_effect=err_resp,
    ):
        ok, err = verify_openrouter_key("sk-or-v1-throttled")
    assert ok is False
    assert err is not None
    assert "rate" in err.lower() or "429" in err


def test_url_error_returns_network_message() -> None:
    with patch(
        "findajob.onboarding.openrouter_smoke.urllib.request.urlopen",
        side_effect=URLError("Name or service not known"),
    ):
        ok, err = verify_openrouter_key("sk-or-v1-good")
    assert ok is False
    assert err is not None
    assert "OpenRouter" in err  # message references the service


def test_unexpected_response_shape_returns_false() -> None:
    """OpenRouter returned 200 but body has no 'choices' field."""
    fake_body = {"some": "other-shape"}
    with patch(
        "findajob.onboarding.openrouter_smoke.urllib.request.urlopen",
        return_value=_ok_response(fake_body),
    ):
        ok, err = verify_openrouter_key("sk-or-v1-good")
    assert ok is False
    assert err is not None
    # #917: humanized — names the service, no raw body leaked to the user.
    assert "OpenRouter" in err
    assert "other-shape" not in err


def test_non_json_response_returns_false() -> None:
    """Server returned 200 but body is HTML or garbage."""

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            return b"<html>upstream proxy error</html>"

    with patch(
        "findajob.onboarding.openrouter_smoke.urllib.request.urlopen",
        return_value=_Resp(),
    ):
        ok, err = verify_openrouter_key("sk-or-v1-good")
    assert ok is False
    assert err is not None
    # #917: humanized — names the service + actionable status link, and no
    # longer leaks the raw upstream body to the user.
    assert "OpenRouter" in err
    assert "status.openrouter.ai" in err
    assert "<html>" not in err


def test_other_http_error_text_carries_no_account_id() -> None:
    body = '{"error": {"message": "key is not allowed here", "code": 403}, "user_id": "user_2Zfake123"}'
    err = HTTPError(
        url="https://openrouter.ai/api/v1/chat/completions",
        code=403,
        msg="x",
        hdrs=None,  # type: ignore[arg-type]
        fp=io.BytesIO(body.encode("utf-8")),
    )
    with patch("findajob.onboarding.openrouter_smoke.urllib.request.urlopen", side_effect=err):
        ok, text = verify_openrouter_key("sk-or-v1-key")
    assert ok is False
    assert text is not None
    assert "key is not allowed here" in text
    assert "user_2Zfake123" not in text


# ── the smoke check calls the scorer's shipped default (D8) (#1169) ─────────────────

# Real OpenRouter error bodies (captured 2026-11-29).
BODY_INVALID_ID = (
    '{"error": {"message": "findajob-probe/no-such-model-1169 is not a valid model ID", "code": 400}, '
    '"user_id": "<redacted>"}'
)
BODY_NO_ENDPOINTS = (
    '{"error": {"message": "No endpoints found matching your data policy (Free model training). '
    'Configure: https://openrouter.ai/settings/privacy", "code": 404, "metadata": {"routing_funnel": '
    '[{"step": "Initial Endpoints", "endpoint_count": 1}], "failed_routing_step": "Filter by Data Policy"}}}'
)
# Approved wording (foreman ruling Q-B5; privacy text revised for #1354, 2026-11-29).
PRIVACY_BLOCKED = (
    "Your OpenRouter key works, but the model findajob uses to score jobs can't be used privately right now. "
    "Check openrouter.ai/settings/privacy, then try again. If that doesn't help, the problem is on findajob's side."
)
MODEL_NOT_AVAILABLE = (
    "Your OpenRouter key works, but the model findajob uses to score jobs isn't available on OpenRouter "
    "right now. Try again later."
)


@pytest.fixture
def logged(monkeypatch):
    """The events the smoke check writes: ``[(name, fields)]``."""
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr("findajob.onboarding.openrouter_smoke.log_event", lambda name, **kw: events.append((name, kw)))
    return events


def _http_error(code: int, body: str) -> HTTPError:
    return HTTPError("u", code, "x", {}, fp=io.BytesIO(body.encode("utf-8")))  # type: ignore[arg-type]


def _sent_model(mock_urlopen) -> str:
    request = mock_urlopen.call_args.args[0]
    return str(json.loads(request.data.decode("utf-8"))["model"])


def _scorer_base(tmp_path, monkeypatch, *, role_text: str | None = None, overrides: str | None = None):
    """Point the resolver at a tmp BASE holding a job_scorer role (and optionally an override file)."""
    import findajob.paths

    roles = tmp_path / "config" / "roles"
    roles.mkdir(parents=True)
    if role_text is not None:
        (roles / "job_scorer.md").write_text(role_text, encoding="utf-8")
    if overrides is not None:
        (tmp_path / "config" / "model_overrides.yaml").write_text(overrides, encoding="utf-8")
    monkeypatch.setattr(findajob.paths, "BASE", str(tmp_path))


_SCORER_ROLE = "---\nmodel: openrouter:vendor-a/scorer-one\nlabel: Job scorer\n---\nBody.\n"


def test_the_payload_model_is_the_scorers_shipped_default() -> None:
    from findajob.llm.model_resolver import default_model

    with patch(
        "findajob.onboarding.openrouter_smoke.urllib.request.urlopen",
        return_value=_ok_response({"choices": [{"message": {"content": "hi"}}]}),
    ) as urlopen:
        ok, _ = verify_openrouter_key("sk-or-v1-good")
    assert ok is True
    sent = _sent_model(urlopen)
    assert sent == default_model("job_scorer")
    assert not sent.startswith("openrouter:")  # stripped to the bare id, as the transport does


def test_the_check_sends_the_data_collection_deny() -> None:
    """The check routes as real calls do (#1354), so a key that passes can run triage."""
    with patch(
        "findajob.onboarding.openrouter_smoke.urllib.request.urlopen",
        return_value=_ok_response({"choices": [{"message": {"content": "hi"}}]}),
    ) as urlopen:
        ok, _ = verify_openrouter_key("sk-or-v1-good")
    assert ok is True
    body = json.loads(urlopen.call_args.args[0].data.decode("utf-8"))
    assert body["provider"] == {"data_collection": "deny"}


def test_an_override_does_not_change_the_payload_model(tmp_path, monkeypatch, real_override_file) -> None:
    """D8: the check tests the key with the model findajob ships, whatever the operator chose."""
    _scorer_base(
        tmp_path,
        monkeypatch,
        role_text=_SCORER_ROLE,
        overrides="overrides:\n  job_scorer: vendor-b/chosen\n",
    )
    from findajob.llm.model_resolver import resolve

    assert resolve("job_scorer").api_id == "vendor-b/chosen"  # the override is live for real calls
    ok_body = _ok_response({"choices": [{"message": {"content": "hi"}}]})
    with patch("findajob.onboarding.openrouter_smoke.urllib.request.urlopen", return_value=ok_body) as urlopen:
        verify_openrouter_key("sk-or-v1-good")
    assert _sent_model(urlopen) == "vendor-a/scorer-one"


def test_the_check_never_calls_the_resolver(monkeypatch) -> None:
    import findajob.onboarding.openrouter_smoke as smoke

    assert not hasattr(smoke, "resolve")


def test_no_smoke_model_constant_is_left() -> None:
    import findajob.onboarding.openrouter_smoke as smoke

    assert not hasattr(smoke, "SMOKE_MODEL")


def test_a_default_model_that_raises_returns_false_without_raising(monkeypatch) -> None:
    def boom(*_a, **_k):
        raise OSError("disk gone")

    monkeypatch.setattr("findajob.onboarding.openrouter_smoke.default_model", boom)
    with patch("findajob.onboarding.openrouter_smoke.urllib.request.urlopen") as urlopen:
        ok, err = verify_openrouter_key("sk-or-v1-good")
    assert ok is False
    assert err is not None
    assert err.startswith("Unexpected error verifying OpenRouter key:")
    assert "https://openrouter.ai/settings/keys" in err
    urlopen.assert_not_called()


OUR_SIDE = "findajob couldn't check your key because of a problem on our side. Please try again later."


def test_with_no_model_at_all_it_says_the_problem_is_ours_and_makes_no_request(tmp_path, monkeypatch, logged) -> None:
    _scorer_base(tmp_path, monkeypatch, role_text=None)  # no job_scorer.md
    with patch("findajob.onboarding.openrouter_smoke.urllib.request.urlopen") as urlopen:
        ok, err = verify_openrouter_key("sk-or-v1-good")
    assert (ok, err) == (False, OUR_SIDE)
    urlopen.assert_not_called()
    ((name, fields),) = logged
    assert name == "onboarding_smoke_no_model"
    assert fields["error"].startswith("ModelConfigError: ")


def test_a_default_model_that_raises_model_config_error_says_the_problem_is_ours(monkeypatch, logged) -> None:
    from findajob.llm.model_resolver import ModelConfigError

    def boom(*_a, **_k):
        raise ModelConfigError("role file is not UTF-8")

    monkeypatch.setattr("findajob.onboarding.openrouter_smoke.default_model", boom)
    with patch("findajob.onboarding.openrouter_smoke.urllib.request.urlopen") as urlopen:
        assert verify_openrouter_key("sk-or-v1-good") == (False, OUR_SIDE)
    urlopen.assert_not_called()
    ((_, fields),) = logged
    assert fields["error"] == "ModelConfigError: role file is not UTF-8"
    assert "ModelConfigError" not in OUR_SIDE


def test_an_unwritable_event_log_still_says_the_problem_is_ours(tmp_path, monkeypatch) -> None:
    _scorer_base(tmp_path, monkeypatch, role_text=None)
    with patch("findajob.onboarding.openrouter_smoke.log_event", side_effect=OSError("disk full")):
        assert verify_openrouter_key("sk-or-v1-good") == (False, OUR_SIDE)


def test_a_400_invalid_model_body_says_the_model_is_not_available(logged) -> None:
    with patch(
        "findajob.onboarding.openrouter_smoke.urllib.request.urlopen",
        side_effect=_http_error(400, BODY_INVALID_ID),
    ):
        ok, err = verify_openrouter_key("sk-or-v1-good")
    assert ok is False
    assert err == MODEL_NOT_AVAILABLE


def test_a_404_data_policy_body_says_the_privacy_settings_block_it(logged) -> None:
    with patch(
        "findajob.onboarding.openrouter_smoke.urllib.request.urlopen",
        side_effect=_http_error(404, BODY_NO_ENDPOINTS),
    ):
        ok, err = verify_openrouter_key("sk-or-v1-good")
    assert ok is False
    assert err == PRIVACY_BLOCKED


def test_the_cause_decides_the_sentence_not_the_status_code(logged) -> None:
    for code, body, expected in (
        (400, BODY_NO_ENDPOINTS, PRIVACY_BLOCKED),
        (404, BODY_INVALID_ID, MODEL_NOT_AVAILABLE),
    ):
        with patch("findajob.onboarding.openrouter_smoke.urllib.request.urlopen", side_effect=_http_error(code, body)):
            assert verify_openrouter_key("sk-or-v1-good") == (False, expected)


def test_the_old_single_sentence_is_gone() -> None:
    import findajob.onboarding.openrouter_smoke as smoke

    assert not hasattr(smoke, "MSG_SCORER_MODEL_UNAVAILABLE")


@pytest.mark.parametrize(
    ("code", "body", "model_in_excerpt"),
    [(400, BODY_INVALID_ID, True), (404, BODY_NO_ENDPOINTS, False)],
    ids=["400-invalid-model", "404-data-policy"],
)
def test_a_refused_model_is_logged_with_the_code_the_model_and_a_redacted_excerpt(
    logged, code, body, model_in_excerpt
) -> None:
    from findajob.llm.model_resolver import default_model

    with patch("findajob.onboarding.openrouter_smoke.urllib.request.urlopen", side_effect=_http_error(code, body)):
        verify_openrouter_key("sk-or-v1-good")
    assert len(logged) == 1
    name, fields = logged[0]
    assert name == "onboarding_smoke_model_refused"
    assert fields["http_code"] == code
    assert fields["model"] == default_model("job_scorer")
    assert fields["excerpt"] == error_excerpt(body)
    assert ("no-such-model-1169" in fields["excerpt"]) is model_in_excerpt
    assert "user_id" not in fields["excerpt"]
    assert "sk-or-v1-good" not in str(fields)


def test_the_logged_excerpt_never_holds_an_account_id(logged) -> None:
    body = BODY_INVALID_ID.replace('"<redacted>"', '"user_2Zfake123"')
    with patch("findajob.onboarding.openrouter_smoke.urllib.request.urlopen", side_effect=_http_error(400, body)):
        verify_openrouter_key("sk-or-v1-good")
    ((_, fields),) = logged
    assert "user_2Zfake123" not in str(fields)


def test_the_new_text_never_carries_the_model_id_or_account_data(logged) -> None:
    for code, body in ((400, BODY_INVALID_ID), (404, BODY_NO_ENDPOINTS)):
        with patch("findajob.onboarding.openrouter_smoke.urllib.request.urlopen", side_effect=_http_error(code, body)):
            _, err = verify_openrouter_key("sk-or-v1-good")
        assert err is not None
        assert "no-such-model" not in err
        assert "user_id" not in err
        assert "deepseek" not in err


def test_other_status_codes_with_a_model_unavailable_body_keep_the_generic_text(logged) -> None:
    for code in (403, 500, 503):
        for body in (BODY_NO_ENDPOINTS, BODY_INVALID_ID):
            with patch(
                "findajob.onboarding.openrouter_smoke.urllib.request.urlopen", side_effect=_http_error(code, body)
            ):
                ok, err = verify_openrouter_key("sk-or-v1-good")
            assert ok is False
            assert err is not None
            assert err.startswith(f"OpenRouter returned HTTP {code}: ")
            assert err not in (PRIVACY_BLOCKED, MODEL_NOT_AVAILABLE)
    assert logged == []


def test_a_400_with_an_unrelated_body_keeps_the_generic_text() -> None:
    body = '{"error": {"message": "messages: field required", "code": 400}}'
    with patch("findajob.onboarding.openrouter_smoke.urllib.request.urlopen", side_effect=_http_error(400, body)):
        ok, err = verify_openrouter_key("sk-or-v1-good")
    assert ok is False
    assert err is not None
    assert err not in (PRIVACY_BLOCKED, MODEL_NOT_AVAILABLE)
    assert err.startswith("OpenRouter returned HTTP 400: messages: field required")
    assert "https://status.openrouter.ai/" in err


def test_a_404_with_an_unrelated_body_keeps_the_generic_text() -> None:
    body = '{"error": {"message": "route not found", "code": 404}}'
    with patch("findajob.onboarding.openrouter_smoke.urllib.request.urlopen", side_effect=_http_error(404, body)):
        ok, err = verify_openrouter_key("sk-or-v1-good")
    assert err is not None
    assert err.startswith("OpenRouter returned HTTP 404:")


def test_the_401_402_429_mapping_is_unchanged_even_when_the_body_names_a_model() -> None:
    expected = {
        401: (
            "OpenRouter rejected the key (401 Unauthorized). Check that the key is "
            "valid and was copied without extra whitespace."
        ),
        402: (
            "OpenRouter rejected the request (402 Payment Required). Add prepaid "
            "credit to your OpenRouter account at https://openrouter.ai/credits and "
            "re-paste."
        ),
        429: "OpenRouter rate-limited the verification request. Wait a minute and re-paste.",
    }
    for code, text in expected.items():
        for body in (BODY_INVALID_ID, "", '{"error": "x"}'):
            with patch(
                "findajob.onboarding.openrouter_smoke.urllib.request.urlopen",
                side_effect=_http_error(code, body),
            ):
                ok, err = verify_openrouter_key("sk-or-v1-key")
            assert (ok, err) == (False, text), (code, body)


def test_an_unwritable_event_log_still_returns_the_refusal_sentence() -> None:
    # The check never raises: a log write failure must not escape the HTTPError handler.
    with (
        patch("findajob.onboarding.openrouter_smoke.log_event", side_effect=OSError("disk full")),
        patch(
            "findajob.onboarding.openrouter_smoke.urllib.request.urlopen",
            side_effect=_http_error(404, BODY_NO_ENDPOINTS),
        ),
    ):
        assert verify_openrouter_key("sk-or-v1-good") == (False, PRIVACY_BLOCKED)
