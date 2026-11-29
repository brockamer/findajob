"""Where the web gate reads its sign-in pair at start-up, and what it does with each source.

The pair can live in ``data/.env`` (the onboarding step writes it there) and in the
process environment. The gate, ``is_auth_configured`` and ``verify_auth`` all resolve it
with ``findajob.web.auth_env.resolve_auth_pair``: a complete pair in ``data/.env`` first,
then a complete pair in the environment, each source taken whole.
"""

from __future__ import annotations

import base64
import os
import sqlite3
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob.onboarding import mark_complete
from findajob.web import verify_auth
from findajob.web.app import create_app
from findajob.web.auth_env import is_auth_configured, resolve_auth_pair, write_auth_credentials

_KEYS = ("FINDAJOB_AUTH_USER", "FINDAJOB_AUTH_PASS")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Start with no pair in the environment and restore it afterwards.

    write_auth_credentials and load_env write os.environ directly. Setting each key
    through monkeypatch first records the original state, so teardown undoes those
    direct writes too.
    """
    for key in _KEYS:
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)
    yield


def _basic(user: str, pw: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode("ascii")


def _write_env(base_root: Path, text: str) -> None:
    (base_root / "data").mkdir(exist_ok=True)
    (base_root / "data" / ".env").write_text(text, encoding="utf-8")


def _client(base_root: Path) -> TestClient:
    db = base_root / "pipeline.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS jobs (id TEXT, fingerprint TEXT, title TEXT, company TEXT, "
        "stage TEXT, fit_score REAL, created_at TEXT, stage_updated TEXT)"
    )
    conn.commit()
    conn.close()
    companies = base_root / "companies"
    companies.mkdir(exist_ok=True)
    mark_complete(base_root)
    app = create_app(companies_root=companies, db_path=db, base_root=base_root)
    return TestClient(app, follow_redirects=False)


def _assert_gate(client: TestClient, user: str, pw: str) -> None:
    assert client.get("/").status_code == 401
    assert client.get("/", headers={"Authorization": _basic(user, "wrong-password")}).status_code == 401
    ok = client.get("/", headers={"Authorization": _basic(user, pw)})
    assert ok.status_code not in (401, 503)


# --- start-up reads data/.env -------------------------------------------------


def test_pair_only_in_env_file_is_enforced_at_startup(tmp_path: Path) -> None:
    _write_env(tmp_path, "FINDAJOB_AUTH_USER=admin\nFINDAJOB_AUTH_PASS=correct-horse-9\n")
    client = _client(tmp_path)
    _assert_gate(client, "admin", "correct-horse-9")
    assert client.app.state.setup_token == ""  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "password",
    ["plain-password", 'mid"quote1', "has#hash12", "a=b=c=d=e", "dollar$sign1", "inner space 1"],
)
def test_pair_saved_by_onboarding_writer_is_enforced_by_a_fresh_process(tmp_path: Path, password: str) -> None:
    write_auth_credentials(tmp_path, "operator", password)
    # A fresh process: the environment holds nothing the writer put there.
    for key in _KEYS:
        os.environ.pop(key, None)
    client = _client(tmp_path)
    _assert_gate(client, "operator", password)


def test_quoted_values_in_env_file_read_like_load_env(tmp_path: Path) -> None:
    _write_env(tmp_path, "# comment\nFINDAJOB_AUTH_USER=\"admin\"\nFINDAJOB_AUTH_PASS='quoted-pass-1'\n")
    _assert_gate(_client(tmp_path), "admin", "quoted-pass-1")


def test_last_definition_in_env_file_wins(tmp_path: Path) -> None:
    _write_env(
        tmp_path,
        "FINDAJOB_AUTH_USER=admin\nFINDAJOB_AUTH_PASS=old-password-1\nFINDAJOB_AUTH_PASS=new-password-1\n",
    )
    _assert_gate(_client(tmp_path), "admin", "new-password-1")


# --- precedence ---------------------------------------------------------------


def test_env_file_pair_takes_precedence_over_environment_pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINDAJOB_AUTH_USER", "env-user")
    monkeypatch.setenv("FINDAJOB_AUTH_PASS", "env-password-1")
    _write_env(tmp_path, "FINDAJOB_AUTH_USER=file-user\nFINDAJOB_AUTH_PASS=file-password-1\n")
    client = _client(tmp_path)
    _assert_gate(client, "file-user", "file-password-1")
    assert client.get("/", headers={"Authorization": _basic("env-user", "env-password-1")}).status_code == 401


def test_half_pair_in_env_file_falls_back_to_environment_pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINDAJOB_AUTH_USER", "env-user")
    monkeypatch.setenv("FINDAJOB_AUTH_PASS", "env-password-1")
    _write_env(tmp_path, "FINDAJOB_AUTH_USER=file-user\n")
    _assert_gate(_client(tmp_path), "env-user", "env-password-1")


def test_half_pairs_from_two_sources_are_never_combined(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINDAJOB_AUTH_USER", "env-user")
    _write_env(tmp_path, "FINDAJOB_AUTH_PASS=file-password-1\n")
    pair = resolve_auth_pair(tmp_path)
    assert not pair.complete
    client = _client(tmp_path)
    assert client.get("/").status_code != 401
    assert client.app.state.setup_token  # type: ignore[attr-defined]


def test_no_env_file_and_no_environment_leaves_gate_open_with_setup_token(tmp_path: Path) -> None:
    client = _client(tmp_path)
    assert client.get("/").status_code != 401
    assert client.app.state.setup_token  # type: ignore[attr-defined]
    assert not is_auth_configured(tmp_path)


# --- data/.env present but unreadable -----------------------------------------


def test_unreadable_env_file_without_environment_pair_refuses_requests(tmp_path: Path) -> None:
    (tmp_path / "data" / ".env").mkdir(parents=True)  # exists, cannot be read as a file
    client = _client(tmp_path)
    assert client.get("/").status_code == 503
    assert client.get("/board/dashboard").status_code == 503
    assert client.get("/healthz").status_code == 200
    assert client.app.state.setup_token == ""  # type: ignore[attr-defined]
    assert is_auth_configured(tmp_path)


def test_unreadable_env_file_with_environment_pair_enforces_that_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FINDAJOB_AUTH_USER", "env-user")
    monkeypatch.setenv("FINDAJOB_AUTH_PASS", "env-password-1")
    (tmp_path / "data" / ".env").mkdir(parents=True)
    _assert_gate(_client(tmp_path), "env-user", "env-password-1")


def test_is_auth_configured_reads_env_file_like_the_gate(tmp_path: Path) -> None:
    _write_env(tmp_path, "FINDAJOB_AUTH_USER=''\nFINDAJOB_AUTH_PASS=x\n")
    assert not is_auth_configured(tmp_path)
    _write_env(tmp_path, "FINDAJOB_AUTH_USER=admin\nFINDAJOB_AUTH_PASS=x\n")
    assert is_auth_configured(tmp_path)


# --- verify_auth uses the same rule -------------------------------------------


class _FakeResponse:
    def __init__(self, status: int, headers: dict[str, str]) -> None:
        self.status = status
        self.headers = headers


def _record_probes(monkeypatch: pytest.MonkeyPatch, responses: list[_FakeResponse]) -> list[dict[str, str]]:
    seen: list[dict[str, str]] = []

    def fake_urlopen(req: urllib.request.Request, timeout: float) -> _FakeResponse:
        seen.append(dict(req.header_items()))
        return responses[len(seen) - 1]

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return seen


@pytest.fixture
def state_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr("findajob.paths.BASE", str(tmp_path))
    monkeypatch.delenv("FINDAJOB_INTERNAL_PORT", raising=False)
    return tmp_path


def test_verify_auth_fails_when_live_process_answers_anonymous_request(
    state_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_env(state_root, "FINDAJOB_AUTH_USER=admin\nFINDAJOB_AUTH_PASS=correct-horse-9\n")
    _record_probes(monkeypatch, [_FakeResponse(200, {})])
    assert verify_auth.main() == 3


def test_verify_auth_fails_when_live_process_refuses_with_503(
    state_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_env(state_root, "FINDAJOB_AUTH_USER=admin\nFINDAJOB_AUTH_PASS=correct-horse-9\n")
    _record_probes(monkeypatch, [_FakeResponse(503, {})])
    assert verify_auth.main() == 3


def test_verify_auth_probes_with_the_pair_the_process_enforces(
    state_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FINDAJOB_AUTH_USER", "env-user")
    monkeypatch.setenv("FINDAJOB_AUTH_PASS", "env-password-1")
    _write_env(state_root, "FINDAJOB_AUTH_USER=file-user\nFINDAJOB_AUTH_PASS=file-password-1\n")
    seen = _record_probes(
        monkeypatch,
        [_FakeResponse(401, {"WWW-Authenticate": 'Basic realm="findajob"'}), _FakeResponse(200, {})],
    )
    assert verify_auth.main() == 0
    assert seen[1]["Authorization"] == _basic("file-user", "file-password-1")


def test_verify_auth_reports_unreadable_env_file_without_environment_pair(
    state_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (state_root / "data" / ".env").mkdir(parents=True)
    _record_probes(monkeypatch, [])
    assert verify_auth.main() == 2
    assert "could not be read" in capsys.readouterr().err
