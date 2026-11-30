"""Prompt builder for the company_discoverer role.

The role file's system prompt does the reasoning; this module produces the
user-prompt string that wraps the candidate's profile. The instruction prose
lives in ``config/roles/user_prompts/company_discoverer.md`` (a ``str.format``
template, read on every call); this module extracts the profile sections and
fills the placeholders.

Field-agnostic: the
scaffolding contains no enumerated industries, named companies, or role
titles. Profile content passes through verbatim — the LLM is responsible
for reading and reasoning about it.

Perplexity-aware: the user prompt's OPENING SENTENCE drives the
single auto-generated search query (per docs.perplexity.ai/guides/
prompt-guide — system prompt is ignored by the search component).
We extract the first target-role bullet's headline + descriptor and
inline them in the opening sentence so the search query is
field-grounded.

Novelty-aware: the discoverer's value is finding companies the candidate
has NOT already named. The opener biases toward "emerging or less-
prominent" organizations, and we extract the candidate's static
``## Target Companies / Organizations`` section to pass as an explicit
exclusion list. Citations are OPTIONAL per row — over-strict per-row
URL requirements caused the model to refuse rather than recommend
training-data-known emerging companies; the operator is the
human-verification layer (the ``/config/`` editor allows hand-editing
``discovered_companies.md``).
"""

from __future__ import annotations

import re
import string
from pathlib import Path

from findajob.llm.model_resolver import default_config_dir
from findajob.profile import extract_section

TEMPLATE_RELPATH = Path("roles") / "user_prompts" / "company_discoverer.md"


# Without these the prompt is useless: no profile, or a search opener with no anchor.
_REQUIRED_PLACEHOLDERS = ("role_headline", "profile")


class PromptTemplateError(RuntimeError):
    """The user-prompt template file is missing, unreadable, empty or unusable."""


def _check_template(text: str, path: Path) -> None:
    """Refuse a template that would send an empty or profile-less prompt."""
    if not text.strip():
        raise PromptTemplateError(f"company_discoverer user-prompt template is empty: {path}")
    try:
        fields = {name.split(".", 1)[0].split("[", 1)[0] for _, name, _, _ in string.Formatter().parse(text) if name}
    except ValueError as e:
        raise PromptTemplateError(f"company_discoverer user-prompt template does not parse ({e}): {path}") from e
    missing = [f for f in _REQUIRED_PLACEHOLDERS if f not in fields]
    if missing:
        raise PromptTemplateError(
            f"company_discoverer user-prompt template lacks the required placeholder(s) "
            f"{', '.join('{' + f + '}' for f in missing)}: {path}"
        )


def _load_template(config_dir: Path | None) -> str:
    """Read the ``str.format`` template from ``<config>/roles/user_prompts/``, fresh on every call."""
    cfg = config_dir if config_dir is not None else default_config_dir()
    path = cfg / TEMPLATE_RELPATH
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise PromptTemplateError(f"company_discoverer user-prompt template unreadable at {path}: {e}") from e
    _check_template(text, path)
    return text


# Match the first bullet line that has a bold-marked headline. Captures the
# bold text and (optionally) the post-em-dash / post-hyphen descriptor up to
# the first sentence-ending punctuation or newline.
_FIRST_BULLET_RE = re.compile(
    r"^\s*-\s*\*\*(?P<headline>[^*]+?)\*\*\s*"
    r"(?:[—–-]\s*(?P<descriptor>[^\n.;]+))?",
    re.MULTILINE,
)

# v3 onboarding schema emits ``## Target Role`` as a single sentence on the
# next line (no bullet, no bold). Schema examples use ``;`` as the
# headline / descriptor separator; em-dash also tolerated for symmetry with
# the bullet form. Metadata lines like ``Open to:`` / ``Not open to:`` are
# part of the section body but should not be used as the role anchor.
_METADATA_PREFIX_RE = re.compile(r"^(open to|not open to|note)\s*:", re.IGNORECASE)
_HEADLINE_DESCRIPTOR_SPLIT_RE = re.compile(r"\s*[;—–]\s*")


def _extract_role_anchor(target_roles_body: str) -> tuple[str, str]:
    """Parse role anchor from either schema:

    - v1/v2 schema: bulleted line with bold-marked headline.
    - v3 onboarding schema: single sentence on the first non-empty line of
      the section body, separator ``;`` or em/en-dash between headline and
      descriptor. ``Open to:`` / ``Not open to:`` metadata lines are
      ignored.
    """
    body = target_roles_body.strip()
    if not body:
        return ("people in the candidate's field", "")

    bullet_match = _FIRST_BULLET_RE.search(body)
    if bullet_match:
        headline = bullet_match.group("headline").strip().rstrip(",.;:")
        descriptor = (bullet_match.group("descriptor") or "").strip().rstrip(",.;:")
        return (headline, descriptor)

    first_line = body.split("\n", 1)[0].strip()
    if not first_line or _METADATA_PREFIX_RE.match(first_line):
        return ("people in the candidate's field", "")

    parts = _HEADLINE_DESCRIPTOR_SPLIT_RE.split(first_line, maxsplit=1)
    if len(parts) == 2:
        headline = parts[0].strip().rstrip(",.;:")
        descriptor = parts[1].strip().rstrip(",.;:")
    else:
        headline = first_line.rstrip(",.;:")
        descriptor = ""
    return (headline, descriptor)


def _placeholder_or(body: str, fallback: str) -> str:
    return body if body else fallback


def build_prompt(profile_text: str, *, config_dir: Path | None = None) -> str:
    """Return the user-prompt string for the company_discoverer role.

    Not pure: it reads the template file on every call, so an edit to the file
    shows up on the next run. For one template and one profile the output is
    deterministic. Raises :class:`PromptTemplateError` when the template file
    is missing or unreadable. The opening sentence inlines
    the candidate's first target-role headline + descriptor so
    Perplexity's search query is field-grounded; the candidate's static
    ``## Target Companies / Organizations`` section is passed as an
    explicit exclusion list so the model surfaces NOVEL companies.
    """
    target_roles = extract_section(profile_text, "Target Roles", "Target Role")
    core_competencies = extract_section(profile_text, "Core Competencies", "Core Competency")
    exclusion_list = extract_section(
        profile_text,
        "Target Companies / Organizations",
        "Target Companies/Organizations",
        "Target Companies",
        "Target Organizations",
    )
    template = _load_template(config_dir)
    headline, descriptor = _extract_role_anchor(target_roles)
    descriptor_clause = f" for {descriptor}" if descriptor else ""
    try:
        return template.format(
            role_headline=headline,
            role_descriptor_clause=descriptor_clause,
            exclusion_list=_placeholder_or(exclusion_list, "(none specified)"),
            target_roles=_placeholder_or(target_roles, "(not specified in profile)"),
            core_competencies=_placeholder_or(core_competencies, "(not specified in profile)"),
            profile=profile_text.strip(),
        )
    except (KeyError, IndexError, ValueError, AttributeError, TypeError) as e:
        raise PromptTemplateError(
            f"company_discoverer user-prompt template does not format ({type(e).__name__}: {e}); "
            "it may use only the placeholders role_headline, role_descriptor_clause, exclusion_list, "
            "target_roles, core_competencies and profile"
        ) from e
