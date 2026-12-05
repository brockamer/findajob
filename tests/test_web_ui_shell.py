"""The redesign shell (#1399): tokens, component macros, layout and the /ui/ sample page.

``/ui/`` draws every macro in every state. These tests pin what the later
redesign pages rely on: the layout loads no Tailwind and nothing from another
origin, the match mark says a word and never a number, every nav target is a
real GET route, and the visible copy is plain language.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.routing import Match

from findajob.llm import free_mode, model_resolver
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from tests.conftest import init_test_db
from tests.plain_copy import assert_plain, plain_copy_problems, visible_text

WEB = Path(__file__).resolve().parent.parent / "src" / "findajob" / "web"


@pytest.fixture()
def base(tmp_path: Path) -> Path:
    init_test_db(tmp_path / "pipeline.db")
    (tmp_path / "companies").mkdir()
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "config").mkdir(exist_ok=True)
    mark_complete(tmp_path)
    return tmp_path


@pytest.fixture()
def app(base: Path):
    return create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)


@pytest.fixture()
def client(app) -> TestClient:
    return TestClient(app)


class _Attrs(HTMLParser):
    """Collects every (tag, attrs) pair and the classes in use."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, dict[str, str]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, {k: v or "" for k, v in attrs}))

    @property
    def classes(self) -> set[str]:
        return {c for _, a in self.tags for c in a.get("class", "").split()}


def _parse(html: str) -> _Attrs:
    p = _Attrs()
    p.feed(html)
    return p


def _render(app, source: str, **ctx) -> str:
    env = app.state.templates.env
    return env.from_string(
        '{% from "ui/_components.html" import '
        + "button, card, pill, chip, match_mark, step, sheet, sheet_trigger, toast"
        + " %}"
        + source
    ).render(**ctx)


# --- the sample page ---------------------------------------------------------


def test_sample_page_renders_every_component_class(client: TestClient) -> None:
    r = client.get("/ui/")
    assert r.status_code == 200
    classes = _parse(r.text).classes
    wanted = {
        "btn", "primary", "ghost", "sm", "danger",
        "pill", "accent", "good", "warn", "bad", "violet",
        "chip", "on", "card", "mm", "mm0", "mm1", "mm2", "mm3",
        "step", "sheet", "toast", "kbd", "ui-top", "ui-main",
    }  # fmt: skip
    assert wanted <= classes, f"not rendered: {sorted(wanted - classes)}"


def test_sample_page_loads_no_tailwind_and_nothing_from_another_origin(client: TestClient) -> None:
    html = client.get("/ui/").text
    assert "tailwind" not in html.lower()
    seen = []
    for tag, attrs in _parse(html).tags:
        for name in ("src", "href", "action"):
            url = attrs.get(name)
            if url is None:
                continue
            seen.append(url)
            assert (url.startswith("/") and not url.startswith("//")) or url.startswith("#"), (
                f"<{tag} {name}={url!r}> is not local"
            )
    assert "/static/ui.css" in seen
    assert "/static/vendor/htmx-2.0.11.min.js" in seen
    assert "/static/vendor/alpinejs-3.17.5.min.js" in seen


