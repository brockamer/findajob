"""Which model a role calls: free mode, else the operator's override, else the role file's default (#1169, #1355).

Three inputs, read fresh on every call (all files are small and nothing caches
them, so a save takes effect on the next LLM call in every process):

- ``config/roles/<role>.md`` — the shipped default, the frontmatter ``model:``
  line in ``openrouter:<id>`` form.
- ``config/model_overrides.yaml`` — the operator's choices, written by the
  Models settings page::

      overrides:
        some_role: vendor/model-id

  Keys are role names, values are bare OpenRouter ids. An empty file or
  ``overrides: {}`` means "no overrides". The file is never deleted.
- ``config/free_mode.yaml`` — the free-mode flag (``enabled: true|false``),
  written by :func:`set_free_mode` and never shipped in the image. While it is
  on, a role in ``free_models.yaml`` (the vetted free ids) resolves to its free
  id, ahead of the override. Free mode never edits ``model_overrides.yaml``:
  the operator's choices apply again when it is turned off. A missing or
  unreadable flag file means off.

The module imports only :mod:`findajob.paths`, :mod:`findajob.audit` and
``yaml``, so :mod:`findajob.llm.openrouter` and :mod:`findajob.cost_tracking`
can both import it without a cycle.

Id forms: a role file holds ``openrouter:<id>``, the override file and the wire
hold ``<id>``, and ``cost_log.model`` holds ``openrouter:<id>``
(:attr:`ResolvedModel.log_id`).

A model findajob calls outside OpenRouter (the podcast voice model) is not a
role and is not choosable. Its name, id and rates live in
``config/model_pricing.yaml`` under ``direct_models`` and are read by
:func:`direct_model` at call time.

Bad input never stops a call. An override that is not choosable or not shaped
like a concrete model id is ignored, and an unreadable file means the shipped
defaults; each emits one event per process per file version.
"""

from __future__ import annotations

import math
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NamedTuple

import yaml

import findajob.paths
from findajob.audit import log_event

OVERRIDES_FILENAME = "model_overrides.yaml"
PRICING_FILENAME = "model_pricing.yaml"
FREE_MODELS_FILENAME = "free_models.yaml"  # shipped with the image: the vetted free ids (#1355)
FREE_MODE_FILENAME = "free_mode.yaml"  # the operator's free-mode flag; never shipped, never in the image

# Roles free mode must answer for: each is in ``free_models:`` (it has a vetted
# free id) or in ``paid_only:`` (it does not, and free mode refuses to launch it).
FREE_MODE_REQUIRED_ROLES: frozenset[str] = frozenset(
    {
        "job_scorer",
        "company_researcher",
        "fit_analyst",
        "briefing_writer",
        "resume_tailor",
        "resume_change_reviewer",
        "cover_letter_writer",
        "recruiter_critic",
        "outreach_drafter",
        "onboarding_interviewer",
        "voice_processor",
    }
)

_OPENROUTER_PREFIX = "openrouter:"
_ID_RE = re.compile(r"([a-z0-9-]+)/([a-z0-9._-]+)")
_VALUE_PREVIEW = 80

_OVERRIDES_HEADER = (
    "# Written by /settings/models/. Do not edit by hand.\n"
    "# Role name -> OpenRouter model id. A role not listed uses the model: line\n"
    "# in config/roles/<role>.md (the shipped default).\n"
)

# One lock for every write, so two saves in one process cannot lose each
# other's change. The page also holds no lock while it fetches the model list.
_write_lock = threading.Lock()

# (event, file path, mtime_ns, role) keys already reported by this process.
_reported: set[tuple[str, str, int, str]] = set()
_reported_lock = threading.Lock()


class ModelConfigError(Exception):
    """A role has no usable default model (missing role file, or no ``model:`` line)."""


class DirectModelUnavailable(ModelConfigError):
    """A direct (non-OpenRouter) model's entry is missing or unusable in ``model_pricing.yaml``."""


@dataclass(frozen=True)
class ResolvedModel:
    role: str
    api_id: str  # bare OpenRouter id: what goes on the wire
    source: Literal["free_mode", "override", "default"]

    @property
    def log_id(self) -> str:
        """The ``openrouter:<id>`` form ``cost_log.model`` and ``role_model()`` use."""
        return _OPENROUTER_PREFIX + self.api_id


