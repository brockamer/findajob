"""Operator diagnostic — surface errors and stale automations."""

import os
import re
import sqlite3
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from findajob import paths, search_pause
from findajob.config_loader import ConfigError, load_hard_reject_patterns, load_rule_exceptions
from findajob.fetchers import dead_boards_store
from findajob.fetchers.adapters.registry import SkippedSource
from findajob.fetchers.board_health import listed_addresses
from findajob.notifications.ntfy import db_connect, recent_log_events, send
from findajob.paths import BASE, resolve_prep_folder
from findajob.prep.quarantine import tracked_top_level_folder_names
from findajob.profile import target_role_text
from findajob.score_basis import BASE_SCORE_SQL

#: A board dead this long (from ``first_dead_at``) whose latest lookup is still unreachable gets the WARN (R4).
UNREACHABLE_ALERT_AFTER = timedelta(days=7)
REVIEW_BACKLOG_WARN = 100  # warn if manual_review backlog exceeds this
TARGET_LOWSCORE_DAYS = 7  # check for mis-scored target company jobs within this window
TARGET_OVERLAP_MAX_LINES = 5  # cap on listed rule matches in the prefilter/target-role WARN block

# Legacy top-level keys on jobs_fetched events (pre-2026-05-04). After the
# adapter-extraction migration (#410.5), per-source counts moved into a nested
# ``adapters: {...}`` dict. _extract_source_counts handles both shapes so the
# 7-day baseline window (which spans the migration boundary) keeps working.
_LEGACY_TOP_LEVEL_SOURCE_KEYS: tuple[str, ...] = ("greenhouse", "ashby", "lever", "jobsapi", "gmail")


def _extract_source_counts(event: dict) -> dict[str, int]:
    """Return per-source counts from a jobs_fetched event, handling shape drift.

    Three shapes seen in the wild:
    - New (post-2026-05-10): counts entirely inside ``event["adapters"]``.
    - Legacy (pre-2026-05-04): counts as top-level keys (greenhouse/ashby/lever/jobsapi/gmail).
    - Hybrid (2026-05-04→2026-05-09): some keys top-level, some inside adapters.

    Takes the max when both locations carry a count for the same source —
    defensive against the hybrid window where one location may be stale.
    """
    counts: dict[str, int] = {}
    adapters = event.get("adapters")
    if isinstance(adapters, dict):
        for name, v in adapters.items():
            if isinstance(v, int):
                counts[name] = v
    for k in _LEGACY_TOP_LEVEL_SOURCE_KEYS:
        v = event.get(k)
        if isinstance(v, int):
            counts[k] = max(counts.get(k, 0), v)
    return counts


def _detect_dead_feeds(
    window_events: list[dict],
    baseline_events: list[dict],
    quiet_sources: frozenset[str] = frozenset(),
) -> list[str]:
    """Return source names present in the 25h window with 0 max but >0 in baseline.

    Source names are enumerated dynamically from event content — new adapters
    (e.g., #617 WorkdayCXS, future ones) are auto-covered without code changes.
    A source is "dead" only when it's CONFIGURED (present in window events,
    even at 0) AND PRODUCING ZERO across all window runs AND had >0 in
    baseline. A source absent from every window event is treated as
    deliberately disabled (e.g., dropped from active_sources.txt), not dead.

    This correctly tolerates gmail oscillation (some runs return 0, some
    return 30 — window_max sees the 30 and skips the warning).
    """
    window_max: dict[str, int] = {}
    window_seen: set[str] = set()
    for e in window_events:
        if e.get("event") != "jobs_fetched":
            continue
        for name, v in _extract_source_counts(e).items():
            window_seen.add(name)
            if v > window_max.get(name, 0):
                window_max[name] = v
    baseline_max: dict[str, int] = {}
    for e in baseline_events:
        if e.get("event") != "jobs_fetched":
            continue
        for name, v in _extract_source_counts(e).items():
            if v > baseline_max.get(name, 0):
                baseline_max[name] = v
    return sorted(
        name
        for name, peak in baseline_max.items()
        if peak > 0 and name in window_seen and window_max.get(name, 0) == 0 and name not in quiet_sources
    )