def test_sample_page_is_behind_the_onboarding_guard(tmp_path: Path) -> None:
    init_test_db(tmp_path / "pipeline.db")
    (tmp_path / "companies").mkdir()
    app = create_app(companies_root=tmp_path / "companies", db_path=tmp_path / "pipeline.db", base_root=tmp_path)
    r = TestClient(app).get("/ui/", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "/onboarding/"


def test_sample_page_is_plain_language(client: TestClient) -> None:
    assert_plain(client.get("/ui/").text)


def test_sample_page_is_not_linked_from_the_old_pages(client: TestClient) -> None:
    for path in ("/", "/board/dashboard", "/tools/"):
        assert 'href="/ui/"' not in client.get(path, follow_redirects=True).text


def test_the_layout_has_no_footer_and_about_shows_the_version(client: TestClient) -> None:
    """The version left the layout's footer (#1406): it is on the About page."""
    html = client.get("/ui/").text
    assert 'data-testid="app-version"' not in html
    assert "<footer" not in html
    about = client.get("/about/").text
    assert 'data-testid="app-version"' in about
    assert re.search(r"findajob (v\S+|version unknown)", visible_text(about))


# --- layout chrome shared with base.html -------------------------------------


def test_error_toast_slot_and_script_are_present(client: TestClient) -> None:
    html = client.get("/ui/").text
    assert 'id="htmx-error-toast"' in html
    assert "/static/htmx_errors.js" in html
    assert 'id="undo-toast"' in html


def test_notification_badge_keeps_polling_after_each_swap(client: TestClient) -> None:
    html = client.get("/ui/").text
    poller = [a for _, a in _parse(html).tags if a.get("hx-get") == "/notifications/badge"]
    assert len(poller) == 1
    assert poller[0].get("hx-trigger") == "load, every 60s"
    # The endpoint answers with a bare badge and no hx-get, so the poller must
    # swap its inside; replacing itself would stop the poll after one load.
    assert poller[0].get("hx-swap") == "innerHTML"
    assert "id" not in poller[0]
    fragment = client.get("/notifications/badge").text
    assert 'id="nav-notif-badge"' in fragment and "hx-get" not in fragment
    assert re.search(r'hx-swap="innerHTML"><span id="nav-notif-badge"></span></span>', html)


def test_free_mode_banner_shows_while_paused(client: TestClient, base: Path) -> None:
    assert 'id="free-mode-banner"' not in client.get("/ui/").text
    model_resolver.set_free_mode(True, config_dir=base / "config")
    free_mode.record_pause(datetime.now(UTC) + timedelta(hours=3), "job_scorer", base=base)
    html = client.get("/ui/").text
    assert 'id="free-mode-banner"' in html
    assert 'action="/settings/free-mode/off"' in html
    assert "Switch back to paid models" in visible_text(html)


# --- nav ----------------------------------------------------------------------


def _nav_hrefs(html: str) -> list[str]:
    """Every link inside the top bar (<header class="ui-top">)."""
    top = re.search(r'<header class="ui-top">(.*?)</header>', html, flags=re.S)
    assert top, "no top bar"
    return [a["href"] for tag, a in _parse(top.group(1)).tags if tag == "a" and "href" in a]


def test_every_nav_and_setup_link_is_a_registered_get_route(app, client: TestClient) -> None:
    hrefs = _nav_hrefs(client.get("/ui/").text)
    assert {
        "/next/",
        "/jobs/",
        "/learned/",
        "/ingest/",
        "/config/",
        "/settings/reject-reasons/",
        "/spending/",
        "/tools/",
        "/docs/",
        "/about/",
    } <= set(hrefs)
    for href in hrefs:
        scope = {"type": "http", "method": "GET", "path": href}
        assert any(route.matches(scope)[0] == Match.FULL for route in app.routes), f"{href} is not a GET route"


@pytest.mark.parametrize(
    ("path", "active"),
    [
        ("/", "Next steps"),
        ("/next/", "Next steps"),
        ("/decide/", "Next steps"),
        ("/jobs/", "All jobs"),
        ("/jobs/s9/", "All jobs"),
        ("/learned/", "Learned"),
        ("/board/score-check/", "Learned"),
        ("/board/filter-proposals/", "Learned"),
        ("/board/rejections-review/", "Learned"),
        ("/board/dashboard", None),
        ("/board/applied", None),
        ("/tools/", None),
        ("/ingest/", None),
        ("/about/", None),
    ],
)
def test_the_nav_marks_the_longest_matching_item(app, path: str, active: str | None) -> None:
    request = Request({"type": "http", "method": "GET", "path": path, "headers": [], "query_string": b"", "app": app})
    app.state.onboarding_complete = True
    html = app.state.templates.env.get_template("ui/base.html").render(request=request, app_version="1.2.3")
    marked = re.findall(r'<a href="[^"]*" class="on" aria-current="page">([^<]*)</a>', html)
    assert marked == ([active] if active else [])


# --- match mark ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("score", "word", "level"),
    [
        (1, "Weak match", 0),
        (4, "Weak match", 0),
        (5, "Fair match", 1),
        (6, "Fair match", 1),
        (7, "Good match", 2),
        (8, "Strong match", 3),
        (9, "Strong match", 3),
        (10, "Strong match", 3),
        (None, "Weak match", 0),
        (0, "Weak match", 0),
        (11, "Strong match", 3),
        (7.5, "Good match", 2),
        (6.99, "Fair match", 1),
        ("8", "Strong match", 3),
        (" 7 ", "Good match", 2),
        ("not a number", "Weak match", 0),
    ],
)
def test_match_mark_boundaries(app, score, word: str, level: int) -> None:
    html = _render(app, "{{ match_mark(s) }}", s=score)
    assert visible_text(html) == word
    assert f'class="mm mm{level}"' in html
    assert html.count('class="on"') == level
    # The number never reaches the reader: not in the text, not in any accessible name.
    assert not re.search(r"\d", visible_text(html))
    assert not re.search(r"\d", " ".join(a.get("aria-label", "") for _, a in _parse(html).tags))


