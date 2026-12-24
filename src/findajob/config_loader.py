"""Loads prefilter rules and companies-of-interest from gitignored configs.

Reads from BASE/config/:
  - prefilter_rules.yaml        (hard_rejects + context_suppressors + rule_exceptions)
  - in_domain_patterns.yaml     (positive + poison)
  - target_companies.md         (Tier 1 section parsed for case-insensitive match)

Missing files emit a UserWarning and return no-op sentinels so the pipeline
degrades gracefully on a fresh install. Malformed files raise ConfigError.
"""

from __future__ import annotations

import contextlib
import functools
import json
import re
import textwrap
import threading
import warnings
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

import yaml

from findajob.audit import log_event
from findajob.paths import BASE

# Module-level paths (overridden in tests via conftest)
_RULES_PATH = Path(BASE) / "config" / "prefilter_rules.yaml"
_IN_DOMAIN_PATH = Path(BASE) / "config" / "in_domain_patterns.yaml"
_TARGET_COMPANIES_PATH = Path(BASE) / "config" / "target_companies.md"
_EXCLUDED_EMPLOYERS_PATH = Path(BASE) / "config" / "excluded_employers.yaml"
_REJECT_REASONS_PATH = Path(BASE) / "config" / "reject_reasons.yaml"
_SPEND_CEILING_PATH = Path(BASE) / "config" / "spend_ceiling.txt"
_PROFILE_PATH = Path(BASE) / "candidate_context" / "profile.md"
_RANKING_BOOST_TERMS_PATH = Path(BASE) / "config" / "ranking_boost_terms.yaml"
_TITLE_SIGNAL_KEYWORDS_PATH = Path(BASE) / "config" / "title_signal_keywords.yaml"
_CRITIQUE_THEME_STOPWORDS_PATH = Path(BASE) / "config" / "critique_theme_stopwords.yaml"

# Field-agnostic fallback used when `config/reject_reasons.yaml` is missing or
# `reasons:` is empty. Operator stacks override via the file (interview-emitted
# in a follow-up to #429); fresh installs and new deployments see this default.
_DEFAULT_REJECT_REASONS: tuple[str, ...] = (
    "Not relevant",
    "Skills Mismatch",
    "Geography",
    "Compensation",
    "Company Not a Fit",
    "Stale/Closed",
    "Already Applied",
    "Not a good fit",
    "Company passed",
    "Other",
)
# The public name: the job page falls back to these when the reasons file is unreadable.
DEFAULT_REJECT_REASONS: tuple[str, ...] = _DEFAULT_REJECT_REASONS
# "Low Fit Score" is the old name of "Not a good fit" (#1401). Stored rows still
# carry it, and a saved reject_reasons.yaml never lists it, so it is in the set
# here as well as being added by `REJECT_REASON_ALIASES` when a file is read.
_DEFAULT_TITLE_SIGNAL_REASONS: frozenset[str] = frozenset({"Skills Mismatch", "Not a good fit", "Low Fit Score"})

# Old reject-reason label -> the label that replaced it (#1401). Rows already in
# the database keep the old label; it is never rewritten. When the new label is
# listed and the old one is not, the old label gets the new label's title-signal
# flag and scorer scope when the files are read, so it keeps teaching the same
# thing. A file that lists the old label itself is read exactly as written.
REJECT_REASON_ALIASES: dict[str, str] = {"Low Fit Score": "Not a good fit"}


def legacy_reject_labels(reasons: Iterable[str]) -> tuple[str, ...]:
    """The old labels that stand in for a listed, renamed reason (#1401).

    An alias key qualifies when its target label is in `reasons` and the key is
    not itself listed. These are values stored rows can still carry, so a filter
    must accept them; they are never added to `reasons`, which feeds the chips.
    """
    listed = set(reasons)
    return tuple(old for old, new in REJECT_REASON_ALIASES.items() if new in listed and old not in listed)


# Field-agnostic default for the outreach contact-ranking domain boost: empty.
# Domain vocabulary is operator/field-specific, so it lives ONLY in gitignored
# config/ranking_boost_terms.yaml — never in tracked code (#964). An operator
# who wants a domain boost seeds that file; everyone else gets no domain tier.
_DEFAULT_RANKING_BOOST_TERMS: frozenset[str] = frozenset()

# Non-empty field-neutral default for the analyze_feedback title-keyword signal
# (#1004) — universal job-title words present in every career field. Operators
# override with their own (typically field-specific) vocabulary via
# config/title_signal_keywords.yaml; the default keeps that analysis section
# useful out of the box. Mirrors _DEFAULT_REJECT_REASONS, NOT the empty
# ranking-boost default. No field-specific terms here.
_DEFAULT_TITLE_SIGNAL_KEYWORDS: tuple[str, ...] = (
    "manager",
    "engineer",
    "senior",
    "director",
    "lead",
    "program",
)

# Field-neutral default denylist for the critique recurring-themes surface
# (#995). These are the recruiter-critic's own *artifact-frame* vocabulary —
# words that name the document being critiqued ("your cover letter", "the
# resume summary", "the opener quote") rather than a substantive, transferable
# flaw. They recur across more companies than the genuine signal terms, so the
# corpus-scaled frequency floor (#932/#951) structurally cannot separate them;
# only a vocabulary denylist can. Deliberately career-neutral — no domain terms
# — so the themes that survive stay the candidate's own. Operators extend this
# (e.g. with role words like "director"/"former" that are noise on THEIR corpus
# but could be signal on someone else's) via config/critique_theme_stopwords.yaml.
_DEFAULT_CRITIQUE_THEME_STOPWORDS: frozenset[str] = frozenset(
    {"cover", "letter", "resume", "opener", "quote", "summary", "bullet"}
)

# Tier 1 parser — moved from findajob.onboarding.injector (#211).
_TIER1_HEADING_RE = re.compile(r"^##\s+tier\s*1\b[^\n]*", re.IGNORECASE | re.MULTILINE)
_NEXT_H2_RE = re.compile(r"^##\s+\S", re.MULTILINE)
_BULLET_RE = re.compile(r"^\s*(?:[-*]\s+|\d+\.\s+)(.*)")
_SPLIT_COMMENTARY_RE = re.compile(r"\s+[—-]\s+|\s+\(")
# Markdown table support: header row precedes a separator row of `---` cells;
# body rows have a non-empty first cell holding the company name.
_TABLE_ROW_RE = re.compile(r"^\s*\|(.+)\|\s*$")
_TABLE_SEPARATOR_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*$")
# Tier 1 multi-name joiner: an operator writing "Google / DeepMind" as one
# bullet or table row means "match either name". Without splitting, the
# substring check `t in c` fails for both ("google / deepmind" is a substring
# of nothing real). Requires surrounding whitespace so legitimate single-name
# uses like "S&P/TSX" or "Boeing/Northrop" — written without spaces around
# the slash — pass through untouched. ` & ` is deliberately NOT split — many
# real company names contain ampersand (Procter & Gamble, Johnson & Johnson,
# Black & Decker), so splitting on ` & ` would corrupt valid entries.
_NAME_JOINER_RE = re.compile(r"\s+/\s+")

# Sentinel regex that never matches anything. Used when a config is missing
# or empty. Returned in place of None so callers don't need a None-check.
_NEVER_MATCH = re.compile(r"(?!x)x")


@dataclass(frozen=True)
class NarrowedRules:
    """The title rules compiled one by one, for a file in which some rule carries exceptions (#1537)."""

    plain: tuple[re.Pattern[str], ...]  # rules without exceptions
    excepted: tuple[tuple[re.Pattern[str], tuple[re.Pattern[str], ...]], ...]  # (rule, its own exceptions)


class TitleRules(NamedTuple):
    """Everything the title check needs, from one read of the file."""

    reject_re: re.Pattern[str]
    suppressor_re: re.Pattern[str] | None  # None without suppressors
    narrowed: NarrowedRules | None  # None when no rule has an exception


_EXCEPTION_ENTRY_KEYS = frozenset({"category", "pattern", "except"})

# Every read-modify-write of prefilter_rules.yaml holds this, so two saves cannot drop each other's change.
_RULES_WRITE_LOCK = threading.RLock()


def _rules_writer[**P](write: Callable[P, None]) -> Callable[P, None]:
    @functools.wraps(write)
    def locked(*args: P.args, **kwargs: P.kwargs) -> None:
        with _RULES_WRITE_LOCK:
            write(*args, **kwargs)

    return locked