def _is_quota_pause(event: dict) -> bool:
    """True for an event that records a real pause, not a gate fault.

    The trip event is only emitted for a real pause. The per-run refusal summary
    is also emitted when the gate faults and refuses requests; a real pause sets
    ``reopens_on`` and a fault-only run leaves it ``None``. Counting a fault as a
    pause would hide a dead RapidAPI feed for as long as the fault lasts.
    """
    name = event.get("event")
    if name == "rapidapi_quota_guard_tripped":
        return True
    return name == "rapidapi_quota_refused" and event.get("reopens_on") is not None


def _quota_paused_sources(events: list[dict]) -> frozenset[str]:
    """Names of the RapidAPI-backed sources the quota guard has paused (#1094).

    A paused source returns zero by design, so ``_detect_dead_feeds`` must not
    call it dead. Either the trip event or a per-run refusal summary with a
    reopening day counts, so the check stays quiet on day two and later of a
    pause, when only the summary is logged. A fault-only summary does not count.
    Empty when the window holds neither.
    """
    if not any(_is_quota_pause(e) for e in events):
        return frozenset()
    # Lazy import, kept out of module load to avoid an import cycle.
    from findajob.fetchers.adapters.registry import REGISTERED_ADAPTERS

    return frozenset(
        cls.name for cls in REGISTERED_ADAPTERS if str(getattr(cls, "_HOST", "")).endswith(".p.rapidapi.com")
    )


