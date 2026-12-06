"""The setup reminders: three conditions about how this install is set up (#603, #671, #981).

The board banners (``routes/board.py``) and the Next steps page (#1404) share these functions, so
a reminder the user dismissed on one does not come back on the other. Each takes the request's
cookies as a plain mapping and reads the dismissal cookie the banner sets. A GET writes nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from findajob.config_loader import load_spend_ceiling
from findajob.fetchers.adapters import registry as _adapter_registry
from findajob.timeutil import pending_timezone


def sources_reminder(cookies: Mapping[str, str]) -> tuple[bool, int]:
    """Decide whether to show the #603 banner + how many adapters would
    fetch under the default. Returns ``(show_banner, default_count)``.

    Banner shows iff `config/active_sources.txt` is absent, onboarding has not
    finished (the only cell that falls back to the default list) AND the
    `active_sources_banner_dismissed` cookie is unset. `default_count`
    is included in the banner copy to give operators a concrete
    "X adapters fetchable" signal even when they choose not to customize.
    """
    if cookies.get("active_sources_banner_dismissed") == "1":
        return False, 0
    if not _adapter_registry.using_default_sources():
        return False, 0
    # Count adapters that would actually fetch under the default — i.e.,
    # in _DEFAULT_ACTIVE_SOURCES AND is_configured() True.
    default_set = set(_adapter_registry._DEFAULT_ACTIVE_SOURCES)
    count = 0
    for cls in _adapter_registry.REGISTERED_ADAPTERS:
        if cls.name not in default_set:
            continue
        try:
            if cls().is_configured():
                count += 1
        except Exception:
            pass
    return True, count


def sources_empty() -> bool:
    """True when no name findajob resolves from `config/active_sources.txt` is a source it has
    (a present file with no names, a typo or a retired name, or an absent file after onboarding
    finished): it searches nothing (#1472). Not cookie-gated. Unreadable counts as no."""
    try:
        return _adapter_registry.searches_no_source()
    except (OSError, UnicodeDecodeError):
        return False


def budget_reminder(cookies: Mapping[str, str], *, ceiling_set: bool | None = None) -> bool:
    """Show the spend-ceiling nudge banner iff no ceiling is configured (#671).

    Banner is suppressed when:
    - ``load_spend_ceiling()`` returns a value (ceiling is set), or
    - The ``spend_ceiling_banner_dismissed`` cookie is "1".

    A caller that already read the ceiling passes ``ceiling_set`` (whether that read found one), so the
    file is read once and the reminder cannot disagree with the caller's own value. ``None`` reads it here.
    """
    if cookies.get("spend_ceiling_banner_dismissed") == "1":
        return False
    if ceiling_set is None:
        ceiling_set = load_spend_ceiling() is not None
    return not ceiling_set


def timezone_reminder(cookies: Mapping[str, str], base_root: Path | str) -> str | None:
    """Return the onboarding-picked zone when it differs from the active TZ —
    a restart is needed to apply it (#981) — unless the user dismissed the
    banner. ``None`` hides the banner.
    """
    if cookies.get("timezone_banner_dismissed") == "1":
        return None
    return pending_timezone(base_root)
