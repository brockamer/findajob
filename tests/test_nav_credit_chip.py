"""Integration tests that the OpenRouter credit chip (#665) is gone from the top bar (#1406).

These exercise the full template render path via TestClient: a layout that includes the chip
again fails them, and so does a page that raises when the helper has no key.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from findajob import openrouter_credits
from findajob.openrouter_credits import CreditInfo
from findajob.web.app import create_app


@pytest.fixture
def app_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Build the app against a tmp DB+companies dir; mark onboarding complete."""
    from findajob.db.migrate import apply_pending
    from findajob.onboarding import mark_complete

    companies = tmp_path / "companies"
    companies.mkdir(exist_ok=True)
    db = tmp_path / "pipeline.db"
    conn = sqlite3.connect(str(db))
    try:
        apply_pending(conn)
    finally:
        conn.close()
    mark_complete(tmp_path)
    app = create_app(companies_root=companies, db_path=db, base_root=tmp_path)
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clear_credit_cache():
    openrouter_credits.reset_cache_for_tests()
    yield
    openrouter_credits.reset_cache_for_tests()


@pytest.mark.parametrize(
    "info",
    [
        CreditInfo(remaining_usd=42.50, state="normal"),
        CreditInfo(remaining_usd=3.42, state="amber"),
        CreditInfo(remaining_usd=0.42, state="red"),
        None,
    ],
)
def test_credit_chip_is_no_longer_in_the_top_bar(app_client: TestClient, info: CreditInfo | None) -> None:
    """The top bar shows no credit or spend chip, whatever the helper says (#1406).

    The credit left is on /spending/ and on a Next steps card. ``_nav_credits.html`` stays in the tree
    until #1407 removes it, but no layout includes it, so the helper is not even called from a page.
    """
    with patch.object(openrouter_credits, "credit_remaining", return_value=info) as helper:
        r = app_client.get("/docs/")

    assert r.status_code == 200
    assert 'id="nav-credit-remaining"' not in r.text
    assert 'id="nav-credits"' not in r.text
    assert not re.search(r"\$\d", r.text.split("</nav>", 1)[0])  # no amount of credit or spend in the bar
    helper.assert_not_called()


def test_credit_chip_does_not_block_page_when_helper_raises(app_client: TestClient) -> None:
    """Defense-in-depth: even if the helper raises (it shouldn't), the page must render.

    The helper's contract is failure-open (never raise), but Jinja's `if` guard
    on the function call provides a second layer — except the call itself would
    propagate. So this test verifies the helper contract holds: returning None
    is the *only* way it fails. If a future refactor breaks that and starts
    raising, this test fails loudly.
    """
    # If the helper raises, the page render WILL 500. This test asserts that
    # the helper's contract is honored — it returns None for any error, never
    # raises. We exercise the real (non-mocked) helper with no API key.
    import os

    saved = os.environ.pop("OPENROUTER_API_KEY", None)
    try:
        r = app_client.get("/docs/")
        assert r.status_code == 200
        assert 'id="nav-credit-remaining"' not in r.text
    finally:
        if saved is not None:
            os.environ["OPENROUTER_API_KEY"] = saved