def _unreachable_long_enough(row: dead_boards_store.DeadBoard, now: datetime) -> bool:
    """R4, and only on fresh evidence (#1535): otherwise the WARN waits for a search that confirms it."""
    if row.resolve_outcome != "unreachable" or not dead_boards_store.recently_confirmed(row, now):
        return False
    try:
        first = datetime.strptime(row.first_dead_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return False
    return now - first >= UNREACHABLE_ALERT_AFTER


def _dead_board_lines(
    rows: list[dead_boards_store.DeadBoard], listed: set[str], *, now: datetime | None = None
) -> tuple[list[str], list[tuple[str, str]], list[str]]:
    """The operator's lines for dead job boards: ``(lines, repaired_pairs_to_delete, addresses_to_mark_alerted)``.

    A NOTE for every repaired row, listed or not. A WARN for each listed row findajob could not
    repair and has not yet reported: one whose lookup ended in an alertable outcome, or a board dead
    for ``UNREACHABLE_ALERT_AFTER`` or more (counted from ``first_dead_at``) whose latest lookup is
    still unreachable (R4), when a search confirmed it within ``CONFIRMED_WITHIN`` (#1535). NOTEs come
    first, then WARNs, each in address order (#1473).
    """
    moment = now or datetime.now(UTC)
    notes: list[str] = []
    warns: list[str] = []
    pairs: list[tuple[str, str]] = []
    marks: list[str] = []
    for row in sorted(rows, key=lambda r: r.address):
        if row.repaired_to is not None:
            notes.append(
                f"NOTE: findajob moved {row.company}'s job board to its new address, {row.repaired_to} "
                f"(it was {row.address}). To undo it, put the old line back in config/feed_urls.txt."
            )
            pairs.append((row.address, row.repaired_to))
            continue
        if row.alerted_at is not None or row.address not in listed:
            continue
        if row.resolve_outcome not in dead_boards_store.ALERTABLE_OUTCOMES and not _unreachable_long_enough(
            row, moment
        ):
            continue
        if row.company:
            subject = f"{row.company}'s job board at {row.address}"
            effect = f"no jobs from {row.company} come in"
        else:
            subject = f"The job board at {row.address}"
            effect = "no jobs from it come in"
        warns.append(
            f"WARN: {subject} was not found, and findajob couldn't find a new address for it, so {effect}. "
            "Correct or remove the line in config/feed_urls.txt."
        )
        marks.append(row.address)
    return notes + warns, pairs, marks


def _touched_phrases(line: str, start: int, end: int) -> str:
    """The comma-separated phrases of ``line`` that ``line[start:end]`` overlaps."""
    left = line.rfind(",", 0, start) + 1
    right = line.find(",", end)
    return line[left : right if right != -1 else len(line)]


def _prefilter_target_overlap_issues(profile_text: str) -> list[str]:
    """WARN: block lines for hard-reject rules that also match the candidate's
    own stated Target Role, or [] when there's nothing to report (#1265).

    Silent — not an error — when there's no profile, or no ``## Target
    Role(s)`` section: both make target_role_text() return "". "Not open
    to:" lines are stripped by target_role_text() before this ever sees
    them, so a rule matching only one of those is expected and never warns.
    A malformed ``prefilter_rules.yaml`` produces a single generic WARN
    rather than crashing the health check or going silent — the config is
    also broken for the live prefilter, so the operator needs to hear about
    it even though this check can't name the specific rule (#1265 F4). A
    hard-reject rule whose own pattern fails to compile as a regex is one
    such malformation: ``load_hard_reject_patterns`` now raises ``ConfigError``
    for it (instead of returning it unchecked), so it also hits this same
    generic WARN rather than being skipped with no trace (#1284).

    Evaluated per comma-separated phrase within each line of the Target
    Role text, not over the whole line or section: production's
    ``scorer_prefilter._hard_reject_match`` only ever sees one job title at
    a time, and a suppressor cancels a reject only when it matches that
    same title. A Target Role line listing several roles ("Site Reliability
    Engineer, Platform Engineer") is the multi-title analogue, so a
    suppressor co-occurring with one role in that list must not cancel an
    unrelated hard-reject match on a different role in the same list —
    checking the suppressor against the whole line (instead of the matched
    phrase) would hide a real conflict (#1265 F1). A rule's own exceptions
    (``rule_exceptions``, #1537) cancel that rule alone, over the same text
    a suppressor is checked against.

    A job title can itself contain a comma ("Director, Platform
    Engineering"), and production matches it whole. So each line also gets
    a whole-line pass for matches that cross a comma. Their suppressor scope
    is the comma-separated phrases the match touches — the closest stand-in
    for that one title — never the whole line, so F1 still holds (#1285).
    The check cannot tell a comma inside a title from one that separates two
    listed roles, so it may warn for a rule that only spans that separator;
    a spurious WARN is preferred over a silent hard reject.
    Never includes target_text itself in the output — only each rule's own
    category/pattern.
    """
    target_text = target_role_text(profile_text)
    if not target_text:
        return []

    try:
        rules, suppressor_patterns = load_hard_reject_patterns()
        rule_exceptions = load_rule_exceptions()
    except ConfigError:
        return ["WARN: prefilter_rules.yaml unreadable — target-role overlap check skipped"]
    if not rules:
        return []

    compiled_suppressors: list[re.Pattern[str]] = []
    for sp in suppressor_patterns:
        try:
            compiled_suppressors.append(re.compile(sp, re.IGNORECASE))
        except re.error:
            continue

    matches: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def cancelled(category: str, pattern: str, text: str) -> bool:
        own = rule_exceptions.get((category, pattern.strip()), ())
        return any(sup.search(text) for sup in compiled_suppressors) or any(
            re.search(e, text, re.IGNORECASE) for e in own
        )

    def record(category: str, pattern: str) -> None:
        key = (category, pattern)
        if key not in seen:
            seen.add(key)
            matches.append(key)

    for line in target_text.splitlines():
        if not line.strip():
            continue
        for phrase in line.split(","):
            if not phrase.strip():
                continue
            for category, pattern in rules:
                if not re.search(pattern, phrase, re.IGNORECASE):
                    continue
                if cancelled(category, pattern, phrase):
                    continue
                record(category, pattern)
        # Whole-line pass for rules that only match across a comma (#1285).
        # Rescans from each match's start + 1 (not finditer), so a suppressed
        # match cannot consume the text of a later, overlapping one.
        for category, pattern in rules:
            rx = re.compile(pattern, re.IGNORECASE)
            pos = 0
            while (m := rx.search(line, pos)) is not None:
                pos = m.start() + 1
                if "," not in m.group(0):
                    continue
                span = _touched_phrases(line, m.start(), m.end())
                if cancelled(category, pattern, span):
                    continue
                record(category, pattern)
                break

    if not matches:
        return []

    lines = [f"WARN: {len(matches)} prefilter rule(s) hard-reject a phrase your Target Role asks for:"]
    for category, pattern in matches[:TARGET_OVERLAP_MAX_LINES]:
        lines.append(f"  • {category}: {pattern}")
    return lines


def _read_profile_text(base: str) -> str:
    """Read ``candidate_context/profile.md`` under ``base``, or "" if missing (#1265).

    A fresh install with no profile yet (or no ``base`` match) must not crash
    the daily health check — mirrors the OSError-tolerant reads elsewhere in
    this module.
    """
    try:
        with open(os.path.join(base, "candidate_context", "profile.md")) as f:
            return f.read()
    except OSError:
        return ""


def _source_issues(
    events: list[dict],
    skipped: list[SkippedSource],
    active: list[str],
    configured: Callable[[str], bool] | None = None,
    file_present: bool = False,
) -> list[str]:
    """Operator lines about job sources (#1460): a retired source triage swapped,
    one it could not swap and why, a name findajob ignores, a ticked Jobs API
    with no key, and searches RapidAPI refused.

    ``events`` is the health-check window; ``skipped`` is
    ``registry.skipped_sources()``; ``active`` is ``registry.listed_sources()``
    (the names written in the file, never the default list);
    ``configured`` defaults to ``registry.source_is_configured``; ``file_present`` is whether
    ``config/active_sources.txt`` exists (an empty list from a present file means nothing is
    searched, #1472; an absent file does not). These lines
    are for whoever runs the stack: the user is never asked to act on them.
    """
    from findajob.fetchers.adapters.registry import RETIRED_SUCCESSORS, plain_name, source_is_configured

    is_configured = configured or source_is_configured
    lines: list[str] = []
    for e in events:
        if e.get("event") == "adapter_replaced":
            old, new = str(e.get("adapter", "?")), str(e.get("successor", "?"))
            lines.append(
                f"NOTE: findajob switched {plain_name(old)} ({old}) to {plain_name(new)} ({new}) in "
                f"config/active_sources.txt. To undo, untick {plain_name(new)} on Settings → Active sources."
            )
    last_skip: dict[str, str] = {}
    for e in events:
        if e.get("event") == "adapter_replace_skipped":
            last_skip[str(e.get("adapter", ""))] = str(e.get("reason", ""))
        elif e.get("event") == "adapter_replace_failed":
            # A check that raised, or a read/write that failed, applies to every retired name.
            for s in skipped:
                last_skip[s.name] = f"failed: {e.get('phase', '?')}"
    only_skipped = (bool(skipped) and set(active) <= {s.name for s in skipped}) or (file_present and not active)
    for s in skipped:
        if s.successor:
            reason = last_skip.get(s.name)
            if reason == "unchecked":
                # The key check could not run (the quota guard paused it, #1094); the swap retries next triage.
                lines.append("WARN: Couldn't check the job search connection this run. It will try again next run.")
                continue
            if reason == "no_key":
                why = "this stack has no RapidAPI key (RAPIDAPI_KEY)"
            elif reason and reason.startswith("check_failed: "):
                why = f"the Jobs API key check failed ({reason.removeprefix('check_failed: ')})"
            elif reason and reason.startswith("failed: "):
                why = f"the swap failed at the {reason.removeprefix('failed: ')} step (see adapter_replace_failed)"
            else:
                why = "triage has not tried yet"
            lines.append(
                f"WARN: config/active_sources.txt still lists {s.name} ({s.plain_name}, shut down), so nothing is "
                f"searched there, and findajob could not switch it to {s.successor} ({s.successor_plain_name}): "
                f"{why}. The next triage switches it once a working RAPIDAPI_KEY is set."
            )
        elif s.retired:
            lines.append(
                f"WARN: config/active_sources.txt lists {s.name} ({s.plain_name}), which findajob no longer "
                "supports; it is ignored. Pick another source on Settings → Active sources."
            )
        else:
            lines.append(
                f'WARN: "{s.name}" in config/active_sources.txt is not a source findajob knows; it is ignored. '
                "Remove it on Settings → Active sources."
            )
    if only_skipped:
        lines.append(
            "WARN: no source in config/active_sources.txt is searched, so this stack finds no new jobs. "
            "Tick at least one source it should use on Settings → Active sources and save."
        )
    # A replacement source that is ticked but cannot run: a key set only under
    # the retired source's own variable (JSEARCH_API_KEY) does not carry over.
    for name in dict.fromkeys(RETIRED_SUCCESSORS.values()):
        if name in active and not is_configured(name):
            lines.append(
                f"WARN: {plain_name(name)} has no RapidAPI key, so it searches nothing. "
                "Set RAPIDAPI_KEY in data/.env and restart findajob."
            )
    refused = sum(1 for e in events if e.get("event") == "jobsapi_403")
    if refused:
        lines.append(
            f"WARN: RapidAPI refused {refused} Jobs API search(es) in the last 25h, so they found nothing. "
            "Check that your RapidAPI account is subscribed to Jobs API and that RAPIDAPI_KEY is right."
        )
    return lines


def _key_refused_line(events: list[dict]) -> str | None:
    """One line for every ``rapidapi_key_refused`` event (HTTP 401) in ``events`` (#1528).

    Each source logs the event at most once a run, so the line names what stopped,
    not a count. ``None`` when no source was refused.
    """
    from findajob.fetchers.rapidapi_refusal import KEY_REFUSED_EVENT, LINKEDIN_GET_SOURCE

    sources = list(dict.fromkeys(str(e.get("source")) for e in events if e.get("event") == KEY_REFUSED_EVENT))
    if not sources:
        return None
    # A 401 refuses the key for every Jobs API endpoint at once, so the line
    # does not list the search sources one by one.
    stopped = []
    if any(s != LINKEDIN_GET_SOURCE for s in sources):
        stopped.append("Jobs API searches found nothing")
    if LINKEDIN_GET_SOURCE in sources:
        stopped.append("LinkedIn job descriptions could not be read")
    return (
        f"WARN: RapidAPI did not accept RAPIDAPI_KEY in the last 25h, so {' and '.join(stopped)}. "
        "Check that RAPIDAPI_KEY in data/.env is your current key from RapidAPI."
    )


def _low_scoring_rows(conn: sqlite3.Connection, cutoff: str) -> list[sqlite3.Row]:
    """Scored or manual-review jobs created since ``cutoff`` whose AI (base) score is 3-6 (#1391)."""
    return conn.execute(
        f"""
        SELECT title, company, {BASE_SCORE_SQL("jobs")} AS relevance_score FROM jobs
        WHERE {BASE_SCORE_SQL("jobs")} BETWEEN 3 AND 6
          AND created_at >= ?
          AND stage IN ('scored', 'manual_review')
          AND archived_at IS NULL
    """,
        (cutoff,),
    ).fetchall()


UNREADABLE_PAUSE_LINE = (
    "WARN: findajob couldn't read config/search_pause.json, so it treats your search as paused. "
    "Resume it under Settings \u2192 Pause search to fix this."
)


def _pause_state() -> search_pause.PauseState:
    """The pause, read once. The real BASE goes in as ``None`` so a test's isolation of it holds."""
    return search_pause.state(None if BASE == paths.BASE else BASE)


def _now_utc() -> datetime:
    """The clock the resume rule reads. Tests patch this."""
    return datetime.now(UTC)


def _resume_quiets_triage_warning(events: list[dict]) -> bool:
    """True while the first scheduled triage after the newest Resume in ``events`` has had no chance yet (#1467).

    ``events`` are the last 25 hours, oldest first. The newest resume (a ``search_resumed``, or a
    ``restore_changed_search_pause`` with ``paused_after`` False) is at time R, and T is the
    first scheduled triage after R. The warning stays quiet while now is before T plus the triage tile's
    maximum runtime; after that the normal "triage has not run" warning applies. An unreadable schedule (T
    unknown) or a ``search_resumed`` with no readable time stays quiet: the 25-hour window bounds it.

    Log and clock times are UTC; ``next_triage_time`` takes naive local time in the scheduler's zone, so
    R and now are both converted to that zone first (the way ``decide.next_search_words`` gets its "now").
    """
    from findajob.timeutil import local_zoneinfo, parse_utc
    from findajob.triage.schedule import next_triage_time
    from findajob.web.cron_registry import CRON_TILES_BY_SLUG

    # A restore that resumed the search (#1467 A8) counts as a resume.
    resumed = [
        parse_utc(e.get("ts"))
        for e in events
        if e.get("event") == "search_resumed"
        or (e.get("event") == "restore_changed_search_pause" and e.get("paused_after") is False)
    ]
    if not resumed:
        return False
    newest = max((r for r in resumed if r is not None), default=None)
    if newest is None:
        return True
    try:
        zone = local_zoneinfo()
        first_run = next_triage_time(now=newest.astimezone(zone).replace(tzinfo=None))
    except Exception:  # noqa: BLE001 - a bad TZ must not kill the push; treat the window as unknown (quiet)
        return True
    tile = CRON_TILES_BY_SLUG.get("triage")
    if first_run is None or tile is None:
        return True
    try:
        now_local = _now_utc().astimezone(zone).replace(tzinfo=None)
    except Exception:  # noqa: BLE001
        return True
    return now_local < first_run + timedelta(minutes=tile.max_runtime_minutes)


def cmd_health_check() -> None:
    events = recent_log_events(hours=25)
    pause = _pause_state()

    # Check triage ran (triage.py logs 'pipeline_complete')
    triage_events = [e for e in events if e.get("event") == "pipeline_complete"]
    triage_ok = bool(triage_events)

    # Check if triage was terminated (SIGTERM from the `timeout` wrapper in
    # ops/scheduled-jobs.yaml, or a manual stop)
    triage_terminated = [e for e in events if e.get("event") == "pipeline_terminated"]

    # Check watchdog ran
    poll_events = [e for e in events if e.get("event") == "watchdog_run"]
    poll_ok = bool(poll_events)

    # Error events
    error_events = [
        e for e in events if any(k in e for k in ("error", "exception", "failed")) or "error" in e.get("event", "")
    ]

    issues: list[str] = []
    if triage_terminated:
        issues.append(
            "ERROR: triage was terminated (SIGTERM) — likely the triage timeout. "
            "Raise FINDAJOB_TRIAGE_TIMEOUT (seconds, default 7200) in the stack .env."
        )
        for e in triage_terminated[:2]:
            issues.append(f"  • {e.get('ts', '?')}: {e.get('note', '?')}")
    elif not triage_ok and not (pause.paused or _resume_quiets_triage_warning(events)):
        issues.append("WARN: pipeline_complete not seen in last 25h")
    if not poll_ok:
        issues.append("WARN: watchdog_run not seen in last 25h")
    if error_events:
        issues.append(f"ERRORS: {len(error_events)} error events in log")
        for e in error_events[:3]:
            issues.append(f"  • [{e.get('event', '?')}] {e.get('error', e.get('reason', e.get('note', '')))}")

    # ── Dead feed detection ─────────────────────────────────────────────
    # Warn if a source returned 0 jobs across ALL runs in the 25h window but
    # had >0 in the last 7 days — indicates a feed silently broke.
    # Using the window max (not latest-only) avoids false positives when a
    # mid-day manual run follows a healthy scheduled run: if any run in the
    # window produced jobs, the source is not dead. Source names are enumerated
    # dynamically from each event's adapters dict (and legacy top-level keys
    # for events older than the 2026-05-10 schema migration) — new adapters
    # auto-get health-check coverage without a code edit (#637).
    fetch_events = [e for e in events if e.get("event") == "jobs_fetched"]
    if fetch_events:
        week_events = recent_log_events(hours=24 * 7)
        dead_feeds = _detect_dead_feeds(fetch_events, week_events, quiet_sources=_quota_paused_sources(events))
        if dead_feeds:
            # Recompute baseline-max for the operator-facing message
            baseline_max: dict[str, int] = {}
            for e in week_events:
                if e.get("event") != "jobs_fetched":
                    continue
                for name, v in _extract_source_counts(e).items():
                    if v > baseline_max.get(name, 0):
                        baseline_max[name] = v
            issues.append(
                f"WARN: {len(dead_feeds)} source(s) returned 0 jobs across all runs in the last 25h "
                f"despite producing jobs in the last 7d — likely silent feed failure:"
            )
            for k in dead_feeds:
                issues.append(f"  • {k}: 0 across all runs today, peak {baseline_max[k]} in last 7d")

    # ── Prefilter rules vs. candidate's Target Role (#1265) ──────────────
    # A hard-reject rule that also matches a phrase in the candidate's own
    # Target Role section would silently score-1 a job the candidate wants —
    # surface it so the operator can edit the rule or the profile.
    issues.extend(_prefilter_target_overlap_issues(_read_profile_text(BASE)))

    # ── Retired or unknown job sources (#1460) ───────────────────────────
    # A stale name in active_sources.txt turns a search off with only a log
    # line; tell the operator here (#1460).
    from findajob.fetchers.adapters import registry as _sources

    try:
        issues.extend(
            _source_issues(
                events,
                _sources.skipped_sources(),
                _sources.listed_sources(),
                file_present=_sources._active_sources_path().exists(),
            )
        )
    except (OSError, UnicodeDecodeError):
        issues.append(
            "WARN: findajob couldn't read your list of active sources, "
            "so it skipped the check for sources that aren't searched."
        )
    # Read from the log only, so an unreadable sources file does not hide it (#1528).
    key_refused = _key_refused_line(events)
    if key_refused:
        issues.append(key_refused)

    # ── System resource checks ──────────────────────────────────────────
    try:
        with open("/proc/meminfo") as f:
            meminfo = {}
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    meminfo[parts[0].rstrip(":")] = int(parts[1])
        mem_total_mb = meminfo.get("MemTotal", 0) // 1024
        mem_avail_mb = meminfo.get("MemAvailable", 0) // 1024
        swap_total_mb = meminfo.get("SwapTotal", 0) // 1024
        swap_free_mb = meminfo.get("SwapFree", 0) // 1024
        swap_used_mb = swap_total_mb - swap_free_mb

        if mem_avail_mb < 256:
            issues.append(f"WARN: low memory — {mem_avail_mb} MB available of {mem_total_mb} MB")
        if swap_total_mb > 0 and swap_used_mb > swap_total_mb * 0.5:
            issues.append(f"WARN: high swap usage — {swap_used_mb}/{swap_total_mb} MB used")
    except Exception:
        pass  # /proc/meminfo unavailable — skip

    # ── Queue health checks ──────────────────────────────────────────────
    conn = db_connect()

    # ── Dead job boards (#1473) ──────────────────────────────────────────
    # Triage repairs a dead company board line or records it. Tell the operator once: a NOTE for a
    # repaired board, a WARN for one that could not be repaired. The rows are marked after the send.
    board_pairs: list[tuple[str, str]] = []
    board_marks: list[str] = []
    try:
        board_rows = dead_boards_store.all_rows(conn)
    except sqlite3.Error:
        board_rows = []  # skip silently, like the /proc/meminfo section
    try:
        # A bad byte must not hide the section: it can only spoil the line it is on.
        with open(os.path.join(BASE, "config", "feed_urls.txt"), encoding="utf-8", errors="replace") as f:
            listed = listed_addresses(f.read().splitlines())
    except OSError:
        listed = set()  # missing or unreadable: the NOTEs still go out, no WARN does
    board_lines, board_pairs, board_marks = _dead_board_lines(board_rows, listed)
    issues.extend(board_lines)

    # Manual review backlog — split by cause for operator clarity. The null-score count keeps archived rows
    # (a scorer failure is a system fault), the real-flag backlog does not (#1465).
    null_score_count = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE stage = 'manual_review' AND relevance_score IS NULL"
    ).fetchone()[0]
    real_review_count = conn.execute(
        "SELECT COUNT(*) FROM jobs "
        "WHERE stage = 'manual_review' AND relevance_score IS NOT NULL AND archived_at IS NULL"
    ).fetchone()[0]
    if null_score_count > 0:
        issues.append(
            f"WARN: {null_score_count} null-score jobs in manual_review "
            "(scorer failure — check OpenRouter / pipeline.jsonl)"
        )
    if real_review_count > REVIEW_BACKLOG_WARN and not pause.paused:
        issues.append(
            f"WARN: {real_review_count} real-flag jobs in manual_review backlog (threshold: {REVIEW_BACKLOG_WARN})"
        )

    if pause.unreadable:
        issues.append(UNREADABLE_PAUSE_LINE)

    # Target company jobs scored 3-6 in the last N days (potential mis-scores worth reviewing).
    # Score 1-2 are excluded — prefilter hard rejects or clear mismatches, not actionable.
    from findajob.config_loader import is_company_of_interest

    cutoff = (datetime.now(UTC) - timedelta(days=TARGET_LOWSCORE_DAYS)).isoformat()
    low_target = _low_scoring_rows(conn, cutoff)
    mis_scored = [
        (r["title"], r["company"], r["relevance_score"]) for r in low_target if is_company_of_interest(r["company"])
    ]
    if mis_scored:
        issues.append(f"REVIEW: {len(mis_scored)} target-company job(s) scored 3-6 in last {TARGET_LOWSCORE_DAYS}d:")
        for title, company, score in mis_scored[:5]:
            issues.append(f"  • {company}: {title} (score={score})")

    # ── Duplicate company folders ────────────────────────────────────────────
    companies_dir = os.path.join(BASE, "companies")
    folder_names = [
        d
        for d in os.listdir(companies_dir)
        if not d.startswith(("_", ".")) and os.path.isdir(os.path.join(companies_dir, d))
    ]
    # Strip timestamp suffix to find duplicates (same company_title_date, different HHMMSS)
    prefixes = [name.rsplit("_", 1)[0] for name in folder_names]
    dupes = {p: n for p, n in Counter(prefixes).items() if n > 1}
    if dupes:
        issues.append(f"WARN: {len(dupes)} duplicate company folder set(s):")
        for prefix, count in list(dupes.items())[:5]:
            issues.append(f"  • {prefix} ({count} copies)")

    # ── Orphan folders (on disk but no DB record points to them) ────────────
    # Matched by folder name at the top level of companies/, not exact path —
    # survives a stale base prefix on the stored path (e.g. an
    # install-directory move).
    tracked_names = tracked_top_level_folder_names(conn)
    orphan_folders = [name for name in folder_names if name not in tracked_names]
    if orphan_folders:
        issues.append(f"WARN: {len(orphan_folders)} folder(s) in companies/ with no matching DB record:")
        for name in orphan_folders[:5]:
            issues.append(f"  • {name}")

    # ── Stuck prep_in_progress jobs ──────────────────────────────────────────
    stuck_cutoff = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    stuck = conn.execute(
        """
        SELECT title, company, stage_updated FROM jobs
        WHERE stage = 'prep_in_progress' AND stage_updated < ?
    """,
        (stuck_cutoff,),
    ).fetchall()
    if stuck:
        issues.append(f"WARN: {len(stuck)} job(s) stuck in prep_in_progress >1h:")
        for r in stuck[:5]:
            issues.append(f"  • {r['company']}: {r['title']}")

    # ── Orphaned prep_folder_path (DB points to missing dir) ─────────────────
    prepped = conn.execute("""
        SELECT title, company, prep_folder_path FROM jobs
        WHERE prep_folder_path IS NOT NULL AND prep_folder_path != ''
          AND stage NOT IN ('rejected', 'withdrawn')
          AND (dupe_of = '' OR dupe_of IS NULL)
    """).fetchall()
    # A path with a stale base prefix whose folder sits under companies/ is not orphaned (#1388).
    companies_root = os.path.join(BASE, "companies")
    orphaned = [
        r for r in prepped if not os.path.isdir(resolve_prep_folder(r["prep_folder_path"], companies_root) or "")
    ]
    if orphaned:
        issues.append(f"WARN: {len(orphaned)} job(s) have prep_folder_path pointing to missing dir:")
        for r in orphaned[:5]:
            issues.append(f"  • {r['company']}: {r['title']}")

    # ── Stage/folder location mismatches ─────────────────────────────────────
    mismatches_rows = conn.execute("""
        SELECT title, company, stage, prep_folder_path FROM jobs
        WHERE prep_folder_path IS NOT NULL AND prep_folder_path != ''
          AND (dupe_of = '' OR dupe_of IS NULL)
    """).fetchall()
    mismatch_count = 0
    for r in mismatches_rows:
        path = resolve_prep_folder(r["prep_folder_path"], companies_root) or ""
        stage = r["stage"]
        if stage == "applied" and "/_applied/" not in path:
            mismatch_count += 1
        elif stage == "not_selected" and "/_applied/" not in path:
            mismatch_count += 1
        elif stage == "waitlisted" and "/_waitlisted/" not in path:
            mismatch_count += 1
        elif stage == "rejected" and path and "/_rejected/" not in path:
            mismatch_count += 1
    if mismatch_count:
        issues.append(f"WARN: {mismatch_count} job(s) with stage/folder location mismatch")

    conn.close()

    if not issues:
        return

    body = "\n".join(issues)
    priority = "high" if any("ERROR" in i for i in issues) else "default"
    row_id = send("💼 findajob — health check", body, priority=priority, tags="warning", kind="health_check")
    if row_id is not None and (board_pairs or board_marks):
        # The notification is stored: do not tell the operator about these boards again.
        marks_conn = None
        try:
            marks_conn = db_connect()
            dead_boards_store.delete_repaired(marks_conn, board_pairs)
            dead_boards_store.mark_alerted(marks_conn, board_marks, dead_boards_store.store_now())
        except sqlite3.Error:
            pass
        finally:
            if marks_conn is not None:
                marks_conn.close()
