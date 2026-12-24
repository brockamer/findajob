"""Candidate profile / voice-sample readers.

Reads from ``candidate_context/profile.md`` (and its sibling
``display_name.txt``, plus ``voice_samples/``) to surface fields that the
LLM-prompted roles need: candidate name, file prefix for generated
artifacts, and accumulated voice samples for tone calibration.

Profile parsing tolerates several markdown shapes (``Name: X``,
``**Name:** X``, etc.) because the onboarding LLM doesn't always emit a
canonical structure. Defaults degrade gracefully — a missing profile
yields ``"Candidate"`` rather than crashing the pipeline.

Extracted from ``utils.py`` in M4.E2.I2 (#550). No logic changes.
"""

from __future__ import annotations

import os
import re

from findajob.paths import BASE

_PROFILE_NAME_RE: re.Pattern[str] = re.compile(
    r"^\s*\*{0,2}\s*Name:\s*\*{0,2}\s*(.+?)\s*\*{0,2}\s*$",
    re.IGNORECASE,
)
_PROFILE_FILE_PREFIX_RE: re.Pattern[str] = re.compile(
    r"^\s*\*{0,2}\s*File\s*Prefix:\s*\*{0,2}\s*(.+?)\s*\*{0,2}\s*$",
    re.IGNORECASE,
)

_CONTROL_CHARS_RE: re.Pattern[str] = re.compile(r"[\x00-\x1f\x7f-\x9f]")

# Shared with findajob.discoverer.prompt — one section parser for ``## <name>``
# markdown sections, so a profile schema change only needs one matching regex.
_SECTION_RE_TEMPLATE = r"^##\s+{name}\s*$\n(?P<body>.*?)(?=^##\s|\Z)"

_NOT_OPEN_TO_LINE_RE = re.compile(
    r"^\s*(?:[-*+]\s*)?\*{0,2}\s*Not open to\s*\*{0,2}\s*:.*$\n?",
    re.IGNORECASE | re.MULTILINE,
)


def extract_section(profile_text: str, *aliases: str) -> str:
    """Return the body of the first matching ``## <name>`` section, stripped.

    Tries each alias in order and returns on the first match; empty string if
    none of the aliases appear in the profile.
    """
    for name in aliases:
        pattern = _SECTION_RE_TEMPLATE.format(name=re.escape(name))
        match = re.search(pattern, profile_text, re.MULTILINE | re.DOTALL | re.IGNORECASE)
        if match:
            return match.group("body").strip()
    return ""


def target_role_text(profile_text: str) -> str:
    """Return the Target Role(s) section body with 'Not open to:' lines stripped.

    Used by the filter-proposal generator as a guard: a proposed "always
    reject" regex must never also match the candidate's own stated target
    role. The "Not open to:" line is deliberately excluded from that check —
    it names roles the candidate already rejects, so a rule matching it is
    expected and desired.
    """
    body = extract_section(profile_text, "Target Roles", "Target Role")
    return _NOT_OPEN_TO_LINE_RE.sub("", body).strip()


def _safe_prefix(value: str) -> str:
    """``value`` without what a file name cannot hold or would hide the file; ``""`` when nothing is left.

    A slash or backslash becomes a hyphen between two parts. Control characters go, and so do dots
    at the start of a part and spaces around it. All else stays: a name that works keeps its file names.
    """
    parts = [_CONTROL_CHARS_RE.sub("", part).lstrip(". ").rstrip() for part in re.split(r"[/\\]", value)]
    return "-".join(part for part in parts if part)


def _last_safe_word(name: str) -> str:
    """The last word of ``name`` that :func:`_safe_prefix` leaves something of, or ``""``."""
    return next((safe for word in reversed(name.split()) if (safe := _safe_prefix(word))), "")


def _clean_profile_field(raw: str | None) -> str:
    """Strip surrounding whitespace, asterisks, and backticks from a profile field value."""
    return (raw or "").strip().strip("*").strip("`").strip()


def read_candidate_name(profile_path: str | None = None) -> str:
    """Read the candidate's full name from profile.md.

    Prefers an explicit `Name: Xxx Yyy` line (from the Identity section).
    Tolerates `**Name:** Xxx Yyy` (bold markdown) and similar variants.
    Returns 'Candidate' if nothing matches.
    """
    if profile_path is None:
        profile_path = f"{BASE}/candidate_context/profile.md"
    try:
        with open(profile_path) as f:
            for line in f:
                m = _PROFILE_NAME_RE.match(line)
                if m:
                    value = _clean_profile_field(m.group(1))
                    if value:
                        return value
    except (FileNotFoundError, OSError):
        pass
    return "Candidate"