# Caches
# One object, so a thread that sees the rules sees their exceptions too: without them it hides a job for good.
_hard_reject_cache: TitleRules | None = None
# Counts the resets. A load keeps its result only if no reset came after it started, or rules read from
# an old file would stay in use after a writer changed the file and reset the cache.
_title_rules_generation = 0
# Held only to store or to reset, never while a file is read or another lock is taken.
_TITLE_RULES_LOCK = threading.Lock()
_in_domain_cache: tuple[re.Pattern[str], re.Pattern[str] | None] | None = None
_companies_cache: frozenset[str] | None = None
# Note: reject_reasons and excluded_employers are intentionally NOT cached so
# /settings/reject-reasons/ (#490) and /settings/excluded-employers/ (#729)
# saves take effect on the next request without a process restart. Cost is
# negligible — small YAML, parse-per-call is microseconds.

# Warnings emitted (dedup per process)
_warned: set[str] = set()


class ConfigError(Exception):
    """Raised when a config file is malformed (bad YAML, bad regex, wrong shape)."""


# What the regex compiler raises on a pattern it cannot use: a repeat count that is too large is an
# OverflowError, very deep nesting a RecursionError, and flags that exclude each other a ValueError, not a
# ``re.error``. Catch these wherever a rule from a file or from the user is compiled (#1420).
REGEX_ERRORS = (re.error, ValueError, OverflowError, RecursionError)


class PatternError(ConfigError):
    """A title pattern the prefilter cannot use: it does not compile, breaks the joined rule, or is empty-matching."""


class RuleNotFound(ConfigError):
    """The title rule to remove is not in prefilter_rules.yaml, or there is no such file."""


class ProfileSectionMissing(ConfigError):
    """profile.md is missing, or has no ``## Excluded Categories`` section. Nothing is created."""


def _build_hard_reject_rules(data: dict) -> tuple[re.Pattern[str], re.Pattern[str] | None]:
    """Validate a parsed ``prefilter_rules.yaml`` mapping and compile it: (reject_re, suppressor_re).

    The one place the loader's rules live. :func:`load_hard_reject_rules` calls it on the file, and
    :func:`add_prefilter_title_pattern` calls it on the text it is about to write, so the writer
    can never leave a file this function refuses.
    """
    hard_rejects = data.get("hard_rejects", {})
    if not isinstance(hard_rejects, dict):
        raise ConfigError(
            f"prefilter_rules.yaml: 'hard_rejects' must be a mapping of category→list, "
            f"got {type(hard_rejects).__name__}"
        )

    reject_patterns: list[str] = []
    for category, patterns in hard_rejects.items():
        if not isinstance(patterns, list):
            raise ConfigError(
                f"prefilter_rules.yaml: hard_rejects['{category}'] must be a list, got {type(patterns).__name__}"
            )
        for p in patterns:
            if not isinstance(p, str):
                raise ConfigError(f"prefilter_rules.yaml: pattern in '{category}' is not a string: {p!r}")
            reject_patterns.append(p)

    reject_re = _compile_patterns(reject_patterns, _RULES_PATH, "hard_rejects")

    suppressors = data.get("context_suppressors", []) or []
    if not isinstance(suppressors, list):
        raise ConfigError(
            f"prefilter_rules.yaml: 'context_suppressors' must be a list, got {type(suppressors).__name__}"
        )
    for p in suppressors:
        if not isinstance(p, str):
            raise ConfigError(f"prefilter_rules.yaml: context_suppressor pattern is not a string: {p!r}")

    suppressor_re: re.Pattern[str] | None = None
    if suppressors:
        suppressor_re = _compile_patterns(suppressors, _RULES_PATH, "context_suppressors")

    _parse_rule_exceptions(data)

    return reject_re, suppressor_re


def compile_title_pattern(pattern: str, label: str = "hard_rejects") -> re.Pattern[str]:
    """One pattern, compiled the way the prefilter compiles it. Raises ConfigError if it cannot be."""
    return _compile_patterns([pattern], _RULES_PATH, label)


def compile_suppressors(patterns: list[str]) -> re.Pattern[str] | None:
    """The ``context_suppressors`` as the prefilter matches them, or ``None`` when there are none."""
    return _compile_patterns(patterns, _RULES_PATH, "context_suppressors") if patterns else None


def _parse_rule_exceptions(data: dict) -> dict[tuple[str, str], tuple[str, ...]]:
    """Validate ``rule_exceptions``: {(category, stripped rule pattern): its exception patterns}.

    The one validator of the key. Two entries for one rule merge. An entry may hold other keys, so that
    a file written by a later version still loads after a rollback: they are ignored here
    (:func:`_unknown_entry_keys`). An empty ``except:`` is an empty list. A missing key or a value that
    cannot be read is refused.
    """
    entries = data.get("rule_exceptions") or []
    if not isinstance(entries, list):
        raise ConfigError(f"prefilter_rules.yaml: 'rule_exceptions' must be a list, got {type(entries).__name__}")

    merged: dict[tuple[str, str], list[str]] = {}
    for entry in entries:
        if not isinstance(entry, dict) or not _EXCEPTION_ENTRY_KEYS <= entry.keys():
            raise ConfigError(
                f"prefilter_rules.yaml: a rule_exceptions entry needs category, pattern and except: {entry!r}"
            )
        category, pattern, excepts = entry["category"], entry["pattern"], entry["except"]
        if excepts is None:  # "except:" with nothing under it, or only comments
            excepts = []
        if not isinstance(category, str) or not isinstance(pattern, str) or not isinstance(excepts, list):
            raise ConfigError(f"prefilter_rules.yaml: wrong type in a rule_exceptions entry: {entry!r}")
        kept = merged.setdefault((category, pattern.strip()), [])
        for value in excepts:
            if not isinstance(value, str):
                raise ConfigError(f"prefilter_rules.yaml: rule exception is not a string: {value!r}")
            compile_title_pattern(value, "rule_exceptions")
            if value not in kept:
                kept.append(value)
    return {rule: tuple(values) for rule, values in merged.items() if values}


def _unknown_entry_keys(data: dict) -> dict[tuple[str, str], list[dict]]:
    """The keys this version does not know, of each entry that has any, by rule. ``data`` must be validated."""
    out: dict[tuple[str, str], list[dict]] = {}
    for entry in data.get("rule_exceptions") or []:
        unknown = {k: v for k, v in entry.items() if k not in _EXCEPTION_ENTRY_KEYS}
        if unknown:
            out.setdefault((entry["category"], entry["pattern"].strip()), []).append(unknown)
    return out


def _build_narrowed_rules(data: dict) -> NarrowedRules | None:
    """The rules of a validated file one by one, or None when no rule in it has an exception."""
    exceptions = _parse_rule_exceptions(data)
    if not exceptions:
        return None
    plain: list[re.Pattern[str]] = []
    excepted: list[tuple[re.Pattern[str], tuple[re.Pattern[str], ...]]] = []
    for category, patterns in (data.get("hard_rejects") or {}).items():
        for p in patterns:
            rule = compile_title_pattern(p, "hard_rejects")
            own = exceptions.get((category, p.strip()))
            if own:
                excepted.append((rule, tuple(compile_title_pattern(e, "rule_exceptions") for e in own)))
            else:
                plain.append(rule)
    return NarrowedRules(tuple(plain), tuple(excepted)) if excepted else None


def load_hard_reject_rules() -> tuple[re.Pattern[str], re.Pattern[str] | None]:
    """(reject_re, suppressor_re) of :func:`load_title_rules`."""
    rules = load_title_rules()
    return rules[0], rules[1]


def _log_unknown_entry_keys(data: dict) -> None:
    """One event per load naming the ignored keys (never their values). A failed log stops nothing."""
    keys = sorted({str(k) for blocks in _unknown_entry_keys(data).values() for block in blocks for k in block})
    if keys:
        with contextlib.suppress(OSError):
            log_event("rule_exceptions_unknown_key", keys=keys)


def load_title_rules() -> TitleRules:
    """The title rules, cached until :func:`_reset_cache`.

    The answer is always one whole read of the file. A reset during the load means the file may have
    changed since: the answer is then returned but not kept, so the next call reads the file again.
    A missing or empty file hides nothing; an unreadable one raises ``ConfigError``.
    """
    global _hard_reject_cache
    cached = _hard_reject_cache  # read once: a reset may land on any line
    if cached is not None:
        return cached

    generation = _title_rules_generation  # before the file is read
    data = _safe_load_yaml(_RULES_PATH, "prefilter_rules.yaml")
    if data is None:
        rules = TitleRules(_NEVER_MATCH, None, None)
    else:
        rules = TitleRules(*_build_hard_reject_rules(data), _build_narrowed_rules(data))
        _log_unknown_entry_keys(data)
    with _TITLE_RULES_LOCK:
        if _title_rules_generation == generation:
            _hard_reject_cache = rules
    return rules


