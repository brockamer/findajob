"""Every masked password or key field has a show/hide control from one shared macro (#1429).

The control is ``reveal`` in ``templates/_secret_input.html``, used as a call block
around the input:

    {% from "_secret_input.html" import reveal %}
    {% call reveal("key") %}
      <input type="password" :type="show ? 'text' : 'password'" ...>
    {% endcall %}
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader

TEMPLATES = Path(__file__).resolve().parents[1] / "src" / "findajob" / "web" / "templates"

# The one page without the control. The public Gmail setup page, where a mailbox owner
# types their app password, loads no script by design and has its own strict
# Content-Security-Policy; a show/hide control needs script.
EXEMPT = {"gmail_link/form.html"}

# One attribute-ish chunk of a tag: a quoted value (which may hold ">") or any other
# character. `type` must follow whitespace, so `:type` / `x-bind:type` never match.
_TAG_CHUNK = r"""(?:"[^"]*"|'[^']*'|[^>"'])"""
_PASSWORD_INPUT = re.compile(
    rf"""<input\b{_TAG_CHUNK}*?\stype\s*=\s*(?:"password"|'password'|password\b){_TAG_CHUNK}*>""",
    re.IGNORECASE,
)
_BIND = ":type=\"show ? 'text' : 'password'\""
_CALL_OPEN = re.compile(r"\{%-?\s*call\s+reveal\(")
_CALL_CLOSE = re.compile(r"\{%-?\s*endcall\s*-?%\}")


def _templates_with_password_inputs() -> list[Path]:
    return sorted(p for p in TEMPLATES.rglob("*.html") if _PASSWORD_INPUT.search(p.read_text(encoding="utf-8")))


def _inside_reveal_call(text: str, pos: int) -> bool:
    """True when ``pos`` falls after a ``{% call reveal(`` and before the next ``{% endcall %}``."""
    opens = [m.end() for m in _CALL_OPEN.finditer(text) if m.end() <= pos]
    if not opens:
        return False
    close = _CALL_CLOSE.search(text, opens[-1])
    return close is not None and close.start() > pos


def test_the_scan_finds_the_known_password_fields() -> None:
    """The guard below is only as good as its scan: check it sees the fields that exist."""
    found = {p.relative_to(TEMPLATES).as_posix() for p in _templates_with_password_inputs()}
    assert {
        "onboarding/_auth_form.html",
        "onboarding/_keys_form.html",
        "onboarding_feed_config/index.html",
        "settings/gemini.html",
        "gmail_config/_card.html",
        "gmail_link/form.html",
    } <= found


@pytest.mark.parametrize(
    "tag",
    [
        '<input type="password" name="a">',
        "<input type='password' name=\"a\">",
        "<input name=a type=password>",
        '<input name="a" type = "password">',
        '<INPUT NAME="A" TYPE="PASSWORD">',
        '<input x-show="a > b" type="password" name="a">',
        '<input name="a"\n       type="password"\n       class="x">',
    ],
)
def test_the_scan_matches_every_way_of_writing_a_password_input(tag: str) -> None:
    assert _PASSWORD_INPUT.search(tag)


@pytest.mark.parametrize(
    "tag", ['<input type="text" name="a">', "<input :type=\"show ? 'text' : 'password'\">", '<input type="email">']
)
def test_the_scan_ignores_other_inputs(tag: str) -> None:
    assert not _PASSWORD_INPUT.search(tag)


@pytest.mark.parametrize("path", _templates_with_password_inputs(), ids=lambda p: p.relative_to(TEMPLATES).as_posix())
def test_every_password_input_has_the_show_hide_control(path: Path) -> None:
    rel = path.relative_to(TEMPLATES).as_posix()
    if rel in EXEMPT:
        pytest.skip("script-free page by design (see EXEMPT)")
    text = path.read_text(encoding="utf-8")
    assert "import reveal" in text and '"_secret_input.html"' in text, f"{rel}: import reveal from _secret_input.html"
    for m in _PASSWORD_INPUT.finditer(text):
        tag = " ".join(m.group(0).split())
        assert _BIND in tag, f"{rel}: {tag[:80]} lacks {_BIND}"
        assert _inside_reveal_call(text, m.start()), f"{rel}: {tag[:80]} is not inside {{% call reveal(...) %}}"