def test_match_mark_without_a_label_names_itself_for_screen_readers(app) -> None:
    html = _render(app, "{{ match_mark(9, show_label=false) }}")
    assert 'role="img"' in html
    assert 'aria-label="Strong match"' in html
    assert visible_text(html) == "Strong match"  # the accessible name is the attribute
    assert 'class="mm-l"' not in html


# --- the other macros ---------------------------------------------------------


def test_button_makes_a_link_a_form_or_a_plain_button(app) -> None:
    link = _render(app, '{{ button("Go", "primary", href="/ui/") }}')
    assert '<a class="btn primary" href="/ui/"' in link
    form = _render(app, '{{ button("Remove", "danger", form="/x/y") }}')
    assert 'method="post"' in form and 'action="/x/y"' in form and 'class="btn danger"' in form
    plain = _render(app, '{{ button("Hmm", size="sm", attrs={"hx-post": "/p"}) }}')
    assert 'class="btn sm"' in plain and 'hx-post="/p"' in plain and 'type="button"' in plain


def test_macros_escape_their_text(app) -> None:
    for call in ("button(t)", "pill(t)", "chip(t)", "toast(t, preview=true)", 'step("i", "", t, "x")'):
        html = _render(app, "{{ " + call + " }}", t="<b>x</b>")
        assert "<b>x</b>" not in html, call


def test_chip_marks_the_current_filter(app) -> None:
    on = _render(app, '{{ chip("Sent", 3, on=true) }}')
    assert 'class="chip on"' in on and 'aria-pressed="true"' in on and '<span class="n">3</span>' in on
    off = _render(app, '{{ chip("Sent", href="/x") }}')
    assert 'class="chip"' in off and 'href="/x"' in off and 'class="n"' not in off


def test_step_takes_buttons_from_a_call_block_or_from_actions(app) -> None:
    called = _render(app, '{% call step("i", "violet", "Title", "Text") %}{{ button("Go", href="/ui/") }}{% endcall %}')
    assert 'class="ic violet"' in called and "<h3>Title</h3>" in called and 'href="/ui/"' in called
    direct = _render(app, '{{ step("i", "", "Title", "Text", actions=a) }}', a="<i>x</i>")
    assert "&lt;i&gt;x&lt;/i&gt;" in direct  # plain text is escaped; pass Markup for HTML


def test_sheet_is_a_labelled_dialog_with_a_trigger(app) -> None:
    html = _render(app, '{% call sheet("s1", "Why?") %}Body text{% endcall %}{{ sheet_trigger("s1", "Open") }}')
    assert '<dialog class="sheet" id="s1" aria-labelledby="s1-title">' in html
    assert '<h2 id="s1-title">Why?</h2>' in html and "Body text" in html
    assert 'data-sheet="s1"' in html and "showModal()" in html