GROUPS: tuple[str, ...] = ("scoring", "research", "application", "interview", "other")


@dataclass(frozen=True)
class RoleInfo:
    """Plain-language facts about a role, from its frontmatter (the Models page and cost estimates)."""

    role: str
    label: str  # the friendly name, e.g. "Cover letter writer"
    summary: str  # one plain sentence: what the role does for the user ("" when unwritten)
    group: str  # one of GROUPS
    use_noun: str  # what one use produces: "The next <use_noun> will use ..."
    cost_operations: tuple[str, ...]  # cost_log.operation values that belong to the role


@dataclass(frozen=True)
class ParsedModelId:
    vendor: str
    model: str
    free: bool


RejectReason = Literal["alias", "router", "variant", "shape"]


def reject_reason(api_id: str) -> RejectReason | None:
    """Why ``api_id`` is not a concrete ``vendor/model`` id, or ``None`` when it is.

    - ``alias``: a leading ``~`` (a moving alias, not one fixed model).
    - ``router``: the ``openrouter`` vendor (``openrouter/free`` and similar pick a
      model per request).
    - ``variant``: any ``:suffix`` other than ``:free``.
    - ``shape``: anything else that is not ``vendor/model``.
    """
    if not isinstance(api_id, str):
        return "shape"
    if api_id.startswith("~"):
        return "alias"
    base, _, suffix = api_id.partition(":")
    m = _ID_RE.fullmatch(base)
    if m is None:
        return "shape"
    if m.group(1) == "openrouter":
        return "router"
    if suffix and suffix != "free":
        return "variant"
    return None


def parse_model_id(api_id: str) -> ParsedModelId | None:
    """Parse a concrete id: ``vendor/model``, optionally followed by ``:free``."""
    if reject_reason(api_id) is not None:
        return None
    base, _, suffix = api_id.partition(":")
    m = _ID_RE.fullmatch(base)
    assert m is not None  # reject_reason returned None
    return ParsedModelId(vendor=m.group(1), model=m.group(2), free=suffix == "free")


def default_config_dir() -> Path:
    """``$BASE/config``, looked up at call time so a test (or a re-pointed BASE) is honoured."""
    return Path(findajob.paths.BASE) / "config"


def overrides_path(config_dir: Path | None = None) -> Path:
    return (config_dir if config_dir is not None else default_config_dir()) / OVERRIDES_FILENAME


def _locate(config_dir: Path | None, roles_dir: Path | None) -> tuple[Path, Path | None]:
    """Return ``(roles directory, config dir to read overrides from or None)``.

    A ``roles_dir`` wins and its parent holds the overrides, but only when it is
    named ``roles``; any other name reads no overrides (defaults only).
    """
    if roles_dir is not None:
        return roles_dir, (roles_dir.parent if roles_dir.name == "roles" else None)
    cfg = config_dir if config_dir is not None else default_config_dir()
    return cfg / "roles", cfg


def roles_dir_for(config_dir: Path | None = None, roles_dir: Path | None = None) -> Path:
    """The directory the transport reads a role file from."""
    return _locate(config_dir, roles_dir)[0]


def _frontmatter_fields(roles: Path, role: str) -> dict[str, str]:
    """The role file's frontmatter as flat ``key: value`` strings (empty when absent).

    The one frontmatter read in this module: only unindented ``key: value``
    lines between the first two ``---`` lines, values as written (no quote
    handling). Lists such as ``cost_operations: [a, b]`` come back as the raw
    string. Unknown keys are kept and ignored by every caller here.
    """
    try:
        text = (roles / f"{role}.md").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):  # an unreadable role file reads like a missing one
        return {}
    fields: dict[str, str] = {}
    in_front = False
    for line in text.splitlines():
        if line.strip() == "---":
            if in_front:
                break  # end of frontmatter
            in_front = True
            continue
        if in_front and ":" in line and not line[:1].isspace():
            key, value = line.split(":", 1)
            fields.setdefault(key.strip(), value.strip())
    return fields


def _raw_default(roles: Path, role: str) -> str | None:
    """The role file's ``model:`` value as written, or ``None`` when absent."""
    return _frontmatter_fields(roles, role).get("model") or None


