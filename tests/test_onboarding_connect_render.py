"""Step 1 renders "Connect OpenRouter" and the result of a sign-in (#1355).

The routes in ``onboarding_openrouter`` end every sign-in in a 303 to
``/onboarding/?connect=<outcome>``. These tests cover what the page then shows:
the Connect button, the fallback link, and one fixed sentence per outcome. The
query value is never reflected.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob.web.app import create_app
from findajob.web.routes import onboarding as onboarding_routes
from tests.conftest import init_test_db

SAVED_KEY = "sk-or-v1-" + "a" * 40

BUTTON = "Connect OpenRouter"
HELP_LINE = "Sign in to OpenRouter or create a free account, and findajob does the rest."
FALLBACK = "Didn't come back here? Paste the code OpenRouter shows you."
PASTE_HEADING = "Or paste a key you already have"

CONNECTED = "OpenRouter is connected."
NO_CREDIT = (
    "Your OpenRouter account has no credit yet, so add credit there or turn on free models to try findajob first."
)
REFUSED = (
    "That sign-in link has expired or was already used, so nothing was saved. Click Connect OpenRouter to try again."
)
FAILED = "OpenRouter didn't finish the sign-in, so nothing was saved. Click Connect OpenRouter to try again."

CREDITS_URL = "https://openrouter.ai/settings/credits"
FREE_SWITCH = "Use free models"
BANNED = ("oauth", "pkce", "429", "rate limit", "api key")


class _Text(HTMLParser):
    """Collect the text a person reads: no tags, attributes, scripts or styles."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in ("script", "style"):
            self._skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def _visible(html: str) -> str:
    parser = _Text()
    parser.feed(html)
    return re.sub(r"\s+", " ", " ".join(parser.parts))


@pytest.fixture()
def base(tmp_path: Path) -> Path:
    init_test_db(tmp_path / "pipeline.db")
    (tmp_path / "companies").mkdir()
    (tmp_path / "data").mkdir(exist_ok=True)
    return tmp_path


@pytest.fixture()
def client(base: Path) -> TestClient:
    return TestClient(
        create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base),
        base_url="http://localhost",  # an address OpenRouter returns to; the others are in test_setup_wording.py
        follow_redirects=False,
    )


@pytest.fixture()
def saved_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", SAVED_KEY)


def _get(client: TestClient, connect: str | None) -> str:
    url = "/onboarding/" if connect is None else f"/onboarding/?connect={connect}"
    r = client.get(url)
    assert r.status_code == 200
    return r.text


# --- the Connect button and the paste fallback --------------------------------------------


def test_step_one_shows_the_connect_button_help_and_fallback(client: TestClient) -> None:
    html = _get(client, None)
    text = _visible(html)
    assert BUTTON in text
    assert HELP_LINE in text
    assert FALLBACK in text
    assert PASTE_HEADING in text
    assert 'href="/onboarding/openrouter/paste"' in html


def test_connect_form_posts_to_start_with_a_full_page_navigation(client: TestClient) -> None:
    # base.html sets hx-boost on <body>; without hx-boost="false" HTMX would fetch the 303
    # and fail on the cross-site redirect instead of letting the browser leave the site.
    html = _get(client, None)
    form = re.search(r'<form[^>]*action="/onboarding/openrouter/start"[^>]*>', html)
    assert form is not None
    assert 'method="post"' in form.group(0)
    assert 'hx-boost="false"' in form.group(0)


def test_connect_sits_above_the_paste_form(client: TestClient) -> None:
    html = _get(client, None)
    start = html.index("/onboarding/openrouter/start")
    assert start < html.index(PASTE_HEADING) < html.index('action="/onboarding/keys"')


def test_summary_branch_has_no_connect_button(client: TestClient, saved_key: None) -> None:
    html = _get(client, None)
    assert "Change keys" in html
    assert "/onboarding/openrouter/start" not in html


def _connect_forms(html: str) -> list[str]:
    return re.findall(r'<form[^>]*action="/onboarding/openrouter/start"[^>]*>', html)


def test_ok_and_no_param_in_the_summary_branch_have_no_connect_form(client: TestClient, saved_key: None) -> None:
    for connect in (None, "ok", "no_credit", "bogus"):
        assert _connect_forms(_get(client, connect)) == [], connect


@pytest.mark.parametrize("connect", ["refused", "failed"])
def test_refusal_in_the_summary_branch_offers_the_connect_button_it_names(
    client: TestClient, saved_key: None, connect: str
) -> None:
    # The message says "Click Connect OpenRouter to try again", so the button must be on the page.
    html = _get(client, connect)
    forms = _connect_forms(html)
    assert len(forms) == 1
    assert 'method="post"' in forms[0] and 'hx-boost="false"' in forms[0]
    text = _visible(html)
    assert BUTTON in text and FALLBACK in text
    assert 'href="/onboarding/openrouter/paste"' in html
    assert "Change keys" in html  # still the summary branch


@pytest.mark.parametrize("connect", ["refused", "failed"])
def test_the_alert_holds_the_refusal_sentence_and_not_the_connect_form(
    client: TestClient, saved_key: None, connect: str
) -> None:
    html = _get(client, connect)
    alerts = re.findall(r'<(\w+)[^>]*role="alert"[^>]*>(.*?)</\1>', html, flags=re.S)
    assert len(alerts) == 1
    tag, inner = alerts[0]
    assert tag == "p"
    assert "<form" not in inner
    assert (REFUSED if connect == "refused" else FAILED) in _visible(inner)
    assert len(_connect_forms(html)) == 1


