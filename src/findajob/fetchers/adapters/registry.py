"""Adapter registry + active-source resolution (#408)."""

from __future__ import annotations

import fcntl
import os
import shutil
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from findajob.audit import log_event
from findajob.metrics.config_changes import record_lever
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
# active_sources.txt is swapped for its successor at the start of triage when
# the successor is ready (`replace_retired_sources`, #1460); otherwise it is
# skipped with an `adapter_unknown` event and reported to the operator by the
# health check. Re-registering
# is a one-line move from this list to REGISTERED_ADAPTERS (see the module
# docstring of the adapter being brought back for what else it needs).
RETIRED_ADAPTERS: list[type[JobSourceAdapter]] = [
    JSearchAdapter,  # type: ignore[list-item]  # #1095 — RapidAPI takes no new JSearch subscriptions
]

# The registered source that replaces a retired one (#1460). Triage writes it
# in place of the retired name, but only when `successor_ready` passes for it
# (for jobs-api14: a RapidAPI key that answers one real Jobs API query). The
# spend belongs to whoever owns the key, and #1094 caps it. Every key is a
# RETIRED_ADAPTERS name and every value a REGISTERED_ADAPTERS name
# (tests/test_retired_source_warning.py).
RETIRED_SUCCESSORS: dict[str, str] = {
    "jsearch": "jobs-api14",
}

# `config_changes.changed_by` for that swap.
REPLACED_BY = "retired_source_upgrade"

# The one line the Active sources page shows after a swap: what changed, and
# that the user has nothing to do.
SWAP_NOTICES: dict[str, str] = {
    "jsearch": "Google Jobs search has shut down, so findajob now searches LinkedIn instead. Nothing for you to do.",
}

# The names users see for a source in health-check and Active sources wording,
# where it differs from the adapter's display_name. "jsearch" jobs show as
# "Google Jobs" on the job page (findajob.web.job_story).
_PLAIN_NAMES: dict[str, str] = {
    "jsearch": "Google Jobs",
    "jobs-api14": "Jobs API",
}

