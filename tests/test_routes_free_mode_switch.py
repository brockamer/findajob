"""The free-mode switch (#1355): the privacy label first, the flag only on confirm.

``GET /settings/free-mode/`` shows the label. ``POST /on`` writes the flag only
when ``confirm=1``. ``POST /off`` is "Switch back to paid models": it clears the
flag and any pause. ``next`` is mapped, never redirected to as given. Model ids
are fake (``vendorx/...``); nothing calls OpenRouter.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import findajob.paths
from findajob import audit
from findajob.llm import free_mode, model_resolver
from findajob.llm.model_resolver import FREE_MODE_REQUIRED_ROLES, free_mode_enabled, resolve
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from tests.conftest import init_test_db

LABEL = "Free models may keep or learn from what you send them, and they stop after a daily limit."
HEADING = "Use free models"
OFF_BUTTON = "Switch back to paid models"
FREE_ID = "vendorx/model-a:free"
PAID_ID = "vendorx/paid-model"
OVERRIDE_ID = "vendorx/chosen-by-operator"
EVIL = "https://evil.example"


class Env:
    def __init__(self, base: Path, client: TestClient) -> None:
        self.base = base
        self.config = base / "config"
        self.client = client

    @property
    def flag_file(self) -> Path:
        return model_resolver.free_mode_path(self.config)

    @property
    def overrides_file(self) -> Path:
        return model_resolver.overrides_path(self.config)

    def lever_rows(self) -> list[tuple[str, str, str]]:
        conn = sqlite3.connect(str(self.base / "pipeline.db"))
        try:
            return conn.execute(
                "SELECT lever, changed_by, change_summary FROM config_changes WHERE lever='free_mode' ORDER BY id"
            ).fetchall()
        finally:
            conn.close()

    def pause(self) -> None:
        free_mode.record_pause(datetime.now(UTC) + timedelta(hours=3), "job_scorer", base=self.base)


def _build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, onboarded: bool = True) -> Env:
    monkeypatch.delenv("FINDAJOB_AUTH_USER", raising=False)
    monkeypatch.delenv("FINDAJOB_AUTH_PASS", raising=False)
    monkeypatch.setattr(findajob.paths, "BASE", str(tmp_path))
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    init_test_db(tmp_path / "pipeline.db")
    (tmp_path / "companies").mkdir()
    (tmp_path / "data").mkdir(exist_ok=True)
    roles = tmp_path / "config" / "roles"
    roles.mkdir(parents=True)
    for role in sorted(FREE_MODE_REQUIRED_ROLES):
        (roles / f"{role}.md").write_text(f"---\nmodel: openrouter:{PAID_ID}\n---\nBODY\n")
    lines = ["free_models:"] + [f"  {role}: {FREE_ID}" for role in sorted(FREE_MODE_REQUIRED_ROLES)]
    (tmp_path / "config" / "free_models.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if onboarded:
        mark_complete(tmp_path)
    # conftest points both file names at ones that never exist; use the real ones so the
    # lever hash (``config/free_mode.yaml``) and the overrides file are the shipped paths.
    monkeypatch.setattr(model_resolver, "FREE_MODE_FILENAME", "free_mode.yaml")
    monkeypatch.setattr(model_resolver, "OVERRIDES_FILENAME", "model_overrides.yaml")
    model_resolver._reset_event_memory()
    app = create_app(companies_root=tmp_path / "companies", db_path=tmp_path / "pipeline.db", base_root=tmp_path)
    return Env(tmp_path, TestClient(app, follow_redirects=False))


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    return _build(tmp_path, monkeypatch)


# ── GET: the label, and nothing written ──────────────────────────────────────


def test_get_shows_heading_label_and_confirm_form_and_writes_nothing(env: Env) -> None:
    resp = env.client.get("/settings/free-mode/?next=models")
    assert resp.status_code == 200
    assert HEADING in resp.text
    assert LABEL in resp.text
    assert 'action="/settings/free-mode/on"' in resp.text
    assert 'name="confirm" value="1"' in resp.text
    assert 'name="next" value="models"' in resp.text
    assert not env.flag_file.exists()
    assert not free_mode_enabled(env.config)
    assert env.lever_rows() == []


def test_get_works_before_onboarding_is_complete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _build(tmp_path, monkeypatch, onboarded=False)
    resp = env.client.get("/settings/free-mode/?next=onboarding")
    assert resp.status_code == 200
    assert LABEL in resp.text
    assert 'name="next" value="onboarding"' in resp.text


def test_get_with_a_hostile_next_renders_the_default_not_the_raw_value(env: Env) -> None:
    resp = env.client.get(f"/settings/free-mode/?next={EVIL}")
    assert resp.status_code == 200
    assert "evil.example" not in resp.text
    assert 'name="next" value="models"' in resp.text


# ── POST /on ─────────────────────────────────────────────────────────────────


def test_on_without_confirm_shows_the_label_and_writes_nothing(env: Env) -> None:
    resp = env.client.post("/settings/free-mode/on", data={"next": "models"})
    assert resp.status_code == 200
    assert LABEL in resp.text
    assert not env.flag_file.exists()
    assert env.lever_rows() == []
    assert resolve("job_scorer", config_dir=env.config).source == "default"


def test_on_with_a_wrong_confirm_value_writes_nothing(env: Env) -> None:
    resp = env.client.post("/settings/free-mode/on", data={"confirm": "0", "next": "models"})
    assert resp.status_code == 200
    assert LABEL in resp.text
    assert not env.flag_file.exists()


def test_on_with_confirm_turns_free_mode_on_and_redirects(env: Env) -> None:
    resp = env.client.post("/settings/free-mode/on", data={"confirm": "1", "next": "models"})
    assert resp.status_code == 303
    assert resp.headers["location"] == "/settings/models/"
    assert free_mode_enabled(env.config)
    resolved = resolve("job_scorer", config_dir=env.config)
    assert resolved.source == "free_mode"
    assert resolved.api_id == FREE_ID


def test_on_records_the_change_with_who_and_what(env: Env) -> None:
    env.client.post("/settings/free-mode/on", data={"confirm": "1", "next": "models"})
    rows = env.lever_rows()
    assert len(rows) == 1
    assert rows[0][0] == "free_mode"
    assert rows[0][1] == "free_mode_switch"
    assert rows[0][2]


def test_a_failed_provenance_write_does_not_fail_the_switch(env: Env) -> None:
    with patch("findajob.web.routes.settings_free_mode.record_lever", side_effect=sqlite3.OperationalError("locked")):
        resp = env.client.post("/settings/free-mode/on", data={"confirm": "1", "next": "models"})
    assert resp.status_code == 303
    assert free_mode_enabled(env.config)
    events = (env.base / "events.jsonl").read_text()
    assert "config_change_record_failed" in events


def test_on_leaves_the_operators_overrides_untouched(env: Env) -> None:
    model_resolver.set_override("job_scorer", OVERRIDE_ID, config_dir=env.config)
    before = env.overrides_file.read_bytes()
    assert OVERRIDE_ID.encode() in before
    env.client.post("/settings/free-mode/on", data={"confirm": "1", "next": "models"})
    assert env.overrides_file.read_bytes() == before
    env.client.post("/settings/free-mode/off", data={"next": "models"})
    assert env.overrides_file.read_bytes() == before


# ── POST /off ────────────────────────────────────────────────────────────────


def test_off_clears_the_flag_and_the_pause_and_redirects(env: Env) -> None:
    model_resolver.set_free_mode(True, config_dir=env.config)
    env.pause()
    assert free_mode.active_pause(base=env.base) is not None
    resp = env.client.post("/settings/free-mode/off", data={"next": "onboarding"})
    assert resp.status_code == 303
    assert resp.headers["location"] == "/onboarding/"
    assert not free_mode_enabled(env.config)
    assert free_mode.active_pause(base=env.base) is None
    assert resolve("job_scorer", config_dir=env.config).source == "default"


def test_off_records_the_change(env: Env) -> None:
    model_resolver.set_free_mode(True, config_dir=env.config)
    env.client.post("/settings/free-mode/off", data={"next": "models"})
    rows = env.lever_rows()
    assert [r[1] for r in rows] == ["free_mode_switch"]


def test_off_when_already_off_is_fine(env: Env) -> None:
    resp = env.client.post("/settings/free-mode/off", data={"next": "models"})
    assert resp.status_code == 303
    assert not free_mode_enabled(env.config)


# ── next is mapped ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("next_value", "expected"),
    [
        ("onboarding", "/onboarding/"),
        ("models", "/settings/models/"),
        ("", "/settings/models/"),
        (EVIL, "/settings/models/"),
        ("//evil.example/x", "/settings/models/"),
        ("/board/", "/settings/models/"),
    ],
)
def test_next_is_mapped_never_followed(env: Env, next_value: str, expected: str) -> None:
    on = env.client.post("/settings/free-mode/on", data={"confirm": "1", "next": next_value})
    off = env.client.post("/settings/free-mode/off", data={"next": next_value})
    assert on.headers["location"] == expected
    assert off.headers["location"] == expected


def test_next_missing_goes_to_the_models_page(env: Env) -> None:
    resp = env.client.post("/settings/free-mode/off")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/settings/models/"


# ── cross-site, before onboarding ────────────────────────────────────────────


def test_a_cross_site_post_is_refused_and_writes_nothing(env: Env) -> None:
    resp = env.client.post("/settings/free-mode/on", data={"confirm": "1", "next": "models"}, headers={"Origin": EVIL})
    assert resp.status_code == 403
    assert not env.flag_file.exists()
    off = env.client.post("/settings/free-mode/off", headers={"Sec-Fetch-Site": "cross-site"})
    assert off.status_code == 403


def test_the_switch_works_before_onboarding_is_complete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _build(tmp_path, monkeypatch, onboarded=False)
    resp = env.client.post("/settings/free-mode/on", data={"confirm": "1", "next": "onboarding"})
    assert resp.status_code == 303
    assert resp.headers["location"] == "/onboarding/"
    assert free_mode_enabled(env.config)


# ── anti-goal: a nightly run never resolves a free id on its own ─────────────


def test_a_run_with_no_confirmed_flag_resolves_no_free_id(env: Env) -> None:
    assert not env.flag_file.exists()
    assert (env.config / "free_models.yaml").exists()
    for role in sorted(FREE_MODE_REQUIRED_ROLES):
        resolved = resolve(role, config_dir=env.config)
        assert not resolved.api_id.endswith(":free"), role
        assert resolved.source != "free_mode", role


def test_viewing_the_label_and_declining_leave_every_role_on_paid(env: Env) -> None:
    env.client.get("/settings/free-mode/?next=models")
    env.client.post("/settings/free-mode/on", data={"next": "models"})
    for role in sorted(FREE_MODE_REQUIRED_ROLES):
        resolved = resolve(role, config_dir=env.config)
        assert not resolved.api_id.endswith(":free"), role
        assert resolved.source != "free_mode", role


def test_get_while_on_offers_the_switch_back_not_the_confirm(env: Env) -> None:
    model_resolver.set_free_mode(True, config_dir=env.config)
    resp = env.client.get("/settings/free-mode/?next=onboarding")
    assert resp.status_code == 200
    assert OFF_BUTTON in resp.text
    assert 'action="/settings/free-mode/off"' in resp.text
    assert 'action="/settings/free-mode/on"' not in resp.text
    assert free_mode_enabled(env.config)
