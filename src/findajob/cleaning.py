"""Job title/company cleaning, normalization, and fingerprinting.

``normalize`` / ``normalize_location`` / ``fingerprint`` / ``loose_fingerprint`` decide
which postings count as the same job. Their built-in lists are frozen (see below);
``config/search_settings.yaml`` can ADD short forms and country-level places for one
instance (``findajob.search_settings``). With no file the output is identical to the
built-ins alone, which ``tests/test_cleaning_golden.py`` pins.
"""

import hashlib
import re
from dataclasses import dataclass

from findajob import search_settings
from findajob.audit import log_event

# ── Normalization & Dedup ──
# FROZEN: changing, adding to or reordering this dict re-hashes every stored job
# (AGENTS.md, Two-Tier Dedup). These are matching vocabulary, not search targeting:
# they filter nothing, they only make two spellings of one title compare equal.
# Per-instance additions go in config/search_settings.yaml, and
# tests/test_cleaning_golden.py pins the built-in hashes.
ABBREVIATIONS: dict[str, str] = {
    r"\bsr\.?\b": "senior",
    r"\bjr\.?\b": "junior",
    r"\bmgr\.?\b": "manager",
    r"\bdir\.?\b": "director",
    r"\beng\.?\b": "engineer",
    r"\bengr\.?\b": "engineer",
    r"\bops\.?\b": "operations",
    r"\binfra\.?\b": "infrastructure",
    r"\bvp\b": "vice president",
    r"\bsvp\b": "senior vice president",
    r"\bhw\b": "hardware",
    r"\bsw\b": "software",
    r"\bdc\b": "data center",
    r"\bmfg\b": "manufacturing",
    r"\bpgm\b": "program",
    r"\btpm\b": "technical program manager",
}


# The 16 tokens behind ABBREVIATIONS; an added short form may not reuse one, because
# overriding a built-in would re-hash every title that uses it. A test pins this
# against ABBREVIATIONS.
_BUILTIN_ABBREVIATION_TOKENS: frozenset[str] = frozenset(
    {"sr", "jr", "mgr", "dir", "eng", "engr", "ops", "infra", "vp", "svp", "hw", "sw", "dc", "mfg", "pgm", "tpm"}
)


@dataclass(frozen=True)
class _Vocab:
    """The per-instance additions from config/search_settings.yaml, compiled."""

    source: search_settings.SearchSettings
    abbreviations: tuple[tuple[re.Pattern[str], str], ...]
    coarse: frozenset[str]


_vocab_cache: _Vocab | None = None


def _vocab() -> _Vocab:
    """The compiled additions for the current settings; rebuilt only when the file changes.

    Builds the coarse places with ``_normalize_location_with``, never the public
    ``normalize_location``: that one calls ``_vocab()`` and would recurse.
    """
    global _vocab_cache
    settings = search_settings.load()
    cached = _vocab_cache
    if cached is not None and cached.source is settings:
        return cached
    abbreviations: list[tuple[re.Pattern[str], str]] = []
    for token, words in settings.extra_abbreviations:
        if token in _BUILTIN_ABBREVIATION_TOKENS:
            log_event(
                "search_settings_entry_skipped",
                key="duplicate_matching.extra_abbreviations",
                reason=f"{token} is already a built-in short form and cannot be changed",
            )
            continue
        abbreviations.append((re.compile(rf"\b{re.escape(token)}\b"), words))
    extra = tuple(abbreviations)
    coarse = frozenset(
        n for place in settings.extra_country_level_places if (n := _normalize_location_with(place, extra))
    )
    _vocab_cache = _Vocab(source=settings, abbreviations=extra, coarse=coarse)
    return _vocab_cache