# Default when config/active_sources.txt is missing (a present file, even an
# empty one, is never replaced by it, #1472): every adapter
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

    Five-cell semantic (#681, #1472):

    | `.onboarding-complete` | `active_sources.txt`     | Result                    |
    |------------------------|--------------------------|---------------------------|
    | absent                 | absent                   | `_DEFAULT_ACTIVE_SOURCES` |
    | absent                 | present                  | parse file                |
    | present                | absent                   | `[]`                      |
    | present                | header-only / empty      | `[]`                      |
    | present                | with names               | parse file                |

    A present file is the user's choice and is parsed whatever the sentinel
    says: no names in it means search nothing, never the defaults, because the
    defaults include paid RapidAPI sources the user did not tick (#1472). The
    Active sources page writes a header-only file when nothing is ticked.

    An absent file is read by the sentinel. "present + absent → []" covers a
    stack that picked none in onboarding before #1488; onboarding now writes a
    header-only file for that choice. "absent + absent →
    default" keeps the behavior of legacy stacks that pre-date
    `/settings/active-sources/` (#603) and have never written the file.
    """
    target = path or _active_sources_path()
    if target.exists():
        names: list[str] = []
        for raw in target.read_text().splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            names.append(line)
        return names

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


@contextmanager
def active_sources_lock(path: Path | None = None) -> Iterator[None]:
    """Hold an exclusive lock for a read-modify-write of `config/active_sources.txt`.

    The triage swap and the Active sources page save both take it, so neither
    can overwrite the other's change with a stale copy (#1460). It is a
    sidecar lock file beside the list; hold it only around the read and the
    write, never across a network call.
    """
    target = path or _active_sources_path()
    lock_path = target.with_name("." + target.name + ".lock")
    # Read-only open: flock needs no write access, so a lock file created by
    # another user (a root `docker exec` triage) does not block the app user.
    fd = os.open(lock_path, os.O_RDONLY | os.O_CREAT, 0o664)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def listed_sources(path: Path | None = None) -> list[str]:
    """The names written in `config/active_sources.txt`, without the defaults
    `_read_active_sources` falls back to; empty when the file is absent."""
    target = path or _active_sources_path()
    if not target.exists():
        return []
    return [
        line.strip() for line in target.read_text().splitlines() if line.strip() and not line.strip().startswith("#")
    ]


def using_default_sources(path: Path | None = None, onboarding_complete_path: Path | None = None) -> bool:
    """True when `_read_active_sources` falls back to `_DEFAULT_ACTIVE_SOURCES`: the
    file is absent and onboarding has not finished (the legacy-stack cell)."""
    target = path or _active_sources_path()
    sentinel = onboarding_complete_path or _onboarding_complete_path()
    return not target.exists() and not sentinel.exists()


def searches_no_source(path: Path | None = None, onboarding_complete_path: Path | None = None) -> bool:
    """True when none of the names `_read_active_sources` resolves is a registered
    adapter, so findajob searches nothing (#1472).

    That covers a present file with no names, only unknown names (a typo) or only
    retired names (including `jsearch` before triage swaps it), and an absent file
    after onboarding finished. False for an absent file
    before onboarding finishes, which resolves to the default list.
    """
    registered = {cls.name for cls in REGISTERED_ADAPTERS}
    return not any(name in registered for name in _read_active_sources(path, onboarding_complete_path))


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


def successor_ready(name: str) -> tuple[bool, str]:
    """Whether the successor source ``name`` can run on this stack, and why not.

    Returns ``(True, "")`` or ``(False, reason)`` where reason is ``no_key`` or
    ``check_failed: <message>`` or ``unchecked`` (the key check could not run,
    for example while the quota guard has the source paused). For jobs-api14
    this sends one real query with the stack's RapidAPI key
    (`verify_rapidapi_key`); never raises.
    """
    if name != "jobs-api14":
        return False, "no_check"
    from findajob.onboarding.rapidapi_smoke import verify_rapidapi_key

    from .jobs_api14 import JobsApi14Adapter

    key = JobsApi14Adapter()._api_key()
    if not key:
        return False, "no_key"
    ok, message = verify_rapidapi_key(key)
    if ok is None:
        return False, "unchecked"
    if ok:
        return True, ""
    # The first sentence only (for example "RapidAPI rejected the request (HTTP
    # 403 Forbidden)."): the rest is onboarding help text and a body excerpt.
    first = (message or "unknown error").split(". ", 1)[0].rstrip(".")
    return False, f"check_failed: {first}"


def replace_retired_sources(
    conn: sqlite3.Connection,
    path: Path | None = None,
    ready: Callable[[str], tuple[bool, str]] | None = None,
) -> list[tuple[str, str]]:
    """Swap each retired name whose successor is ready for that successor, in place.

    Rewrites only the matching lines of `config/active_sources.txt` (comments,
    order and file mode kept; a successor already listed is not added twice),
    then adds one `config_changes` row for the `active_sources` lever and one
    `adapter_replaced` event per swap. A successor that is not ready leaves the
    file unchanged and logs `adapter_replace_skipped` with the reason; the
    health check reports it to the operator. Returns the `(old, new)` pairs.
    A failed read or write logs `adapter_replace_failed`; triage goes on.
    ``ready`` defaults to :func:`successor_ready`, called at most once per
    successor and only when a retired name is listed.
    """
    target = path or _active_sources_path()
    if not target.exists():
        return []
    try:
        lines = target.read_text().splitlines(keepends=True)
    except (OSError, UnicodeDecodeError) as exc:
        log_event("adapter_replace_failed", phase="read", error_type=type(exc).__name__, error=str(exc)[:500])
        return []

    listed = [line.strip() for line in lines]
    wanted = {RETIRED_SUCCESSORS[n] for n in listed if n in RETIRED_SUCCESSORS}
    if not wanted:
        return []
    check = ready or successor_ready
    usable: set[str] = set()
    for successor in sorted(wanted):
        try:
            ok, reason = check(successor)
        except Exception as exc:  # noqa: BLE001 - a failed check must not stop triage
            log_event("adapter_replace_failed", phase="check", error_type=type(exc).__name__)
            continue
        if ok:
            usable.add(successor)
        else:
            olds = sorted(n for n, s in RETIRED_SUCCESSORS.items() if s == successor and n in listed)
            for old in olds:
                log_event("adapter_replace_skipped", adapter=old, successor=successor, reason=reason[:300])
    if not usable:
        return []
    # Re-read and write under the lock the Active sources page save also takes,
    # so a save made during the check, or between this read and the write, is
    # never overwritten with an older copy.
    try:
        lock = active_sources_lock(target)
        lock.__enter__()
    except OSError as exc:
        log_event("adapter_replace_failed", phase="lock", error_type=type(exc).__name__, error=str(exc)[:500])
        return []
    try:
        # Re-read after the check (a network call): a save on the Active sources
        # page while it ran must not be overwritten with the older copy.
        try:
            lines = target.read_text().splitlines(keepends=True)
        except (OSError, UnicodeDecodeError) as exc:
            log_event("adapter_replace_failed", phase="read", error_type=type(exc).__name__, error=str(exc)[:500])
            return []
        listed = [line.strip() for line in lines]

        present = {n for n in listed if n and not n.startswith("#")}
        swaps: list[tuple[str, str]] = []
        out: list[str] = []
        for line in lines:
            name = line.strip()
            new = RETIRED_SUCCESSORS.get(name)
            if new is None or new not in usable:
                out.append(line)
                continue
            if (name, new) not in swaps:
                swaps.append((name, new))
            if new in present:
                continue  # already listed: drop the retired line rather than repeat the successor
            present.add(new)
            out.append(new + ("\n" if line.endswith("\n") else ""))
        if not swaps:
            return []  # a save during the check already removed the retired name

        # Its own temp name, so it cannot interleave with the settings page's writer.
        tmp = target.with_suffix(target.suffix + ".swap.tmp")
        try:
            tmp.write_text("".join(out))
            shutil.copymode(target, tmp)
            os.replace(tmp, target)
        except OSError as exc:
            tmp.unlink(missing_ok=True)
            log_event("adapter_replace_failed", phase="write", error_type=type(exc).__name__, error=str(exc)[:500])
            return []
    finally:
        lock.__exit__(None, None, None)

    for old, new in swaps:
        log_event("adapter_replaced", adapter=old, successor=new)
    summary = "; ".join(f"Replaced retired source {old} with {new}" for old, new in swaps)
    try:
        record_lever(conn, "active_sources", changed_by=REPLACED_BY, change_summary=summary, base=target.parent.parent)
    except sqlite3.Error as exc:
        log_event("adapter_replace_failed", phase="record", error_type=type(exc).__name__, error=str(exc)[:500])
    return swaps


def swap_notices(conn: sqlite3.Connection) -> list[str]:
    """The Active sources page's after-swap lines: one per retired source the
    latest `active_sources` change replaced. Empty once anything else has
    changed the file since (the next triage records that change)."""
    row = conn.execute(
        "SELECT changed_by, change_summary FROM config_changes WHERE lever = 'active_sources' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if not row or row[0] != REPLACED_BY:
        return []
    summary = row[1] or ""
    return [text for old, text in SWAP_NOTICES.items() if f"source {old} with" in summary]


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
    file, which `_read_active_sources` reads as `[]`: nothing is searched, and
    the defaults are not switched on (#1472).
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
