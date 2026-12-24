"""Can the scorer use the two rule files, and what to say when it cannot (#1420).

``config/prefilter_rules.yaml`` and ``config/excluded_employers.yaml`` are read for every job before it is
scored. One entry that does not compile, alone or beside the others, makes the whole file unusable, and
then no job can be scored. :func:`problem_in` is the one check: ``/config/``, the onboarding injector and
the excluded-employers settings call it before they write, and :func:`broken` runs it on the files on disk
for triage, the health check and the pages. It uses the loader's own builders, so it refuses exactly what
scoring refuses. A file that is changed on disk is only reported, not refused.

The words the user reads about it are here too, because the health check and the web pages share them.
"""

from __future__ import annotations

import functools
from collections.abc import Sequence
from dataclasses import dataclass

import yaml

from findajob import config_loader
from findajob.config_loader import ConfigError

TITLE_RULES = "config/prefilter_rules.yaml"
EXCLUDED_EMPLOYERS = "config/excluded_employers.yaml"
RULE_FILES = (TITLE_RULES, EXCLUDED_EMPLOYERS)

SHOWN_MAX = 120  # characters of a broken entry that are shown


@dataclass(frozen=True)
class Problem:
    """Why the scorer cannot use ``file``. ``entry`` is the first entry it cannot use and ``line`` the
    line (from 1) the YAML reader stopped at; both are ``None`` when neither can be named."""

    file: str
    entry: str | None = None
    line: int | None = None


def _build(relpath: str, data: dict) -> None:
    if relpath == TITLE_RULES:
        config_loader._build_hard_reject_rules(data)
        config_loader._build_narrowed_rules(data)
    else:
        config_loader._build_excluded_employers(data)


def _compiles(patterns: list[str]) -> bool:
    try:
        config_loader._compile_patterns(patterns, config_loader._RULES_PATH, "check")
    except ConfigError:
        return False
    return True


def _first_unusable(patterns: list[str]) -> str | None:
    """The first pattern that does not compile alone, else the one that breaks the joined set."""
    for p in patterns:
        if not _compiles([p]):
            return p
    if _compiles(patterns):
        return None
    works, fails = 0, len(patterns)  # the first ``works`` patterns join, the first ``fails`` do not
    while fails - works > 1:
        middle = (works + fails) // 2
        if _compiles(patterns[:middle]):
            works = middle
        else:
            fails = middle
    return patterns[fails - 1]


def _strings(value: object) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _pattern_lists(relpath: str, data: dict) -> list[list[str]]:
    """The patterns the loader joins, one list for each join, and each rule exception on its own."""
    if relpath == EXCLUDED_EMPLOYERS:
        return [_strings(data.get("regex"))]
    hard_rejects = data.get("hard_rejects")
    rules = [p for v in hard_rejects.values() for p in _strings(v)] if isinstance(hard_rejects, dict) else []
    entries = data.get("rule_exceptions")
    entries = [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []
    exceptions = [p for e in entries for p in _strings(e.get("except"))]
    return [rules, _strings(data.get("context_suppressors")), *([p] for p in exceptions)]


@functools.lru_cache(maxsize=8)
def problem_in(relpath: str, text: str) -> Problem | None:
    """Why the scorer could not use ``text`` as ``relpath`` (one of :data:`RULE_FILES`), or ``None``.

    An empty file, or one with comments only, is usable: it hides nothing.
    """
    if not text.strip():
        return None
    try:
        data = yaml.safe_load(text)
    except Exception as e:  # noqa: BLE001 - as in the loader: ValueError, KeyError and others
        mark = getattr(e, "problem_mark", None)
        return Problem(relpath, line=mark.line + 1 if mark is not None else None)
    if data is None:
        return None
    if not isinstance(data, dict):
        return Problem(relpath)
    try:
        _build(relpath, data)
    except ConfigError:
        found = (_first_unusable(patterns) for patterns in _pattern_lists(relpath, data) if patterns)
        return Problem(relpath, entry=next((p for p in found if p is not None), None))
    return None


def broken() -> tuple[Problem, ...]:
    """The rule files on disk that the scorer cannot use now, title rules first. Reads both files every time."""
    problems: list[Problem] = []
    for relpath, path in (
        (TITLE_RULES, config_loader._RULES_PATH),
        (EXCLUDED_EMPLOYERS, config_loader._EXCLUDED_EMPLOYERS_PATH),
    ):
        try:
            problem = problem_in(relpath, path.read_text())
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError):
            problem = Problem(relpath)
        if problem is not None:
            problems.append(problem)
    return tuple(problems)