def _parse_list(raw: str) -> tuple[str, ...]:
    """``[a, b]`` (or ``a, b``) as ``("a", "b")``; blank items are dropped."""
    inner = raw.strip()
    if inner.startswith("[") and inner.endswith("]"):
        inner = inner[1:-1]
    return tuple(item.strip().strip("'\"") for item in inner.split(",") if item.strip().strip("'\""))


def role_info(role: str, *, config_dir: Path | None = None) -> RoleInfo:
    """The role's label, summary, group, use noun and cost operations.

    Every field is optional in the role file. Defaults: label is the role name
    with ``_`` as a space, capitalised; summary ``""``; group ``other`` (also
    for a value not in :data:`GROUPS`); use noun the lower-cased label; cost
    operations ``(role,)``. A missing role file gives the defaults.
    """
    fields = _frontmatter_fields(_locate(config_dir, None)[0], role)
    label = fields.get("label") or role.replace("_", " ").capitalize()
    group = fields.get("group", "")
    return RoleInfo(
        role=role,
        label=label,
        summary=fields.get("summary", ""),
        group=group if group in GROUPS else "other",
        use_noun=fields.get("use_noun") or label.lower(),
        cost_operations=_parse_list(fields.get("cost_operations", "")) or (role,),
    )


def role_label(role: str, *, roles_dir: Path | None = None) -> str:
    """The role's ``label:`` as the Models page shows it, else the role name with ``_`` as a space.

    Reads the same frontmatter field as :func:`role_info`. For text that names a
    role to the operator (a notification) where the transport already holds a
    roles directory.
    """
    return _frontmatter_fields(roles_dir_for(roles_dir=roles_dir), role).get("label") or role.replace("_", " ")


def role_max_tokens(role: str, *, config_dir: Path | None = None) -> int | None:
    """The role file's ``max_tokens:`` as an int, or ``None`` when absent or not a whole number."""
    raw = _frontmatter_fields(_locate(config_dir, None)[0], role).get("max_tokens", "")
    try:
        return int(raw)
    except ValueError:
        return None


def _strip_prefix(raw: str) -> str:
    return raw[len(_OPENROUTER_PREFIX) :] if raw.startswith(_OPENROUTER_PREFIX) else raw


def default_model(role: str, *, config_dir: Path | None = None) -> str | None:
    """The shipped default as a bare id (``openrouter:`` stripped), or ``None``."""
    raw = _raw_default(_locate(config_dir, None)[0], role)
    return _strip_prefix(raw) if raw else None


def choosable_roles(*, config_dir: Path | None = None) -> list[str]:
    """Roles an operator may override: ``config/roles/*.md`` whose default is an ``openrouter:`` id."""
    roles = _locate(config_dir, None)[0]
    out = []
    for p in sorted(roles.glob("*.md")):
        raw = _raw_default(roles, p.stem)
        if raw and raw.startswith(_OPENROUTER_PREFIX) and raw[len(_OPENROUTER_PREFIX) :]:
            out.append(p.stem)
    return out


def _report_once(event: str, path: Path, mtime_ns: int, subject: str = "", **fields: object) -> None:
    key = (event, str(path), mtime_ns, subject)
    with _reported_lock:
        if key in _reported:
            return
        _reported.add(key)
    log_event(event, **fields)


def _reset_event_memory() -> None:
    """For tests: forget which events this process has already reported."""
    with _reported_lock:
        _reported.clear()


def _read_section(cfg: Path) -> tuple[dict[object, object] | None, int, str | None]:
    """Read the override file: ``(overrides mapping or None, mtime_ns, error)``.

    ``error`` is ``None`` for a readable file (absent, empty, ``overrides:``
    left blank and ``overrides: {}`` all read as no overrides), else why the
    file cannot be used. The one place that decides "unreadable".
    """
    path = overrides_path(cfg)
    try:
        mtime_ns = path.stat().st_mtime_ns
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, 0, None
    except (OSError, UnicodeDecodeError) as exc:
        # Any read or decode failure is "unreadable": defaults, one event per file version.
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError:
            mtime_ns = 0
        return None, mtime_ns, type(exc).__name__
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return None, mtime_ns, "yaml"
    except Exception as exc:  # noqa: BLE001 - PyYAML's constructors raise ValueError, RecursionError, ...
        # A damaged or hand-edited file must never stop an LLM call: it is "unreadable".
        return None, mtime_ns, type(exc).__name__
    if data is None:
        return None, mtime_ns, None
    if not isinstance(data, dict):
        return None, mtime_ns, "not_a_mapping"
    section = data.get("overrides")
    if section is None:
        return None, mtime_ns, None
    if not isinstance(section, dict):
        return None, mtime_ns, "overrides_not_a_mapping"
    return section, mtime_ns, None