def test_the_exempt_page_still_has_no_script() -> None:
    """The exemption holds only while the page stays script-free."""
    for rel in EXEMPT:
        text = (TEMPLATES / rel).read_text(encoding="utf-8")
        base = (TEMPLATES / "gmail_link/_public_base.html").read_text(encoding="utf-8")
        assert "<script" not in text and "<script" not in base
        assert "x-data" not in text


def _render(kind: str) -> str:
    env = Environment(loader=FileSystemLoader(str(TEMPLATES)), autoescape=True)
    src = (
        '{% from "_secret_input.html" import reveal %}'
        f'{{% call reveal("{kind}") %}}<input type="password" {_BIND} name="x">{{% endcall %}}'
    )
    return env.from_string(src).render()


@pytest.mark.parametrize(("kind", "noun"), [("password", "password"), ("key", "key")])
def test_the_control_is_a_labelled_keyboard_button(kind: str, noun: str) -> None:
    html = _render(kind)
    button = re.search(r"<button\b[^>]*>.*?</button>", html, re.DOTALL)
    assert button is not None
    b = button.group(0)
    assert 'type="button"' in b  # never submits the form; Enter/Space work as on any button
    assert f":aria-label=\"show ? 'Hide {noun}' : 'Show {noun}'\"" in b
    assert f'aria-label="Show {noun}"' in b  # the label before Alpine runs
    # One state signal only: the changing label says what the button does next, so no
    # aria-pressed (a screen reader would announce the state twice).
    assert "aria-pressed" not in b
    assert ">Show<" in b and "x-text=\"show ? 'Hide' : 'Show'\"" in b


def test_the_field_starts_masked_and_a_submit_masks_it_again() -> None:
    html = _render("password")
    assert 'x-data="{ show: false }"' in html
    assert '@submit.window="show = false"' in html
    # An HTMX button (the Gmail card's Save) sends no submit event: mask on a request from
    # the field's own form too, but not on other requests (the nav bell polls every 60 s).
    assert (
        "x-on:htmx:before-request.window=\"if ($el.closest('form')?.contains($event.detail.elt)) show = false\"" in html
    )


def test_the_settings_page_renders_the_control(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """User-reachable: the Gemini settings page (no key saved) shows the key field with its control."""
    import sqlite3

    from fastapi.testclient import TestClient

    from findajob.db.migrate import apply_pending
    from findajob.onboarding import mark_complete
    from findajob.web.app import create_app

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    for d in ("data", "companies", "candidate_context", "config"):
        (tmp_path / d).mkdir()
    conn = sqlite3.connect(tmp_path / "data" / "pipeline.db")
    try:
        apply_pending(conn)
    finally:
        conn.close()
    mark_complete(tmp_path)
    app = create_app(
        companies_root=tmp_path / "companies", db_path=tmp_path / "data" / "pipeline.db", base_root=tmp_path
    )
    html = TestClient(app).get("/settings/gemini/").text
    assert 'name="gemini_api_key"' in html
    assert 'aria-label="Show key"' in html


def test_the_saved_key_form_renders_the_control(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The Gemini page's "Update key" form (shown when a key is saved) has the control too."""
    import sqlite3

    from fastapi.testclient import TestClient

    from findajob.db.migrate import apply_pending
    from findajob.onboarding import mark_complete
    from findajob.web.app import create_app

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    for d in ("data", "companies", "candidate_context", "config"):
        (tmp_path / d).mkdir()
    conn = sqlite3.connect(tmp_path / "data" / "pipeline.db")
    try:
        apply_pending(conn)
    finally:
        conn.close()
    mark_complete(tmp_path)
    app = create_app(
        companies_root=tmp_path / "companies", db_path=tmp_path / "data" / "pipeline.db", base_root=tmp_path
    )
    html = TestClient(app).get("/settings/gemini/").text
    assert "Update key" in html
    assert 'placeholder="Paste new key to replace current one"' in html
    assert 'aria-label="Show key"' in html
