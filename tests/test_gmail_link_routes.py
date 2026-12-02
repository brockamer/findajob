"""#1077 Task 7 - the public ``/gmail-link/{token}`` page a mailbox owner opens.

The page is reachable without the instance login (the auth gate lets one path shape
through while a sign-in pair is in force), so these tests run with a pair set and send
no credentials. Gmail is never contacted: ``gmail_setup.check_login_only`` is replaced.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from findajob import audit, gmail_imap, gmail_setup
from findajob import gmail_credential_links as links
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from findajob.web.middleware import CONTENT_SECURITY_POLICY
from findajob.web.routes.gmail_link import expires_in_text
from tests.conftest import init_test_db

SENDERS = ["jobs@example.com", "alerts@example.org"]
ADDRESS = "owner@example.com"
PASSWORD = "abcdabcdabcdabcd"
OTHER_PASSWORD = "qrstqrstqrstqrst"
OK = gmail_imap.TestResult.SUCCESS
REJECTED = gmail_imap.TestResult.AUTH_FAILED
UNREACHABLE = gmail_imap.TestResult.CONNECTION_ERROR

STRICT_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; "
    "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)
INVALID_TITLE = "This link can't be used"


class Env:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, complete: bool = True) -> None:
        self.tmp_path = tmp_path
        self.db_path = tmp_path / "pipeline.db"
        init_test_db(self.db_path)
        self.config_path = tmp_path / "config" / "gmail.json"
        self.state_path = tmp_path / "config" / "gmail_state.json"
        monkeypatch.setattr(gmail_imap, "GMAIL_CONFIG_PATH", str(self.config_path))
        monkeypatch.setattr(gmail_imap, "GMAIL_STATE_PATH", str(self.state_path))
        self.log_path = tmp_path / "logs" / "pipeline.jsonl"
        monkeypatch.setattr(audit, "LOG_PATH", str(self.log_path))
        (tmp_path / "companies").mkdir()
        if complete:
            mark_complete(tmp_path)
        self.app = create_app(companies_root=tmp_path / "companies", db_path=self.db_path, base_root=tmp_path)
        self.calls: list[tuple[str, str, list[str]]] = []
        self.result = OK

        def fake_check(address: str, password: str, senders: list[str]) -> gmail_imap.TestResult:
            self.calls.append((address, password, list(senders)))
            return self.result

        monkeypatch.setattr(gmail_setup, "check_login_only", fake_check)

    def client(self, *, scheme: str = "https", headers: dict[str, str] | None = None) -> TestClient:
        return TestClient(self.app, base_url=f"{scheme}://testserver", follow_redirects=False, headers=headers)

    def conn(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, timeout=10)

    def new_token(self, *, senders: list[str] | None = None, ttl_hours: int = 72) -> str:
        conn = self.conn()
        try:
            allowlist = SENDERS if senders is None else senders
            _, token = links.create_link(conn, sender_allowlist=allowlist, ttl_hours=ttl_hours)
        finally:
            conn.close()
        return token

    def row(self, token: str) -> dict[str, Any]:
        digest = hashlib.sha256(token.encode()).hexdigest()
        conn = self.conn()
        conn.row_factory = sqlite3.Row
        try:
            return dict(conn.execute("SELECT * FROM gmail_credential_links WHERE token_hash = ?", (digest,)).fetchone())
        finally:
            conn.close()

    def sql(self, token: str, statement: str) -> None:
        digest = hashlib.sha256(token.encode()).hexdigest()
        conn = self.conn()
        try:
            conn.execute(f"UPDATE gmail_credential_links SET {statement} WHERE token_hash = ?", (digest,))
            conn.commit()
        finally:
            conn.close()

    def events(self) -> list[dict[str, Any]]:
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text().splitlines() if line.strip()]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    monkeypatch.setenv("FINDAJOB_AUTH_USER", "admin")
    monkeypatch.setenv("FINDAJOB_AUTH_PASS", "correct-horse-9")
    monkeypatch.delenv(links.ALLOW_HTTP_ENV, raising=False)
    return Env(tmp_path, monkeypatch)


def _post(client: TestClient, token: str, *, address: str = ADDRESS, pw: str = PASSWORD, **kw: Any):
    return client.post(f"/gmail-link/{token}", data={"address": address, "app_password": pw}, **kw)


# --- expiry text -------------------------------------------------------------

_NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)


def _at(delta: timedelta) -> str:
    return (_NOW + delta).strftime("%Y-%m-%d %H:%M:%S")


@pytest.mark.parametrize(
    ("delta", "expected"),
    [
        (timedelta(hours=72), "3 days"),
        (timedelta(hours=71, minutes=59, seconds=58), "3 days"),
        (timedelta(hours=168), "7 days"),
        (timedelta(hours=48), "2 days"),
        (timedelta(hours=47, minutes=30), "48 hours"),
        (timedelta(hours=47), "47 hours"),
        (timedelta(hours=24), "24 hours"),
        (timedelta(hours=2), "2 hours"),
        (timedelta(hours=1), "1 hour"),
        (timedelta(minutes=50), "1 hour"),
        (timedelta(minutes=5), "1 hour"),
        (timedelta(seconds=0), "1 hour"),
        (timedelta(hours=-3), "1 hour"),
    ],
)
def test_expires_in_text(delta: timedelta, expected: str) -> None:
    assert expires_in_text(_at(delta), now=_NOW) == expected


def test_expires_in_text_never_shows_a_date_or_zone() -> None:
    text = expires_in_text(_at(timedelta(hours=72)), now=_NOW)
    assert "UTC" not in text and "2026" not in text and ":" not in text


# --- reaching the page -------------------------------------------------------


def test_valid_token_renders_without_login(env: Env) -> None:
    token = env.new_token()
    client = env.client()
    assert client.get("/").status_code == 401  # the gate is in force
    r = client.get(f"/gmail-link/{token}")
    assert r.status_code == 200
    assert "Connect your Gmail to findajob" in r.text
    assert "www-authenticate" not in r.headers


def test_link_page_works_before_onboarding_is_complete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINDAJOB_AUTH_USER", "admin")
    monkeypatch.setenv("FINDAJOB_AUTH_PASS", "correct-horse-9")
    monkeypatch.delenv(links.ALLOW_HTTP_ENV, raising=False)
    env = Env(tmp_path, monkeypatch, complete=False)
    token = env.new_token()
    r = env.client().get(f"/gmail-link/{token}")
    assert r.status_code == 200
    assert "Connect your Gmail to findajob" in r.text


def test_operator_pages_still_require_login(env: Env) -> None:
    client = env.client()
    for path in ("/board/", "/config/gmail/", "/settings/", "/gmail-link/"):
        assert client.get(path).status_code == 401, path


def test_short_wrong_token_page_matches_expired_page(env: Env) -> None:
    token = env.new_token()
    env.sql(token, "expires_at = datetime('now', '-1 hour')")
    client = env.client()
    expired = client.get(f"/gmail-link/{token}")
    short = client.get("/gmail-link/x")
    assert expired.status_code == short.status_code == 404
    assert expired.content == short.content


def _invalid_variants(env: Env) -> dict[str, tuple[int, bytes]]:
    client = env.client()
    out: dict[str, tuple[int, bytes]] = {}

    def record(name: str, token: str) -> None:
        r = client.get(f"/gmail-link/{token}")
        out[name] = (r.status_code, r.content)
        p = _post(client, token)
        out[name + " POST"] = (p.status_code, p.content)

    record("unknown", "unknownunknownunknownunknownunknownunknown00")
    record("short", "x")
    expired = env.new_token()
    env.sql(expired, "expires_at = datetime('now', '-1 hour')")
    record("expired", expired)
    used = env.new_token()
    env.sql(used, "used_at = datetime('now')")
    record("used", used)
    revoked = env.new_token()
    env.sql(revoked, "revoked_at = datetime('now'), revoked_reason = 'operator'")
    record("revoked", revoked)
    spent = env.new_token()
    env.sql(spent, f"attempts = {links.MAX_ATTEMPTS}")
    record("spent", spent)
    return out


def test_invalid_tokens_are_indistinguishable(env: Env) -> None:
    without_cfg = _invalid_variants(env)
    env.config_path.parent.mkdir(parents=True, exist_ok=True)
    env.config_path.write_text(
        json.dumps({"_schema": 1, "address": ADDRESS, "app_password": PASSWORD, "sender_allowlist": SENDERS})
    )
    with_cfg = _invalid_variants(env)
    variants = {**{f"a-{k}": v for k, v in without_cfg.items()}, **{f"b-{k}": v for k, v in with_cfg.items()}}
    assert {status for status, _ in variants.values()} == {404}
    assert len({body for _, body in variants.values()}) == 1
    body = next(iter(variants.values()))[1].decode()
    assert INVALID_TITLE in body
    assert env.calls == []


def test_security_headers_and_single_strict_csp(env: Env) -> None:
    token = env.new_token()
    client = env.client()
    responses = [
        client.get(f"/gmail-link/{token}"),
        client.get("/gmail-link/nosuchtoken"),
        _post(client, token, address="bad"),
        env.client(scheme="http").get(f"/gmail-link/{token}"),
    ]
    for r in responses:
        csps = r.headers.get_list("content-security-policy")
        assert csps == [STRICT_CSP]
        assert csps[0] != CONTENT_SECURITY_POLICY
        assert r.headers["referrer-policy"] == "same-origin"
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["x-robots-tag"] == "noindex, nofollow"
        assert r.headers["x-frame-options"] == "DENY"


def test_page_loads_no_scripts_and_no_instance_data(env: Env) -> None:
    token = env.new_token()
    pages = [env.client().get(f"/gmail-link/{token}"), env.client().get("/gmail-link/nosuchtoken")]
    for r in pages:
        text = r.text.lower()
        for forbidden in ("<script", "<link", "<nav", "/board/", "spend", "/static/", "hx-", "x-data", "instance"):
            assert forbidden not in text, forbidden
    form = pages[0].text
    assert 'action=""' in form
    assert token not in form


def test_plain_http_refused_before_lookup(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    token = env.new_token()

    def boom(*a: object, **k: object) -> None:
        raise AssertionError("the token was looked up over plain http")

    monkeypatch.setattr(links, "check", boom)
    client = env.client(scheme="http")
    for r in (client.get(f"/gmail-link/{token}"), _post(client, token)):
        assert r.status_code == 403
        assert "This page needs a secure connection" in r.text
    assert env.calls == []
    row = env.row(token)
    assert row["revoked_at"] is None and row["attempts"] == 0


def test_plain_http_allowed_with_override(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(links.ALLOW_HTTP_ENV, "1")
    token = env.new_token()
    r = env.client(scheme="http").get(f"/gmail-link/{token}")
    assert r.status_code == 200
    assert "Connect your Gmail to findajob" in r.text


def test_get_never_changes_counters(env: Env) -> None:
    token = env.new_token()
    before = env.row(token)
    client = env.client()
    for _ in range(3):
        assert client.get(f"/gmail-link/{token}").status_code == 200
    assert env.row(token) == before
    assert env.events() == []


# --- the owner's page text ---------------------------------------------------


def test_owner_page_shows_senders_and_cannot_disconnect_line(env: Env) -> None:
    token = env.new_token()
    r = env.client().get(f"/gmail-link/{token}")
    text = r.text
    assert "Job-alert senders" in text
    assert "The person who sent you this link chose these senders. findajob reads job-alert emails from them:" in text
    for sender in SENDERS:
        assert f"<li>{sender}</li>" in text
    assert "They can change this list later." in text
    last_sender = text.index(f"<li>{SENDERS[-1]}</li>")
    assert (
        last_sender < text.index("They can change this list later.") < text.index("findajob also looks for rejection")
    )
    assert "findajob also looks for rejection emails from any sender, as described below." in text
    assert "You can't disconnect from this page." in text.replace("&#39;", "'")
    assert "Removing it at Google works at once and needs nobody's help." in text.replace("&#39;", "'")
    assert "This link works once. It stops working in about 3 days." in text
    for label in ("Gmail address", "App password", "Check and save"):
        assert label in text
    assert (
        "Your app password is stored by the findajob set up for you, and the person who runs it can read it. "
        "You can remove it at Google at any time."
    ) in text
    assert "Google shows the app password as 16 letters in four groups." in text
    # Order: intro, expiry, senders, cannot-disconnect, disclosure, above-the-fields line, form.
    order = [
        "Someone who runs findajob for you sent you this link.",
        "This link works once.",
        "Job-alert senders",
        "disconnect from this page",
        "What findajob does",
        "stored by the findajob set up for you",
        "<form",
    ]
    positions = [text.replace("&#39;", "'").find(s) for s in order]
    assert all(p >= 0 for p in positions), positions
    assert positions == sorted(positions)


def test_owner_page_renders_reworded_disclosure(env: Env) -> None:
    token = env.new_token()
    text = env.client().get(f"/gmail-link/{token}").text
    assert "What findajob sends to other services" in text
    assert "emails from the senders listed for this findajob" in text
    assert "https://github.com/" in text  # github_blob_url reached the partial
    assert "src/findajob/gmail_imap.py" in text
    assert "Show full disclosure" in text


# --- posting -----------------------------------------------------------------


def test_success_writes_fresh_state(env: Env) -> None:
    token = env.new_token()
    env.state_path.parent.mkdir(parents=True, exist_ok=True)
    env.state_path.write_text(
        json.dumps({"_schema": 1, "last_uid": 999, "rejection_last_uid": 999, "last_error": "auth_failed"})
    )
    r = _post(env.client(), token)
    assert r.status_code == 200
    state = gmail_imap.load_state()
    assert state.rejection_last_uid == 0
    assert state.last_uid == 0
    assert state.last_error is None
    assert state.last_login_at is not None
    cfg = gmail_imap.load_config()
    assert cfg is not None
    assert cfg.address == ADDRESS and cfg.app_password == PASSWORD and cfg.sender_allowlist == SENDERS
    assert stat.S_IMODE(os.stat(env.config_path).st_mode) == 0o600
    assert env.calls == [(ADDRESS, PASSWORD, SENDERS)]


def _snapshot_files(root: Path) -> dict[str, str]:
    """Content hash of every file under ``root`` except the database and the audit log.

    The audit log is excluded on purpose: the route is meant to append an event to it,
    and the events test pins what they may contain.
    """
    out: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root)
        if "logs" in rel.parts or p.name.startswith("pipeline.db"):
            continue
        out[str(rel)] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _snapshot_db(db_path: Path) -> list[str]:
    conn = sqlite3.connect(db_path)
    try:
        return [line for line in conn.iterdump() if "gmail_credential_links" not in line]
    finally:
        conn.close()


def test_success_writes_only_gmail_files_and_link_row(env: Env) -> None:
    token = env.new_token()
    files_before, db_before = _snapshot_files(env.tmp_path), _snapshot_db(env.db_path)
    r = _post(env.client(), token)
    assert r.status_code == 200
    assert "Gmail is connected" in r.text
    files_after, db_after = _snapshot_files(env.tmp_path), _snapshot_db(env.db_path)
    changed = {k for k in set(files_before) | set(files_after) if files_before.get(k) != files_after.get(k)}
    assert changed == {"config/gmail.json", "config/gmail_state.json"}
    assert db_after == db_before
    row = env.row(token)
    assert row["used_at"] is not None and row["revoked_at"] is None


def test_success_events_carry_no_secrets(env: Env) -> None:
    token = env.new_token()
    _post(env.client(), token)
    events = env.events()
    assert [e["event"] for e in events] == ["gmail_credential_link_used"]
    raw = env.log_path.read_text()
    for secret in (ADDRESS, PASSWORD, token):
        assert secret not in raw
    assert set(events[0]) == {"ts", "event", "link_id"}


def test_second_post_after_success_is_invalid(env: Env) -> None:
    token = env.new_token()
    client = env.client()
    assert _post(client, token).status_code == 200
    r = _post(client, token, pw=OTHER_PASSWORD)
    assert r.status_code == 404
    assert INVALID_TITLE in r.text
    assert len(env.calls) == 1
    cfg = gmail_imap.load_config()
    assert cfg is not None and cfg.app_password == PASSWORD
    assert client.get(f"/gmail-link/{token}").status_code == 404


def test_done_page_text(env: Env) -> None:
    token = env.new_token()
    text = _post(env.client(), token).text.replace("&#39;", "'")
    assert "Google accepted your app password and findajob saved it. This link no longer works." in text
    assert (
        "To stop findajob reading your mail at any time, remove the app password at myaccount.google.com/apppasswords."
        in text
    )
    assert "instance" not in text.lower()


def test_password_rejections_revoke_link_at_limit(env: Env) -> None:
    token = env.new_token()
    env.result = REJECTED
    client = env.client()
    for i in range(links.MAX_FAILED_ATTEMPTS - 1):
        r = _post(client, token)
        assert r.status_code == 400, i
        assert "Google did not accept that address and app password." in r.text
        assert env.row(token)["revoked_at"] is None
    r = _post(client, token)
    assert r.status_code == 404 and INVALID_TITLE in r.text
    row = env.row(token)
    assert row["revoked_reason"] == "failed_passwords"
    calls = len(env.calls)
    assert calls == links.MAX_FAILED_ATTEMPTS
    assert _post(client, token).status_code == 404
    assert len(env.calls) == calls  # no further login attempts
    events = [e for e in env.events() if e["event"] == "gmail_credential_link_password_rejected"]
    assert [e["revoked"] for e in events] == [False] * (links.MAX_FAILED_ATTEMPTS - 1) + [True]
    assert all(set(e) == {"ts", "event", "link_id", "revoked"} for e in events)
    assert not env.config_path.exists()


def test_connection_errors_count_toward_attempt_cap(env: Env) -> None:
    token = env.new_token()
    env.result = UNREACHABLE
    client = env.client()
    for i in range(links.MAX_ATTEMPTS - 1):
        r = _post(client, token)
        assert r.status_code == 503, i
        assert "findajob could not reach Gmail just now. Wait a few minutes and try again." in r.text
    r = _post(client, token)
    assert r.status_code == 404 and INVALID_TITLE in r.text
    assert env.row(token)["revoked_reason"] == "attempt_limit"
    assert len(env.calls) == links.MAX_ATTEMPTS
    assert _post(client, token).status_code == 404
    assert len(env.calls) == links.MAX_ATTEMPTS
    assert env.row(token)["failed_attempts"] == 0


def test_bad_format_does_not_touch_link(env: Env) -> None:
    token = env.new_token()
    before = env.row(token)
    client = env.client()
    r = _post(client, token, pw="tooshort")
    assert r.status_code == 400
    assert "The app password is 16 letters. Spaces don't count." in r.text.replace("&#39;", "'")
    assert _post(client, token, address="no-at-sign").status_code == 400
    assert env.row(token) == before
    assert env.calls == []


def test_password_with_spaces_and_newline_accepted(env: Env) -> None:
    token = env.new_token()
    r = _post(env.client(), token, pw="abcd abcd\nabcd abcd ")
    assert r.status_code == 200
    assert env.calls == [(ADDRESS, PASSWORD, SENDERS)]
    cfg = gmail_imap.load_config()
    assert cfg is not None and cfg.app_password == PASSWORD


def test_address_with_quote_rejected(env: Env) -> None:
    token = env.new_token()
    r = _post(env.client(), token, address='ow"ner@example.com')
    assert r.status_code == 400
    assert "Enter a valid email address." in r.text
    assert env.calls == []
    assert env.row(token)["attempts"] == 0


def test_missing_form_fields_render_form_not_422(env: Env) -> None:
    token = env.new_token()
    client = env.client()
    # A browser always labels a form post; the gate refuses an unlabelled one with 415 first.
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    for r in (
        client.post(f"/gmail-link/{token}", headers=form),
        client.post(f"/gmail-link/{token}", content=b"", headers=form),
    ):
        assert r.status_code == 400
        assert "Enter a valid email address." in r.text
        assert "<form" in r.text
    r = client.post(f"/gmail-link/{token}", data={"address": ADDRESS})
    assert r.status_code == 400
    assert "Enter the app password." in r.text
    assert "The app password is 16 letters." not in r.text
    assert env.calls == []


def test_form_error_does_not_echo_the_password(env: Env) -> None:
    token = env.new_token()
    env.result = REJECTED
    r = _post(env.client(), token)
    assert PASSWORD not in r.text
    assert token not in r.text


def test_save_failure_after_consume_shows_save_failed_page(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    token = env.new_token()

    def broken(_cfg: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(gmail_imap, "save_config", broken)
    client = env.client()
    r = _post(client, token)
    assert r.status_code == 500
    text = r.text.replace("&#39;", "'")
    assert "Gmail was not connected" in text
    assert "Google accepted your app password, but findajob could not save it. This link no longer works." in text
    assert env.row(token)["used_at"] is not None
    events = env.events()
    assert [e["event"] for e in events] == ["gmail_credential_link_save_failed"]
    assert set(events[0]) == {"ts", "event", "link_id"}
    assert PASSWORD not in env.log_path.read_text() and "disk full" not in env.log_path.read_text()
    assert _post(client, token).status_code == 404


def test_event_log_failure_does_not_turn_success_into_error(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    token = env.new_token()

    def boom(*a: object, **k: object) -> None:
        raise OSError("log volume is full")

    monkeypatch.setattr(audit, "log_event", boom)
    monkeypatch.setattr("findajob.web.routes.gmail_link.log_event", boom)
    r = _post(env.client(), token)
    assert r.status_code == 200
    assert "Gmail is connected" in r.text


def test_cross_site_post_rejected_and_link_untouched(env: Env) -> None:
    token = env.new_token()
    before = env.row(token)
    r = _post(env.client(), token, headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    assert env.row(token) == before
    assert env.calls == []
    assert not env.config_path.exists()


def test_same_origin_post_passes_cross_site_check(env: Env) -> None:
    token = env.new_token()
    r = _post(env.client(), token, headers={"Sec-Fetch-Site": "same-origin"})
    assert r.status_code == 200
    assert "Gmail is connected" in r.text


def test_post_with_real_origin_and_no_fetch_metadata_passes(env: Env) -> None:
    # A browser without Sec-Fetch-Site (Safari before 16.4) falls to the Origin check. The
    # page's referrer policy must leave the real Origin on its own form post, not "null".
    token = env.new_token()
    r = _post(env.client(), token, headers={"Origin": "https://testserver"})
    assert r.status_code == 200
    assert "Gmail is connected" in r.text
    assert env.row(token)["used_at"] is not None


def test_post_with_null_origin_and_no_fetch_metadata_is_refused(env: Env) -> None:
    token = env.new_token()
    before = env.row(token)
    r = _post(env.client(), token, headers={"Origin": "null"})
    assert r.status_code == 403
    assert env.row(token) == before


def test_non_ascii_address_rejected_without_claiming_an_attempt(env: Env) -> None:
    token = env.new_token()
    r = _post(env.client(), token, address="ow\u00e9ner@example.com")
    assert r.status_code == 400
    assert "Enter a valid email address." in r.text
    assert env.calls == []
    assert env.row(token)["attempts"] == 0


def test_non_ascii_password_rejected_without_claiming_an_attempt(env: Env) -> None:
    token = env.new_token()
    r = _post(env.client(), token, pw="abcdabcdabcdabc\u00e9")
    assert r.status_code == 400
    assert "The app password is 16 letters." in r.text.replace("&#39;", "'")
    assert env.calls == []
    assert env.row(token)["attempts"] == 0


def test_address_with_apostrophe_is_accepted(env: Env) -> None:
    token = env.new_token()
    r = _post(env.client(), token, address="o'brien@example.com")
    assert r.status_code == 200
    assert env.calls == [("o'brien@example.com", PASSWORD, SENDERS)]