def load_rule_exceptions() -> dict[tuple[str, str], tuple[str, ...]]:
    """{(category, stripped rule pattern): exception patterns}, read from the file now. Not cached."""
    data = _safe_load_yaml(_RULES_PATH, "prefilter_rules.yaml")
    return {} if data is None else _parse_rule_exceptions(data)


def load_hard_reject_patterns() -> tuple[list[tuple[str, str]], list[str]]:
    """(rules, suppressor_patterns). rules is a list of (category, pattern) pairs.

    Unlike load_hard_reject_rules(), which compiles every category into one
    alternation for prefilter matching, this keeps each rule's own category
    and pattern string intact so a caller can name the specific rule that
    matched (health_check's Target-Role-overlap warning, #1265). Not cached —
    called at most once per health-check run. Missing/empty config returns
    ([], []), mirroring load_hard_reject_rules' no-op-for-missing-config
    behavior. Each hard-reject pattern is compile-checked here too (#1284):
    without it, a rule with an invalid pattern passed load silently, and the
    caller's own re.compile of it failed the same way the live prefilter's
    load_hard_reject_rules() already does loudly — except here the failure
    was swallowed instead of surfaced.
    """
    data = _safe_load_yaml(_RULES_PATH, "prefilter_rules.yaml")
    if data is None:
        return ([], [])

    hard_rejects = data.get("hard_rejects", {})
    if not isinstance(hard_rejects, dict):
        raise ConfigError(
            f"prefilter_rules.yaml: 'hard_rejects' must be a mapping of category→list, "
            f"got {type(hard_rejects).__name__}"
        )

    rules: list[tuple[str, str]] = []
    for category, patterns in hard_rejects.items():
        if not isinstance(patterns, list):
            raise ConfigError(
                f"prefilter_rules.yaml: hard_rejects['{category}'] must be a list, got {type(patterns).__name__}"
            )
        for p in patterns:
            if not isinstance(p, str):
                raise ConfigError(f"prefilter_rules.yaml: pattern in '{category}' is not a string: {p!r}")
            try:
                re.compile(p)
            except REGEX_ERRORS as e:
                raise ConfigError(
                    f"prefilter_rules.yaml: invalid regex in hard_rejects['{category}']: {p!r} — {e}"
                ) from e
            rules.append((category, p))

    suppressors = data.get("context_suppressors", []) or []
    if not isinstance(suppressors, list):
        raise ConfigError(
            f"prefilter_rules.yaml: 'context_suppressors' must be a list, got {type(suppressors).__name__}"
        )
    for p in suppressors:
        if not isinstance(p, str):
            raise ConfigError(f"prefilter_rules.yaml: context_suppressor pattern is not a string: {p!r}")

    _parse_rule_exceptions(data)  # an unreadable file is unreadable to every reader

    return (rules, list(suppressors))


def load_in_domain_rules() -> tuple[re.Pattern[str], re.Pattern[str] | None]:
    """(in_domain_re, poison_re). poison_re is None if no poison configured."""
    global _in_domain_cache
    if _in_domain_cache is not None:
        return _in_domain_cache

    data = _safe_load_yaml(_IN_DOMAIN_PATH, "in_domain_patterns.yaml")
    if data is None:
        _in_domain_cache = (_NEVER_MATCH, None)
        return _in_domain_cache

    positive = data.get("positive", [])
    if not isinstance(positive, list):
        raise ConfigError(f"in_domain_patterns.yaml: 'positive' must be a list, got {type(positive).__name__}")
    for p in positive:
        if not isinstance(p, str):
            raise ConfigError(f"in_domain_patterns.yaml: positive pattern is not a string: {p!r}")

    positive_re = _compile_patterns(positive, _IN_DOMAIN_PATH, "positive")

    poison = data.get("poison", []) or []
    if not isinstance(poison, list):
        raise ConfigError(f"in_domain_patterns.yaml: 'poison' must be a list, got {type(poison).__name__}")
    for p in poison:
        if not isinstance(p, str):
            raise ConfigError(f"in_domain_patterns.yaml: poison pattern is not a string: {p!r}")

    poison_re: re.Pattern[str] | None = None
    if poison:
        poison_re = _compile_patterns(poison, _IN_DOMAIN_PATH, "poison")

    _in_domain_cache = (positive_re, poison_re)
    return _in_domain_cache


def parse_target_companies_tier1(target_companies_md: str) -> list[str]:
    """Extract Tier 1 company names from `target_companies.md` content.

    Parses the `## Tier 1` section (case-insensitive heading match), reads
    bullets OR markdown table body rows through the next `##` heading or EOF,
    strips bullet markers (`-`, `*`, `1.`), and trims trailing parenthetical
    or em-dash commentary.

    Markdown tables: when a `| ... |` row is followed by a separator row
    (`|---|---|`), the first row is treated as the header and skipped along
    with the separator; subsequent body rows contribute their first-cell
    value as the company name. Mixed bullet+table content within one section
    is supported.

    Multi-name entries: a name field containing ` / ` (with surrounding
    whitespace) is split into multiple entries — `"Google / DeepMind"` emits
    both `"Google"` and `"DeepMind"`. This rescues the common "either of
    these" shorthand from `is_company_of_interest`'s substring check, which
    would otherwise silently fail to match either name on its own. Slashes
    without surrounding whitespace (`"S&P/TSX"`, `"Boeing/Northrop"`) and
    `&`-joined names (`"Procter & Gamble"`) pass through untouched — the
    former is treated as a single intentional name; the latter is too common
    in real company names to risk splitting.

    Returns an ordered list (de-duplication and case-folding are caller
    concerns). Empty list if no Tier 1 section is present.
    """
    match = _TIER1_HEADING_RE.search(target_companies_md)
    if not match:
        return []
    section_start = match.end()
    remainder = target_companies_md[section_start:]
    next_h2 = _NEXT_H2_RE.search(remainder)
    section = remainder[: next_h2.start()] if next_h2 else remainder
    companies: list[str] = []
    lines = section.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        bullet = _BULLET_RE.match(line)
        if bullet:
            _emit_tier1_names(bullet.group(1), companies)
            i += 1
            continue
        table_row = _TABLE_ROW_RE.match(line)
        if table_row and _TABLE_SEPARATOR_RE.match(line):
            # Stray separator with no preceding header row — just skip it.
            i += 1
            continue
        if table_row and i + 1 < len(lines) and _TABLE_SEPARATOR_RE.match(lines[i + 1]):
            # Header row followed by separator — skip both, body starts after.
            i += 2
            continue
        if table_row:
            cells = [c.strip() for c in table_row.group(1).split("|")]
            if cells and cells[0]:
                _emit_tier1_names(cells[0], companies)
        i += 1
    return companies


def _emit_tier1_names(raw: str, companies: list[str]) -> None:
    """Strip trailing commentary, split on ` / ` joiners, append non-empty names."""
    parts = _SPLIT_COMMENTARY_RE.split(raw.strip(), maxsplit=1)
    head = parts[0].strip()
    if not head:
        return
    for sub in _NAME_JOINER_RE.split(head):
        sub = sub.strip()
        if sub:
            companies.append(sub)


def load_companies_of_interest() -> frozenset[str]:
    """Lowercase Tier 1 company names from `config/target_companies.md` (#211).

    Reads the Tier 1 section directly. Used for case-insensitive substring
    matching by `is_company_of_interest()` (consumed by `notify.py` mis-score
    health check).
    """
    global _companies_cache
    if _companies_cache is not None:
        return _companies_cache

    try:
        raw = _TARGET_COMPANIES_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        _warn_once("config/target_companies.md missing — notify mis-score check will be disabled")
        _companies_cache = frozenset()
        return _companies_cache

    names = parse_target_companies_tier1(raw)
    if not names:
        _warn_once(
            "config/target_companies.md has no '## Tier 1' section (or it's empty) — "
            "notify mis-score check will be disabled"
        )

    _companies_cache = frozenset(n.lower() for n in names)
    return _companies_cache


def is_company_of_interest(company: str) -> bool:
    """Case-insensitive substring check. False for empty/None inputs."""
    if not company:
        return False
    c = company.lower()
    return any(t in c for t in load_companies_of_interest())


def _warn_once(msg: str) -> None:
    """Emit a UserWarning only once per process. Deduped via _warned set."""
    if msg in _warned:
        return
    _warned.add(msg)
    warnings.warn(msg, UserWarning, stacklevel=3)


