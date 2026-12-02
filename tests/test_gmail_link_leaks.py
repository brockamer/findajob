"""#1077 Task 10 - the setup-link token and the app password leak nowhere.

One end-to-end run through the real app: the operator creates a link through the panel,
the mailbox owner opens it, gets turned away, hits a connection error and finally
connects. Afterwards neither the token nor the password may appear in any captured log
line, in stdout or stderr, or in any file under the instance root except
``config/gmail.json`` (the one place the password belongs). Gmail is never contacted.
"""

from __future__ import annotations

import base64
import logging
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import gmail_credential_links as links
from findajob import gmail_imap
from tests.test_gmail_link_routes import ADDRESS, REJECTED, SENDERS, UNREACHABLE, Env

TYPED_PASSWORD = "wxyz wxyz wxyz wxyz"
NORMALISED_PASSWORD = "wxyzwxyzwxyzwxyz"
_URL_RE = re.compile(r"https?://[^\"'<>\s]+/gmail-link/([A-Za-z0-9_-]+)")
_USER, _PASS = "admin", "correct-horse-9"


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    monkeypatch.setenv("FINDAJOB_AUTH_USER", _USER)
    monkeypatch.setenv("FINDAJOB_AUTH_PASS", _PASS)
    monkeypatch.delenv(links.ALLOW_HTTP_ENV, raising=False)
    return Env(tmp_path, monkeypatch)


@pytest.fixture(autouse=True)
def _quiet_test_client() -> Iterator[None]:
    """The test client is the browser here: httpx logs every URL it requests, token included.

    That line belongs to the harness, not the app, so keep it out of the capture.
    """
    loggers = [logging.getLogger(name) for name in ("httpx", "httpcore")]
    levels = [lg.level for lg in loggers]
    for lg in loggers:
        lg.setLevel(logging.WARNING)
    yield
    for lg, level in zip(loggers, levels, strict=True):
        lg.setLevel(level)


def _operator(env: Env) -> TestClient:
    basic = base64.b64encode(f"{_USER}:{_PASS}".encode()).decode()
    return env.client(headers={"Authorization": f"Basic {basic}", "HX-Request": "true"})


def _post(client: TestClient, token: str):
    return client.post(f"/gmail-link/{token}", data={"address": ADDRESS, "app_password": TYPED_PASSWORD})


def test_password_and_token_leak_nowhere(
    env: Env, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG)

    # Create the link through the operator panel, so the creation path is covered too.
    created = _operator(env).post(
        "/config/gmail/link", data={"sender_allowlist": "\n".join(SENDERS), "ttl_hours": "72"}
    )
    assert created.status_code == 200
    match = _URL_RE.search(created.text)
    assert match is not None
    token = match.group(1)
    assert len(token) >= 32

    # The access-log path: one record for the link, through the logger the redactor guards.
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1234", "POST", f"/gmail-link/{token}", "1.1", 200),
        None,
    )
    logging.getLogger("uvicorn.access").handle(record)
    assert "/gmail-link/<redacted>" in caplog.text  # the record reached the capture, redacted

    # The owner's side: a GET, a rejected password, a connection error, then success.
    owner = env.client()
    assert owner.get(f"/gmail-link/{token}").status_code == 200

    env.result = REJECTED
    assert _post(owner, token).status_code == 400
    assert env.row(token)["used_at"] is None

    env.result = UNREACHABLE
    assert _post(owner, token).status_code == 503
    assert env.row(token)["used_at"] is None

    env.result = gmail_imap.TestResult.SUCCESS
    done = _post(owner, token)
    assert done.status_code == 200 and "Gmail is connected" in done.text
    assert env.row(token)["used_at"] is not None
    assert [c[1] for c in env.calls] == [NORMALISED_PASSWORD] * 3  # the password did travel

    secrets = {
        "token": token.encode(),
        "typed password": TYPED_PASSWORD.encode(),
        "normalised password": NORMALISED_PASSWORD.encode(),
    }

    # Positive control: the one file that may hold the password does hold it.
    assert NORMALISED_PASSWORD.encode() in env.config_path.read_bytes()

    # Logs and process output.
    out = capsys.readouterr()
    for label, needle in secrets.items():
        text = needle.decode()
        assert text not in caplog.text, f"{label} in a log line"
        assert text not in out.out + out.err, f"{label} in stdout or stderr"

    # Every file under the instance root except config/gmail.json, the database and its
    # write-ahead log included. The database holds only the token's SHA-256.
    scanned: list[str] = []
    for path in sorted(env.tmp_path.rglob("*")):
        if not path.is_file() or path == env.config_path:
            continue
        data = path.read_bytes()
        scanned.append(path.name)
        for label, needle in secrets.items():
            assert needle not in data, f"{label} found in {path.relative_to(env.tmp_path)}"
    assert "pipeline.db" in scanned and "pipeline.jsonl" in scanned  # the walk is not vacuous

    # The audit log records the use, and never the address.
    audit_text = env.log_path.read_text()
    assert ADDRESS not in audit_text
    assert "gmail_credential_link_used" in [e["event"] for e in env.events()]
