"""Tests for the key-info client in findajob.openrouter_credits (#1355).

``check_key`` reads ``GET /api/v1/key``; ``fetch_credit_balance`` reads
``GET /api/v1/credits``; ``has_no_credit`` combines them. Neither network
function may raise, and the key must never reach a logged event.

Mocks ``urllib.request.urlopen`` at the module under test — no real network.
"""

from __future__ import annotations

import http.client
import io
import json
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import pytest

from findajob import openrouter_credits as oc
from findajob.openrouter_credits import (
    KeyCheck,
    KeyInfo,
    check_key,
    fetch_credit_balance,
    has_no_credit,
)

KEY = "sk-or-v1-secret-key-value"
URLOPEN = "findajob.openrouter_credits.urllib.request.urlopen"
LOG_EVENT = "findajob.openrouter_credits.log_event"


class _FakeResp:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self):
        return self._body


def _json_resp(obj: object) -> _FakeResp:
    return _FakeResp(json.dumps(obj).encode())


def _http_error(code: int) -> HTTPError:
    return HTTPError("https://openrouter.ai/api/v1/key", code, "x", {}, io.BytesIO(b""))  # type: ignore[arg-type]


def _key_body(**data: object) -> dict:
    return {"data": data}


# --- check_key -------------------------------------------------------------


def test_free_tier_key_with_exhausted_daily_requests_parses():
    body = _key_body(
        is_free_tier=True,
        free_model_daily_requests={"used": 50, "limit": 50, "remaining": 0},
    )
    with patch(URLOPEN, return_value=_json_resp(body)):
        result = check_key(KEY)
    assert result == KeyCheck(
        status="ok",
        info=KeyInfo(is_free_tier=True, free_daily_remaining=0, free_daily_limit=50),
    )


def test_paid_key_without_free_fields_is_ok_with_none_fields():
    with patch(URLOPEN, return_value=_json_resp(_key_body(is_free_tier=False, label="x"))):
        result = check_key(KEY)
    assert result.status == "ok"
    assert result.info == KeyInfo(is_free_tier=False, free_daily_remaining=None, free_daily_limit=None)


def test_wrongly_typed_fields_become_none_not_errors():
    body = _key_body(
        is_free_tier="yes",
        free_model_daily_requests={"remaining": "lots", "limit": True},
    )
    with patch(URLOPEN, return_value=_json_resp(body)):
        result = check_key(KEY)
    assert result == KeyCheck("ok", KeyInfo(None, None, None))


@pytest.mark.parametrize(
    ("raw", "expected"), [(0, 0.0), (-0.5, -0.5), (12.5, 12.5), (None, None), ("0", None), (False, None)]
)
def test_the_keys_own_limit_is_read(raw, expected):
    with patch(URLOPEN, return_value=_json_resp(_key_body(is_free_tier=False, limit_remaining=raw))):
        info = check_key(KEY).info
    assert info is not None
    assert info.limit_remaining == expected


def test_401_is_rejected():
    with patch(URLOPEN, side_effect=_http_error(401)):
        assert check_key(KEY) == KeyCheck(status="rejected", info=None)


@pytest.mark.parametrize(
    "side_effect",
    [
        _http_error(500),
        _http_error(503),
        _http_error(403),
        URLError("dns"),
        TimeoutError(),
        OSError("boom"),
    ],
)
def test_other_failures_are_unknown(side_effect):
    with patch(URLOPEN, side_effect=side_effect):
        assert check_key(KEY) == KeyCheck(status="unknown", info=None)


@pytest.mark.parametrize(
    "body",
    [b"<html>nope</html>", b"\xff\xfe", b"[]", b'{"data": "x"}', b"{}", b'{"data": null}'],
)
def test_non_json_or_bad_shape_is_unknown(body):
    with patch(URLOPEN, return_value=_FakeResp(body)):
        assert check_key(KEY) == KeyCheck(status="unknown", info=None)


