"""The one conditional exception in the sign-in gate: ``/gmail-link/<token>`` (#1077).

Exactly one path segment of ``[A-Za-z0-9_-]{1,64}`` under ``/gmail-link/`` skips sign-in,
and only while a complete pair is in force and readable. In every other state that path
gets a bare 503, so a link never opens an instance that is not behind a login. Every
other path shape keeps the normal gate.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from findajob.gmail_credential_links import create_link
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from findajob.web.auth import LINK_MAX_BODY, LINK_UNAVAILABLE_TEXT, pair_in_force
from tests.conftest import init_test_db

_KEYS = ("FINDAJOB_AUTH_USER", "FINDAJOB_AUTH_PASS")
_LINK = "/gmail-link/abcdABCD0123_-xyz"
_OWNER_TEXT = "This link can't be used right now. Ask the person who sent it to you."


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _KEYS:
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)


def _client(base_root: Path, *, env_dir: bool = False) -> TestClient:
    if env_dir:
        (base_root / "data" / ".env").mkdir(parents=True)  # exists, cannot be read as a file
    db = base_root / "pipeline.db"
    init_test_db(db)
    companies = base_root / "companies"
    companies.mkdir(exist_ok=True)
    mark_complete(base_root)
    app = create_app(companies_root=companies, db_path=db, base_root=base_root)
    return TestClient(app, base_url="https://testserver", follow_redirects=False)


def _live_link(base_root: Path) -> str:
    conn = sqlite3.connect(base_root / "pipeline.db")
    try:
        _, token = create_link(conn, sender_allowlist=["jobs@example.com"])
    finally:
        conn.close()
    return f"/gmail-link/{token}"


def _pair(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINDAJOB_AUTH_USER", "admin")
    monkeypatch.setenv("FINDAJOB_AUTH_PASS", "correct-horse-9")


def test_link_path_passes_without_credentials_when_pair_in_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pair(monkeypatch)
    client = _client(tmp_path)
    assert client.get("/").status_code == 401
    # Past the gate: a live link opens the owner page without the sign-in.
    resp = client.get(_live_link(tmp_path))
    assert resp.status_code == 200
    assert "Connect your Gmail to findajob" in resp.text
    # An unknown token is past the gate too, and gets the app's own 404 page, not 401/503.
    assert client.get(_LINK).status_code == 404


def test_link_path_refused_with_503_when_auth_unavailable(tmp_path: Path) -> None:
    client = _client(tmp_path, env_dir=True)
    assert client.app.state.auth_unavailable is True  # type: ignore[attr-defined]
    assert client.get(_LINK).status_code == 503
    assert client.post(_LINK).status_code == 503


def test_link_path_refused_with_503_when_flag_set_over_a_pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pair(monkeypatch)
    client = _client(tmp_path)
    client.app.state.auth_unavailable = True  # type: ignore[attr-defined]
    assert client.get(_LINK).status_code == 503


def test_link_path_refused_with_503_when_no_pair(tmp_path: Path) -> None:
    client = _client(tmp_path)
    assert client.get("/").status_code != 401  # gate is open, yet the link is refused
    assert client.get(_LINK).status_code == 503
    assert client.post(_LINK).status_code == 503


def test_link_path_refused_with_503_when_half_pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINDAJOB_AUTH_USER", "admin")
    client = _client(tmp_path)
    assert client.get("/").status_code != 401
    assert client.get(_LINK).status_code == 503
    client.app.state.auth_user = ""  # type: ignore[attr-defined]
    client.app.state.auth_pass = "only-a-password"  # type: ignore[attr-defined]
    assert client.get(_LINK).status_code == 503


def test_link_refusal_has_owner_text_and_no_store(tmp_path: Path) -> None:
    client = _client(tmp_path)
    resp = client.get(_LINK)
    assert resp.status_code == 503
    assert resp.text == _OWNER_TEXT == LINK_UNAVAILABLE_TEXT
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["content-type"] == "text/plain; charset=utf-8"


def test_two_segment_path_gets_normal_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pair(monkeypatch)
    client = _client(tmp_path)
    assert client.get("/gmail-link/x/y").status_code == 401


def test_bare_prefix_gets_normal_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pair(monkeypatch)
    client = _client(tmp_path)
    assert client.get("/gmail-link/").status_code == 401
    assert client.get("/gmail-link").status_code == 401


def test_put_to_link_path_gets_normal_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pair(monkeypatch)
    client = _client(tmp_path)
    for method in ("PUT", "DELETE", "PATCH"):
        assert client.request(method, _LINK).status_code == 401, method


def test_out_of_class_segment_gets_normal_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pair(monkeypatch)
    client = _client(tmp_path)
    # "t%C3%A9st" reaches the gate percent-decoded ("tést"), which is outside the class.
    for tail in ("tok.", "tok)", "a" * 5000, "t%C3%A9st", "a" * 65, "tok%2Fx", "tok%20x"):
        resp = client.get(f"/gmail-link/{tail}")
        assert resp.status_code == 401, tail
        assert resp.headers["www-authenticate"] == 'Basic realm="findajob"', tail
    assert client.get("/gmail-link/" + "a" * 64).status_code == 404  # the longest allowed segment passes


def test_out_of_class_segment_is_not_a_link_without_pair(tmp_path: Path) -> None:
    client = _client(tmp_path)
    # With no pair the normal gate is open; an out-of-class path is not the link rule's business.
    assert client.get("/gmail-link/tok.").status_code != 503


def test_pair_in_force_predicate() -> None:
    def state(**kw: object) -> SimpleNamespace:
        return SimpleNamespace(**kw)

    assert pair_in_force(state(auth_user="u", auth_pass="p", auth_unavailable=False))
    assert pair_in_force(state(auth_user="u", auth_pass="p"))  # flag absent counts as available
    assert not pair_in_force(state(auth_user="u", auth_pass="p", auth_unavailable=True))
    assert not pair_in_force(state(auth_user="u", auth_pass=""))
    assert not pair_in_force(state(auth_user="", auth_pass="p"))
    assert not pair_in_force(state(auth_user="", auth_pass=""))
    assert not pair_in_force(state())


def test_refusal_writes_no_log_line(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    client = _client(tmp_path)
    with caplog.at_level(logging.DEBUG, logger="findajob"):
        caplog.clear()
        assert client.get(_LINK).status_code == 503
    assert [r.getMessage() for r in caplog.records if "gmail-link" in r.getMessage()] == []
    assert [r for r in caplog.records if r.name.startswith("findajob.web.auth")] == []


# --- the request body is bounded and typed before it is parsed (#1077 F1) -----------------

_FORM = {"Content-Type": "application/x-www-form-urlencoded"}


def _no_route_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("the route handler was reached")

    monkeypatch.setattr("findajob.gmail_credential_links.check", boom)


def _assert_refusal(resp: object, status: int) -> None:
    assert resp.status_code == status  # type: ignore[attr-defined]
    assert resp.text == LINK_UNAVAILABLE_TEXT  # type: ignore[attr-defined]
    assert resp.headers["cache-control"] == "no-store"  # type: ignore[attr-defined]
    assert resp.headers["content-type"] == "text/plain; charset=utf-8"  # type: ignore[attr-defined]


def test_oversize_body_gets_413_before_the_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pair(monkeypatch)
    client = _client(tmp_path)
    _no_route_reached(monkeypatch)
    body = b"address=" + b"a" * (LINK_MAX_BODY + 1)
    _assert_refusal(client.post(_LINK, content=body, headers=_FORM), 413)
    # Exactly at the cap is not refused by the size rule (the route would be reached).
    with pytest.raises(AssertionError, match="route handler was reached"):
        client.post(_LINK, content=b"a" * LINK_MAX_BODY, headers=_FORM)


def test_non_numeric_content_length_gets_411(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pair(monkeypatch)
    client = _client(tmp_path)
    _no_route_reached(monkeypatch)
    for bad in ("abc", "-1", "+5", "1e3", " ", "12 3", "0x10"):
        resp = client.post(_LINK, content=b"", headers={**_FORM, "Content-Length": bad})
        _assert_refusal(resp, 411)


def test_multipart_post_gets_415(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pair(monkeypatch)
    client = _client(tmp_path)
    _no_route_reached(monkeypatch)
    resp = client.post(_LINK, files={"f": ("f.txt", b"data")})
    _assert_refusal(resp, 415)
    _assert_refusal(client.post(_LINK, content=b"{}", headers={"Content-Type": "application/json"}), 415)
    _assert_refusal(client.post(_LINK, content=b"x"), 415)  # no Content-Type at all


def test_media_type_is_compared_after_semicolon_strip_and_lowercase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pair(monkeypatch)
    client = _client(tmp_path)
    resp = client.post(
        _LINK,
        content=b"address=x",
        headers={"Content-Type": " Application/X-WWW-Form-Urlencoded ; charset=UTF-8"},
    )
    assert resp.status_code == 404  # past the gate: an unknown token gets the app's 404


def test_missing_content_length_gets_411(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pair(monkeypatch)
    client = _client(tmp_path)
    _no_route_reached(monkeypatch)

    def chunks() -> Iterator[bytes]:
        yield b"address=x"

    # A generator body is sent chunked: no Content-Length header at all.
    resp = client.post(_LINK, content=chunks(), headers=_FORM)
    _assert_refusal(resp, 411)


def test_any_transfer_encoding_gets_411_even_with_a_small_content_length(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pair(monkeypatch)
    client = _client(tmp_path)
    _no_route_reached(monkeypatch)
    for value in ("chunked", "gzip, chunked", "identity"):
        headers = {**_FORM, "Transfer-Encoding": value, "Content-Length": "5"}
        # The test client passes the headers to the ASGI scope as given, both declared.
        _assert_refusal(client.post(_LINK, content=b"a=b&c", headers=headers), 411)


def test_normal_urlencoded_post_still_reaches_the_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pair(monkeypatch)
    client = _client(tmp_path)
    link = _live_link(tmp_path)
    # A blank form is refused by the route's own validation (400 with the form again), so it
    # got past the gate and the body checks without touching Gmail or the attempt counter.
    resp = client.post(link, data={"address": "", "app_password": ""})
    assert resp.status_code == 400
    assert "Enter a valid email address." in resp.text
    assert "Connect your Gmail to findajob" in resp.text


def test_get_is_not_body_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pair(monkeypatch)
    client = _client(tmp_path)
    assert client.get(_live_link(tmp_path), headers={"Content-Type": "multipart/form-data"}).status_code == 200


def test_body_refusal_applies_only_while_pair_in_force(tmp_path: Path) -> None:
    client = _client(tmp_path)  # no pair: the 503 comes first, whatever the body
    resp = client.post(_LINK, content=b"x", headers={"Content-Type": "application/json"})
    assert resp.status_code == 503


def test_body_refusal_writes_no_log_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _pair(monkeypatch)
    client = _client(tmp_path)
    with caplog.at_level(logging.DEBUG):
        caplog.clear()
        assert client.post(_LINK, files={"f": ("f.txt", b"data")}).status_code == 415
        assert client.post(_LINK, content=b"a" * (LINK_MAX_BODY + 1), headers=_FORM).status_code == 413
    assert [r for r in caplog.records if r.name.startswith("findajob.web.auth")] == []