def load_excluded_employers() -> tuple[frozenset[str], re.Pattern[str] | None]:
    """`(exact_set, regex_re)` from `config/excluded_employers.yaml`.

    `exact_set` is a frozenset of lowercased company names for case-insensitive
    exact match. `regex_re` is a compiled case-insensitive alternation, or
    `None` if no regex patterns are configured.

    Missing file, empty file, or empty lists → `(frozenset(), None)` —
    company-exclusion stage becomes a no-op. Malformed entries raise
    `ConfigError`.

    Returns fresh values on every call so `/settings/excluded-employers/`
    saves take effect on the next request without a process restart (#729).
    """
    data = _safe_load_yaml(_EXCLUDED_EMPLOYERS_PATH, "excluded_employers.yaml")
    return (frozenset(), None) if data is None else _build_excluded_employers(data)


def _build_excluded_employers(data: dict) -> tuple[frozenset[str], re.Pattern[str] | None]:
    """Validate a parsed ``excluded_employers.yaml`` mapping and compile it: (exact_set, regex_re)."""
    exact = data.get("exact", []) or []
    if not isinstance(exact, list):
        raise ConfigError(f"excluded_employers.yaml: 'exact' must be a list, got {type(exact).__name__}")
    for e in exact:
        if not isinstance(e, str):
            raise ConfigError(f"excluded_employers.yaml: exact entry is not a string: {e!r}")

    regex = data.get("regex", []) or []
    if not isinstance(regex, list):
        raise ConfigError(f"excluded_employers.yaml: 'regex' must be a list, got {type(regex).__name__}")
    for p in regex:
        if not isinstance(p, str):
            raise ConfigError(f"excluded_employers.yaml: regex pattern is not a string: {p!r}")

    exact_set = frozenset(e.strip().lower() for e in exact if e.strip())
    regex_re: re.Pattern[str] | None = None
    if regex:
        regex_re = _compile_patterns(regex, _EXCLUDED_EMPLOYERS_PATH, "regex")

    return (exact_set, regex_re)


def load_reject_reasons() -> tuple[tuple[str, ...], frozenset[str]]:
    """`(reasons, title_signal_reasons)` from `config/reject_reasons.yaml`.

    `reasons` is the ordered tuple of reject-reason labels — powers the
    dropdown in `_reject_cell.html` and the filter-chip values in
    `web/filters/registry.py`.
    Single source of truth: same values everywhere fixes the silent-filtering
    drift bug surfaced by the #301 audit (§2.1).

    `title_signal_reasons` is the subset of `reasons` that signals the SCORER
    MISSED the title — used by `findajob.analyze_feedback._prefilter_candidates`
    to identify prefilter candidates. Reasons not in this set are excluded from that
    analysis. May be empty (analysis becomes a no-op).

    Missing file or empty `reasons:` → returns the field-agnostic defaults
    (`_DEFAULT_REJECT_REASONS` / `_DEFAULT_TITLE_SIGNAL_REASONS`). Malformed
    entries raise `ConfigError`.

    Returns fresh values on every call — small file, parse-per-call cost is
    negligible (~µs), and lets `/settings/reject-reasons/` saves take effect
    on the next request without a process restart (#490).
    """
    data = _safe_load_yaml(_REJECT_REASONS_PATH, "reject_reasons.yaml")
    if data is None:
        return (_DEFAULT_REJECT_REASONS, _DEFAULT_TITLE_SIGNAL_REASONS)

    raw_reasons = data.get("reasons", [])
    if not isinstance(raw_reasons, list):
        raise ConfigError(f"reject_reasons.yaml: 'reasons' must be a list, got {type(raw_reasons).__name__}")
    for r in raw_reasons:
        if not isinstance(r, str):
            raise ConfigError(f"reject_reasons.yaml: reasons entry is not a string: {r!r}")
    if not raw_reasons:
        return (_DEFAULT_REJECT_REASONS, _DEFAULT_TITLE_SIGNAL_REASONS)

    raw_title = data.get("title_signal_reasons", []) or []
    if not isinstance(raw_title, list):
        raise ConfigError(f"reject_reasons.yaml: 'title_signal_reasons' must be a list, got {type(raw_title).__name__}")
    for t in raw_title:
        if not isinstance(t, str):
            raise ConfigError(f"reject_reasons.yaml: title_signal_reasons entry is not a string: {t!r}")

    reasons = tuple(raw_reasons)
    title_signal = set(raw_title)
    for old in legacy_reject_labels(reasons):
        if REJECT_REASON_ALIASES[old] in title_signal:
            title_signal.add(old)
    return (reasons, frozenset(title_signal))


# #1337: what a reject reason teaches the scorer. "role" = the posting's role is
# wrong for the operator, "company" = the employer is, "none" = the reason says
# nothing the scorer can learn from (geography, pay, stale posting, ...).
SCORER_SCOPES: tuple[str, ...] = ("role", "company", "none")
_DEFAULT_SCORER_SCOPE: dict[str, str] = {
    "Not relevant": "role",
    "Skills Mismatch": "role",
    "Not a good fit": "role",
    "Low Fit Score": "role",  # alias of "Not a good fit" (REJECT_REASON_ALIASES)
    "Company Not a Fit": "company",
    "Geography": "none",
    "Compensation": "none",
    "Company passed": "none",
    "Stale/Closed": "none",
    "Already Applied": "none",
    "Other": "none",
}


def explicit_scorer_scopes() -> dict[str, str]:
    """The `scorer_scope:` entries written in `config/reject_reasons.yaml`.

    Empty when the file or the key is absent. Raises `ConfigError` when the key
    is not a mapping of string labels to one of `SCORER_SCOPES`.
    """
    data = _safe_load_yaml(_REJECT_REASONS_PATH, "reject_reasons.yaml")
    if data is None:
        return {}
    raw = data.get("scorer_scope")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"reject_reasons.yaml: 'scorer_scope' must be a mapping, got {type(raw).__name__}")
    out: dict[str, str] = {}
    for label, scope in raw.items():
        if not isinstance(label, str):
            raise ConfigError(f"reject_reasons.yaml: scorer_scope key is not a string: {label!r}")
        if scope not in SCORER_SCOPES:
            raise ConfigError(
                f"reject_reasons.yaml: scorer_scope[{label!r}] must be one of {list(SCORER_SCOPES)}, got {scope!r}"
            )
        out[label] = scope
    return out


_explicit_scorer_scope = explicit_scorer_scopes  # old private name, kept for existing callers


def load_scorer_scopes() -> dict[str, str]:
    """`{label: scope}` for every reject reason in `load_reject_reasons()`.

    The explicit `scorer_scope:` entry wins, then the shipped default for the
    label, then `"none"`. Read per call, like `load_reject_reasons`.
    """
    reasons, _ = load_reject_reasons()
    explicit = _explicit_scorer_scope()
    scopes = {r: explicit.get(r, _DEFAULT_SCORER_SCOPE.get(r, "none")) for r in reasons}
    for old in legacy_reject_labels(reasons):
        scopes[old] = scopes[REJECT_REASON_ALIASES[old]]
    return scopes


def unscoped_reject_reasons() -> tuple[str, ...]:
    """Reasons with neither an explicit `scorer_scope:` entry nor a shipped default.

    The scorer ignores these (they count as `"none"`); the settings page asks
    the operator to answer them.
    """
    reasons, _ = load_reject_reasons()
    explicit = _explicit_scorer_scope()
    return tuple(r for r in reasons if r not in explicit and r not in _DEFAULT_SCORER_SCOPE)


def load_ranking_boost_terms() -> frozenset[str]:
    """Lowercased domain-vocabulary terms that boost a contact in the outreach
    ranker (`find_contacts.rank_contacts`), from `config/ranking_boost_terms.yaml`.

    Operator-curated and field-specific by nature, so the terms live in
    gitignored config rather than tracked code — the repo stays field-agnostic
    (#964). A missing or empty file returns the empty default
    (`_DEFAULT_RANKING_BOOST_TERMS`); the domain-boost tier simply contributes
    nothing. That empty state is the intended field-neutral default, NOT a
    degradation, so — unlike the prefilter configs — no warning is emitted on a
    missing file. Malformed content raises `ConfigError`.

    Returns fresh values on every call (no cache) so a `/config/` edit takes
    effect on the next run without a process restart.
    """
    try:
        text = _RANKING_BOOST_TERMS_PATH.read_text()
    except FileNotFoundError:
        return _DEFAULT_RANKING_BOOST_TERMS
    if not text.strip():
        return _DEFAULT_RANKING_BOOST_TERMS
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ConfigError(f"ranking_boost_terms.yaml: YAML parse error: {e}") from e
    if data is None:
        return _DEFAULT_RANKING_BOOST_TERMS
    if not isinstance(data, dict):
        raise ConfigError(f"ranking_boost_terms.yaml: top level must be a mapping, got {type(data).__name__}")
    raw = data.get("terms", []) or []
    if not isinstance(raw, list):
        raise ConfigError(f"ranking_boost_terms.yaml: 'terms' must be a list, got {type(raw).__name__}")
    for t in raw:
        if not isinstance(t, str):
            raise ConfigError(f"ranking_boost_terms.yaml: terms entry is not a string: {t!r}")
    return frozenset(t.strip().lower() for t in raw if t.strip())


