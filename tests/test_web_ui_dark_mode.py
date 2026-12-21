"""Dark mode for the redesigned pages (#1408).

``ui.css`` holds the light tokens on ``:root`` and the dark tokens on ``:root`` inside
``@media (prefers-color-scheme: dark)``, so the pages follow the device setting with no
script. These tests pin that switch, check that every colour token has a dark value, and
check the text/background token pairs the pages' styles combine at 4.5:1 or more in both
themes (the #1399 pairs, plus text on the tinted notes and the inverted chip and toast).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import findajob.web

STATIC = Path(findajob.web.__file__).parent / "static"
TEMPLATES = Path(findajob.web.__file__).parent / "templates"
UI_CSS = STATIC / "ui.css"

_DARK_MEDIA = "@media (prefers-color-scheme: dark)"
_TOKEN_RE = re.compile(r"--([a-z0-9-]+):\s*([^;]+);")
_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def _block_after(css: str, start: int) -> str:
    """Return the text between the first ``{`` at or after ``start`` and its matching ``}``."""
    open_at = css.index("{", start)
    depth = 0
    for i in range(open_at, len(css)):
        if css[i] == "{":
            depth += 1
        elif css[i] == "}":
            depth -= 1
            if depth == 0:
                return css[open_at + 1 : i]
    raise AssertionError("unbalanced braces in ui.css")


def _tokens(block: str) -> dict[str, str]:
    return {name: value.strip() for name, value in _TOKEN_RE.findall(block)}


def _themes() -> tuple[dict[str, str], dict[str, str]]:
    css = UI_CSS.read_text(encoding="utf-8")
    light = _tokens(_block_after(css, css.index(":root {")))
    media_at = css.index(_DARK_MEDIA)
    media = _block_after(css, media_at)
    dark = _tokens(_block_after(media, media.index(":root")))
    return light, dark


def _colour_tokens(theme: dict[str, str]) -> dict[str, str]:
    return {name: value for name, value in theme.items() if _HEX_RE.match(value)}


def _luminance(hex_colour: str) -> float:
    channels = [int(hex_colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(fg: str, bg: str) -> float:
    a, b = sorted((_luminance(fg), _luminance(bg)), reverse=True)
    return (a + 0.05) / (b + 0.05)


_TEXT = ["ink", "ink-2", "ink-3", "accent", "good", "warn", "bad", "violet"]
_SURFACES = ["canvas", "surface", "sunk"]
_SOFTS = ["accent-soft", "good-soft", "warn-soft", "bad-soft", "violet-soft"]
# Warn text sits on warn-soft or on a card, never on sunk or another tone's -soft: in light
# mode it is 4.43:1 on sunk and 4.18-4.42:1 on the other -soft colours, so a style that puts
# it there needs a darker light --warn first.
_UNUSED = {("warn", "sunk")}
_PAIRS = (
    [(fg, bg) for fg in _TEXT for bg in _SURFACES if (fg, bg) not in _UNUSED]
    + [(tone, f"{tone}-soft") for tone in ("accent", "good", "warn", "bad", "violet")]
    # Body and muted text on the tinted notes (.why, .job-alert, .doc-flag, .step .ic).
    + [(fg, soft) for fg in ("ink", "ink-2", "ink-3") for soft in _SOFTS]
    + [("accent-ink", "accent"), ("surface", "ink")]  # the main button; a selected chip and a toast
)


def test_ui_css_has_one_dark_switch_driven_by_the_device_setting() -> None:
    css = UI_CSS.read_text(encoding="utf-8")
    assert css.count(_DARK_MEDIA) == 1
    # The dark values live in the media rule only: no attribute switch that nothing sets.
    assert "data-theme" not in css


def test_ui_css_tells_the_browser_both_schemes_are_supported() -> None:
    css = UI_CSS.read_text(encoding="utf-8")
    root = _block_after(css, css.index(":root {"))
    assert re.search(r"color-scheme:\s*light dark;", root)


def test_layout_declares_both_schemes_before_the_stylesheet_loads() -> None:
    html = (TEMPLATES / "ui" / "base.html").read_text(encoding="utf-8")
    meta = html.index('<meta name="color-scheme" content="light dark">')
    assert meta < html.index('href="/static/ui.css"')


def test_every_colour_token_has_a_dark_value() -> None:
    light, dark = _themes()
    light_colours = _colour_tokens(light)
    assert len(light_colours) >= 19
    assert set(_colour_tokens(dark)) == set(light_colours)
    # Shadows are tuned for each background too.
    assert {"sh-1", "sh-2"} <= set(dark)


@pytest.mark.parametrize("fg,bg", _PAIRS, ids=[f"{f}-on-{b}" for f, b in _PAIRS])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_text_pairs_are_readable_in_both_themes(theme: str, fg: str, bg: str) -> None:
    light, dark = _themes()
    tokens = light if theme == "light" else dark
    ratio = _contrast(tokens[fg], tokens[bg])
    assert ratio >= 4.5, f"{fg} on {bg} is {ratio:.2f}:1 in {theme}"


def test_contrast_check_fails_a_known_bad_pair() -> None:
    # Instrument check: the mockup's muted text failed on the sunk surface (#1399).
    assert _contrast("#7a808a", "#efede8") < 4.5
    assert _contrast("#000000", "#ffffff") == pytest.approx(21.0)
