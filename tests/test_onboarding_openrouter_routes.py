"""Connect OpenRouter routes: start, callback, paste page and paste POST (#1355 A4).

The routes are a security gate reachable before the app's auth is configured.
Every test that reaches the key store patches the network seams
(``openrouter_connect.exchange`` and ``openrouter_credits.check_key``).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from findajob import audit
from findajob import openrouter_credits as credits_mod
from findajob.onboarding import openrouter_connect
from findajob.openrouter_credits import KeyCheck, KeyInfo
from findajob.web.app import create_app
from tests.conftest import init_test_db

KEY = "sk-or-v1-" + "a" * 40
CODE = "code-" + "c" * 30
CALLBACK = "http://testserver/onboarding/openrouter/callback"


@pytest.fixture(autouse=True)
def _no_ambient_web_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FINDAJOB_WEB_URL", raising=False)


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("FINDAJOB_AUTH_USER", raising=False)
    monkeypatch.delenv("FINDAJOB_AUTH_PASS", raising=False)
    # save_keys writes os.environ directly; setenv-then-delenv makes monkeypatch
    # restore "unset" at teardown so the key cannot leak into other tests.
    monkeypatch.setenv("OPENROUTER_API_KEY", "placeholder")
    monkeypatch.delenv("OPENROUTER_API_KEY")
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "logs" / "pipeline.jsonl"))
    init_test_db(tmp_path / "pipeline.db")
    (tmp_path / "companies").mkdir()
    (tmp_path / "data").mkdir(exist_ok=True)
    return tmp_path


@pytest.fixture()
def client(base: Path) -> TestClient:
    return TestClient(
        create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base),
        follow_redirects=False,
    )


@pytest.fixture()
def ok_network():
    """exchange -> KEY; check_key -> ok with a paid-tier key; balance lookup unused."""
    check = KeyCheck(status="ok", info=KeyInfo(is_free_tier=False, free_daily_remaining=None, free_daily_limit=None))
    with (
        patch.object(openrouter_connect, "exchange", return_value=KEY) as ex,
        patch.object(credits_mod, "check_key", return_value=check) as ck,
        patch.object(credits_mod, "has_no_credit", return_value=False) as hnc,
    ):
        yield ex, ck, hnc


def _env_text(base: Path) -> str:
    p = base / "data" / ".env"
    return p.read_text() if p.exists() else ""


def _start(client: TestClient) -> str:
    resp = client.post("/onboarding/openrouter/start")
    assert resp.status_code == 303
    return parse_qs(urlparse(resp.headers["location"]).query)["state"][0]


def _loc(resp: Any) -> str:
    return str(resp.headers["location"])


# --- start --------------------------------------------------------------------


def test_start_redirects_to_openrouter_with_a_challenge_and_stores_a_record(client: TestClient, base: Path) -> None:
    resp = client.post("/onboarding/openrouter/start")
    assert resp.status_code == 303
    url = urlparse(_loc(resp))
    assert (url.scheme, url.netloc, url.path) == ("https", "openrouter.ai", "/auth")
    q = parse_qs(url.query)
    assert q["callback_url"] == [CALLBACK]
    assert q["code_challenge_method"] == ["S256"]
    assert q["code_challenge"][0]
    store = json.loads((base / openrouter_connect.STORE_RELPATH).read_text())
    assert len(store) == 1
    (rec,) = store.values()
    assert rec["mode"] == "callback" and rec["callback_url"] == CALLBACK and rec["used_at"] is None


def test_start_works_before_onboarding_is_complete(client: TestClient) -> None:
    # fixture app has no onboarding marker: the router must not be guarded
    assert client.post("/onboarding/openrouter/start").status_code == 303


def test_cross_site_post_to_start_is_refused_and_stores_nothing(client: TestClient, base: Path) -> None:
    resp = client.post("/onboarding/openrouter/start", headers={"Origin": "https://evil.example"})
    assert resp.status_code == 403
    assert not (base / openrouter_connect.STORE_RELPATH).exists()


def test_cross_site_post_to_paste_is_refused(client: TestClient, base: Path, ok_network) -> None:
    resp = client.post(
        "/onboarding/openrouter/paste",
        data={"state": "x", "code": CODE},
        headers={"Sec-Fetch-Site": "cross-site"},
    )
    assert resp.status_code == 403
    assert _env_text(base) == ""


# --- callback -----------------------------------------------------------------


def test_callback_success_saves_the_key_and_redirects_ok(client: TestClient, base: Path, ok_network) -> None:
    state = _start(client)
    resp = client.get("/onboarding/openrouter/callback", params={"code": CODE, "state": state})
    assert resp.status_code == 303
    assert _loc(resp) == "/onboarding/?connect=ok"
    assert f"OPENROUTER_API_KEY={KEY}" in _env_text(base)
    assert os.environ["OPENROUTER_API_KEY"] == KEY
    ex, _, _ = ok_network
    assert ex.call_args.args[0] == CODE


def test_callback_free_tier_saves_and_redirects_no_credit(client: TestClient, base: Path, ok_network) -> None:
    _, _, hnc = ok_network
    hnc.return_value = True
    state = _start(client)
    resp = client.get("/onboarding/openrouter/callback", params={"code": CODE, "state": state})
    assert _loc(resp) == "/onboarding/?connect=no_credit"
    assert KEY in _env_text(base)


def test_callback_key_check_unknown_still_saves_and_says_ok(client: TestClient, base: Path) -> None:
    state = _start(client)
    with (
        patch.object(openrouter_connect, "exchange", return_value=KEY),
        patch.object(credits_mod, "check_key", return_value=KeyCheck(status="unknown", info=None)),
        patch.object(credits_mod, "has_no_credit", return_value=None),
    ):
        resp = client.get("/onboarding/openrouter/callback", params={"code": CODE, "state": state})
    assert _loc(resp) == "/onboarding/?connect=ok"
    assert KEY in _env_text(base)


def test_callback_key_check_rejected_saves_nothing(client: TestClient, base: Path) -> None:
    state = _start(client)
    with (
        patch.object(openrouter_connect, "exchange", return_value=KEY),
        patch.object(credits_mod, "check_key", return_value=KeyCheck(status="rejected", info=None)),
    ):
        resp = client.get("/onboarding/openrouter/callback", params={"code": CODE, "state": state})
    assert _loc(resp) == "/onboarding/?connect=failed"
    assert _env_text(base) == ""


@pytest.mark.parametrize("kind", ["refused", "unreachable", "malformed"])
def test_callback_exchange_failure_saves_nothing(client: TestClient, base: Path, kind: str) -> None:
    state = _start(client)
    with patch.object(openrouter_connect, "exchange", side_effect=openrouter_connect.ExchangeFailed(kind)):
        resp = client.get("/onboarding/openrouter/callback", params={"code": CODE, "state": state})
    assert _loc(resp) == "/onboarding/?connect=failed"
    assert _env_text(base) == ""


def test_callback_replayed_state_is_refused_and_exchange_not_called_again(
    client: TestClient, base: Path, ok_network
) -> None:
    ex, _, _ = ok_network
    state = _start(client)
    client.get("/onboarding/openrouter/callback", params={"code": CODE, "state": state})
    (base / "data" / ".env").unlink()
    ex.reset_mock()
    resp = client.get("/onboarding/openrouter/callback", params={"code": CODE, "state": state})
    assert _loc(resp) == "/onboarding/?connect=refused"
    ex.assert_not_called()
    assert _env_text(base) == ""


def test_callback_unknown_state_is_refused(client: TestClient, base: Path, ok_network) -> None:
    ex, _, _ = ok_network
    resp = client.get("/onboarding/openrouter/callback", params={"code": CODE, "state": "nope"})
    assert _loc(resp) == "/onboarding/?connect=refused"
    ex.assert_not_called()
    assert _env_text(base) == ""


@pytest.mark.parametrize("params", [{}, {"code": CODE}, {"state": "x"}, {"code": "", "state": ""}])
def test_callback_missing_params_is_refused_not_a_422(client: TestClient, ok_network, params: dict[str, str]) -> None:
    resp = client.get("/onboarding/openrouter/callback", params=params)
    assert resp.status_code == 303
    assert _loc(resp) == "/onboarding/?connect=refused"
    ok_network[0].assert_not_called()


def test_callback_expired_state_is_refused(client: TestClient, base: Path, ok_network) -> None:
    state = _start(client)
    real = openrouter_connect.claim
    late = lambda: 10**10  # noqa: E731

    def claim_late(*a: Any, **kw: Any):
        return real(*a, now=late, **kw)

    with patch.object(openrouter_connect, "claim", side_effect=claim_late):
        resp = client.get("/onboarding/openrouter/callback", params={"code": CODE, "state": state})
    assert _loc(resp) == "/onboarding/?connect=refused"
    ok_network[0].assert_not_called()
    assert _env_text(base) == ""


def test_callback_with_a_paste_state_is_mismatched_and_burns_it(client: TestClient, base: Path, ok_network) -> None:
    page = client.get("/onboarding/openrouter/paste")
    state = _paste_state(page.text)
    resp = client.get("/onboarding/openrouter/callback", params={"code": CODE, "state": state})
    assert _loc(resp) == "/onboarding/?connect=refused"
    ok_network[0].assert_not_called()
    assert _env_text(base) == ""
    # the burned state no longer works on its own flow either
    resp = client.post("/onboarding/openrouter/paste", data={"state": state, "code": CODE})
    assert _loc(resp) == "/onboarding/?connect=refused"
    ok_network[0].assert_not_called()


def test_callback_on_a_different_host_is_mismatched(client: TestClient, base: Path, ok_network) -> None:
    state = _start(client)  # issued for http://testserver
    resp = client.get(
        "/onboarding/openrouter/callback",
        params={"code": CODE, "state": state},
        headers={"Host": "other.example"},
    )
    assert _loc(resp) == "/onboarding/?connect=refused"
    ok_network[0].assert_not_called()
    assert _env_text(base) == ""


def test_control_character_key_is_failed_and_env_unchanged(client: TestClient, base: Path) -> None:
    (base / "data" / ".env").write_text("RAPIDAPI_KEY=keepme\n")
    before = _env_text(base)
    state = _start(client)
    with (
        patch.object(openrouter_connect, "exchange", return_value="sk-or-v1-a\nX=y"),
        patch.object(credits_mod, "check_key", return_value=KeyCheck(status="ok", info=KeyInfo(False, None, None))),
        patch.object(credits_mod, "has_no_credit", return_value=False),
    ):
        resp = client.get("/onboarding/openrouter/callback", params={"code": CODE, "state": state})
    assert resp.status_code == 303
    assert _loc(resp) == "/onboarding/?connect=failed"
    assert _env_text(base) == before


# --- paste --------------------------------------------------------------------


def _paste_state(html: str) -> str:
    m = re.search(r'name="state"\s+value="([^"]+)"', html) or re.search(r'value="([^"]+)"\s+name="state"', html)
    assert m, html
    return m.group(1)


def test_paste_page_has_link_hidden_state_and_a_plain_form(client: TestClient, base: Path) -> None:
    resp = client.get("/onboarding/openrouter/paste")
    assert resp.status_code == 200
    html = resp.text
    assert "https://openrouter.ai/auth?" in html
    link = re.search(r'<a[^>]*href="https://openrouter.ai/auth\?[^>]*>', html)
    assert link is not None
    assert 'target="_blank"' in link.group(0) and 'rel="noopener noreferrer"' in link.group(0)
    # keep htmx from snapshotting the live state into sessionStorage
    assert 'hx-history="false"' in html
    assert 'action="/onboarding/openrouter/paste"' in html and 'hx-boost="false"' in html
    assert 'name="code"' in html
    assert "callback_url" not in html  # paste mode: OpenRouter shows the code
    assert "no-store" in resp.headers.get("cache-control", "")
    store = json.loads((base / openrouter_connect.STORE_RELPATH).read_text())
    (rec,) = store.values()
    assert rec["mode"] == "paste" and rec["callback_url"] is None


def test_paste_round_trip_saves_the_key(client: TestClient, base: Path, ok_network) -> None:
    state = _paste_state(client.get("/onboarding/openrouter/paste").text)
    resp = client.post("/onboarding/openrouter/paste", data={"state": state, "code": f"  {CODE}\n"})
    assert resp.status_code == 303
    assert _loc(resp) == "/onboarding/?connect=ok"
    assert KEY in _env_text(base)
    assert ok_network[0].call_args.args[0].strip() == CODE


def test_paste_post_with_a_callback_state_is_mismatched(client: TestClient, base: Path, ok_network) -> None:
    state = _start(client)
    resp = client.post("/onboarding/openrouter/paste", data={"state": state, "code": CODE})
    assert _loc(resp) == "/onboarding/?connect=refused"
    ok_network[0].assert_not_called()
    assert _env_text(base) == ""


def test_paste_post_missing_fields_is_refused_not_a_422(client: TestClient, ok_network) -> None:
    resp = client.post("/onboarding/openrouter/paste", data={})
    assert resp.status_code == 303
    assert _loc(resp) == "/onboarding/?connect=refused"


def test_paste_post_exchange_failure_is_failed(client: TestClient, base: Path) -> None:
    state = _paste_state(client.get("/onboarding/openrouter/paste").text)
    with patch.object(openrouter_connect, "exchange", side_effect=openrouter_connect.ExchangeFailed("refused")):
        resp = client.post("/onboarding/openrouter/paste", data={"state": state, "code": CODE})
    assert _loc(resp) == "/onboarding/?connect=failed"
    assert _env_text(base) == ""


# --- write errors answer "failed", never a 500 ---------------------------------------


def test_claim_oserror_is_failed_not_a_500(client: TestClient, base: Path, ok_network) -> None:
    state = _start(client)
    with patch.object(openrouter_connect, "claim", side_effect=OSError("disk full")):
        resp = client.get("/onboarding/openrouter/callback", params={"code": CODE, "state": state})
    assert resp.status_code == 303
    assert _loc(resp) == "/onboarding/?connect=failed"
    ok_network[0].assert_not_called()
    assert _env_text(base) == ""


def test_save_oserror_is_failed_not_a_500(client: TestClient, base: Path, ok_network) -> None:
    from findajob.web.routes import onboarding_openrouter as routes

    state = _start(client)
    with patch.object(routes, "save_keys", side_effect=OSError("read-only")):
        resp = client.get("/onboarding/openrouter/callback", params={"code": CODE, "state": state})
    assert resp.status_code == 303
    assert _loc(resp) == "/onboarding/?connect=failed"
    assert _env_text(base) == ""


def test_start_oserror_is_failed_not_a_500(client: TestClient, base: Path) -> None:
    with patch.object(openrouter_connect, "begin", side_effect=OSError("disk full")):
        resp = client.post("/onboarding/openrouter/start")
    assert resp.status_code == 303
    assert _loc(resp) == "/onboarding/?connect=failed"


def test_paste_page_oserror_is_failed_not_a_500(client: TestClient, base: Path) -> None:
    with patch.object(openrouter_connect, "begin", side_effect=OSError("disk full")):
        resp = client.get("/onboarding/openrouter/paste")
    assert resp.status_code == 303
    assert _loc(resp) == "/onboarding/?connect=failed"


def test_io_failures_log_only_stage_and_kind(client: TestClient, base: Path, ok_network) -> None:
    from findajob.web.routes import onboarding_openrouter as routes

    state = _start(client)
    logged = MagicMock()
    with (
        patch.object(routes, "log_event", logged),
        patch.object(routes, "save_keys", side_effect=OSError("secret-path-" + KEY)),
    ):
        client.get("/onboarding/openrouter/callback", params={"code": CODE, "state": state})
    assert logged.call_args_list
    blob = repr(logged.call_args_list)
    assert KEY not in blob and "secret-path" not in blob
    assert "io" in blob


# --- no secrets in logs, redirects or bodies -----------------------------------


def test_no_secret_reaches_a_log_event_a_redirect_or_a_body(client: TestClient, base: Path, ok_network) -> None:
    from findajob.web.routes import onboarding_openrouter as routes

    responses = []
    logged = MagicMock()
    with patch.object(routes, "log_event", logged):
        start = client.post("/onboarding/openrouter/start")
        state = parse_qs(urlparse(_loc(start)).query)["state"][0]
        verifier = next(iter(json.loads((base / openrouter_connect.STORE_RELPATH).read_text()).values()))["verifier"]
        responses.append(client.get("/onboarding/openrouter/callback", params={"code": CODE, "state": state}))
        responses.append(client.get("/onboarding/openrouter/callback", params={"code": CODE, "state": state}))
        # failure paths too
        s2 = _start(client)
        with patch.object(openrouter_connect, "exchange", side_effect=openrouter_connect.ExchangeFailed("refused")):
            responses.append(client.get("/onboarding/openrouter/callback", params={"code": CODE, "state": s2}))
        page = client.get("/onboarding/openrouter/paste")
        s3 = _paste_state(page.text)
        responses.append(client.post("/onboarding/openrouter/paste", data={"state": s3, "code": CODE}))
    assert logged.call_count >= 4
    secrets_ = [CODE, verifier, state, KEY, s2, s3]
    dump = json.dumps([[list(c.args), c.kwargs] for c in logged.call_args_list])
    for secret in secrets_:
        assert secret not in dump
    for r in responses:
        assert r.status_code == 303
        assert r.headers["location"].startswith("/onboarding/?connect=")
        for secret in secrets_:
            assert secret not in r.headers["location"] and secret not in r.text
    events = {c.args[0] for c in logged.call_args_list}
    assert {
        "openrouter_connect_started",
        "openrouter_connect_refused",
        "openrouter_connect_saved",
    } <= events


# --- #1409: forwarded host and best-effort logging ------------------------------------


def test_start_builds_the_callback_from_the_first_forwarded_host(client: TestClient) -> None:
    resp = client.post(
        "/onboarding/openrouter/start",
        headers={"X-Forwarded-Host": "jobs.example.test, internal:8000", "X-Forwarded-Proto": "https"},
    )
    q = parse_qs(urlparse(_loc(resp)).query)
    assert q["callback_url"][0].endswith("//jobs.example.test/onboarding/openrouter/callback")


def test_start_ignores_a_forwarded_host_that_is_not_a_plain_host(client: TestClient) -> None:
    resp = client.post("/onboarding/openrouter/start", headers={"X-Forwarded-Host": "evil.test/x?y=1"})
    q = parse_qs(urlparse(_loc(resp)).query)
    assert q["callback_url"] == [CALLBACK]


def test_a_failing_log_write_does_not_change_the_callback_result(
    client: TestClient, base: Path, ok_network, monkeypatch: pytest.MonkeyPatch
) -> None:
    from findajob.web.routes import onboarding_openrouter as route

    state = _start(client)

    def boom(*a: object, **k: object) -> None:
        raise OSError("read-only file system")

    monkeypatch.setattr(route, "log_event", boom)
    resp = client.get("/onboarding/openrouter/callback", params={"code": CODE, "state": state})
    assert resp.status_code == 303
    assert "connect=ok" in _loc(resp)


# --- FINDAJOB_WEB_URL decides the return address when it is set ---------------------


CONFIGURED_CALLBACK = "https://jobs.example.org/onboarding/openrouter/callback"


def _callback_of(resp: Any) -> str:
    return parse_qs(urlparse(_loc(resp)).query)["callback_url"][0]


def test_configured_web_url_in_data_env_is_the_return_address(client: TestClient, base: Path, ok_network) -> None:
    (base / "data" / ".env").write_text("FINDAJOB_WEB_URL=https://jobs.example.org/\n")
    resp = client.post("/onboarding/openrouter/start", headers={"X-Forwarded-Host": "other.example.com"})
    assert _callback_of(resp) == CONFIGURED_CALLBACK
    (rec,) = json.loads((base / openrouter_connect.STORE_RELPATH).read_text()).values()
    assert rec["callback_url"] == CONFIGURED_CALLBACK
    state = parse_qs(urlparse(_loc(resp)).query)["state"][0]
    back = client.get("/onboarding/openrouter/callback", params={"code": CODE, "state": state})
    assert _loc(back) == "/onboarding/?connect=ok"


def test_configured_web_url_in_the_environment_is_the_return_address(
    client: TestClient, base: Path, ok_network, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FINDAJOB_WEB_URL", "https://jobs.example.org")
    resp = client.post("/onboarding/openrouter/start", headers={"X-Forwarded-Host": "other.example.com"})
    assert _callback_of(resp) == CONFIGURED_CALLBACK
    state = parse_qs(urlparse(_loc(resp)).query)["state"][0]
    back = client.get("/onboarding/openrouter/callback", params={"code": CODE, "state": state})
    assert _loc(back) == "/onboarding/?connect=ok"


def test_the_shipped_placeholder_web_url_keeps_the_request_derived_address(client: TestClient, base: Path) -> None:
    (base / "data" / ".env").write_text("FINDAJOB_WEB_URL=https://findajob-handle.example.com\n")
    assert _callback_of(client.post("/onboarding/openrouter/start")) == CALLBACK


@pytest.mark.parametrize(
    "value",
    [
        "not a url",
        "ftp://jobs.example.org",
        "javascript:alert(1)",
        "https://user@jobs.example.org",
        "https://jobs.example.org/?x=1",
        "https://jobs.example.org/#frag",
        "  ",
    ],
)
def test_a_malformed_web_url_keeps_the_request_derived_address(
    client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("FINDAJOB_WEB_URL", value)
    assert _callback_of(client.post("/onboarding/openrouter/start")) == CALLBACK