@pytest.mark.parametrize("connect", ["refused", "failed"])
def test_refusal_in_the_form_branch_has_exactly_one_connect_form(client: TestClient, connect: str) -> None:
    assert len(_connect_forms(_get(client, connect))) == 1


# --- the result of a sign-in ----------------------------------------------------------------


def test_ok_says_connected_in_the_summary_branch(client: TestClient, saved_key: None) -> None:
    html = _get(client, "ok")
    assert CONNECTED in _visible(html)
    assert "Change keys" in html  # summary branch
    assert NO_CREDIT not in html
    assert CREDITS_URL not in html


def test_no_credit_says_so_and_links_to_add_credit(client: TestClient, saved_key: None) -> None:
    html = _get(client, "no_credit")
    text = _visible(html)
    assert CONNECTED in text
    assert NO_CREDIT in text
    link = re.search(rf'<a[^>]*href="{re.escape(CREDITS_URL)}"[^>]*>', html)
    assert link is not None
    assert 'target="_blank"' in link.group(0)
    assert 'rel="noopener noreferrer"' in link.group(0)


def test_no_credit_offers_use_free_models_through_the_switch_page(client: TestClient, saved_key: None) -> None:
    """#1355: the second way forward. The link opens the switch, which shows the label first."""
    html = _get(client, "no_credit")
    box = re.search(r'<div[^>]*role="status"[^>]*>.*?</div>', html, re.S)
    assert box is not None
    link = re.search(r'<a[^>]*href="/settings/free-mode/\?next=onboarding"[^>]*>(.*?)</a>', box.group(0), re.S)
    assert link is not None
    assert _visible(link.group(1)).strip() == FREE_SWITCH
    assert 'action="/settings/free-mode/on"' not in html


@pytest.mark.parametrize("connect", [None, "ok", "refused", "failed"])
def test_only_the_no_credit_result_offers_free_models(client: TestClient, connect: str | None) -> None:
    assert "/settings/free-mode/" not in _get(client, connect)


@pytest.mark.parametrize("connect", ["", "bogus", "OK", "ok%20", "<script>alert(1)</script>", "refused%0a"])
def test_any_other_value_shows_nothing(client: TestClient, saved_key: None, connect: str) -> None:
    html = _get(client, connect)
    for sentence in (CONNECTED, NO_CREDIT, REFUSED, FAILED):
        assert sentence not in html
    assert CREDITS_URL not in html


def test_the_query_value_is_never_reflected(client: TestClient) -> None:
    html = _get(client, "zzreflectedzz")
    assert "zzreflectedzz" not in html


@pytest.mark.parametrize(("connect", "sentence"), [("refused", REFUSED), ("failed", FAILED)])
def test_refusal_shows_in_the_form_branch_when_no_key_is_saved(client: TestClient, connect: str, sentence: str) -> None:
    html = _get(client, connect)
    assert sentence in _visible(html)
    assert 'action="/onboarding/keys"' in html  # form branch
    assert "Change keys" not in html
    assert CONNECTED not in html


@pytest.mark.parametrize(("connect", "sentence"), [("refused", REFUSED), ("failed", FAILED)])
def test_refusal_shows_in_the_summary_branch_when_an_older_key_is_saved(
    client: TestClient, saved_key: None, connect: str, sentence: str
) -> None:
    html = _get(client, connect)
    assert sentence in _visible(html)
    assert "Change keys" in html  # summary branch
    assert CONNECTED not in html
    # a refusal is never dressed as the green success box
    assert "border-red-300" in html and "border-emerald-300" not in html


def test_ok_without_a_saved_key_does_not_claim_a_connection(client: TestClient) -> None:
    # A hand-typed ?connect=ok on an instance with no key must not say "connected".
    html = _get(client, "ok")
    assert CONNECTED not in html


def test_ok_on_the_change_keys_form_does_not_show_above_the_empty_form(client: TestClient, saved_key: None) -> None:
    r = client.get("/onboarding/?manual=1&connect=ok")
    assert CONNECTED not in r.text
    assert 'action="/onboarding/keys"' in r.text


def test_a_keys_form_error_shows_no_connect_message(client: TestClient) -> None:
    r = client.post("/onboarding/keys", data={"openrouter_api_key": "not-a-key"})
    assert r.status_code == 400
    for sentence in (CONNECTED, NO_CREDIT, REFUSED, FAILED):
        assert sentence not in r.text


# --- wording --------------------------------------------------------------------------------


def _assert_plain(text: str, where: str) -> None:
    low = text.lower()
    for word in BANNED:
        assert word not in low, f"{where} contains {word!r}"


def test_connect_surfaces_use_no_jargon(client: TestClient, saved_key: None) -> None:
    partial = client.app.state.templates.get_template("onboarding/_connect_openrouter.html").render()
    _assert_plain(_visible(partial), "_connect_openrouter.html")
    # the partial must carry the approved strings on its own
    assert BUTTON in partial and HELP_LINE in partial and FALLBACK in partial

    paste = client.get("/onboarding/openrouter/paste")
    assert paste.status_code == 200
    _assert_plain(_visible(paste.text), "openrouter_paste.html")

    box = re.search(r'<div[^>]*role="status"[^>]*>.*?</div>', _get(client, "no_credit"), re.S)
    assert box is not None
    assert "Add credit on OpenRouter" in _visible(box.group(0))
    _assert_plain(_visible(box.group(0)), "no_credit result box")

    messages = [m for m, _no_credit, _failure in onboarding_routes._CONNECT_RESULTS.values()]
    assert messages
    for message in (*messages, NO_CREDIT):
        _assert_plain(message, "connect message")