def test_blank_key_is_unknown_without_a_request():
    with patch(URLOPEN) as urlopen:
        assert check_key("  ") == KeyCheck(status="unknown", info=None)
    urlopen.assert_not_called()


def test_authorization_header_and_url_for_check_key():
    with patch(URLOPEN, return_value=_json_resp(_key_body(is_free_tier=False))) as urlopen:
        check_key(KEY)
    req = urlopen.call_args.args[0]
    assert req.full_url == "https://openrouter.ai/api/v1/key"
    assert req.get_header("Authorization") == f"Bearer {KEY}"
    assert urlopen.call_args.kwargs["timeout"] == 5.0


@pytest.mark.parametrize(
    "side_effect",
    [_http_error(401), _http_error(500), URLError(KEY), TimeoutError(KEY), OSError(KEY)],
)
def test_key_never_appears_in_logged_events(side_effect):
    with patch(URLOPEN, side_effect=side_effect), patch(LOG_EVENT) as log:
        check_key(KEY)
        fetch_credit_balance(KEY)
    assert log.called, "failures should be logged"
    assert KEY not in repr(log.call_args_list)


def test_credits_403_is_expected_and_not_logged():
    """A normal key always gets 403 from /credits (needs a management key): no failure event."""
    with patch(URLOPEN, side_effect=_http_error(403)), patch(LOG_EVENT) as log:
        assert fetch_credit_balance(KEY) is None
    assert not [c for c in log.call_args_list if c.args[0] == "openrouter_credits_fetch_failed"]


def test_credits_500_is_still_logged():
    with patch(URLOPEN, side_effect=_http_error(500)), patch(LOG_EVENT) as log:
        assert fetch_credit_balance(KEY) is None
    assert [c for c in log.call_args_list if c.args[0] == "openrouter_credits_fetch_failed"]


def test_key_check_403_is_still_logged():
    with patch(URLOPEN, side_effect=_http_error(403)), patch(LOG_EVENT) as log:
        assert check_key(KEY) == KeyCheck(status="unknown", info=None)
    assert [c for c in log.call_args_list if c.args[0] == "openrouter_key_check_failed"]


def test_bad_body_logged_without_key():
    with patch(URLOPEN, return_value=_FakeResp(b"not json")), patch(LOG_EVENT) as log:
        check_key(KEY)
    assert log.called
    assert KEY not in repr(log.call_args_list)


def test_a_failing_log_write_does_not_break_check_key():
    with patch(URLOPEN, side_effect=_http_error(500)), patch(LOG_EVENT, side_effect=OSError("disk full")):
        assert check_key(KEY) == KeyCheck(status="unknown", info=None)
        assert fetch_credit_balance(KEY) is None


class _TruncatedResp(_FakeResp):
    def read(self):
        raise http.client.IncompleteRead(b"{", 100)


@pytest.mark.parametrize(
    "bad_key",
    ["sk-or-v1-abc\n", "sk-or-v1-abc\r\nX-Evil: 1", "sk-or-v1-\u2019abc", "sk-or-v1-caf\u00e9", "sk or", "\tkey"],
)
def test_key_with_unsendable_characters_is_refused_before_any_request(bad_key):
    with patch(URLOPEN) as urlopen, patch(LOG_EVENT) as log:
        assert check_key(bad_key) == KeyCheck(status="unknown", info=None)
        assert fetch_credit_balance(bad_key) is None
        assert has_no_credit(bad_key, None) is None
    urlopen.assert_not_called()
    assert bad_key not in repr(log.call_args_list)


@pytest.mark.parametrize(
    "side_effect",
    [
        ValueError(f"Invalid header value b'Bearer {KEY}\\n'"),
        http.client.HTTPException(KEY),
        UnicodeEncodeError("latin-1", KEY, 0, 1, KEY),
    ],
)
def test_header_and_http_client_exceptions_do_not_escape(side_effect):
    with patch(URLOPEN, side_effect=side_effect), patch(LOG_EVENT) as log:
        assert check_key(KEY) == KeyCheck(status="unknown", info=None)
        assert fetch_credit_balance(KEY) is None
    assert log.called
    assert KEY not in repr(log.call_args_list)


