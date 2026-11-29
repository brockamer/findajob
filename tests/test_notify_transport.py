"""What `send()` puts on the wire, checked against a real local HTTP server.

A mock of the POST call only shows what a dict held. These tests run the real
`_post` against a server on 127.0.0.1 and read the request it received: one
header per field, UTF-8 bytes as sent, and the body exactly as given.
"""

from __future__ import annotations

import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from findajob.notifications import ntfy

# Captured at import, before the autouse conftest fixture swaps `_post` out.
_REAL_POST = ntfy._post


class _Recorder(BaseHTTPRequestHandler):
    received: list[dict] = []
    # Path → Location for paths that answer 302 instead of 200.
    redirects: dict[str, str] = {}

    def _record(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        _Recorder.received.append(
            {
                "method": self.command,
                "path": self.path,
                "headers": self.headers,
                "body": self.rfile.read(length),
            }
        )
        if self.path in _Recorder.redirects:
            self.send_response(302)
            self.send_header("Location", _Recorder.redirects[self.path])
        else:
            self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802 - http.server naming
        self._record()

    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        self._record()

    def log_message(self, *args) -> None:
        pass


def _wire(value: str) -> str:
    """http.server decodes header bytes as Latin-1; undo that to compare UTF-8 text."""
    return value.encode("latin-1").decode("utf-8")


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db = tmp_path / "pipeline.db"
    conn = sqlite3.connect(db)
    conn.execute(
        """
        CREATE TABLE notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sent_at TEXT NOT NULL DEFAULT (datetime('now')),
            kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
            priority TEXT NOT NULL DEFAULT 'default', tags TEXT,
            delivery_status TEXT NOT NULL DEFAULT 'sent', delivery_error TEXT,
            cta_url TEXT, read_at TEXT
        )
        """
    )
    conn.commit()
    conn.close()

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    _Recorder.received = []
    _Recorder.redirects = {}

    monkeypatch.setattr(ntfy, "DB_PATH", str(db))
    monkeypatch.setenv("NTFY_TOPIC", "test-topic")
    monkeypatch.setattr(ntfy, "load_env", lambda: {})
    ntfy._runtime.cache_clear()
    monkeypatch.setattr(ntfy, "_post", _REAL_POST)
    monkeypatch.setattr(ntfy, "_ntfy_url", lambda: f"http://127.0.0.1:{httpd.server_port}/test-topic")
    yield db, _Recorder.received, httpd.server_port
    httpd.shutdown()
    httpd.server_close()
    ntfy._runtime.cache_clear()


def _status(db: Path) -> str:
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT delivery_status FROM notifications").fetchone()[0]
    finally:
        conn.close()


def test_real_post_is_the_module_function():
    assert _REAL_POST.__module__ == "findajob.notifications.ntfy"
    assert _REAL_POST.__name__ == "_post"


def test_newline_in_title_sends_one_title_header(server):
    db, received, _port = server
    ntfy.send("Job at Acme\r\nX-Injected: yes", "body", kind="prep_briefing_ready")

    assert len(received) == 1
    headers = received[0]["headers"]
    assert headers.get_all("Title") == ["Job at Acme  X-Injected: yes"]
    assert headers.get("X-Injected") is None
    assert _status(db) == "sent"


def test_leading_and_trailing_control_characters_are_trimmed(server):
    db, received, _port = server
    ntfy.send("\n\tDrafts ready\n", "body", priority="high\n", tags="memo\r", kind="prep_drafts_ready")

    headers = received[0]["headers"]
    assert headers.get_all("Title") == ["Drafts ready"]
    assert headers.get_all("Priority") == ["high"]
    assert headers.get_all("Tags") == ["memo"]
    assert _status(db) == "sent"


def test_non_ascii_title_arrives_as_utf8(server):
    _db, received, _port = server
    title = "Café Systems — Director 🚀"
    ntfy.send(title, "body", kind="prep_briefing_ready")

    assert _wire(received[0]["headers"]["Title"]) == title


def test_body_is_sent_verbatim(server):
    _db, received, _port = server
    body = "@/etc/hostname\nline two über"
    ntfy.send("t", body, kind="send_raw")

    req = received[0]
    assert req["body"] == body.encode("utf-8")
    assert req["path"] == "/test-topic"
    assert req["headers"]["Content-Type"] == "text/plain; charset=utf-8"


def test_redirect_is_not_followed_and_counts_as_failed(server):
    """A 3xx must not be chased: requests would replay it as a GET that publishes nothing."""
    db, received, port = server
    _Recorder.redirects["/test-topic"] = f"http://127.0.0.1:{port}/elsewhere"
    ntfy.send("t", "body", kind="send_raw")

    assert [(r["method"], r["path"]) for r in received] == [("POST", "/test-topic")]
    assert _status(db) == "failed"
    conn = sqlite3.connect(db)
    try:
        err = conn.execute("SELECT delivery_error FROM notifications").fetchone()[0]
    finally:
        conn.close()
    assert err == "ntfy returned HTTP 302"
