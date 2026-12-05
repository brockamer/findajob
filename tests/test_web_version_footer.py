"""Every classic page shows the version it runs in a footer (#1061, M1 done-test).

The redesigned layout has no footer (#1406): its pages show the version on /about/ (tests/test_web_about.py).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from tests.conftest import init_test_db


def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.delenv("FINDAJOB_AUTH_USER", raising=False)
    monkeypatch.delenv("FINDAJOB_AUTH_PASS", raising=False)
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    (tmp_path / "companies").mkdir()
    mark_complete(tmp_path)
    app = create_app(companies_root=tmp_path / "companies", db_path=db, base_root=tmp_path)
    return TestClient(app, follow_redirects=True)


@pytest.mark.parametrize("path", ["/docs/", "/settings/timezone/", "/ingest/"])
def test_page_footer_shows_running_version(tmp_path, monkeypatch, path):
    monkeypatch.setattr("findajob.web.app.findajob_version", lambda: "9.8.7")
    resp = _client(tmp_path, monkeypatch).get(path)
    assert resp.status_code == 200
    assert '<footer data-testid="app-version"' in resp.text
    assert "findajob v9.8.7" in resp.text


def test_footer_says_unknown_plainly(tmp_path, monkeypatch):
    monkeypatch.setattr("findajob.web.app.findajob_version", lambda: "unknown")
    resp = _client(tmp_path, monkeypatch).get("/docs/")
    assert "findajob version unknown" in resp.text
    assert "findajob vunknown" not in resp.text
