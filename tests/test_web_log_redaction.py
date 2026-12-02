"""The Gmail setup-link token never reaches a log line (#1077).

Four sites record a request path: the uvicorn access log, the cross-site warning, the
restore-gate warning and the ``http_5xx`` event. Each must show ``<redacted>`` in place
of the token.
"""

from __future__ import annotations

import base64
import json
import logging
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from findajob import audit
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from findajob.web.log_redaction import LinkTokenRedactor, redact_link_path
from tests.conftest import init_test_db

TOKEN = "abcdabcdabcdabcd"
LINK = f"/gmail-link/{TOKEN}"
USER, PASS = "admin", "correct-horse-9"


def _auth() -> dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"{USER}:{PASS}".encode()).decode()}


def _app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FINDAJOB_AUTH_USER", USER)
    monkeypatch.setenv("FINDAJOB_AUTH_PASS", PASS)
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    (tmp_path / "companies").mkdir()
    (tmp_path / "logs").mkdir()
    (tmp_path / "data").mkdir(exist_ok=True)
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "logs" / "pipeline.jsonl"))
    mark_complete(tmp_path)
    return create_app(companies_root=tmp_path / "companies", db_path=db, base_root=tmp_path)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (LINK, "/gmail-link/<redacted>"),
        (f"{LINK}?x=1&y=2", "/gmail-link/<redacted>?x=1&y=2"),
        (f"{LINK}/boom", "/gmail-link/<redacted>/boom"),
        (f"{LINK}#frag", "/gmail-link/<redacted>#frag"),
        ("/board/trigger-triage", "/board/trigger-triage"),
        ("/gmail-link/", "/gmail-link/"),
        ("", ""),
    ],
)
def test_redact_link_path_variants(path: str, expected: str) -> None:
    assert redact_link_path(path) == expected


def test_access_record_is_redacted() -> None:
    # uvicorn: '%s - "%s %s HTTP/%s" %d' with the path plus query as the third argument.
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1234", "GET", f"{LINK}?a=b", "1.1", 200),
        None,
    )
    assert LinkTokenRedactor().filter(record) is True
    line = record.getMessage()
    assert TOKEN not in line
    assert '"GET /gmail-link/<redacted>?a=b HTTP/1.1" 200' in line


def test_redactor_leaves_other_records_alone() -> None:
    plain = logging.LogRecord("x", logging.INFO, __file__, 1, "n=%d s=%s none=%s", (3, "/board/", None), None)
    LinkTokenRedactor().filter(plain)
    assert plain.args == (3, "/board/", None)
    assert plain.getMessage() == "n=3 s=/board/ none=None"
    bare = logging.LogRecord("x", logging.INFO, __file__, 1, f"no args {LINK}", None, None)
    LinkTokenRedactor().filter(bare)
    assert bare.getMessage() == "no args /gmail-link/<redacted>"


def test_create_app_installs_redactor_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    access = logging.getLogger("uvicorn.access")
    for f in [f for f in access.filters if isinstance(f, LinkTokenRedactor)]:
        access.removeFilter(f)
    _app(tmp_path, monkeypatch)
    (tmp_path / "second").mkdir()
    _app(tmp_path / "second", monkeypatch)
    assert len([f for f in access.filters if isinstance(f, LinkTokenRedactor)]) == 1


def test_cross_site_warning_redacts_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = TestClient(_app(tmp_path, monkeypatch), follow_redirects=False)
    with caplog.at_level(logging.WARNING, logger="findajob.web.middleware.cross_site"):
        # A real form body: the link path refuses a POST that is not a small urlencoded
        # form (411/413/415) before the cross-site check runs.
        resp = client.post(LINK, data={"address": "x"}, headers={**_auth(), "Origin": "https://evil.example"})
    assert resp.status_code == 403
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "cross-site request rejected" in text
    assert "/gmail-link/<redacted>" in text
    assert TOKEN not in text


def test_restore_gate_warning_redacts_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    app = _app(tmp_path, monkeypatch)
    client = TestClient(app, follow_redirects=False)
    app.state.restore_gate.active = True
    with caplog.at_level(logging.WARNING, logger="findajob.web.middleware.restore_gate"):
        resp = client.get(LINK, headers=_auth())
    assert resp.status_code == 503
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "request refused during restore" in text
    assert "/gmail-link/<redacted>" in text
    assert TOKEN not in text


def test_http_5xx_event_redacts_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(tmp_path, monkeypatch)

    @app.get("/gmail-link/{token}/boom")
    async def _boom(token: str) -> None:
        raise HTTPException(status_code=500, detail="boom")

    client = TestClient(app, follow_redirects=False)
    resp = client.get(f"{LINK}/boom", headers=_auth())
    assert resp.status_code == 500
    raw = (tmp_path / "logs" / "pipeline.jsonl").read_text()
    assert TOKEN not in raw
    events = [json.loads(line) for line in raw.splitlines() if line.strip()]
    five = [e for e in events if e.get("event") == "http_5xx"]
    assert five, events
    assert five[-1]["path"] == "/gmail-link/<redacted>/boom"