def overrides_unreadable(*, config_dir: Path | None = None) -> bool:
    """True when the override file exists but cannot be used (the Models page shows a banner)."""
    cfg = config_dir if config_dir is not None else default_config_dir()
    return _read_section(cfg)[2] is not None


def _load(cfg: Path) -> dict[str, str]:
    path = overrides_path(cfg)
    section, mtime_ns, error = _read_section(cfg)
    if error is not None:
        _report_once("model_overrides_unreadable", path, mtime_ns, error=error)
        return {}
    if section is None:
        return {}

    choosable = set(choosable_roles(config_dir=cfg))
    good: dict[str, str] = {}
    for key, value in section.items():
        role = str(key)
        if role not in choosable:
            _report_once("model_override_ignored", path, mtime_ns, role, role=role, reason="not_choosable")
            continue
        if not isinstance(value, str) or parse_model_id(value) is None:
            reason = reject_reason(value) if isinstance(value, str) else "shape"
            _report_once(
                "model_override_ignored",
                path,
                mtime_ns,
                role,
                role=role,
                reason=reason,
                value=str(value)[:_VALUE_PREVIEW],
            )
            continue
        good[role] = value
    return good


def load_overrides(*, config_dir: Path | None = None) -> dict[str, str]:
    """The valid overrides in the file: ``{role: bare id}``. Never raises; bad entries are skipped."""
    return _load(config_dir if config_dir is not None else default_config_dir())


def resolve(role: str, *, config_dir: Path | None = None, roles_dir: Path | None = None) -> ResolvedModel:
    """The model ``role`` calls now. Raises :class:`ModelConfigError` when it has no default.

    ``roles_dir`` (tests, and callers that already hold one) names the roles
    directory; the override file is then read from its parent, and only when it
    is named ``roles``.
    """
    roles, cfg = _locate(config_dir, roles_dir)
    raw = _raw_default(roles, role)
    if not raw or not _strip_prefix(raw):
        raise ModelConfigError(f"Role '{role}' has no model: in frontmatter.")
    if cfg is not None and raw.startswith(_OPENROUTER_PREFIX):
        # Free mode first. The free list is read only while the flag is on, so a
        # missing list does not report on every call with free mode off.
        if free_mode_enabled(cfg):
            free_id = load_free_models(config_dir=cfg).get(role)
            if free_id is not None:
                return ResolvedModel(role=role, api_id=free_id, source="free_mode")
        chosen = _load(cfg).get(role)
        if chosen is not None:
            return ResolvedModel(role=role, api_id=chosen, source="override")
    return ResolvedModel(role=role, api_id=_strip_prefix(raw), source="default")


# ── the free-mode flag (#1355) ───────────────────────────────────────────

_FREE_MODE_HEADER = (
    "# Written by the Models settings page. Do not edit by hand.\n"
    "# While enabled is true, a role with a vetted free model calls that model.\n"
    "# model_overrides.yaml is not changed by free mode.\n"
)


def free_mode_path(config_dir: Path | None = None) -> Path:
    return (config_dir if config_dir is not None else default_config_dir()) / FREE_MODE_FILENAME


def free_mode_enabled(config_dir: Path | None = None) -> bool:
    """True only when ``config/free_mode.yaml`` holds ``enabled: true``. Never raises.

    A missing file, an unreadable or non-UTF-8 one, invalid YAML, a non-mapping
    or any other value for ``enabled`` all mean off. An unreadable file (not a
    missing one) emits one ``free_mode_flag_unreadable`` event per file version.
    """
    path = free_mode_path(config_dir)
    mtime_ns = 0
    try:
        mtime_ns = path.stat().st_mtime_ns
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except Exception as exc:  # noqa: BLE001 - OSError, UnicodeDecodeError, PyYAML's YAMLError/ValueError/RecursionError
        _report_once("free_mode_flag_unreadable", path, mtime_ns, error=type(exc).__name__)
        return False
    return isinstance(data, dict) and data.get("enabled") is True


