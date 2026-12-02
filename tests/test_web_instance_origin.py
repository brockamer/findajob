"""``findajob.web.instance_origin``: the one rule for the address this instance is reached at (#1077)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from findajob.web.instance_origin import InstanceOrigin, instance_origin


@pytest.fixture
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("FINDAJOB_WEB_URL", raising=False)
    (tmp_path / "data").mkdir()
    return tmp_path


def _client(base: Path, scheme: str = "http") -> TestClient:
    app = FastAPI()
    app.state.base_root = base

    @app.get("/probe")
    def probe(request: Request) -> dict[str, object]:
        found = instance_origin(request)
        return {"origin": found.origin, "configured": found.configured}

    return TestClient(app, base_url=f"{scheme}://testserver")


def _probe(client: TestClient, **headers: str) -> InstanceOrigin:
    body = client.get("/probe", headers=headers).json()
    return InstanceOrigin(origin=body["origin"], configured=body["configured"])


def test_configured_web_url_wins(base: Path) -> None:
    (base / "data" / ".env").write_text("FINDAJOB_WEB_URL=https://jobs.example.org/\n")
    found = _probe(_client(base), **{"X-Forwarded-Host": "other.example.com"})
    assert found.origin == "https://jobs.example.org"


def test_configured_value_keeps_path_prefix(base: Path) -> None:
    (base / "data" / ".env").write_text("FINDAJOB_WEB_URL=https://example.org/findajob/\n")
    assert _probe(_client(base)).origin == "https://example.org/findajob"


def test_first_plain_forwarded_host_used(base: Path) -> None:
    found = _probe(_client(base), **{"X-Forwarded-Host": "jobs.example.test, internal:8000"})
    assert found.origin == "http://jobs.example.test"


def test_forwarded_host_with_path_or_query_ignored(base: Path) -> None:
    for bad in ("evil.test/x?y=1", "evil.test/x", "evil.test?y=1", "user@evil.test"):
        found = _probe(_client(base), **{"X-Forwarded-Host": bad})
        assert found.origin == "http://testserver", bad


def test_scheme_follows_request(base: Path) -> None:
    found = _probe(_client(base, "https"), **{"X-Forwarded-Host": "jobs.example.test:8443"})
    assert found.origin == "https://jobs.example.test:8443"


def test_configured_flag(base: Path) -> None:
    assert _probe(_client(base)).configured is False
    assert _probe(_client(base), **{"X-Forwarded-Host": "jobs.example.test"}).configured is False
    (base / "data" / ".env").write_text("FINDAJOB_WEB_URL=https://jobs.example.org\n")
    assert _probe(_client(base)).configured is True