def title_rules_broken() -> bool:
    return any(p.file == TITLE_RULES for p in broken())


# ── Words ─────────────────────────────────────────────────────────────────────

CARD_TITLE = "findajob has stopped judging new jobs"
FIX_RULES = "Fix the rules"
FIX_LIST = "Fix the list"
TITLE_RULES_UNREADABLE = "findajob can't read your title rules right now. Next steps has a button to fix them."
CANNOT_ADD = "findajob can't read your title rules, so it couldn't add this one. Next steps has a button to fix them."

_NAME = {TITLE_RULES: "your title rules", EXCLUDED_EMPLOYERS: "your list of excluded employers"}
_NAME_ON_CARD = {**_NAME, TITLE_RULES: "your title rules, the list that hides jobs by their title"}
_ENTRY = {TITLE_RULES: "rule", EXCLUDED_EMPLOYERS: "entry"}
_NOT_SAVED = "Not saved, and the file hasn't changed. "


def _shown(entry: str) -> str:
    return entry if len(entry) <= SHOWN_MAX else entry[:SHOWN_MAX].rstrip() + "…"


def _fixed(problems: Sequence[Problem]) -> str:
    if len(problems) > 1:
        return "both are fixed"
    return "the rules are fixed" if problems[0].file == TITLE_RULES else "the list is fixed"


def card_line(problems: Sequence[Problem]) -> str:
    """The Next steps card's line for one or both files; ``problems`` is not empty."""
    names = [_NAME_ON_CARD[p.file] for p in problems]
    parts = [f"It can't read {names[0]}." if len(names) == 1 else f"It can't read {names[0]}, or {names[1]}."]
    parts += [f"The {_ENTRY[p.file]} it can't use: “{_shown(p.entry)}”." for p in problems if p.entry is not None]
    parts.append(f"New jobs are kept, and findajob judges them at the next search after {_fixed(problems)}.")
    parts.append("If you're not sure how, ask the person who runs your findajob.")
    return " ".join(parts)


def alert_line(problems: Sequence[Problem]) -> str:
    """The health check's line for one or both files; ``problems`` is not empty."""
    names = " or ".join(_NAME[p.file] for p in problems)
    return (
        f"ERROR: findajob can't read {names}, so it isn't scoring new jobs. They are kept, and get scored "
        f"at the next search after {_fixed(problems)}. Next steps shows what to do."
    )


def not_saved(problem: Problem) -> str:
    """The answer at ``/config/`` when a save is refused."""
    if problem.entry is not None:
        return f"{_NOT_SAVED}findajob can't use this {_ENTRY[problem.file]}: {_shown(problem.entry)}"
    if problem.line is not None:
        return f"{_NOT_SAVED}findajob can't read line {problem.line}."
    what = "these title rules" if problem.file == TITLE_RULES else "this list of excluded employers"
    return f"{_NOT_SAVED}findajob can't read {what}."


def interview_message(problem: Problem) -> str:
    """The answer when onboarding cannot finish because of the title rules the interview wrote."""
    if problem.entry is None:
        return (
            "findajob can't read the title rules from your interview, so nothing was saved. Send this message below, "
            "then click Finalize again: Please write prefilter_rules.yaml again. It can't be read as YAML rules."
        )
    return (
        "One of the title rules from your interview doesn't work, so nothing was saved. Send this message below, "
        "then click Finalize again: Please write prefilter_rules.yaml again. "
        f"This rule doesn't work: {_shown(problem.entry)}"
    )
