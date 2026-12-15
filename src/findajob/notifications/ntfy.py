"""Shared infrastructure for the notification suite.

- `send()` — persist to `notifications` table, then POST to ntfy.sh
- `_persist_notification()` — DB write that survives ntfy outages
- `db_connect()` — pipeline DB connection
- `recent_log_events()` — pipeline.jsonl events in a window, newest rotated file included
- `_p()` — pluralization helper
- `NOTIFICATION_KINDS` — closed-set taxonomy

Module-load side effect (the original `_env = load_env()` + NTFY_TOPIC /
NTFY_URL / WEB_BASE_URL globals) is replaced with a `functools.cache`-d
`_runtime()` accessor so the file read happens on first call, not at
import time.
"""

import functools
import gzip
import json
import os
import re
import sqlite3
import zlib
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

import requests

from findajob.audit import log_event
from findajob.db import connect
from findajob.paths import BASE, configured_web_url, load_env

DB_PATH = f"{BASE}/data/pipeline.db"
LOG_PATH = f"{BASE}/logs/pipeline.jsonl"

NTFY_TIMEOUT_S = 10

# C0 and C1 control characters, DEL included. A header value must hold none:
# a line break in a title would start a new header line.
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")

# Set once `send()` has logged `ntfy_unconfigured`, so a run with no topic
# logs the event a single time rather than once per notification.
_unconfigured_logged = False


# #1328: placeholder topics from shipped templates and doc examples. A stack seeded from an older
# `data/.env.example` holds one until onboarding writes the real topic; it is a
# public topic anyone can subscribe to, so it counts as no topic.
_PLACEHOLDER_TOPICS = frozenset({"your-ntfy-topic", "your-topic-name"})


@functools.cache
def _runtime() -> dict[str, str]:
    """Lazy runtime config — env loaded on first call, not at import.

    `data/.env` may not exist on a brand-new stack; `load_env()` is a
    graceful no-op there. The defaults match the pre-extraction module
    globals literally, except the topic: there is no default. An unset
    topic is ``""`` and `send()` skips delivery, because any fixed topic
    name is one anyone on the public ntfy service can subscribe to. A
    template placeholder (`_PLACEHOLDER_TOPICS`) is read as unset.
    """
    env = load_env()
    web_url = configured_web_url()
    if not web_url:
        fly_app = os.environ.get("FLY_APP_NAME")
        web_url = f"https://{fly_app}.fly.dev" if fly_app else "http://localhost:8090"
    topic = (env.get("NTFY_TOPIC") or os.environ.get("NTFY_TOPIC") or "").strip()
    if topic in _PLACEHOLDER_TOPICS:
        topic = ""
    return {
        "ntfy_topic": topic,
        "web_base_url": web_url.rstrip("/"),
    }


def _ntfy_url() -> str:
    return f"https://ntfy.sh/{_runtime()['ntfy_topic']}"


def _header_value(value: str) -> bytes:
    """Return ``value`` as one safe header line, UTF-8 encoded.

    Control characters become spaces and the ends are trimmed, so a title
    with a line break still sends one header. Bytes, not ``str``: requests
    sends a ``str`` header as Latin-1, which garbles or rejects non-ASCII.
    """
    return _CONTROL_CHARS.sub(" ", value).strip().encode("utf-8")


def _post(url: str, *, body: bytes, headers: dict[str, bytes]) -> requests.Response:
    """POST one notification to ntfy. The single network call in this module.

    Redirects are not followed: requests would replay a 301/302 as a GET,
    which publishes nothing yet can answer 200. A 3xx is a failed delivery.
    """
    return requests.post(url, data=body, headers=headers, timeout=NTFY_TIMEOUT_S, allow_redirects=False)


# Closed-set kind taxonomy (#440). Adding a new kind = update this tuple AND
# the per-kind color/label in templates/notifications/_kind.html.
NOTIFICATION_KINDS: tuple[str, ...] = (
    "daily_stats",
    "apply_reminder",
    "feedback_review",
    "health_check",
    "send_raw",
    "discovery_run",
    "gmail_auth_failure",
    "rejection_detected",
    "waitlist_resurface",
    "prep_briefing_ready",
    "prep_drafts_ready",
    "prep_failure",
    "prep_paused",
    "interview_prep_ready",
    "interview_prep_failed",
    "interview_prep_paused",
    "study_guide_failed",
    "flashcard_failed",
    "podcast_ready",
    "podcast_failed",
    "spend_ceiling_warning",
    "spend_ceiling_reached",
    "model_unavailable",
    "rapidapi_quota_paused",
)


