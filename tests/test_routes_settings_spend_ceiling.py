"""Tests for GET + POST /settings/spend-ceiling/ (#671).

Covers:
- GET shows the form with current ceiling or "No ceiling set"
- POST with applies_per_week recommendation writes computed value
- POST with override writes the numeric value
- POST with action=disable writes "disabled" sentinel
- Atomic write via tmp + os.replace
- Recommendation formula matches SCORING_FLOOR_USD + n * 4.3 * PER_PREP_USD
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import config_loader
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from findajob.web.routes.settings_spend_ceiling import (
    _APPLIES_PER_WEEK_OPTIONS,
    PER_PREP_USD,
    SCORING_FLOOR_USD,
    _recommended_ceiling,
)


@pytest.fixture()
def client(tmp_path: Path) -> TestClient:
    """Minimal app with a real (migration-applied) DB and onboarding complete."""
    from findajob.db.migrate import apply_pending

    db_path = tmp_path / "pipeline.db"
    conn = sqlite3.connect(str(db_path))
    try:
        apply_pending(conn)
    finally:
        conn.close()

    companies = tmp_path / "companies"
    companies.mkdir()
    mark_complete(tmp_path)
    return TestClient(
        create_app(companies_root=companies, db_path=db_path, base_root=tmp_path), headers={"HX-Request": "true"}
    )


def _ceiling_file(tmp_path: Path) -> Path:
    return tmp_path / "config" / "spend_ceiling.txt"


# ── GET /settings/spend-ceiling/ ─────────────────────────────────────────────


def test_get_shows_no_ceiling_when_absent(client: TestClient) -> None:
    """No spend_ceiling.txt → page shows 'No ceiling set'."""
    # conftest already redirects _SPEND_CEILING_PATH to a non-existent fixture
    resp = client.get("/settings/spend-ceiling/")
    assert resp.status_code == 200
    assert "No ceiling set" in resp.text


def test_get_shows_current_ceiling_when_set(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When spend_ceiling.txt contains a value, current_ceiling is displayed."""
    p = tmp_path / "spend_ceiling.txt"
    p.write_text("75.00")
    monkeypatch.setattr(config_loader, "_SPEND_CEILING_PATH", p)

    resp = client.get("/settings/spend-ceiling/")
    assert resp.status_code == 200
    assert "75.00" in resp.text


def test_get_renders_applies_per_week_options(client: TestClient) -> None:
    """Recommendation form includes all applies_per_week options."""
    resp = client.get("/settings/spend-ceiling/")
    assert resp.status_code == 200
    for n in _APPLIES_PER_WEEK_OPTIONS:
        assert str(n) in resp.text


# ── POST with recommendation ──────────────────────────────────────────────────


def test_post_recommendation_writes_computed_ceiling(client: TestClient, tmp_path: Path) -> None:
    """POSTing applies_per_week=3 writes SCORING_FLOOR + 3*4.3*PER_PREP to file."""
    resp = client.post(
        "/settings/spend-ceiling/",
        data={"action": "save", "ceiling_override": "", "applies_per_week": "3"},
    )
    assert resp.status_code == 200
    assert "Ceiling set" in resp.text

    f = _ceiling_file(tmp_path)
    assert f.exists()
    written = float(f.read_text().strip())
    expected = _recommended_ceiling(3)
    assert abs(written - expected) < 0.01


def test_recommendation_formula_matches_constants() -> None:
    """Formula: SCORING_FLOOR_USD + n * 4.3 * PER_PREP_USD (unit test, no HTTP)."""
    for n in _APPLIES_PER_WEEK_OPTIONS:
        expected = SCORING_FLOOR_USD + n * 4.3 * PER_PREP_USD
        assert abs(_recommended_ceiling(n) - expected) < 0.001


