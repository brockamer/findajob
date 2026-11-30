"""The OpenRouter sign-in link and the code-for-key exchange (#1355)."""

from __future__ import annotations

import http.client
import io
import json
import logging
import urllib.error
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from findajob.onboarding import openrouter_connect as oc

CALLBACK = "https://app.example.test/onboarding/openrouter/callback"
KEY = "sk-or-v1-" + "k" * 40
CODE = "the-oauth-code-123"
VERIFIER = "the-pkce-verifier-" + "v" * 40
URLOPEN = "findajob.onboarding.openrouter_connect.urllib.request.urlopen"


def _pending() -> oc.Pending:
    return oc.Pending(state="st4te-value", verifier=VERIFIER, challenge="chal-lenge_value")


class _Resp:
    def __init__(self, body: bytes | Exception, status: int = 200) -> None:
        self._body = body
        self.status = status

    def read(self, n: int = -1) -> bytes:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


def _http_error(code: int, body: bytes = b'{"error":{"message":"nope"}}') -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://openrouter.ai/api/v1/auth/keys", code, "msg", {}, io.BytesIO(body))  # type: ignore[arg-type]


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Capture each request; answer 200 with a good key unless a test replaces urlopen."""
    calls: list[Any] = []

    def fake(req: Any, timeout: float | None = None) -> _Resp:
        calls.append((req, timeout))
        return _Resp(json.dumps({"key": KEY}).encode())

    monkeypatch.setattr(URLOPEN, fake)
    return calls


def _raises(monkeypatch: pytest.MonkeyPatch, exc: BaseException) -> None:
    def fake(req: Any, timeout: float | None = None) -> _Resp:
        raise exc

    monkeypatch.setattr(URLOPEN, fake)


# --- auth_url ---------------------------------------------------------------


def test_auth_url_is_exact() -> None:
    expected = "https://openrouter.ai/auth?" + urlencode(
        [
            ("callback_url", CALLBACK),
            ("code_challenge", "chal-lenge_value"),
            ("code_challenge_method", "S256"),
            ("state", "st4te-value"),
            ("key_label", "findajob"),
        ]
    )
    assert oc.auth_url(_pending(), CALLBACK) == expected


def test_auth_url_params_round_trip_and_set_no_limit_or_expiry() -> None:
    parts = urlsplit(oc.auth_url(_pending(), CALLBACK))
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "openrouter.ai", "/auth")
    q = parse_qs(parts.query, strict_parsing=True)
    assert q == {
        "callback_url": [CALLBACK],
        "code_challenge": ["chal-lenge_value"],
        "code_challenge_method": ["S256"],
        "state": ["st4te-value"],
        "key_label": ["findajob"],
    }
    assert "limit" not in q and "expiration" not in q
    assert VERIFIER not in oc.auth_url(_pending(), CALLBACK)


def test_auth_url_paste_mode_leaves_out_callback_url() -> None:
    q = parse_qs(urlsplit(oc.auth_url(_pending(), None)).query)
    assert "callback_url" not in q
    assert set(q) == {"code_challenge", "code_challenge_method", "state", "key_label"}


# --- exchange: the request and the success path ------------------------------


def test_exchange_posts_json_and_returns_the_key(sent: list[Any]) -> None:
    assert oc.exchange(CODE, VERIFIER) == KEY
    ((req, timeout),) = sent
    assert req.full_url == "https://openrouter.ai/api/v1/auth/keys"
    assert req.get_method() == "POST"
    assert json.loads(req.data) == {"code": CODE, "code_verifier": VERIFIER, "code_challenge_method": "S256"}
    assert req.get_header("Content-type") == "application/json"
    assert req.get_header("Http-referer") and req.get_header("X-title")
    assert req.get_header("Authorization") is None
    assert timeout == 15


def test_exchange_strips_and_caps_the_code(sent: list[Any]) -> None:
    oc.exchange("  " + "c" * 600 + "\n", VERIFIER)
    assert json.loads(sent[0][0].data)["code"] == "c" * 512


@pytest.mark.parametrize("code", ["", "   \n\t "])
def test_empty_code_is_refused_without_a_request(sent: list[Any], code: str) -> None:
    with pytest.raises(oc.ExchangeFailed) as ei:
        oc.exchange(code, VERIFIER)
    assert ei.value.kind == "refused"
    assert sent == []


def test_returned_key_is_stripped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(URLOPEN, lambda req, timeout=None: _Resp(json.dumps({"key": KEY + "\n"}).encode()))
    assert oc.exchange(CODE, VERIFIER) == KEY


@pytest.mark.parametrize(
    "bad", [KEY + " tail", KEY[:12] + "\t" + KEY[12:], KEY + "\u00e9", KEY[:12] + "\x00" + KEY[12:]]
)
def test_returned_key_with_whitespace_or_non_ascii_is_malformed(monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
    monkeypatch.setattr(URLOPEN, lambda req, timeout=None: _Resp(json.dumps({"key": bad}).encode()))
    with pytest.raises(oc.ExchangeFailed) as ei:
        oc.exchange(CODE, VERIFIER)
    assert ei.value.kind == "malformed"


# --- exchange: failures ------------------------------------------------------


@pytest.mark.parametrize("status", [400, 401, 403, 404, 405, 422, 429])
def test_4xx_is_refused(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    _raises(monkeypatch, _http_error(status))
    with pytest.raises(oc.ExchangeFailed) as ei:
        oc.exchange(CODE, VERIFIER)
    assert ei.value.kind == "refused"


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_5xx_is_unreachable(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    _raises(monkeypatch, _http_error(status))
    with pytest.raises(oc.ExchangeFailed) as ei:
        oc.exchange(CODE, VERIFIER)
    assert ei.value.kind == "unreachable"


@pytest.mark.parametrize(
    "exc",
    [
        urllib.error.URLError("no route"),
        TimeoutError("timed out"),
        OSError("reset"),
        ConnectionResetError("reset"),
        http.client.IncompleteRead(b"par"),
        http.client.RemoteDisconnected("closed"),
        ValueError("Invalid header value b'x\\r\\ny'"),
        UnicodeEncodeError("ascii", "é", 0, 1, "ordinal not in range"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_transport_errors_are_unreachable(monkeypatch: pytest.MonkeyPatch, exc: BaseException) -> None:
    _raises(monkeypatch, exc)
    with pytest.raises(oc.ExchangeFailed) as ei:
        oc.exchange(CODE, VERIFIER)
    assert ei.value.kind == "unreachable"


@pytest.mark.parametrize("exc", [http.client.IncompleteRead(b"par"), TimeoutError("slow"), ValueError("x")])
def test_errors_while_reading_the_body_are_unreachable(monkeypatch: pytest.MonkeyPatch, exc: BaseException) -> None:
    monkeypatch.setattr(URLOPEN, lambda req, timeout=None: _Resp(exc))
    with pytest.raises(oc.ExchangeFailed) as ei:
        oc.exchange(CODE, VERIFIER)
    assert ei.value.kind == "unreachable"


@pytest.mark.parametrize(
    "body",
    [
        b"<html>gateway</html>",
        b"\xff\xfe not utf-8",
        b"",
        b"[]",
        b'"sk-or-v1-abc"',
        b"{}",
        b'{"key": null}',
        b'{"key": 12345}',
        b'{"key": ""}',
        b'{"key": "not-an-openrouter-key"}',
        b'{"key": "   "}',
    ],
)
def test_bad_body_or_bad_key_is_malformed(monkeypatch: pytest.MonkeyPatch, body: bytes) -> None:
    monkeypatch.setattr(URLOPEN, lambda req, timeout=None: _Resp(body))
    with pytest.raises(oc.ExchangeFailed) as ei:
        oc.exchange(CODE, VERIFIER)
    assert ei.value.kind == "malformed"


def test_exchange_failed_kind_and_message_are_fixed() -> None:
    for kind in ("refused", "unreachable", "malformed"):
        e = oc.ExchangeFailed(kind)  # type: ignore[arg-type]
        assert e.kind == kind
        assert str(e) == kind


# --- nothing secret in an error or a log --------------------------------------


@pytest.mark.parametrize(
    "exc",
    [
        _http_error(403, json.dumps({"error": {"message": f"bad {CODE} {VERIFIER} {KEY}"}}).encode()),
        _http_error(500, f"oops {CODE} {VERIFIER} {KEY}".encode()),
        urllib.error.URLError(f"POST {CODE} {VERIFIER}"),
        ValueError(f"Invalid header value {CODE} {VERIFIER}"),
        http.client.HTTPException(f"{CODE} {VERIFIER}"),
        OSError(f"{CODE} {VERIFIER}"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_failures_leak_neither_code_verifier_nor_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, exc: BaseException
) -> None:
    _raises(monkeypatch, exc)
    with caplog.at_level(logging.DEBUG), pytest.raises(oc.ExchangeFailed) as ei:
        oc.exchange(CODE, VERIFIER)
    shown = repr(ei.value) + str(ei.value) + repr(ei.value.args) + caplog.text
    for secret in (CODE, VERIFIER, KEY):
        assert secret not in shown
    # The cause chain is cut too: a traceback must not echo the request or body.
    assert ei.value.__cause__ is None
    assert ei.value.__suppress_context__ is True


def test_malformed_key_is_not_in_the_error(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    bad = "sk-or-v2-secret-looking-value"
    monkeypatch.setattr(URLOPEN, lambda req, timeout=None: _Resp(json.dumps({"key": bad}).encode()))
    with caplog.at_level(logging.DEBUG), pytest.raises(oc.ExchangeFailed) as ei:
        oc.exchange(CODE, VERIFIER)
    assert bad not in repr(ei.value) + str(ei.value) + caplog.text


def test_non_string_code_is_refused_without_a_request(sent: list[Any]) -> None:
    with pytest.raises(oc.ExchangeFailed) as ei:
        oc.exchange(None, VERIFIER)  # type: ignore[arg-type]
    assert ei.value.kind == "refused"
    assert sent == []