def load_title_signal_keywords() -> tuple[str, ...]:
    """Lowercased title keywords tracked in the analyze_feedback applied-vs-
    rejected signal (section 3), from `config/title_signal_keywords.yaml`.

    Mirrors the reject_reasons shape: a missing or empty file returns the
    non-empty field-neutral default (`_DEFAULT_TITLE_SIGNAL_KEYWORDS`) so the
    analysis stays useful out of the box; a present `keywords:` list REPLACES
    the default with the operator's own (typically field-specific) vocabulary.
    Like the ranking-boost loader, a missing file is the intended default — not
    a degradation — so no warning is emitted. Malformed content raises
    `ConfigError`.

    Returns fresh values on every call (no cache) so a `/config/` edit takes
    effect on the next run without a process restart.
    """
    try:
        text = _TITLE_SIGNAL_KEYWORDS_PATH.read_text()
    except FileNotFoundError:
        return _DEFAULT_TITLE_SIGNAL_KEYWORDS
    if not text.strip():
        return _DEFAULT_TITLE_SIGNAL_KEYWORDS
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ConfigError(f"title_signal_keywords.yaml: YAML parse error: {e}") from e
    if data is None:
        return _DEFAULT_TITLE_SIGNAL_KEYWORDS
    if not isinstance(data, dict):
        raise ConfigError(f"title_signal_keywords.yaml: top level must be a mapping, got {type(data).__name__}")
    raw = data.get("keywords", []) or []
    if not isinstance(raw, list):
        raise ConfigError(f"title_signal_keywords.yaml: 'keywords' must be a list, got {type(raw).__name__}")
    for k in raw:
        if not isinstance(k, str):
            raise ConfigError(f"title_signal_keywords.yaml: keywords entry is not a string: {k!r}")
    cleaned = tuple(k.strip().lower() for k in raw if k.strip())
    return cleaned or _DEFAULT_TITLE_SIGNAL_KEYWORDS


def load_critique_theme_stopwords() -> frozenset[str]:
    """Lowercased denylist of artifact-frame terms dropped from the critique
    recurring-themes surface (`critique_aggregator.analyze`), from
    `config/critique_theme_stopwords.yaml` (#995).

    UNION semantics, unlike `load_title_signal_keywords` (which REPLACES): the
    operator's `stopwords:` list is added ON TOP OF the non-empty field-neutral
    default (`_DEFAULT_CRITIQUE_THEME_STOPWORDS`). A denylist must union — a
    replace would let an operator who adds one word silently drop the universal
    artifact-frame filters and reintroduce the noise the default removes (#932's
    floor can't separate that noise from signal; this denylist is what does).

    A missing or empty file returns the bare default — that's the intended
    field-neutral state, not a degradation, so (like the ranking-boost loader)
    no warning is emitted. Malformed content raises `ConfigError`.

    Returns fresh values on every call (no cache) so a `/config/` edit takes
    effect on the next run without a process restart.
    """
    try:
        text = _CRITIQUE_THEME_STOPWORDS_PATH.read_text()
    except FileNotFoundError:
        return _DEFAULT_CRITIQUE_THEME_STOPWORDS
    if not text.strip():
        return _DEFAULT_CRITIQUE_THEME_STOPWORDS
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ConfigError(f"critique_theme_stopwords.yaml: YAML parse error: {e}") from e
    if data is None:
        return _DEFAULT_CRITIQUE_THEME_STOPWORDS
    if not isinstance(data, dict):
        raise ConfigError(f"critique_theme_stopwords.yaml: top level must be a mapping, got {type(data).__name__}")
    raw = data.get("stopwords", []) or []
    if not isinstance(raw, list):
        raise ConfigError(f"critique_theme_stopwords.yaml: 'stopwords' must be a list, got {type(raw).__name__}")
    for w in raw:
        if not isinstance(w, str):
            raise ConfigError(f"critique_theme_stopwords.yaml: stopwords entry is not a string: {w!r}")
    return _DEFAULT_CRITIQUE_THEME_STOPWORDS | frozenset(w.strip().lower() for w in raw if w.strip())


_SPEND_CEILING_DISABLED = frozenset({"disabled", "none", "off", "0"})


def load_spend_ceiling() -> float | None:
    """Monthly LLM spend ceiling in USD from ``config/spend_ceiling.txt``.

    Returns ``None`` (gate is a no-op) when the file is absent, empty, or
    contains a disabled sentinel (``disabled``, ``none``, ``off``, ``0`` —
    case-insensitive). Returns a positive float when a valid ceiling is set.
    Returns ``None`` and logs a warning on malformed content.

    No cache — parse-per-call so saves take effect on the next request
    without a process restart (mirrors ``load_reject_reasons`` pattern).
    """
    try:
        raw = _SPEND_CEILING_PATH.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None

    if not raw:
        return None

    if raw.lower() in _SPEND_CEILING_DISABLED:
        return None

    try:
        value = float(raw)
    except ValueError:
        _warn_once(f"config/spend_ceiling.txt: unrecognised value {raw!r} — ceiling disabled")
        return None

    if value <= 0:
        return None

    return value