def test_recommendation_values_per_option_locked() -> None:
    """Numeric lock-in: each applies_per_week option recommends the value
    promised in ``docs/getting-started/cost.md``'s "Monthly scenarios" table.

    Formula-shape coverage (``test_recommendation_formula_matches_constants``)
    accepts any value of ``PER_PREP_USD`` because both sides of the assertion
    import it. This test pins the *output* the user actually sees, so an
    accidental constant drift (#688 cause: $0.25 instead of the prep cost)
    fails loudly. Values match SCORING_FLOOR_USD=$15, PER_PREP_USD=$1.20.
    """
    expected = {
        1: 22.16,
        3: 32.48,
        5: 42.80,
        10: 68.60,
        20: 120.20,
    }
    for applies, dollars in expected.items():
        assert _recommended_ceiling(applies) == pytest.approx(dollars, abs=0.01), (
            f"applies_per_week={applies}: got {_recommended_ceiling(applies):.2f}, expected {dollars:.2f}"
        )


# ── POST with override ────────────────────────────────────────────────────────


def test_post_override_writes_numeric_value(client: TestClient, tmp_path: Path) -> None:
    """ceiling_override=42.50 writes 42.50 to the file."""
    resp = client.post(
        "/settings/spend-ceiling/",
        data={"action": "save", "ceiling_override": "42.50", "applies_per_week": "3"},
    )
    assert resp.status_code == 200
    assert "42.50" in resp.text

    f = _ceiling_file(tmp_path)
    assert f.exists()
    assert float(f.read_text().strip()) == pytest.approx(42.50)


def test_post_invalid_override_returns_error(client: TestClient, tmp_path: Path) -> None:
    """Non-numeric override → error message, file not written."""
    resp = client.post(
        "/settings/spend-ceiling/",
        data={"action": "save", "ceiling_override": "abc", "applies_per_week": "3"},
    )
    assert resp.status_code == 200
    assert "Could not save" in resp.text or "Invalid" in resp.text
    assert not _ceiling_file(tmp_path).exists()


def test_post_zero_override_returns_error(client: TestClient, tmp_path: Path) -> None:
    """Zero override → error message (must be positive)."""
    resp = client.post(
        "/settings/spend-ceiling/",
        data={"action": "save", "ceiling_override": "0", "applies_per_week": "3"},
    )
    assert resp.status_code == 200
    assert "Could not save" in resp.text or "greater than zero" in resp.text


# ── POST disable ─────────────────────────────────────────────────────────────


def test_post_disable_writes_disabled_sentinel(client: TestClient, tmp_path: Path) -> None:
    """action=disable writes 'disabled' to the file."""
    resp = client.post(
        "/settings/spend-ceiling/",
        data={"action": "disable"},
    )
    assert resp.status_code == 200
    assert "disabled" in resp.text.lower()

    f = _ceiling_file(tmp_path)
    assert f.exists()
    # load_spend_ceiling must interpret this as None
    import findajob.config_loader as cl
    from findajob.config_loader import load_spend_ceiling

    original = cl._SPEND_CEILING_PATH
    cl._SPEND_CEILING_PATH = f
    try:
        assert load_spend_ceiling() is None
    finally:
        cl._SPEND_CEILING_PATH = original


# ── Atomic write ──────────────────────────────────────────────────────────────


def test_post_uses_atomic_write(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Write goes through tmp + os.replace (not direct open)."""
    import os

    rename_calls: list[tuple[str, str]] = []
    real_replace = os.replace

    def _spy(src: str, dst: str) -> None:
        rename_calls.append((str(src), str(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _spy)
    client.post(
        "/settings/spend-ceiling/",
        data={"action": "save", "ceiling_override": "30.00", "applies_per_week": "3"},
    )
    assert rename_calls, "atomic write must use os.replace"
    _, dst = rename_calls[0]
    assert dst == str(_ceiling_file(tmp_path))


def test_get_says_every_ai_call_stops_at_the_ceiling(client: TestClient) -> None:
    """#1487: the ceiling stops scoring too, and the month follows the stack's time zone."""
    text = " ".join(client.get("/settings/spend-ceiling/").text.split())
    assert "findajob stops all AI work, including scoring new jobs" in text
    assert "New jobs still come in and wait to be scored." in text
    assert "at the start of next month in your time zone, or as soon as you raise the cap" in text
    assert "Scoring and triage are unaffected" not in text
    assert "UTC" not in text
    assert "Monthly AI spending cap</h1>" in text
    assert "LLM spend ceiling" not in text
    assert "or as soon as you raise the cap; jobs that are waiting are scored on the next search." in text
