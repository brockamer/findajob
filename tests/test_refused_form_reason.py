"""A form the server refuses shows the page's own reason (#1628).

`base.html` sets ``hx-boost="true"``, so htmx sends a plain form and does not swap in a
4xx answer: the user sees only "Request failed (400)". A form whose refusal is a page
must set ``hx-boost="false"``.
"""

from __future__ import annotations

import ast
import html
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import gmail_imap
from findajob.web import connections_upload
from findajob.web.app import create_app
from findajob.web.connections_upload import validate_connections_csv
from tests.conftest import init_test_db
from tests.plain_copy import assert_plain

WEB = Path(connections_upload.__file__).parent
TEMPLATES = WEB / "templates"
FORM = re.compile(r"<form\b[^>]*>")


def _boosted_post_forms(text: str) -> list[str]:
    return [
        tag
        for tag in FORM.findall(text)
        if 'method="post"' in tag.lower() and "hx-post" not in tag and 'hx-boost="false"' not in tag
    ]


# Route files that hand TemplateResponse a status from a variable. Their pages were read by hand:
# the forms on them set hx-boost="false", or the page is not on the boosted layout.
STATUS_FROM_A_VARIABLE = {"gmail_link.py", "onboarding_interview.py", "onboarding_restore.py", "settings_models.py"}


def _pages_answered_with_4xx() -> dict[str, str]:
    """{template: route file} for every TemplateResponse a route sends with a literal 4xx status.

    A file that passes the status some other way must be on the list above.
    """
    found: dict[str, str] = {}
    for path in sorted((WEB / "routes").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "TemplateResponse"):
                continue
            args = {k.arg: k.value for k in node.keywords}
            status = args.get("status_code")
            if status is not None and not isinstance(status, ast.Constant):
                assert path.name in STATUS_FROM_A_VARIABLE, f"{path.name}:{node.lineno}: check its forms, then list it"
            if not (isinstance(status, ast.Constant) and 400 <= status.value < 500):
                continue
            name = args.get("name")
            assert isinstance(name, ast.Constant), f"{path.name}:{node.lineno}: give the template name as a string"
            found[name.value] = path.name
    return found


def test_a_page_that_can_answer_a_refusal_has_no_boosted_form() -> None:
    pages = _pages_answered_with_4xx()
    # The scan finds the four pages this was written for.
    assert {
        "onboarding_connections/index.html",
        "onboarding_gmail_config/index.html",
        "settings/connections.html",
        "onboarding/spend_ceiling.html",
    } <= set(pages)
    for name, route in pages.items():
        text = (TEMPLATES / name).read_text(encoding="utf-8")
        if '{% extends "base.html" %}' not in text:
            continue  # not on the boosted layout
        assert _boosted_post_forms(text) == [], f'{name} ({route}) needs hx-boost="false" on these forms'


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    for d in ("data", "config", "companies", "candidate_context"):
        (tmp_path / d).mkdir()
    init_test_db(tmp_path / "data" / "pipeline.db")
    (tmp_path / "data" / ".onboarding-complete").touch()  # the settings page needs a finished setup
    monkeypatch.setattr(gmail_imap, "load_config", lambda: None)
    app = create_app(
        companies_root=tmp_path / "companies", db_path=tmp_path / "data" / "pipeline.db", base_root=tmp_path
    )
    return TestClient(app, follow_redirects=False)


WRONG_FILE = {"files": {"connections_csv": ("Connections.csv", b"a,b\n1,2\n", "text/csv")}}
BAD_AMOUNT = {"data": {"action": "save", "applies_per_week": "5", "ceiling_override": "-1"}}


@pytest.mark.parametrize(
    ("url", "sent", "reason"),
    [
        ("/onboarding/connections/s1/upload", WRONG_FILE, "should have LinkedIn's column names"),
        ("/settings/connections/upload", WRONG_FILE, "should have LinkedIn's column names"),
        ("/onboarding/gmail-config/s1/finish", {}, "Enter your Gmail address and app password and click Save"),
        ("/onboarding/spend-ceiling/s1/", BAD_AMOUNT, "Enter an amount above 0, for example 50."),
    ],
)
def test_a_refusal_is_a_page_with_its_reason(client: TestClient, url: str, sent: dict, reason: str) -> None:
    response = client.post(url, **sent)
    assert response.status_code == 400
    page = html.unescape(response.text)
    assert "<html" in page and page.count(reason) == 1
    assert _boosted_post_forms(page.split("<main", 1)[-1]) == []


def test_continue_on_the_gmail_step_keeps_the_page(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """HTMX gets only the reason, so a typed app password is not lost; a passed test moves on."""
    url, hx = "/onboarding/gmail-config/s1/finish", {"headers": {"HX-Request": "true"}}
    page = client.get("/onboarding/gmail-config/s1/").text
    assert f'hx-post="{url}" hx-target="#gmail-finish-error"' in page and 'id="gmail-finish-error"' in page

    monkeypatch.setattr(gmail_imap, "load_config", lambda: None)
    refused = client.post(url, **hx)
    assert refused.status_code == 200 and "<html" not in refused.text
    assert "Enter your Gmail address and app password" in refused.text
    assert_plain(refused.text)

    monkeypatch.setattr(gmail_imap, "load_config", lambda: object())
    state = gmail_imap.GmailState()
    monkeypatch.setattr(gmail_imap, "load_state", lambda: state)
    refused = client.post(url, **hx)
    assert "needs a working sign-in to your Gmail" in refused.text and "HX-Redirect" not in refused.headers
    assert_plain(refused.text)

    state = gmail_imap.GmailState(last_login_at="2026-12-24T00:00:00Z")
    passed = client.post(url, **hx)
    assert passed.headers["HX-Redirect"] == "/onboarding/connections/s1/"


def test_the_file_messages_are_plain(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connections_upload, "MAX_BYTES", 1024 * 1024)
    cases = {
        b"x" * (1024 * 1024 + 1): "This file is too big (more than 1 MB).",
        b"\xff\xfe\x00": "findajob can't read this file.",
        b"First Name,Last Name\rAda,Lovelace\r": "findajob can't read this file.",  # old Mac line endings
        b"": "This file is empty.",
        b"First Name,Last Name\n": "these are missing: Company, Position, Connected On, URL.",
    }
    for raw, expected in cases.items():
        error, text = validate_connections_csv(raw)
        assert error is not None and expected in error and text == ""
        assert_plain(error)
