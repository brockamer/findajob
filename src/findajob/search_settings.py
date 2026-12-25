"""Optional per-instance search and matching settings (#1168).

Reads ``config/search_settings.yaml``. The file is optional:

- **No file means today's behaviour.** The defaults below reproduce the request
  parameters and the duplicate-matching keys findajob used before this module
  existed. They live here, next to the reader, so a stack that does nothing sends
  identical API requests and keeps identical fingerprints.
- **Added matching entries re-key new jobs only.** The lists under
  ``duplicate_matching`` and ``extra_staffing_firms`` ADD to the frozen built-in
  lists in ``findajob.cleaning`` and ``findajob.classification``; they never remove
  or change a built-in. Jobs already stored keep the key they were stored with, so
  a posting that is already on the board may be ingested once more if it reappears
  under a different link.
- **A file that cannot be read means the built-in defaults.** An unreadable or
  wrong-shaped file turns the whole file off (one ``search_settings_unreadable``
  event per file version). A single bad entry is skipped on its own
  (``search_settings_entry_skipped``). Jobs ingested while the file is broken are
  keyed with the defaults only.

The file is re-read whenever its ``(mtime, size)`` changes, so the web process and
the triage subprocess agree after an edit without a restart.

``JSearchAdapter`` (``fetchers/adapters/jsearch.py``) does not read this file: it is
retired (#1095) and no stack runs it. If it is ever re-registered, its ``_params`` should read
``load().country`` the same way the jobs-api14 Indeed and Bing adapters do.

This module imports only ``yaml``, ``findajob.audit`` and ``findajob.paths``. It must
never import ``findajob.cleaning``, because ``cleaning`` imports it.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, replace
from pathlib import Path

import yaml

from findajob.audit import log_event
from findajob.paths import BASE

_SETTINGS_PATH = Path(BASE) / "config" / "search_settings.yaml"  # test seam

_DEFAULT_COUNTRY = "us"
_DEFAULT_EXPERIENCE_LEVELS: tuple[str, ...] = ("midSenior", "director")
_DEFAULT_EMPLOYMENT_TYPES: tuple[str, ...] = ("fulltime",)

_TOP_KEYS: frozenset[str] = frozenset({"search", "duplicate_matching", "extra_staffing_firms"})
_SEARCH_KEYS: frozenset[str] = frozenset({"country", "experience_levels", "employment_types"})
_DUPLICATE_KEYS: frozenset[str] = frozenset({"extra_abbreviations", "extra_country_level_places"})

_COUNTRY_RE = re.compile(r"^[a-z]{2}$")
_WORD_RE = re.compile(r"^[A-Za-z]+$")
_TOKEN_RE = re.compile(r"^[a-z0-9]+$")
_WORDS_RE = re.compile(r"^[a-z0-9 ]+$")

_UNREADABLE_MESSAGE = (
    "config/search_settings.yaml could not be read, so its search settings and extra matching "
    "entries are off until it is fixed; findajob is using the built-in defaults."
)


@dataclass(frozen=True)
class SearchSettings:
    country: str = _DEFAULT_COUNTRY
    experience_levels: tuple[str, ...] = _DEFAULT_EXPERIENCE_LEVELS  # () -> parameter omitted
    employment_types: tuple[str, ...] = _DEFAULT_EMPLOYMENT_TYPES  # () -> parameter omitted
    extra_abbreviations: tuple[tuple[str, str], ...] = ()  # file order kept
    extra_country_level_places: tuple[str, ...] = ()
    extra_staffing_firms: tuple[str, ...] = ()
    version: tuple[int, int] = (0, 0)  # (mtime_ns, size); (0, 0) = no file
    # False when the file may ask for a country that ``country`` does not hold: the file cannot be read,
    # its ``search.country`` is not a country code, or it has no country and a key nobody knows, which can
    # be a misspelled or misplaced one. The location gate assumes the US only when this is True (#1475).
    country_known: bool = True


DEFAULT = SearchSettings()
_UNREADABLE = replace(DEFAULT, country_known=False)

_lock = threading.Lock()
_cached: SearchSettings | None = None
_reported: set[tuple[str, tuple[int, int], str]] = set()


def _reset_cache() -> None:
    """For tests: forget the parsed file and which events were already reported."""
    global _cached
    with _lock:
        _cached = None
        _reported.clear()


def _log(event: str, **fields: str) -> None:
    """Log an event; a logging failure must never break job matching or a search."""
    try:
        log_event(event, **fields)
    except Exception:
        # normalize() never raised before this module existed; keep it that way.
        pass


def _skipped(version: tuple[int, int], key: str, reason: str) -> None:
    """Log one ``search_settings_entry_skipped`` per (file version, key, reason)."""
    marker = ("entry", version, f"{key}|{reason}")
    if marker in _reported:
        return
    _reported.add(marker)
    _log("search_settings_entry_skipped", key=key, reason=reason)


def _unreadable(version: tuple[int, int], error: str) -> None:
    marker = ("unreadable", version, error)
    if marker in _reported:
        return
    _reported.add(marker)
    _log("search_settings_unreadable", error=error, message=_UNREADABLE_MESSAGE)


def _section(data: dict[object, object], name: str, version: tuple[int, int]) -> dict[object, object]:
    value = data.get(name)
    if value is None:
        return {}
    if not isinstance(value, dict):
        _skipped(version, name, "not a mapping")
        return {}
    return value


def _unknown_keys(section: dict[object, object], known: frozenset[str], prefix: str, version: tuple[int, int]) -> None:
    for key in section:
        if key not in known:
            _skipped(version, f"{prefix}{key}", "unknown key")


def _str_list(section: dict[object, object], key: str, qualified: str, version: tuple[int, int]) -> list[str] | None:
    """The string items of ``section[key]``; None if the key is absent or not a list."""
    value = section.get(key)
    if value is None:
        return None
    if not isinstance(value, list):
        _skipped(version, qualified, "not a list")
        return None
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            _skipped(version, qualified, "entry is not a non-empty string")
            continue
        out.append(item.strip())
    return out


def _words(
    section: dict[object, object],
    key: str,
    version: tuple[int, int],
    default: tuple[str, ...],
    prefix: str = "search.",
) -> tuple[str, ...]:
    """A list of ``^[A-Za-z]+$`` words. ``[]`` is allowed (parameter omitted)."""
    items = _str_list(section, key, f"{prefix}{key}", version)
    if items is None:
        return default
    good: list[str] = []
    for item in items:
        if not _WORD_RE.match(item):
            _skipped(version, f"{prefix}{key}", f"{item!r} is not letters only")
        elif item not in good:
            good.append(item)
    if items and not good:
        # Every entry was bad: keep the default rather than widen the search to every level or type.
        return default
    return tuple(good)


def _parse(data: dict[object, object], version: tuple[int, int]) -> SearchSettings:
    _unknown_keys(data, _TOP_KEYS, "", version)

    search = _section(data, "search", version)
    _unknown_keys(search, _SEARCH_KEYS, "search.", version)
    country = _DEFAULT_COUNTRY
    raw_country = search.get("country")
    country_known = True
    if raw_country is not None:
        if isinstance(raw_country, str) and _COUNTRY_RE.match(raw_country.strip().lower()):
            country = raw_country.strip().lower()
        else:
            _skipped(version, "search.country", "not a two-letter country code")
            country_known = False
    elif data.get("search") is not None and not isinstance(data["search"], dict):
        country_known = False
    elif set(data) - _TOP_KEYS or set(search) - _SEARCH_KEYS:
        country_known = False
    levels = _words(search, "experience_levels", version, _DEFAULT_EXPERIENCE_LEVELS)
    types = _words(search, "employment_types", version, _DEFAULT_EMPLOYMENT_TYPES)

    dup = _section(data, "duplicate_matching", version)
    _unknown_keys(dup, _DUPLICATE_KEYS, "duplicate_matching.", version)
    if raw_country is None and set(dup) - _DUPLICATE_KEYS:
        country_known = False
    abbreviations: list[tuple[str, str]] = []
    raw_abbr = dup.get("extra_abbreviations")
    if raw_abbr is not None:
        if not isinstance(raw_abbr, dict):
            _skipped(version, "duplicate_matching.extra_abbreviations", "not a mapping")
        else:
            seen: set[str] = set()
            for k, v in raw_abbr.items():
                token = k.strip().lower() if isinstance(k, str) else ""
                words = " ".join(v.lower().split()) if isinstance(v, str) else ""
                if not _TOKEN_RE.match(token):
                    _skipped(version, "duplicate_matching.extra_abbreviations", f"{k!r} is not a single token")
                elif not _WORDS_RE.match(words) or not words.strip():
                    _skipped(version, "duplicate_matching.extra_abbreviations", f"{token}: replacement not letters")
                elif token not in seen:
                    seen.add(token)
                    abbreviations.append((token, words))
    places = _str_list(dup, "extra_country_level_places", "duplicate_matching.extra_country_level_places", version)
    firms = _str_list(data, "extra_staffing_firms", "extra_staffing_firms", version)

    return SearchSettings(
        country=country,
        experience_levels=levels,
        employment_types=types,
        extra_abbreviations=tuple(abbreviations),
        extra_country_level_places=tuple(places or ()),
        extra_staffing_firms=tuple(" ".join(f.lower().split()) for f in firms or ()),
        version=version,
        country_known=country_known,
    )


def _read() -> SearchSettings:
    path = _SETTINGS_PATH
    try:
        st = path.stat()
    except FileNotFoundError:
        return DEFAULT
    except OSError as exc:
        _unreadable((0, 0), type(exc).__name__)
        return _UNREADABLE
    version = (st.st_mtime_ns, st.st_size)
    cached = _cached
    if cached is not None and cached.version == version:
        return cached
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        return _remember(SearchSettings(version=version), version, unreadable="yaml")
    except Exception as exc:  # noqa: BLE001 - OSError, UnicodeDecodeError, PyYAML's ValueError/RecursionError
        return _remember(SearchSettings(version=version), version, unreadable=type(exc).__name__)
    if data is None:
        return _remember(SearchSettings(version=version), version)
    if not isinstance(data, dict):
        return _remember(SearchSettings(version=version), version, unreadable="not_a_mapping")
    return _remember(_parse(data, version), version)


def _remember(settings: SearchSettings, version: tuple[int, int], *, unreadable: str | None = None) -> SearchSettings:
    global _cached
    if unreadable is not None:
        _unreadable(version, unreadable)
        settings = replace(settings, country_known=False)
    _cached = settings
    return settings


def load() -> SearchSettings:
    """The current settings: parsed once per file version, ``DEFAULT`` when there is no usable file."""
    with _lock:
        return _read()
