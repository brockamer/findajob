"""Adapter registry + active-source resolution (#408)."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from findajob.audit import log_event
from findajob.paths import BASE

from .algora_bounties import AlgoraBountiesAdapter
from .ashby import AshbyAdapter
from .base import JobSourceAdapter
from .gem import GemAdapter
from .gmail import GmailLinkedInAdapter
from .greenhouse import GreenhouseAdapter
from .himalayas import HimalayasAdapter
from .hn_firebase import HNFirebaseAdapter
from .jobicy import JobicyAdapter
from .jobs_api14 import JobsApi14Adapter
from .jobs_api14_bing import JobsApi14BingAdapter
from .jobs_api14_indeed import JobsApi14IndeedAdapter
from .jsearch import JSearchAdapter
from .lever import LeverAdapter
from .remote_ok import RemoteOkAdapter
from .remotive import RemotiveAdapter
from .we_work_remotely import WeWorkRemotelyAdapter
from .workday_cxs import WorkdayCXSAdapter

REGISTERED_ADAPTERS: list[type[JobSourceAdapter]] = [
    JobsApi14Adapter,  # type: ignore[list-item]
    JobsApi14IndeedAdapter,  # type: ignore[list-item]
    JobsApi14BingAdapter,  # type: ignore[list-item]
    GreenhouseAdapter,  # type: ignore[list-item]
    AshbyAdapter,  # type: ignore[list-item]
    LeverAdapter,  # type: ignore[list-item]
    GmailLinkedInAdapter,  # type: ignore[list-item]
    WorkdayCXSAdapter,  # type: ignore[list-item]
    RemoteOkAdapter,  # type: ignore[list-item]  # #853 — opt-in, not auto-enabled
    HimalayasAdapter,  # type: ignore[list-item]  # #853 — opt-in, not auto-enabled
    WeWorkRemotelyAdapter,  # type: ignore[list-item]  # #853 — opt-in, not auto-enabled
    RemotiveAdapter,  # type: ignore[list-item]  # #853 — opt-in, not auto-enabled
    JobicyAdapter,  # type: ignore[list-item]  # #853 — opt-in, not auto-enabled
    AlgoraBountiesAdapter,  # type: ignore[list-item]  # #853 Phase 3 — opt-in
    HNFirebaseAdapter,  # type: ignore[list-item]  # #853 Phase 3 — opt-in
    GemAdapter,  # type: ignore[list-item]  # #249 — opt-in, not auto-enabled
]

# A retired adapter keeps its module and unit tests but no stack runs it: it is
# not in REGISTERED_ADAPTERS, so it is not offered on /settings/active-sources/
# and iter_configured_adapters() never builds it. A stale name in
# active_sources.txt is skipped with an `adapter_unknown` event and named, with
# what to pick instead, by the health check and the Active sources page
# (#1460). The file is never rewritten for the user: turning on a replacement
# can start paid calls, so the user ticks it. Re-registering
# is a one-line move from this list to REGISTERED_ADAPTERS (see the module
# docstring of the adapter being brought back for what else it needs).
RETIRED_ADAPTERS: list[type[JobSourceAdapter]] = [
    JSearchAdapter,  # type: ignore[list-item]  # #1095 — RapidAPI takes no new JSearch subscriptions
]

# The registered source to suggest in place of a retired one (#1460). Only
# suggested: nothing writes it into active_sources.txt, because switching can
# start paid calls on the user's key. Every key is a RETIRED_ADAPTERS name and
# every value a REGISTERED_ADAPTERS name (tests/test_retired_source_warning.py).
RETIRED_SUCCESSORS: dict[str, str] = {
    "jsearch": "jobs-api14",
}

# The names users see for a source in health-check and Active sources wording,
# where it differs from the adapter's display_name. "jsearch" jobs show as
# "Google Jobs" on the job page (findajob.web.job_story).
_PLAIN_NAMES: dict[str, str] = {
    "jsearch": "Google Jobs",
    "jobs-api14": "Jobs API",
}

# Default when config/active_sources.txt is missing or empty: every adapter
# whose pre-#410.5 behavior was "fired by the orchestrator regardless of
# active_sources.txt." Pre-#410.5 the orchestrator fired the four
# fetch_*_jobs wrappers (greenhouse / ashby / lever / gmail) unconditionally
# and only the RapidAPI adapters (jobs-api14 / jobs-api14-indeed / jsearch,
# since retired in #1095)
# were registry-gated. Keeping the pre-#408 ["jobs-api14"]-only default
# after #410.5 would silently drop four sources for any stack without an
# explicit file. is_configured() remains the correct gate for "can this
# adapter run on this stack" — active_sources.txt is for "operator opted
# some out", not "operator forgot to opt in".
#
# **New adapters added post-#410.5 are NOT auto-enabled.** They go into
# REGISTERED_ADAPTERS (so the conformance + registry-membership invariants
# see them) but stay out of this default list — operators opt in via
# `config/active_sources.txt`. `jobs-api14-bing` (#422) is the first
# adapter to follow this opt-in pattern.
_DEFAULT_ACTIVE_SOURCES: list[str] = [
    "jobs-api14",
    "jobs-api14-indeed",
    "greenhouse",
    "ashby",
    "lever",
    "gmail",
    # jobs-api14-bing intentionally omitted — opt-in only (#422 AC #3).
]


def _active_sources_path() -> Path:
    return Path(BASE) / "config" / "active_sources.txt"


def _onboarding_complete_path() -> Path:
    return Path(BASE) / "data" / ".onboarding-complete"


def _read_active_sources(
    path: Path | None = None,
    onboarding_complete_path: Path | None = None,
) -> list[str]:
    """Return the list of adapter names active for this stack.

    Five-cell semantic (#681):

    | `.onboarding-complete` | `active_sources.txt`     | Result                    |
    |------------------------|--------------------------|---------------------------|
    | absent                 | absent                   | `_DEFAULT_ACTIVE_SOURCES` |
    | absent                 | present                  | parse file                |
    | present                | absent                   | `[]`                      |
    | present                | header-only / empty      | `_DEFAULT_ACTIVE_SOURCES` |
    | present                | with names               | parse file                |

    The "present + absent → []" cell is the bug fix: post-onboarding, file
    absent now means "user explicitly picked none in Phase-3g source-selection"
    rather than "fall back to default". The "absent + absent → default" cell
    preserves legacy-stack behavior (stacks pre-dating `/settings/active-sources/`
    in #603 that have never written the file). The "present + header-only →
    default" cell preserves the `/settings/` "uncheck-everything → revert to
    default" UX documented at `_write_active_sources` below.
    """
    target = path or _active_sources_path()
    if target.exists():
        names: list[str] = []
        for raw in target.read_text().splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            names.append(line)
        return names if names else list(_DEFAULT_ACTIVE_SOURCES)

    sentinel = onboarding_complete_path or _onboarding_complete_path()
    if sentinel.exists():
        return []
    return list(_DEFAULT_ACTIVE_SOURCES)


@dataclass(frozen=True)
class SkippedSource:
    """An active-sources name that triage skips, and what to pick instead."""

    name: str
    retired: bool
    successor: str | None  # registered name that replaces it, when one is known

    @property
    def plain_name(self) -> str:
        """The name users see for this source; the raw name for an unknown one."""
        return plain_name(self.name)

    @property
    def successor_plain_name(self) -> str | None:
        return plain_name(self.successor) if self.successor else None


def plain_name(name: str) -> str:
    """The name users see for ``name`` in warnings: a plain name, else the display name, else ``name``."""
    return _PLAIN_NAMES.get(name) or display_name_for(name) or name


def display_name_for(name: str) -> str | None:
    """Display name of a registered or retired adapter, or None for an unknown name."""
    for cls in (*REGISTERED_ADAPTERS, *RETIRED_ADAPTERS):
        if cls.name == name:
            return cls.display_name
    return None


def source_is_configured(name: str) -> bool:
    """True when the registered adapter ``name`` has what it needs to fetch (its key).

    False for an unknown name or an adapter whose setup raises.
    """
    for cls in REGISTERED_ADAPTERS:
        if cls.name == name:
            try:
                return bool(cls().is_configured())
            except Exception:
                return False
    return False


def skipped_sources(path: Path | None = None) -> list[SkippedSource]:
    """Return each active name no registered adapter has, in file order, once.

    Reads `config/active_sources.txt` (not the log), so the health check and
    the Active sources page report a skipped name whether or not triage has run.
    """
    registered_names = {cls.name for cls in REGISTERED_ADAPTERS}
    retired_names = {cls.name for cls in RETIRED_ADAPTERS}
    return [
        SkippedSource(name=name, retired=name in retired_names, successor=RETIRED_SUCCESSORS.get(name))
        for name in dict.fromkeys(_read_active_sources(path))
        if name not in registered_names
    ]


def log_unknown_sources() -> None:
    """Log one `adapter_unknown` event per active name that no registered adapter has.

    `retired` says whether the name is a retired source (in `RETIRED_ADAPTERS`)
    or just unknown, such as a typo. Triage calls this once per run, before its
    fetch retries, so a skipped name gives one line however often the fetch is
    retried or the file repeats the name. Nothing raises.
    """
    registered_names = {cls.name for cls in REGISTERED_ADAPTERS}
    retired_names = {cls.name for cls in RETIRED_ADAPTERS}
    for name in dict.fromkeys(_read_active_sources()):
        if name in registered_names:
            continue
        retired = name in retired_names
        reason = "findajob no longer supports this source." if retired else "findajob has no source with this name."
        log_event("adapter_unknown", adapter=name, retired=retired, message=f"Skipped {name}: {reason}")


def iter_configured_adapters() -> Iterator[JobSourceAdapter]:
    """Yield adapter instances active for this stack and properly configured.

    A name in the active list that matches no registered adapter is skipped
    without a log line; `log_unknown_sources()` reports those names, once per
    triage run.
    """
    active_names = _read_active_sources()
    for cls in REGISTERED_ADAPTERS:
        if cls.name not in active_names:
            continue
        # A source whose setup raises (unreadable config file, bad env value)
        # is skipped like a failed fetch, so later sources still run (#1140).
        try:
            instance = cls()
            configured = instance.is_configured()
        except Exception as exc:
            log_event(
                "adapter_failed",
                adapter=cls.name,
                phase="setup",
                error_type=type(exc).__name__,
                error=str(exc)[:500],
            )
            continue
        if not configured:
            log_event("adapter_not_configured", adapter=cls.name)
            continue
        yield instance


def _write_active_sources(names: list[str], path: Path | None = None) -> None:
    """Atomically write the active-sources list to ``config/active_sources.txt``.

    Header comment + one adapter name per line. Atomic via tmp + os.replace
    so a crash mid-write doesn't truncate the file (matches the
    `gmail_imap.save_config` pattern). Empty `names` produces a header-only
    file — `_read_active_sources` treats that as empty and falls back to
    `_DEFAULT_ACTIVE_SOURCES`, which is the intentional behavior for the
    settings UI's "uncheck everything → revert to default" flow.
    """
    import os

    target = path or _active_sources_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    body = "# Managed by /settings/active-sources/. Edit there to keep this file in sync.\n"
    for name in names:
        body += f"{name}\n"
    tmp.write_text(body)
    os.replace(str(tmp), str(target))