def read_file_prefix(profile_path: str | None = None) -> str:
    """Read the prefix used in generated filenames.

    Resolution order:
      1. ``display_name.txt`` sibling of profile.md (single line, written by
         the #328 onboarding injector). Last word of the line — deterministic,
         matches the AbbrevName-Last shape used historically.
      2. Explicit ``File Prefix:`` line in profile.md (legacy).
      3. ``Name:`` line in profile.md, last word (legacy fallback).
      4. ``Candidate`` if nothing else matches.

    The display_name.txt path is the structured source — preferred over
    profile.md narrative parsing, which can break when the LLM emits the
    "Name" / "Identity" section in a non-standard shape.

    The result holds nothing that a file name cannot hold (#1616): the files are written after
    the model call is paid. Its length is not limited. A word with nothing safe in it is passed over for the word before
    it, and a source with nothing safe in it for the next source.
    """
    if profile_path is None:
        profile_path = f"{BASE}/candidate_context/profile.md"

    # 1. Structured source from #328 onboarding — sibling of profile.md
    display_name_path = os.path.join(os.path.dirname(profile_path), "display_name.txt")
    try:
        with open(display_name_path) as f:
            prefix = _last_safe_word(f.read())
        if prefix:
            return prefix
    except (FileNotFoundError, OSError):
        pass

    # 2. Legacy: explicit File Prefix line in profile.md
    try:
        with open(profile_path) as f:
            for line in f:
                m = _PROFILE_FILE_PREFIX_RE.match(line)
                if m:
                    value = _safe_prefix(_clean_profile_field(m.group(1)))
                    if value:
                        return value
    except (FileNotFoundError, OSError):
        pass

    # 3. Legacy: last word of Name line in profile.md
    return _last_safe_word(read_candidate_name(profile_path)) or "Candidate"


def load_voice_samples(samples_dir: str | None = None, max_chars: int = 32000) -> str:
    """Concatenate candidate voice samples for style calibration.

    Reads .md and .txt files from candidate_context/voice_samples/ (excluding
    README*), joins with double-newline separators, caps at max_chars. Returns
    empty string when the directory is missing, contains no samples, or only
    contains README files.
    """
    if samples_dir is None:
        samples_dir = f"{BASE}/candidate_context/voice_samples"
    if not os.path.isdir(samples_dir):
        return ""

    parts: list[str] = []
    for name in sorted(os.listdir(samples_dir)):
        if name.lower().startswith("readme"):
            continue
        if not (name.endswith(".md") or name.endswith(".txt")):
            continue
        path = os.path.join(samples_dir, name)
        try:
            with open(path) as f:
                content = f.read().strip()
        except OSError:
            continue
        if content:
            parts.append(content)

    if not parts:
        return ""

    text = "\n\n".join(parts)
    if len(text) > max_chars:
        text = text[:max_chars]
    return text


_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_BOLD_LABEL_RE = re.compile(r"^(?:\*\*[^*]*:\*\*|\*\*[^*]*\*\*:)")
_TIER_LABEL_RE = re.compile(r"^tier\s*\d*\b", re.IGNORECASE)
_EMPHASIS_RE = re.compile(r"(\*\*|__|\*)(.+?)\1")
_UNDERSCORE_EMPHASIS_RE = re.compile(r"(?<!\w)_(?!\s)(.+?)(?<!\s)_(?!\w)")
_PAREN_RE = re.compile(r"\s*\([^)]*\)")
_NOTE_RE = re.compile(r"\s[\u2014\u2013-]\s|[\u2014\u2013]|\s\(")


def target_company_names(profile_text: str) -> list[str]:
    """Company names of the profile's Target Companies section; ``[]`` when absent.

    Headings tried, as in the company discoverer: "Target Companies /
    Organizations", "Target Companies/Organizations", "Target Companies",
    "Target Organizations". Per line: bullets and span emphasis are stripped;
    balanced parentheticals are removed; "Label:" with nothing after it is a
    group header and gives nothing. A colon splits "label: names" for a
    "Tier N" label (names after it only); a bold label that is not a tier
    label gives both the label and the names after it; otherwise it is
    "Name: note" and the note is dropped. A note after a spaced dash, an em or
    en dash, or an unbalanced " (" is cut; the rest splits on commas and
    " / ". An unspaced hyphen stays ("Hewlett-Packard").

    Limit: a prose sentence in the section can yield phrase "names". That
    errs toward protecting more jobs from the floor's perspective.
    """
    from findajob.config_loader import _emit_tier1_names

    body = extract_section(
        profile_text,
        "Target Companies / Organizations",
        "Target Companies/Organizations",
        "Target Companies",
        "Target Organizations",
    )
    names: list[str] = []
    for line in body.splitlines():
        text = line.strip()
        if not text or text.startswith(("#", "|")):
            continue
        text = _BULLET_PREFIX_RE.sub("", text).strip()
        bold_label = _BOLD_LABEL_RE.match(text) is not None
        text = _EMPHASIS_RE.sub(r"\2", text)
        text = _UNDERSCORE_EMPHASIS_RE.sub(r"\1", text)
        text = _PAREN_RE.sub("", text)
        segments = [text]
        if ":" in text:
            before, after = text.split(":", 1)
            if not after.strip():
                continue
            if _TIER_LABEL_RE.match(before.strip()):
                segments = [after]
            elif bold_label:
                segments = [before, after]  # not a tier label: protect both readings
            else:
                segments = [before]
        for seg in segments:
            seg = _NOTE_RE.split(seg, maxsplit=1)[0]
            for part in seg.split(","):
                _emit_tier1_names(part.strip().rstrip("."), names)
    return names