def set_free_mode(enabled: bool, *, config_dir: Path) -> None:
    """Write ``enabled: <bool>`` to ``config/free_mode.yaml`` (atomic, mode ``0600``).

    Same write as :func:`_write_unlocked`, under the same lock: a ``.tmp`` file
    in the same directory, ``os.replace``d over the flag, so a failure leaves
    the old file intact. Off writes ``enabled: false``; the file is never
    deleted. ``model_overrides.yaml`` is not touched.
    """
    body = _FREE_MODE_HEADER + yaml.safe_dump({"enabled": bool(enabled)}, default_flow_style=False)
    path = free_mode_path(config_dir)
    with _write_lock:
        fd, tmp = tempfile.mkstemp(dir=config_dir, prefix=f"{FREE_MODE_FILENAME}.", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(body)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


# ── the shipped list of free models (#1355) ──────────────────────────────


def free_models_path(config_dir: Path | None = None) -> Path:
    return (config_dir if config_dir is not None else default_config_dir()) / FREE_MODELS_FILENAME


def _read_free_file(cfg: Path) -> tuple[dict[object, object], Path, int]:
    """The free-models file as a mapping, plus its path and mtime. Never raises.

    A missing, unreadable, non-UTF-8, non-YAML or non-mapping file reads as an
    empty mapping and emits one ``free_models_unreadable`` event per file
    version. An empty file is not unreadable.
    """
    path = free_models_path(cfg)
    mtime_ns = 0
    try:
        mtime_ns = path.stat().st_mtime_ns
        text = path.read_text(encoding="utf-8")
        data = yaml.safe_load(text)
    except FileNotFoundError:
        _report_once("free_models_unreadable", path, 0, error="missing")
        return {}, path, 0
    except yaml.YAMLError:
        _report_once("free_models_unreadable", path, mtime_ns, error="yaml")
        return {}, path, mtime_ns
    except Exception as exc:  # noqa: BLE001 - OSError, UnicodeDecodeError, and PyYAML's ValueError/RecursionError
        _report_once("free_models_unreadable", path, mtime_ns, error=type(exc).__name__)
        return {}, path, mtime_ns
    if data is None:
        return {}, path, mtime_ns
    if not isinstance(data, dict):
        _report_once("free_models_unreadable", path, mtime_ns, error="not_a_mapping")
        return {}, path, mtime_ns
    return data, path, mtime_ns


def _free_section(cfg: Path, key: str, kind: type) -> tuple[object, Path, int]:
    """The ``key`` section if it is a ``kind`` (dict or list), else an empty one (and an event)."""
    data, path, mtime_ns = _read_free_file(cfg)
    section = data.get(key)
    if section is None:
        return kind(), path, mtime_ns
    if not isinstance(section, kind):
        _report_once("free_models_unreadable", path, mtime_ns, key, error=f"{key}_not_a_{kind.__name__}")
        return kind(), path, mtime_ns
    return section, path, mtime_ns


def _refuse(path: Path, mtime_ns: int, section: str, role: str, reason: str | None, value: object = "") -> None:
    _report_once(
        "free_model_refused",
        path,
        mtime_ns,
        f"{section}:{role}",
        section=section,
        role=role,
        reason=reason,
        value=str(value)[:_VALUE_PREVIEW],
    )


def _free_id_reason(value: object) -> str | None:
    """Why ``value`` is not a concrete ``vendor/model:free`` id, or ``None`` when it is."""
    if not isinstance(value, str):
        return "shape"
    reason = reject_reason(value)
    if reason is not None:
        return reason
    parsed = parse_model_id(value)
    return None if parsed is not None and parsed.free else "not_free"


def _load_free_map(cfg: Path, key: str) -> tuple[dict[str, str], Path, int]:
    """Valid ``role -> concrete :free id`` entries of one section; refusals are reported."""
    section, path, mtime_ns = _free_section(cfg, key, dict)
    assert isinstance(section, dict)
    choosable = set(choosable_roles(config_dir=cfg))
    good: dict[str, str] = {}
    for raw_role, value in section.items():
        role = str(raw_role)
        reason = "not_choosable" if role not in choosable else _free_id_reason(value)
        if reason is not None:
            _refuse(path, mtime_ns, key, role, reason, value)
            continue
        good[role] = str(value)
    return good, path, mtime_ns


def _load_role_list(cfg: Path, key: str, allowed: set[str], reason: str) -> frozenset[str]:
    section, path, mtime_ns = _free_section(cfg, key, list)
    assert isinstance(section, list)
    good: set[str] = set()
    for item in section:
        role = str(item)
        if role not in allowed:
            _refuse(path, mtime_ns, key, role, reason)
            continue
        good.add(role)
    return frozenset(good)


def load_free_models(*, config_dir: Path | None = None) -> dict[str, str]:
    """The vetted ``{role: vendor/model:free}`` map. Never raises; a refused entry is skipped.

    Refused (one ``free_model_refused`` event per file version): a role that is
    not choosable, a router or alias id, a variant other than ``:free``, a
    non-free id, anything not shaped like an id.
    """
    cfg = config_dir if config_dir is not None else default_config_dir()
    return _load_free_map(cfg, "free_models")[0]


def load_free_fallbacks(*, config_dir: Path | None = None) -> dict[str, str]:
    """The second ``:free`` id per role, ``{role: id}``. Same id rules as :func:`load_free_models`.

    A fallback for a role that has no entry in ``free_models:``
    (``fallback_not_free_role``), or equal to that role's primary
    (``fallback_same_as_primary``), is refused.
    """
    cfg = config_dir if config_dir is not None else default_config_dir()
    primaries = _load_free_map(cfg, "free_models")[0]
    candidates, path, mtime_ns = _load_free_map(cfg, "fallbacks")
    good: dict[str, str] = {}
    for role, value in candidates.items():
        if role not in primaries:
            _refuse(path, mtime_ns, "fallbacks", role, "fallback_not_free_role", value)
        elif value == primaries[role]:
            _refuse(path, mtime_ns, "fallbacks", role, "fallback_same_as_primary", value)
        else:
            good[role] = value
    return good


def load_paid_only(*, config_dir: Path | None = None) -> frozenset[str]:
    """Roles free mode has no usable free id for (the D6 launch refusal). Unknown roles are refused."""
    cfg = config_dir if config_dir is not None else default_config_dir()
    return _load_role_list(cfg, "paid_only", set(choosable_roles(config_dir=cfg)), "not_choosable")


def load_reasoning_off(*, config_dir: Path | None = None) -> frozenset[str]:
    """Roles whose free call sends reasoning off. Each must have an entry in ``free_models:``."""
    cfg = config_dir if config_dir is not None else default_config_dir()
    return _load_role_list(cfg, "reasoning_off", set(_load_free_map(cfg, "free_models")[0]), "reasoning_off_not_free")


@dataclass(frozen=True)
class DirectModel:
    """A model findajob calls outside OpenRouter: its display name, provider, wire id and rates."""

    name: str  # the friendly name the Models page shows
    provider: str
    model: str  # the id sent on the wire (and written to cost_log.model)
    input_per_mtok: float  # USD per million input tokens
    output_per_mtok: float  # USD per million output tokens


def _rate(value: object) -> float | None:
    """``value`` as a finite, non-negative rate, or ``None`` when it is not one.

    A bool is not a number here. A value ``float()`` cannot take (an integer too
    large for a float raises ``OverflowError``) is unusable, like NaN, infinity
    and a negative number: a price that is not a plain finite amount of money
    must never reach a cost sum, and zero stays valid (a free model).
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        rate = float(value)
    except (OverflowError, ValueError, TypeError):
        return None
    return rate if math.isfinite(rate) and rate >= 0 else None


def direct_model(key: str, *, config_dir: Path | None = None) -> DirectModel:
    """The ``direct_models`` entry ``key`` in ``config/model_pricing.yaml``, read now (no cache).

    Raises :class:`DirectModelUnavailable` when the file is missing, unreadable,
    not UTF-8, not valid YAML, of the old shape (no ``direct_models`` mapping),
    lacks ``key``, or the entry has a missing or wrongly typed field. Never
    raises anything else: an unexpected error is turned into the same exception.
    """
    try:
        return _read_direct_model(key, config_dir)
    except DirectModelUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - callers (the Models page, a podcast run) must not see any other type
        raise DirectModelUnavailable(f"{PRICING_FILENAME} cannot be used ({type(exc).__name__})") from exc


def _read_direct_model(key: str, config_dir: Path | None) -> DirectModel:
    path = (config_dir if config_dir is not None else default_config_dir()) / PRICING_FILENAME
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise DirectModelUnavailable(f"{PRICING_FILENAME} is missing") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise DirectModelUnavailable(f"{PRICING_FILENAME} cannot be read ({type(exc).__name__})") from exc
    try:
        data = yaml.safe_load(text)
    except Exception as exc:  # noqa: BLE001 - PyYAML's constructors raise ValueError, RecursionError, ...
        raise DirectModelUnavailable(f"{PRICING_FILENAME} is not valid YAML ({type(exc).__name__})") from exc
    section = data.get("direct_models") if isinstance(data, dict) else None
    if not isinstance(section, dict):
        raise DirectModelUnavailable(f"{PRICING_FILENAME} has no direct_models mapping")
    entry = section.get(key)
    if not isinstance(entry, dict):
        raise DirectModelUnavailable(f"{PRICING_FILENAME} has no direct_models entry '{key}'")
    texts = {}
    for field in ("name", "provider", "model"):
        value = entry.get(field)
        if not isinstance(value, str) or not value.strip():
            raise DirectModelUnavailable(f"direct_models '{key}' has no usable '{field}'")
        texts[field] = value.strip()
    rates = {}
    for field in ("input_per_mtok", "output_per_mtok"):
        rate = _rate(entry.get(field))
        if rate is None:
            raise DirectModelUnavailable(f"direct_models '{key}' has no usable '{field}'")
        rates[field] = rate
    return DirectModel(
        name=texts["name"],
        provider=texts["provider"],
        model=texts["model"],
        input_per_mtok=rates["input_per_mtok"],
        output_per_mtok=rates["output_per_mtok"],
    )


def _write_unlocked(mapping: dict[str, str], cfg: Path) -> None:
    path = overrides_path(cfg)
    body = _OVERRIDES_HEADER + yaml.safe_dump({"overrides": dict(sorted(mapping.items()))}, default_flow_style=False)
    fd, tmp = tempfile.mkstemp(dir=cfg, prefix=f"{OVERRIDES_FILENAME}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_overrides(mapping: dict[str, str], *, config_dir: Path) -> None:
    """Replace the file with ``mapping`` (atomic; an empty mapping writes ``overrides: {}``).

    Writes a ``.tmp`` file in the same directory and ``os.replace`` it, so a
    failure leaves the old file intact. Never deletes the file. Callers do not
    validate here: the page checks a value against the live model list first.
    To change one role, use :func:`set_override`, which reads and writes under
    the same lock.
    """
    with _write_lock:
        _write_unlocked(dict(mapping), config_dir)


class OverrideChange(NamedTuple):
    """What :func:`set_override` found in the file before it wrote."""

    previous: str | None  # the role's override before the change
    replaced_unreadable: bool  # the file could not be read and was replaced


def set_override(role: str, api_id: str | None, *, config_dir: Path) -> OverrideChange:
    """Set one role's override (``None`` clears it), keeping every other entry.

    The read-modify-write runs under the write lock, so two concurrent saves
    for different roles lose neither. An unreadable file is replaced. The
    returned :class:`OverrideChange` was read under the same lock, so the
    caller's provenance row names the true previous value.
    """
    with _write_lock:
        unreadable = _read_section(config_dir)[2] is not None
        current = _load(config_dir)
        previous = current.get(role)
        if api_id is None:
            current.pop(role, None)
        else:
            current[role] = api_id
        _write_unlocked(current, config_dir)
        return OverrideChange(previous=previous, replaced_unreadable=unreadable)
