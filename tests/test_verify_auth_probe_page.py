"""The page ``verify_auth`` requests must stay behind the sign-in, and stay cheap (#1593).

``verify_auth`` proves the live gate by requesting one page. If that page were ever
public, the check would prove nothing about the others, so these tests run it against
the real app and its real middleware.
"""

from __future__ import annotations

import sqlite3
import urllib.request
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import openrouter_credits
from findajob.onboarding import mark_complete
from findajob.web import auth, verify_auth
from findajob.web.app import create_app


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """The real app with a pair in force. ``verify_auth``'s requests go to it."""
    monkeypatch.setattr("findajob.paths.BASE", str(tmp_path))
    monkeypatch.setattr("findajob.paths.load_env", lambda *a, **k: {})
    monkeypatch.setenv("FINDAJOB_AUTH_USER", "tester")
    monkeypatch.setenv("FINDAJOB_AUTH_PASS", "s3cret")
    companies = tmp_path / "companies"
    companies.mkdir()
    mark_complete(tmp_path)
    app = create_app(companies_root=companies, db_path=tmp_path / "pipeline.db", base_root=tmp_path)
    test_client = TestClient(app)

    def probe(headers: dict[str, str]) -> tuple[int, dict[str, str]]:
        response = test_client.get(verify_auth.PROBE_PATH, headers=headers, follow_redirects=False)
        return response.status_code, dict(response.headers)

    monkeypatch.setattr(verify_auth, "_probe", probe)
    return test_client


def test_probe_page_is_on_no_exemption_from_the_sign_in() -> None:
    assert not auth._is_allowlisted(verify_auth.PROBE_PATH)
    assert auth._LINK_PATH_RE.fullmatch(verify_auth.PROBE_PATH) is None


def test_healthy_gate_passes_against_the_real_app(client: TestClient) -> None:
    anonymous = client.get(verify_auth.PROBE_PATH, follow_redirects=False)
    assert anonymous.status_code == 401
    assert anonymous.headers["www-authenticate"].lower().startswith("basic")
    assert verify_auth.main() == 0


def test_a_public_probe_page_fails_the_check(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    public = auth._ALLOWLIST_EXACT | {verify_auth.PROBE_PATH}
    monkeypatch.setattr(auth, "_ALLOWLIST_EXACT", public)
    assert verify_auth.main() == 3


def test_probe_page_reads_no_database_and_calls_no_service(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    used: list[str] = []

    def refuse(what: str):
        def _refuse(*_args: object, **_kwargs: object) -> None:
            used.append(what)
            raise AssertionError(f"the probe page used {what}")

        return _refuse

    # With no key the credit lookup returns before it calls out, which would hide a new call.
    monkeypatch.setenv("OPENROUTER_API_KEY", "not-a-real-key")
    openrouter_credits.reset_cache_for_tests()
    monkeypatch.setattr(sqlite3, "connect", refuse("the database"))
    monkeypatch.setattr(urllib.request, "urlopen", refuse("the network"))
    assert verify_auth.main() == 0
    assert used == []