def test_toast_undo_posts_to_its_url_and_preview_does_not(app) -> None:
    live = _render(app, '{{ toast("Done.", undo_url="/undo/1", oob=true) }}')
    assert 'hx-post="/undo/1"' in live and 'hx-swap-oob="true"' in live and 'id="undo-toast"' in live
    preview = _render(app, '{{ toast("Done.", undo_url="/undo/1", preview=true) }}')
    assert "hx-post" not in preview and "x-data" not in preview and "Undo" in preview


def test_an_inline_toast_does_not_take_the_layout_slot_id(app) -> None:
    # Two elements with id="undo-toast" would send the Undo response into the
    # empty layout slot and leave the visible toast in place.
    inline = _render(app, '{{ toast("Done.", undo_url="/undo/1") }}')
    assert 'id="undo-toast"' not in inline
    assert 'hx-target="closest .toast"' in inline
    named = _render(app, '{{ toast("Done.", undo_url="/undo/1", id="t2") }}')
    assert 'id="t2"' in named


def test_card_wraps_its_call_block(app) -> None:
    html = _render(app, '{% call card("pad") %}<p>Inside</p>{% endcall %}')
    assert '<div class="card pad"><p>Inside</p></div>' in html
    assert '<div class="card">' in _render(app, "{% call card() %}x{% endcall %}")


def test_the_new_layout_does_not_boost_links(client: TestClient) -> None:
    # The old layout boosts; htmx drops <head> from a boosted response, so a
    # boosted click between the layouts keeps the wrong CSS and scripts.
    html = client.get("/ui/").text
    assert "hx-boost" not in html.split("<body", 1)[1].split(">", 1)[0]
    assert 'hx-boost="true"' not in html


# --- the plain-copy helper (an instrument is checked on known cases) ----------


@pytest.mark.parametrize(
    "html",
    [
        "<p>Your score is 8</p>",
        "<p>Scored today</p>",
        "<p>Asking the LLM</p>",
        "<p>Uses a regex</p>",
        "<p>Stage: applied</p>",
        "<p>Run triage now</p>",
        "<p>The prompt is long</p>",
        "<p>Your API token</p>",
        "<p>Running anthropic/claude-sonnet-4.6</p>",
        "<p>Using vendor/model-9b:free</p>",
        "<p>Rated 7/10</p>",
        "<p>Rated 7 out of 10</p>",
        "<p>Change: +3 points</p>",
        "<p>Down -2 this week</p>",
        '<span aria-label="Match score 8">x</span>',
        '<input placeholder="Paste your token">',
        '<input type="submit" value="Run triage">',
        "<p>Using deepseek today</p>",
        "<p>Rated 3/10</p>",
    ],
)
def test_assert_plain_rejects_jargon_and_numbers_that_judge(html: str) -> None:
    assert plain_copy_problems(html), html
    with pytest.raises(AssertionError):
        assert_plain(html)


@pytest.mark.parametrize(
    "html",
    [
        "<p>Three jobs are ready for a decision.</p>",
        "<p>Strong match</p>",
        "<p>Open 9-5, Monday to Friday, and/or Saturday</p>",
        "<p>Call 555-0100 on the 3rd. It costs $4.50.</p>",
        "<script>var score = 8; var token = 1;</script><style>.stage{}</style><p>Fine</p>",
        '<a class="mm3" href="/board/stage">Open</a>',
        "<p>Sent 10/10/2026, follow up 11/10/2026</p>",
        "<p>Applied Mar 10</p>",
        "<p>Model x10/10 build</p>",
        '<input type="text" value="anything">',
    ],
)
def test_assert_plain_accepts_plain_copy(html: str) -> None:
    assert_plain(html)


def test_the_helper_sees_text_through_attributes_but_not_through_scripts() -> None:
    assert "Strong match" in visible_text('<span aria-label="Strong match"></span>')
    assert "score" not in visible_text("<script>score</script>")