def _persist_notification(
    kind: str,
    title: str,
    body: str,
    priority: str,
    tags: str | None,
    delivery_status: str,
    delivery_error: str | None,
    cta_url: str | None,
) -> int | None:
    """Insert a row into the notifications table. Returns row id, or None on error.

    Persistence failures must NOT crash the caller — ntfy delivery and audit
    persistence are independent. A missing table on a brand-new stack with no
    init_db run is the only realistic failure; in that case we skip silently.
    """
    try:
        conn = db_connect()
        try:
            cur = conn.execute(
                """
                INSERT INTO notifications
                    (kind, title, body, priority, tags, delivery_status, delivery_error, cta_url)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (kind, title, body, priority, tags, delivery_status, delivery_error, cta_url),
            )
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def send(title, body, priority="default", tags=None, kind="send_raw", cta_url=None):
    """Persist a notification row, then push via ntfy.sh.

    The DB row is the source of truth for the in-app notification dashboard
    (#440). We insert FIRST so the audit trail captures even ntfy outages,
    then attempt delivery. If ntfy.sh fails (a network error or any
    non-2xx response), the row stays with `delivery_status='failed'` and
    `delivery_error` populated — never deleted. Returns the row id (or None if persistence itself failed).

    `kind` must be one of NOTIFICATION_KINDS; ValueError on unknown kind.

    With no ntfy topic configured nothing is sent: the row is stored with
    `delivery_status='in_app_only'` and `ntfy_unconfigured` is logged once
    per process.
    """
    if kind not in NOTIFICATION_KINDS:
        raise ValueError(f"Unknown notification kind {kind!r}; expected one of {NOTIFICATION_KINDS}")
    if not _runtime()["ntfy_topic"]:
        global _unconfigured_logged
        if not _unconfigured_logged:
            _unconfigured_logged = True
            log_event("ntfy_unconfigured")
        return _persist_notification(
            kind=kind,
            title=title,
            body=body,
            priority=priority,
            tags=tags,
            delivery_status="in_app_only",
            delivery_error=None,
            cta_url=cta_url,
        )
    headers = {
        "Content-Type": b"text/plain; charset=utf-8",
        "Title": _header_value(title),
        "Priority": _header_value(priority),
    }
    if tags:
        headers["Tags"] = _header_value(tags)
    delivery_error: str | None
    try:
        resp = _post(_ntfy_url(), body=body.encode("utf-8"), headers=headers)
    except requests.RequestException as exc:
        # The class name only: requests' message text holds the URL, and the
        # URL holds the topic.
        delivery_status = "failed"
        delivery_error = f"ntfy request failed: {type(exc).__name__}"
    else:
        if 200 <= resp.status_code < 300:
            delivery_status = "sent"
            delivery_error = None
        else:
            delivery_status = "failed"
            delivery_error = f"ntfy returned HTTP {resp.status_code}"
    return _persist_notification(
        kind=kind,
        title=title,
        body=body,
        priority=priority,
        tags=tags,
        delivery_status=delivery_status,
        delivery_error=delivery_error,
        cta_url=cta_url,
    )


def _p(n: int, singular: str, plural: str | None = None) -> str:
    """Pluralize for user-facing notification strings (#151)."""
    return f"{n} {singular}" if n == 1 else f"{n} {plural or singular + 's'}"


def db_connect() -> sqlite3.Connection:
    conn = connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _collect(lines: Iterable[str], cutoff: str, events: list[dict]) -> None:
    for line in lines:
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(e, dict) and isinstance(e.get("ts"), str) and e["ts"] >= cutoff:
            events.append(e)


def _rotation_mark() -> tuple[bool, tuple[int, int, int] | None]:
    """What changes whenever ``audit._rotate`` runs: ``.1`` appears, then a new ``.1.gz``.

    The live file's inode cannot serve: ``_rotate`` deletes the old live
    file's last name and the next write can reuse its inode number.
    """
    try:
        st = os.stat(f"{LOG_PATH}.1.gz")
        gz: tuple[int, int, int] | None = (st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        gz = None
    return os.path.exists(f"{LOG_PATH}.1"), gz


def _read_window(cutoff: str) -> list[dict]:
    events: list[dict] = []
    plain, gz = f"{LOG_PATH}.1", f"{LOG_PATH}.1.gz"
    try:
        if os.path.exists(plain):
            with open(plain, encoding="utf-8", errors="replace") as f:
                _collect(f, cutoff, events)
        elif os.path.exists(gz):
            with gzip.open(gz, "rt", encoding="utf-8", errors="replace") as f:
                _collect(f, cutoff, events)
    except (OSError, EOFError, zlib.error):
        # A damaged (zlib.error) or truncated (EOFError) rotated file keeps
        # what was read before the fault and never hides the live file's
        # events.
        pass
    try:
        with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
            _collect(f, cutoff, events)
    except FileNotFoundError:
        pass
    return events


def recent_log_events(hours: int = 25) -> list[dict]:
    """Return log entries from the last N hours, oldest first.

    Reads the newest rotated file as well as the live one, so a size
    rotation between a run and the next health check does not hide the
    run's events (#1541). ``audit._rotate`` renames the live file to
    ``.1`` and then gzips it to ``.1.gz``; while ``.1`` exists it is the
    complete copy and ``.1.gz`` may be half-written, so ``.1`` wins.

    Only the newest rotated file is read. A window long enough to span
    two rotations (the 7-day dead-feed baseline, on a busy log) misses
    the events in ``.2.gz`` and older (#1545).

    A rotation during the read would pair the old rotated file with the
    new, near-empty live file and skip the run in between. When the
    rotated files change across a read, it reads again, up to three times.
    """
    cutoff = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    before = _rotation_mark()
    for _ in range(3):  # a retry can itself land inside the rotation it follows
        events = _read_window(cutoff)
        after = _rotation_mark()
        if after == before:
            break
        before = after
    return events