def save_reject_reasons(
    reasons: tuple[str, ...],
    title_signal_reasons: frozenset[str],
    scorer_scope: Mapping[str, str] | None = None,
) -> None:
    """Atomically write `config/reject_reasons.yaml` (#490).

    Validates input before writing. On validation failure, raises ConfigError
    and does not touch the file. On write failure, the original file is left
    intact (atomic os.replace).

    Validation:
      - `reasons` must be non-empty (after stripping whitespace)
      - Each reason: non-empty after strip, no comma (URL filter contract)
      - No duplicate reasons (post-strip)
      - `title_signal_reasons` ⊆ set(reasons) (post-strip)
      - `scorer_scope` (#1337): each value in `SCORER_SCOPES`, each key in
        `reasons`. `None` keeps the file's existing explicit entries for the
        reasons that remain (entries for removed reasons are dropped); a given
        mapping replaces them.
    """
    import os
    import tempfile

    cleaned_reasons = tuple(r.strip() for r in reasons if r.strip())
    if not cleaned_reasons:
        raise ConfigError("reject_reasons: 'reasons' must be non-empty")
    for r in cleaned_reasons:
        if "," in r:
            raise ConfigError(
                f"reject_reasons: reason {r!r} contains comma; the URL filter contract uses comma as separator"
            )
    if len(set(cleaned_reasons)) != len(cleaned_reasons):
        raise ConfigError("reject_reasons: duplicate entries in 'reasons'")

    # A loaded set can hold an alias key the file does not list (#1401); drop it
    # so a load-then-save round trip works. Any other unknown label still raises.
    alias_keys = set(REJECT_REASON_ALIASES) - set(cleaned_reasons)
    cleaned_title = frozenset(t.strip() for t in title_signal_reasons if t.strip() and t.strip() not in alias_keys)
    extra = cleaned_title - set(cleaned_reasons)
    if extra:
        raise ConfigError(f"reject_reasons: title_signal entries not in reasons: {sorted(extra)}")

    if scorer_scope is None:
        # Keep what the file already says. A malformed scorer_scope block raises
        # ConfigError rather than being dropped: rewriting without it would
        # revert the operator's answers to the shipped defaults. The settings
        # route shows the message, and a save that passes scorer_scope= fixes it.
        kept: Mapping[str, str] = _explicit_scorer_scope() if _REJECT_REASONS_PATH.exists() else {}
        cleaned_scope = {r: kept[r] for r in cleaned_reasons if r in kept}
    else:
        stripped_scope = {k.strip(): v for k, v in scorer_scope.items()}
        if len(stripped_scope) != len(scorer_scope):
            raise ConfigError("reject_reasons: duplicate entries in 'scorer_scope' (after stripping whitespace)")
        stray = sorted(set(stripped_scope) - set(cleaned_reasons))
        if stray:
            raise ConfigError(f"reject_reasons: scorer_scope entries not in reasons: {stray}")
        for label, scope in stripped_scope.items():
            if scope not in SCORER_SCOPES:
                raise ConfigError(
                    f"reject_reasons: scorer_scope[{label!r}] must be one of {list(SCORER_SCOPES)}, got {scope!r}"
                )
        cleaned_scope = {r: stripped_scope[r] for r in cleaned_reasons if r in stripped_scope}

    lines = ["reasons:"]
    for r in cleaned_reasons:
        lines.append(f"  - {r}")
    if cleaned_title:
        lines.append("title_signal_reasons:")
        for r in cleaned_reasons:
            if r in cleaned_title:
                lines.append(f"  - {r}")
    if cleaned_scope:
        lines.append("scorer_scope:")
        for r, scope in cleaned_scope.items():
            # A JSON string is a valid YAML double-quoted key, so any label round-trips.
            lines.append(f"  {json.dumps(r)}: {scope}")
    body = "\n".join(lines) + "\n"

    _REJECT_REASONS_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=_REJECT_REASONS_PATH.name + ".",
        suffix=".tmp",
        dir=str(_REJECT_REASONS_PATH.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(body)
        os.replace(tmp_name, _REJECT_REASONS_PATH)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def save_excluded_employers(exact: tuple[str, ...], regex: tuple[str, ...]) -> None:
    """Atomically write `config/excluded_employers.yaml` (#729).

    Validates input before writing. On validation failure, raises ConfigError
    and does not touch the file. On write failure, the original file is left
    intact (atomic os.replace).

    Validation:
      - Each `exact` entry: non-empty after strip
      - No duplicate `exact` entries (case-insensitive, post-strip)
      - Each `regex` entry: non-empty after strip, compiles via re.compile
      - No duplicate `regex` entries (post-strip)
      - The `regex` entries still compile together, as the scorer joins them (#1420)

    Empty `exact` and empty `regex` are both valid — yields an explicit
    `exact: []\\nregex: []\\n` no-op file (operator-configured "no exclusions").
    """
    import os
    import tempfile

    cleaned_exact = tuple(e.strip() for e in exact if e.strip())
    lowered = [e.lower() for e in cleaned_exact]
    if len(set(lowered)) != len(lowered):
        raise ConfigError("excluded_employers: duplicate entries in 'exact' (case-insensitive)")

    cleaned_regex = tuple(p.strip() for p in regex if p.strip())
    if len(set(cleaned_regex)) != len(cleaned_regex):
        raise ConfigError("excluded_employers: duplicate entries in 'regex'")
    for p in cleaned_regex:
        try:
            re.compile(p)
        except REGEX_ERRORS as e:
            raise ConfigError(f"excluded_employers: invalid regex {p!r} — {e}") from e

    lines = []
    if cleaned_exact:
        lines.append("exact:")
        for entry in cleaned_exact:
            lines.append(f"  - {_yaml_scalar(entry)}")
    else:
        lines.append("exact: []")
    if cleaned_regex:
        lines.append("regex:")
        for pattern in cleaned_regex:
            lines.append(f"  - {_yaml_scalar(pattern)}")
    else:
        lines.append("regex: []")
    body = "\n".join(lines) + "\n"
    # Each entry compiles alone, but the scorer joins them: refuse a set it could not use (#1420).
    from findajob import rule_files  # it imports this module

    if (problem := rule_files.problem_in(rule_files.EXCLUDED_EMPLOYERS, body)) is not None:
        raise ConfigError(rule_files.not_saved(problem))

    _EXCLUDED_EMPLOYERS_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=_EXCLUDED_EMPLOYERS_PATH.name + ".",
        suffix=".tmp",
        dir=str(_EXCLUDED_EMPLOYERS_PATH.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(body)
        os.replace(tmp_name, _EXCLUDED_EMPLOYERS_PATH)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


# Strings a pattern is tried on to see whether it can match an empty span. A pattern with an
# empty match would hide every title, so it is refused. A word boundary, optional spaces and a
# word boundary has no match in "" but an empty one at the start of "ab", which is why more than
# "" is tried.
_EMPTY_MATCH_PROBES = ("", "a", " ", "a b", "ab cd")


def _matches_empty_span(pattern: str) -> bool:
    compiled = re.compile(pattern, re.IGNORECASE)
    return any(m.start() == m.end() for probe in _EMPTY_MATCH_PROBES for m in compiled.finditer(probe))


def _read_rules_mapping() -> dict:
    """The parsed ``prefilter_rules.yaml`` as a mapping (``{}`` when the file is missing or blank).

    Raises ConfigError on a YAML error or a top level that is not a mapping. Shared by
    :func:`add_prefilter_title_pattern` and :func:`prefilter_title_pattern_present`.
    """
    if not _RULES_PATH.exists():
        return {}
    text = _RULES_PATH.read_text()  # OSError and UnicodeError pass: the callers answer them
    if not text.strip():
        return {}
    try:
        data = yaml.safe_load(text) or {}
    except Exception as e:  # noqa: BLE001 - see _safe_load_yaml
        raise ConfigError(f"prefilter_rules.yaml: YAML parse error: {e}") from e
    if not isinstance(data, dict):
        raise ConfigError(f"prefilter_rules.yaml: top-level must be a mapping, got {type(data).__name__}")
    return data


def prefilter_title_pattern_present(pattern: str, category: str = "operator_added") -> bool:
    """True when ``pattern`` (stripped) is already in ``hard_rejects[category]``: the writer's own duplicate check.

    Read-only. A missing file, category or a malformed category reads as "not present";
    a YAML error raises ConfigError, as the writer does.
    """
    hard_rejects = _read_rules_mapping().get("hard_rejects") or {}
    cat_list = hard_rejects.get(category) if isinstance(hard_rejects, dict) else None
    return isinstance(cat_list, list) and pattern.strip() in cat_list


def _check_one_line(cleaned: str) -> None:
    # One rule is one line of printable text. A line break would store a second line as part of
    # the same rule; a control character (tab included) or a document marker line would break
    # the YAML the loader reads.
    if any(ch in cleaned for ch in "\r\n\x0b\x0c\x85\u2028\u2029"):
        raise PatternError("prefilter_rules: a pattern must be one line")
    if not all(ch.isprintable() for ch in cleaned):
        raise PatternError("prefilter_rules: a pattern may hold only printable characters")


def _write_rules(
    hard_rejects: dict,
    context_suppressors: list,
    exceptions: dict[tuple[str, str], tuple[str, ...]],
    unknown: dict[tuple[str, str], list[dict]],
    *,
    change: str,
    error: type[ConfigError],
    check_suppressors: bool = True,
) -> None:
    """Emit, read back and atomically replace prefilter_rules.yaml; the one place the file is written.

    The exact text is parsed back and run through the loader's own validation before the write, and it
    must hold exactly the rules intended: nothing dropped, merged, split or changed. This covers the
    entries the file already held, which are written out again here. ``unknown`` holds the entry keys this
    version does not know (:func:`_unknown_entry_keys`): each is written back, on an entry with an empty
    ``except`` when its rule has no exception left. ``change`` ends the error message.
    """
    import os
    import tempfile

    lines: list[str] = []
    if hard_rejects:
        lines.append("hard_rejects:")
        for cat_name, patterns in hard_rejects.items():
            if not patterns:
                lines.append(f"  {cat_name}: []")
                continue
            lines.append(f"  {cat_name}:")
            for p in patterns:
                lines.append(f"    - {_yaml_scalar(p)}")
    if context_suppressors:
        lines.append("context_suppressors:")
        for p in context_suppressors:
            lines.append(f"  - {_yaml_scalar(p)}")
    if exceptions or unknown:
        lines.append("rule_exceptions:")
        for category, pattern in dict.fromkeys((*exceptions, *unknown)):
            own = exceptions.get((category, pattern), ())
            # One entry for each block of unknown keys, so two blocks cannot overwrite each other.
            for i, block in enumerate(unknown.get((category, pattern)) or [{}]):
                values = own if i == 0 else ()
                lines.append(f"  - category: {_yaml_scalar(category)}")
                lines.append(f"    pattern: {_yaml_scalar(pattern)}")
                lines.append("    except:" if values else "    except: []")
                for p in values:
                    lines.append(f"      - {_yaml_scalar(p)}")
                if block:
                    dumped = yaml.safe_dump(block, sort_keys=False, default_flow_style=False)
                    lines.append(textwrap.indent(dumped.rstrip("\n"), "    "))
    body = "\n".join(lines) + "\n"

    try:
        reparsed = yaml.safe_load(body) or {}
        if not isinstance(reparsed, dict):
            raise ConfigError("top level is not a mapping")
        if reparsed:
            _build_hard_reject_rules(reparsed)
    except (yaml.YAMLError, ConfigError) as e:
        raise error(f"prefilter_rules: the rules file would not load with {change}") from e
    expected = {k: (v or []) for k, v in hard_rejects.items()}
    if (
        (reparsed.get("hard_rejects") or {}) != expected
        or (check_suppressors and (reparsed.get("context_suppressors") or []) != list(context_suppressors))
        or _parse_rule_exceptions(reparsed) != exceptions
        or _unknown_entry_keys(reparsed) != unknown
    ):
        raise error(f"prefilter_rules: the rules file would not read back as written with {change}")

    _RULES_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=_RULES_PATH.name + ".",
        suffix=".tmp",
        dir=str(_RULES_PATH.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(body)
        os.replace(tmp_name, _RULES_PATH)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def check_title_pattern(pattern: str) -> str:
    """The stripped title rule, or an error when it is not usable by itself. Reads and writes no file."""
    cleaned = pattern.strip()
    if not cleaned:
        raise ConfigError("prefilter_rules: pattern must be non-empty")
    _check_one_line(cleaned)
    try:
        re.compile(cleaned)
    except REGEX_ERRORS as e:
        raise PatternError(f"prefilter_rules: invalid regex {cleaned!r} — {e}") from e
    if _matches_empty_span(cleaned):
        raise PatternError(f"prefilter_rules: pattern {cleaned!r} matches an empty span")
    return cleaned


def _check_joined(new_hard_rejects: dict, cleaned: str) -> None:
    """``PatternError`` when the rules with the new one ``cleaned`` do not compile as the one alternation."""
    joined = [p for patterns in new_hard_rejects.values() if isinstance(patterns, list) for p in patterns]
    try:
        _compile_patterns([p for p in joined if isinstance(p, str)], _RULES_PATH, "hard_rejects")
    except ConfigError as e:
        raise PatternError(f"prefilter_rules: {cleaned!r} cannot join the hard-reject rules") from e


def check_new_title_rule(pattern: str, category: str = "operator_added") -> str:
    """:func:`check_title_pattern`, and the rule must also compile beside the rules in the file. Writes nothing.

    A pattern with a leading flag such as ``(?i)`` compiles alone and not joined, so it is refused here too.
    """
    cleaned = check_title_pattern(pattern)
    load_hard_reject_patterns()  # a file with a wrong shape is a ConfigError here
    hard_rejects = _read_rules_mapping().get("hard_rejects") or {}
    _check_joined({**hard_rejects, category: [*(hard_rejects.get(category) or []), cleaned]}, cleaned)
    return cleaned


@_rules_writer
def add_prefilter_title_pattern(pattern: str, category: str = "operator_added") -> None:
    """Append a single title regex to `hard_rejects[category]` in prefilter_rules.yaml (#653).

    Append-one semantics (not replace-all): the per-row 'Add exclusion rule'
    affordance commits exactly one new pattern. Loading the whole file just to
    round-trip through `save_excluded_employers`-style replace would be churn.

    Validation:
      - pattern: non-empty after strip, one line, printable characters only
      - pattern compiles via re.compile
      - pattern does not match an empty span (it would hide every title)
      - the existing hard-reject patterns plus the new one still compile as the
        single alternation the prefilter builds (`_compile_patterns`)
      - pattern not already present in the target category (case-sensitive — regex)

    The exact text to be written is parsed back and run through the loader's own validation
    (`_build_hard_reject_rules`) before the write; it must read back as the intended rules.

    A pattern the prefilter could not use raises `PatternError` (a `ConfigError`).

    Preserves other categories, context_suppressors and other rules' exceptions; exceptions left over
    for the rule being added (it was removed by hand) are dropped. Creates the file (and
    the category) if absent. Atomic write — on os.replace failure the original
    file is left intact.

    YAML `#` comments in the file are not preserved across writes (same as
    `save_excluded_employers` — yaml.safe_load + hand-rolled emit). The first
    save will drop the guidance comments in `prefilter_rules.yaml.example`.
    """
    cleaned = check_title_pattern(pattern)

    data = _read_rules_mapping()

    hard_rejects = data.get("hard_rejects") or {}
    if not isinstance(hard_rejects, dict):
        raise ConfigError(f"prefilter_rules.yaml: 'hard_rejects' must be a mapping, got {type(hard_rejects).__name__}")
    cat_list = hard_rejects.get(category) or []
    if not isinstance(cat_list, list):
        raise ConfigError(
            f"prefilter_rules.yaml: hard_rejects['{category}'] must be a list, got {type(cat_list).__name__}"
        )
    if cleaned in cat_list:
        raise ConfigError(f"prefilter_rules: duplicate pattern {cleaned!r} in category '{category}'")
    new_cat_list = list(cat_list) + [cleaned]
    new_hard_rejects = {**hard_rejects, category: new_cat_list}

    # The prefilter joins every category into one alternation: the new rule must survive that.
    _check_joined(new_hard_rejects, cleaned)

    context_suppressors = data.get("context_suppressors") or []
    if not isinstance(context_suppressors, list):
        raise ConfigError(
            f"prefilter_rules.yaml: 'context_suppressors' must be a list, got {type(context_suppressors).__name__}"
        )

    exceptions = _parse_rule_exceptions(data)
    unknown = _unknown_entry_keys(data)
    if not any(isinstance(p, str) and p.strip() == cleaned for p in cat_list):
        exceptions.pop((category, cleaned), None)  # a new rule starts without exceptions
        unknown.pop((category, cleaned), None)

    _write_rules(
        new_hard_rejects,
        context_suppressors,
        exceptions,
        unknown,
        change=f"{cleaned!r} added",
        error=PatternError,
    )


@_rules_writer
def remove_prefilter_title_pattern(pattern: str, category: str = "operator_added") -> None:
    """Remove a single title regex from `hard_rejects[category]` in prefilter_rules.yaml.

    Inverse of add_prefilter_title_pattern (#653). Backs the filter-proposal
    revert path: an auto-applied rule is pulled back out by exact, case-sensitive
    string match. Raises RuleNotFound if the file is missing or the pattern is not
    present, and any other ConfigError if the file cannot be read or written as rules.
    Drops the removed rule's exceptions. Empties out the category key when it becomes empty so a stale
    'auto_added: []' block doesn't linger. Preserves other categories and
    context_suppressors. Atomic write. Like add, does NOT call `_reset_cache`; a caller that re-reads
    the rules in the same process resets it (the title-rule restore does).

    YAML `#` comments are not preserved across writes (same as add — safe_load
    + hand-rolled emit).
    """
    cleaned = pattern.strip()
    if not cleaned:
        raise ConfigError("prefilter_rules: pattern must be non-empty")

    if not _RULES_PATH.exists():
        raise RuleNotFound("prefilter_rules.yaml: file does not exist — nothing to remove")
    data = _read_rules_mapping()

    hard_rejects = data.get("hard_rejects") or {}
    if not isinstance(hard_rejects, dict):
        raise ConfigError(f"prefilter_rules.yaml: 'hard_rejects' must be a mapping, got {type(hard_rejects).__name__}")
    cat_list = hard_rejects.get(category) or []
    if not isinstance(cat_list, list):
        raise ConfigError(
            f"prefilter_rules.yaml: hard_rejects['{category}'] must be a list, got {type(cat_list).__name__}"
        )
    # An entry matches on its stripped text, so a hand-edited entry with padding can be removed.
    new_cat_list = [p for p in cat_list if not (isinstance(p, str) and p.strip() == cleaned)]
    if len(new_cat_list) == len(cat_list):
        raise RuleNotFound(f"prefilter_rules: pattern {cleaned!r} not found in category '{category}'")
    if new_cat_list:
        new_hard_rejects = {**hard_rejects, category: new_cat_list}
    else:
        new_hard_rejects = {k: v for k, v in hard_rejects.items() if k != category}

    context_suppressors = data.get("context_suppressors") or []
    if not isinstance(context_suppressors, list):
        raise ConfigError(
            f"prefilter_rules.yaml: 'context_suppressors' must be a list, got {type(context_suppressors).__name__}"
        )

    exceptions = _parse_rule_exceptions(data)
    exceptions.pop((category, cleaned), None)
    unknown = _unknown_entry_keys(data)
    unknown.pop((category, cleaned), None)

    _write_rules(
        new_hard_rejects,
        context_suppressors,
        exceptions,
        unknown,
        change=f"{cleaned!r} removed",
        error=ConfigError,
        check_suppressors=False,
    )


@_rules_writer
def set_title_rule_exceptions(
    category: str, pattern: str, exceptions: Sequence[str], *, known: Sequence[str] = ()
) -> None:
    """Replace the exceptions of the rule ``pattern`` in ``hard_rejects[category]``; an empty list clears them.

    The rule must be in the file (``ConfigError``). A new exception must be one printable line that compiles
    and does not match an empty span, which would cancel the whole rule (``PatternError``). One the rule
    already has is carried over exactly as it is, so a hand-written one never blocks a save. ``known`` names
    others to treat so: a gate that puts back what it has just replaced. Same atomic
    write and read-back as the other two writers, and like them does not call ``_reset_cache``.
    """
    if not isinstance(category, str):
        raise ConfigError(f"prefilter_rules: category must be text, got {category!r}")
    data = _read_rules_mapping()
    _build_hard_reject_rules(data)  # the whole file is written out again, so all of it must be usable
    hard_rejects = data.get("hard_rejects") or {}
    rule = (category, pattern.strip())
    if not any(p.strip() == rule[1] for p in hard_rejects.get(category) or []):
        raise ConfigError(f"prefilter_rules: pattern {rule[1]!r} not found in category '{category}'")

    current = _parse_rule_exceptions(data)
    stored = (*current.get(rule, ()), *known)
    cleaned: list[str] = []
    for given in exceptions:
        if given in stored:
            if given not in cleaned:
                cleaned.append(given)
            continue
        value = given.strip()
        if not value:
            raise PatternError("prefilter_rules: an exception must be non-empty")
        _check_one_line(value)
        try:
            compile_title_pattern(value, "rule_exceptions")
        except ConfigError as e:
            raise PatternError(f"prefilter_rules: invalid exception {value!r}") from e
        if _matches_empty_span(value):
            raise PatternError(f"prefilter_rules: exception {value!r} matches an empty span")
        if value not in cleaned:
            cleaned.append(value)

    if cleaned:
        current[rule] = tuple(cleaned)
    else:
        current.pop(rule, None)

    _write_rules(
        hard_rejects,
        data.get("context_suppressors") or [],
        current,
        _unknown_entry_keys(data),
        change=f"new exceptions for {rule[1]!r}",
        error=PatternError,
    )


def _excluded_section_bounds(lines: list[str]) -> tuple[int, int] | None:
    """(heading index, index of the next ``## `` heading or len) of ``## Excluded Categories``, else None."""
    start: int | None = None
    for i, line in enumerate(lines):
        if line.rstrip() == "## Excluded Categories":
            start = i
            break
    if start is None:
        return None
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].startswith("## "):
            end = i
            break
    return start, end


def profile_excluded_category_present(entry: str) -> bool:
    """True when ``entry`` (stripped) is already in the ``## Excluded Categories`` section.

    This is the writer's own duplicate check.

    Read-only: a substring match on the section's text. No profile, or no section, reads as
    "not present" (the writer then refuses with :class:`ProfileSectionMissing`).
    """
    if not _PROFILE_PATH.exists():
        return False
    lines = _PROFILE_PATH.read_text().split("\n")
    bounds = _excluded_section_bounds(lines)
    if bounds is None:
        return False
    return " ".join(entry.split()) in "\n".join(lines[bounds[0] + 1 : bounds[1]])


def append_profile_excluded_category(entry: str) -> None:
    """Append a prose entry to the ## Excluded Categories section of profile.md (#653).

    The section is the JD-content-signal destination for the per-row 'Add
    exclusion rule' affordance. New entries land at the end of the section
    (immediately before the next ## H2 or EOF), separated by a blank line from
    existing content. Atomic write.

    Validation:
      - entry: non-empty after strip; runs of whitespace and line breaks collapse to one space
      - profile.md exists (operator has completed onboarding), else `ProfileSectionMissing`
      - ## Excluded Categories section is present in profile.md, else `ProfileSectionMissing`
      - entry text not already present in the section (substring match)

    Neither the file nor the section is ever created here.
    """
    import os
    import tempfile

    # One entry is one line: a line break inside it could start a "## " heading and split the
    # section. An entry that itself begins with "## " is written as typed.
    cleaned = " ".join(entry.split())
    if not cleaned:
        raise ConfigError("profile excluded_categories: entry must be non-empty")
    if not _PROFILE_PATH.exists():
        raise ProfileSectionMissing(f"profile.md not found at {_PROFILE_PATH}")

    text = _PROFILE_PATH.read_text()
    lines = text.split("\n")

    bounds = _excluded_section_bounds(lines)
    if bounds is None:
        raise ProfileSectionMissing("profile.md: '## Excluded Categories' section not found")
    start, end = bounds

    section_body = "\n".join(lines[start + 1 : end])
    if cleaned in section_body:
        raise ConfigError(f"profile excluded_categories: entry already present (duplicate): {cleaned!r}")

    body_lines = lines[start + 1 : end]
    while body_lines and body_lines[-1].strip() == "":
        body_lines.pop()

    new_body = body_lines + ["", cleaned] if body_lines else ["", cleaned]
    if end < len(lines):
        new_body.append("")

    new_lines = lines[: start + 1] + new_body + lines[end:]
    new_text = "\n".join(new_lines)
    if text.endswith("\n") and not new_text.endswith("\n"):
        new_text += "\n"

    fd, tmp_name = tempfile.mkstemp(
        prefix=_PROFILE_PATH.name + ".",
        suffix=".tmp",
        dir=str(_PROFILE_PATH.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(new_text)
        os.replace(tmp_name, _PROFILE_PATH)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _yaml_scalar(s: str) -> str:
    """Quote a YAML scalar safely. Single-quoted form covers regex
    metachars + names with colons / leading dashes / etc. Embedded
    single quotes are doubled per YAML spec."""
    return "'" + s.replace("'", "''") + "'"


def _reset_cache() -> None:
    """Clears module-level caches and warning dedup. Tests call it; `title_rule_audit` and the
    gates in `user_rules` call it after a rule or its exceptions change, so the next check reads the
    rules now on disk."""
    global _hard_reject_cache, _title_rules_generation, _in_domain_cache, _companies_cache
    with _TITLE_RULES_LOCK:
        _title_rules_generation += 1  # a load already under way must not be kept
        _hard_reject_cache = None
    _in_domain_cache = None
    _companies_cache = None
    _warned.clear()


def _safe_load_yaml(path: Path, label: str) -> dict | None:
    """Read YAML. Returns None if file missing (with warning) or empty.
    Raises ConfigError on a file that cannot be read, a parse error or a non-mapping top-level."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        _warn_once(f"config/{label} missing — prefilter will be a no-op for this config")
        return None
    except (OSError, UnicodeError) as e:
        raise ConfigError(f"config/{label}: cannot be read: {type(e).__name__}") from e

    if not text.strip():
        _warn_once(f"config/{label} is empty — prefilter will be a no-op for this config")
        return None

    try:
        data = yaml.safe_load(text)
    except Exception as e:  # noqa: BLE001 - a value the reader cannot build raises ValueError, KeyError and others
        raise ConfigError(f"config/{label}: YAML parse error: {e}") from e

    if data is None:
        _warn_once(f"config/{label} parsed to null — prefilter will be a no-op for this config")
        return None

    if not isinstance(data, dict):
        raise ConfigError(f"config/{label}: top level must be a mapping, got {type(data).__name__}")

    return data


def _compile_patterns(patterns: list[str], path: Path, label: str) -> re.Pattern[str]:
    """Compile a list of regex strings into a single alternation. Bad patterns
    raise ConfigError with the offending pattern surfaced."""
    if not patterns:
        return _NEVER_MATCH
    for p in patterns:
        try:
            re.compile(p)
        except REGEX_ERRORS as e:
            raise ConfigError(f"{path.name}: invalid regex in {label}: {p!r} — {e}") from e
    try:
        return re.compile("|".join(f"(?:{p})" for p in patterns), re.IGNORECASE)
    except REGEX_ERRORS as e:  # each is valid alone, but not inside its group or beside the others
        shown = repr(patterns[0]) if len(patterns) == 1 else f"{len(patterns)} patterns together"
        raise ConfigError(f"{path.name}: invalid regex in {label}: {shown} — {e}") from e


def title_pattern_matches(pattern: str, title: str) -> bool:
    """Whether the one title rule ``pattern`` matches ``title``, the way the prefilter's reject rule does.

    It compiles through :func:`_compile_patterns` (the prefilter's own compile: one case-insensitive
    ``(?:...)`` alternation, searched, not anchored). Context suppressors are not applied, so this
    answers "does the rule match?", not "would Stage 1 reject?". A pattern that does not compile
    matches nothing.
    """
    try:
        return _compile_patterns([pattern], _RULES_PATH, "hard_rejects").search(title) is not None
    except ConfigError:
        return False
