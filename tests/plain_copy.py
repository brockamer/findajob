"""Plain-language check for user-facing copy (#1395 plain-language rule).

The redesigned pages say what a thing means for the user: no internal
vocabulary, no model names, no numbers that stand for a judgement. Page tests
call ``assert_plain(html)`` on a rendered page; later redesign PRs reuse it.

``visible_text`` is what a person reads or hears: the text of the page, plus the
attributes a screen reader or a hover shows (``aria-label``, ``title``, ``alt``,
``placeholder``, and the ``value`` of a submit, button or reset input). Script
and style bodies are left out.

Known limits: a bare number next to a word ("Match: 8", "85% match") is not
caught, and only the model families listed below are. Write dates as words
("Mar 10"): a short date such as "3/10" reads as a mark out of ten and fails.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser

# Words the user should never meet. Whole words, any case.
JARGON_WORDS = (
    "score",
    "scores",
    "scored",
    "scoring",
    "llm",
    "regex",
    "stage",
    "stages",
    "triage",
    "fingerprint",
    "prompt",
    "prompts",
    "token",
    "tokens",
    "openrouter",
    "claude",
    "gpt",
    "gemini",
    "llama",
    "sonnet",
    "opus",
    "haiku",
    "deepseek",
    "mistral",
    "qwen",
)
_JARGON_RE = re.compile(r"\b(" + "|".join(JARGON_WORDS) + r")\b", re.IGNORECASE)
# A model id: vendor/name with a digit in the name, or any ":free" suffix.
_MODEL_ID_RE = re.compile(r"\b[a-z][a-z0-9-]*/[a-z][a-z0-9.-]*\d[a-z0-9.-]*\b|:free\b", re.IGNORECASE)
# A signed number ("+3", "-2", "−1") not glued to a word or a range ("9-5").
_SIGNED_NUMBER_RE = re.compile(r"(?<![\w.])[+\-−]\d")
# A mark out of ten ("7/10", "7 out of 10"), but not part of a full date ("10/10/2026").
_OUT_OF_TEN_RE = re.compile(r"\b(?<![\d/])\d+(?:\.\d+)?\s*(?:/|out of)\s*10\b(?!/\d)", re.IGNORECASE)

_READABLE_ATTRS = ("aria-label", "title", "alt", "placeholder")
_SKIP_TAGS = {"script", "style"}
_BUTTON_INPUTS = {"submit", "button", "reset"}


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP_TAGS:
            self._skip += 1
            return
        for name, value in attrs:
            if name in _READABLE_ATTRS and value:
                self.parts.append(value)
        if tag == "input" and (dict(attrs).get("type") or "").lower() in _BUTTON_INPUTS:
            value = dict(attrs).get("value")
            if value:
                self.parts.append(value)

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def visible_text(html: str) -> str:
    """The words a person reads or hears on the page, whitespace collapsed."""
    parser = _Text()
    parser.feed(html)
    parser.close()
    return " ".join(" ".join(parser.parts).split())


def plain_copy_problems(html: str) -> list[str]:
    """Every jargon word, model id, signed number or mark out of ten in the visible text."""
    text = visible_text(html)
    problems = [f"jargon word: {m.group(0)!r}" for m in _JARGON_RE.finditer(text)]
    problems += [f"model id: {m.group(0)!r}" for m in _MODEL_ID_RE.finditer(text)]
    problems += [f"signed number: {text[m.start() : m.end() + 3]!r}" for m in _SIGNED_NUMBER_RE.finditer(text)]
    problems += [f"mark out of ten: {m.group(0)!r}" for m in _OUT_OF_TEN_RE.finditer(text)]
    return problems


def assert_plain(html: str) -> None:
    problems = plain_copy_problems(html)
    assert not problems, "copy is not plain language: " + "; ".join(problems)