def _normalize_with(text: str, extra: tuple[tuple[re.Pattern[str], str], ...]) -> str:
    text = text.lower().strip()
    for pattern, replacement in ABBREVIATIONS.items():
        text = re.sub(pattern, replacement, text)
    for compiled, words in extra:
        text = compiled.sub(words, text)
    text = re.sub(r"[^a-z0-9 ]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def normalize(text: str) -> str:
    return _normalize_with(text, _vocab().abbreviations)


# Parenthetical work-mode tags LinkedIn appends to location: "(On-site)",
# "(Remote)", "(Hybrid)". Strip before normalizing so re-ingests with/without
# the tag produce stable fingerprints (#182 Bug B).
_LOC_WORK_MODE_RE: re.Pattern[str] = re.compile(r"\s*\((?:on[- ]?site|remote|hybrid)\)\s*", re.IGNORECASE)

# Trailing country suffixes: ", United States" / ", US" / ", Canada" / ", UK".
# LinkedIn appends these inconsistently — strip so fingerprints stay stable.
_LOC_TRAILING_COUNTRY_RE: re.Pattern[str] = re.compile(
    r",\s*(?:united\s+states|usa?|canada|uk|united\s+kingdom)\s*$", re.IGNORECASE
)

# Tokens that by themselves indicate a coarse (country-level or unknown)
# location — used by is_coarse_location().
#
# Known trade-off: "Remote, US" and "Remote, Canada" both normalize to
# "remote" and produce identical fingerprints, so cross-border remote
# postings of the same (company, title) collapse into one row. Acceptable
# when remote roles are not split by country; an instance that needs the
# split adds no coarse places, and a richer location model would be needed
# to keep cross-border remote postings distinct.
_COARSE_LOCATION_TOKENS: frozenset[str] = frozenset(
    {"", "us", "usa", "united states", "canada", "uk", "united kingdom", "eu", "europe", "remote"}
)


def _normalize_location_with(location: str, extra: tuple[tuple[re.Pattern[str], str], ...]) -> str:
    if not location:
        return ""
    s = _LOC_WORK_MODE_RE.sub(" ", location)
    s = _LOC_TRAILING_COUNTRY_RE.sub("", s)
    return _normalize_with(s, extra)


def normalize_location(location: str) -> str:
    """Canonicalize a location string for fingerprinting.

    Strips LinkedIn work-mode parentheticals and trailing country suffixes
    that vary across ingest runs. Returns the lowercase normalized form.
    """
    return _normalize_location_with(location, _vocab().abbreviations)


def is_coarse_location(location: str) -> bool:
    """True if location is country-level or empty — triggers Tier 2 loose dedup.

    Specific city-level locations ("Barstow, TX", "Menlo Park, CA") are NOT
    coarse, so distinct-location reqs (e.g., site managers in different cities)
    still produce distinct fingerprints. The built-in tokens can be added to
    from config/search_settings.yaml (``extra_country_level_places``).
    """
    vocab = _vocab()
    n = _normalize_location_with(location, vocab.abbreviations)
    return n in _COARSE_LOCATION_TOKENS or n in vocab.coarse


def fingerprint(title: str, company: str, location: str = "") -> str:
    """Tier 1 strict fingerprint — exact location match required."""
    key = normalize(title) + "|" + normalize(company) + "|" + normalize_location(location)
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def loose_fingerprint(title: str, company: str) -> str:
    """Tier 2 loose fingerprint — (title, company) only, for cross-source
    syndication where one side has a coarse location (#182 Bug C)."""
    key = normalize(title) + "|" + normalize(company)
    return hashlib.sha256(key.encode()).hexdigest()[:16]


# ── Title Cleaning ──
# Job boards (especially Indeed via Jobs API) append metadata directly to the title field:
# board name, location, salary, time-ago, badges. Strip everything after these markers.
_TITLE_SPLIT_PATTERNS: re.Pattern[str] = re.compile(
    r"(?:"
    r"Jobs via \w[\w ]*·"  # "Jobs via Dice ·"
    r"|\bvia \w[\w ]*·"  # "via LinkedIn ·"
    r"|\s·\s"  # generic " · " separator
    r"|\s[-–]\s(?:Remote|Hybrid|On-?site|Contract|Full.?time|Part.?time)"
    r"|\$[\d,]+[Kk]?\s*[-–]"  # salary range start "$140K -"
    r"|\d+\s*(?:hour|day|week|month)s?\s+ago"  # "2 days ago"
    r"|(?:Easy|Quick)\s+Apply"
    r"|Actively\s+recruiting"
    r"|Fast\s+growing"
    r")",
    re.IGNORECASE,
)


def clean_title(raw_title: str) -> str:
    """Strip job board metadata appended to title field by Indeed/Jobs API.

    Also collapses all whitespace runs (including NBSP U+00A0) to single
    spaces and strips leading/trailing whitespace — str.strip() with no
    args misses NBSP (#182 Bug A).
    """
    m = _TITLE_SPLIT_PATTERNS.search(raw_title)
    if m:
        raw_title = raw_title[: m.start()]
    # Collapse any-whitespace runs (incl. NBSP) to a single space, then strip
    # both whitespace and the board-separator chars that may remain at edges.
    collapsed = re.sub(r"\s+", " ", raw_title, flags=re.UNICODE)
    return collapsed.strip(" ·-–\t\xa0")


# Company field from LinkedIn API often has location/metadata appended:
# "Google – Multiple Sites4 days ago", "Google · Sunnyvale, CA, US 12 connections"
_COMPANY_SPLIT_PATTERNS: re.Pattern[str] = re.compile(
    r"(?:"
    r"\s[·–—-]\s"  # " · " or " – " separator before location
    r"|\d+\s+connections?"  # "12 connections"
    r"|\d+\s*(?:hour|day|week|month)s?\s+ago"  # "3 days ago"
    r"|(?:Easy|Quick)\s+Apply"
    r"|Actively\s+recruiting"
    r"|,\s*[A-Z][a-z]+,\s*(?:United States|US|Canada|UK)"  # ", Sunnyvale, United States"
    r")",
    re.IGNORECASE,
)


def clean_company(raw_company: str) -> str:
    """Strip location/metadata appended to company field by LinkedIn/Indeed API."""
    if not raw_company:
        return ""
    m = _COMPANY_SPLIT_PATTERNS.search(raw_company)
    if m:
        raw_company = raw_company[: m.start()]
    return raw_company.strip(" ·-–,")


# Regex to extract numeric LinkedIn job ID from job URLs
# Matches: linkedin.com/jobs/view/1234567890 and linkedin.com/comm/jobs/view/1234567890
_LINKEDIN_JOB_ID_RE: re.Pattern[str] = re.compile(r"linkedin\.com/(?:comm/)?jobs/view/(\d+)", re.IGNORECASE)


def extract_linkedin_job_id(url: str | None) -> str | None:
    """Extract numeric job ID from a LinkedIn job URL. Returns str or None."""
    m = _LINKEDIN_JOB_ID_RE.search(url or "")
    return m.group(1) if m else None


# Bare-numeric job ID — used to detect anchor-text leakage where the parser
# stored "1234567890" as the job title (#656).
_JOB_ID_ONLY_RE: re.Pattern[str] = re.compile(r"^\d{5,}$")


def is_degenerate_title(title: str, company: str = "", url: str = "") -> bool:
    """Return True iff `title` looks like anchor-text leakage, not a real role.

    Used by triage to decide whether to swap in `_linkedin_title` (cached from
    the LinkedIn API response) over an incoming title from email-anchor
    parsing. Degeneracy markers (any one is enough):

      - empty / whitespace-only
      - fewer than 6 characters
      - starts with http:// or https://
      - equals the source URL (whole-string match)
      - equals the company string (whole-string match)
      - matches the bare-numeric job-ID pattern (5+ digits, no other chars)
    """
    if not title:
        return True
    t = title.strip()
    if not t or len(t) < 6:
        return True
    if t.lower().startswith(("http://", "https://")):
        return True
    if url and t == url.strip():
        return True
    if company and t == company.strip():
        return True
    if _JOB_ID_ONLY_RE.match(t):
        return True
    return False