def test_truncated_body_is_unknown_and_logged_without_key():
    with patch(URLOPEN, return_value=_TruncatedResp(b"")), patch(LOG_EVENT) as log:
        assert check_key(KEY) == KeyCheck(status="unknown", info=None)
        assert fetch_credit_balance(KEY) is None
    assert log.called
    assert KEY not in repr(log.call_args_list)


# --- fetch_credit_balance --------------------------------------------------


def test_balance_is_total_credits_minus_total_usage():
    body = {"data": {"total_credits": 10.5, "total_usage": 3.25}}
    with patch(URLOPEN, return_value=_json_resp(body)) as urlopen:
        assert fetch_credit_balance(KEY) == pytest.approx(7.25)
    req = urlopen.call_args.args[0]
    assert req.full_url == "https://openrouter.ai/api/v1/credits"
    assert req.get_header("Authorization") == f"Bearer {KEY}"


def test_balance_can_be_zero_or_negative():
    body = {"data": {"total_credits": 5, "total_usage": 5}}
    with patch(URLOPEN, return_value=_json_resp(body)):
        assert fetch_credit_balance(KEY) == 0.0


@pytest.mark.parametrize(
    "side_effect",
    [_http_error(403), _http_error(401), _http_error(500), URLError("x"), TimeoutError()],
)
def test_balance_errors_return_none(side_effect):
    with patch(URLOPEN, side_effect=side_effect):
        assert fetch_credit_balance(KEY) is None


@pytest.mark.parametrize(
    "body",
    [
        b"nope",
        b"[]",
        b'{"data": 1}',
        b'{"data": {}}',
        b'{"data": {"total_credits": 1}}',
        b'{"data": {"total_credits": "a", "total_usage": 1}}',
        b'{"data": {"total_credits": true, "total_usage": 1}}',
        b'{"data": {"total_credits": NaN, "total_usage": 1}}',
    ],
)
def test_balance_bad_shape_returns_none(body):
    with patch(URLOPEN, return_value=_FakeResp(body)):
        assert fetch_credit_balance(KEY) is None


def test_balance_blank_key_is_none_without_a_request():
    with patch(URLOPEN) as urlopen:
        assert fetch_credit_balance("") is None
    urlopen.assert_not_called()


# --- has_no_credit ---------------------------------------------------------

FREE = KeyInfo(is_free_tier=True, free_daily_remaining=0, free_daily_limit=50)
PAID = KeyInfo(is_free_tier=False, free_daily_remaining=None, free_daily_limit=None)
UNSURE = KeyInfo(is_free_tier=None, free_daily_remaining=None, free_daily_limit=None)


@pytest.mark.parametrize(
    ("info", "balance", "expected"),
    [
        (FREE, 25.0, True),
        (FREE, None, True),
        (PAID, 0.0, True),
        (PAID, -1.0, True),
        (UNSURE, 0.0, True),
        (None, 0.0, True),
        (PAID, 5.0, False),
        (PAID, None, False),
        (UNSURE, 5.0, False),
        (None, 5.0, False),
        (UNSURE, None, None),
        (None, None, None),
    ],
)
def test_has_no_credit_rules(info, balance, expected):
    with patch.object(oc, "fetch_credit_balance", return_value=balance):
        assert has_no_credit(KEY, info) is expected


def test_has_no_credit_passes_the_key_to_the_balance_lookup():
    with patch.object(oc, "fetch_credit_balance", return_value=1.0) as fetch:
        has_no_credit(KEY, PAID)
    fetch.assert_called_once_with(KEY)


def test_has_no_credit_end_to_end_with_403_credits():
    """A non-management key gets 403 on /credits: no answer, free flag decides."""
    with patch(URLOPEN, side_effect=_http_error(403)):
        assert has_no_credit(KEY, PAID) is False
        assert has_no_credit(KEY, FREE) is True
        assert has_no_credit(KEY, None) is None
