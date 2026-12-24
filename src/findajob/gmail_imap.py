"""Gmail IMAP client for findajob.

Read-only, app-password authenticated. The only IMAP verbs called are
LOGIN, LIST, SELECT, SEARCH, FETCH (BODY.PEEK[] — does NOT mark messages
read), and LOGOUT. No STORE, COPY, EXPUNGE, APPEND, MOVE, CREATE, DELETE,
or SUBSCRIBE. The transparency contract (#330) is pinned as executable
assertions in tests/test_transparency_invariants.py.
"""

from __future__ import annotations

import imaplib
import json
import re
import socket
import ssl
import time
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from findajob.audit import log_event
from findajob.env_file import write_private
from findajob.gmail_alert_floor import AlertFloor
from findajob.paths import BASE
from findajob.timeutil import parse_utc

GMAIL_CONFIG_PATH = f"{BASE}/config/gmail.json"
GMAIL_STATE_PATH = f"{BASE}/config/gmail_state.json"

_SCHEMA_VERSION = 1

# How long a reader keeps its position while Gmail refuses a search or an email (#1444).
# A chosen number, not a measured one.
HOLD_DAYS = 3

# Which reader: its name is also the prefix of its ``*_held_*`` state fields.
Reader = Literal["alerts", "rejection"]

# Default ATS sender allowlist for rejection-detection scanning (#362).
# Spec: the #362 design notes (maintainer-private) §3.1.
#
# Entries are bare domains; IMAP SEARCH FROM uses RFC 3501 substring match,
# so "myworkday.com" matches "cyrusone@myworkday.com" without enumerating
# per-tenant local-parts. The set is kept in parity with SENDER_FINGERPRINTS
# in findajob.rejection_detector.patterns — IMAP and classifier must agree on
# coverage, else the IMAP layer silently drops rejections before classification.
#
# Treated as a floor at load_config(): persisted ∪ DEFAULT, so existing
# deployments pick up new senders when this tuple grows without a schema migration
# (#658). Hand-removing a default from a persisted config will be re-added on
# next load — acceptable today because no UI exposes per-sender removal.
#
# Workday tenants with custom mail domains (talent.{company}.com instead of
# myworkday.com) bypass this filter. Empirically rare: a 90-day probe of the
# operator's mailbox found 1 rejection from talent.{company}.com (Digital
# Realty). If a target employer using a custom Workday tenant emerges, add
# its bare domain to this tuple directly.
DEFAULT_REJECTION_ALLOWLIST: tuple[str, ...] = (
    "us.greenhouse-mail.io",
    "eu.greenhouse-mail.io",
    "ashbyhq.com",
    "hire.lever.co",
    "myworkday.com",
    "smartrecruiters.com",
    "email.careers.microsoft.com",
    "oracle.com",
    "tesla.com",
)

# Curated subset of rejection body markers for IMAP BODY search.
# Complements the sender-domain allowlist above: sender-domain covers known
# ATS platforms; body-marker search catches rejections from any sender
# (company-owned domains, unknown ATS, etc.) without per-company config.
#
# Selected for IMAP search suitability: discriminating enough to avoid
# excessive false-positive fetches, common enough to cover real rejections.
# The classifier (rejection_detector.classifier) has the full marker set for
# body classification after fetch — this list only needs to be good enough
# to surface the email to the classifier.
REJECTION_IMAP_BODY_MARKERS: tuple[str, ...] = (
    "decided to move forward with other candidates",
    "decided to pursue other candidates",
    "will not be moving forward",
    "unable to move forward with your application",
    "we have decided not to proceed",
    "we will not be proceeding with your candidacy",
    "your application was not selected",
)


@dataclass(frozen=True)
class GmailConfig:
    address: str
    app_password: str
    sender_allowlist: list[str]
    configured_at: str
    rejection_sender_allowlist: list[str] = field(default_factory=lambda: list(DEFAULT_REJECTION_ALLOWLIST))


def _validate_config_payload(payload: dict) -> bool:
    if payload.get("_schema") != _SCHEMA_VERSION:
        return False
    address = payload.get("address", "")
    if not isinstance(address, str) or "@" not in address or len(address) > 254:
        return False
    pw = payload.get("app_password", "")
    if not isinstance(pw, str):
        return False
    pw_stripped = pw.replace(" ", "")
    if len(pw_stripped) != 16 or not pw_stripped.isalnum():
        return False
    senders = payload.get("sender_allowlist", [])
    if not isinstance(senders, list) or len(senders) > 20:
        return False
    if not all(isinstance(s, str) and "@" in s for s in senders):
        return False
    rej_senders = payload.get("rejection_sender_allowlist")
    if rej_senders is not None:
        if not isinstance(rej_senders, list) or len(rej_senders) > 50:
            return False
        # Accept bare domains ("myworkday.com") and full addresses
        # ("no-reply@hire.lever.co"). Both are valid IMAP FROM substring inputs;
        # the codebase migrated from full-address to bare-domain in #658.
        if not all(isinstance(s, str) and s and " " not in s and "." in s for s in rej_senders):
            return False
    return True


def load_config() -> GmailConfig | None:
    """Return :class:`GmailConfig` from ``config/gmail.json`` or ``None``.

    Returns ``None`` for: missing file, malformed JSON, schema mismatch,
    or any validation failure. Logs a ``gmail_config_invalid`` event on
    validation failure so the operator can debug from pipeline.jsonl.
    """
    p = Path(GMAIL_CONFIG_PATH)
    if not p.exists():
        return None
    try:
        payload = json.loads(p.read_text())
    except json.JSONDecodeError as e:
        log_event("gmail_config_invalid", reason="json", error=str(e))
        return None
    except OSError as e:
        log_event("gmail_config_invalid", reason="read_error", error=str(e))
        return None
    if not _validate_config_payload(payload):
        log_event("gmail_config_invalid", reason="schema_or_validation")
        return None
    persisted_rej = payload.get("rejection_sender_allowlist", [])
    # Treat DEFAULT_REJECTION_ALLOWLIST as a floor: persisted ∪ DEFAULT, defaults
    # first for deterministic SEARCH order. Lets existing stacks pick up new
    # ATS senders when the tuple grows without a schema migration (#658).
    merged_rej = list(DEFAULT_REJECTION_ALLOWLIST) + [s for s in persisted_rej if s not in DEFAULT_REJECTION_ALLOWLIST]
    return GmailConfig(
        address=payload["address"],
        app_password=payload["app_password"].replace(" ", ""),
        sender_allowlist=list(payload["sender_allowlist"]),
        configured_at=payload["configured_at"],
        rejection_sender_allowlist=merged_rej,
    )


@dataclass(frozen=True)
class GmailState:
    last_uid: int = 0
    last_uidvalidity: int = 0
    auth_failure_streak: int = 0
    last_fetched_at: str | None = None
    last_login_at: str | None = None
    last_error: str | None = None
    rejection_last_uid: int = 0
    rejection_backlog_scan_complete: bool = False
    rejection_backlog_window_days: int = 0
    # The mailbox's UIDVALIDITY when the rejection reader last read it (#1435). Kept
    # apart from last_uidvalidity, which the job-alert reader updates first. 0 means
    # not recorded yet (every state file from before this field): adopt, don't rescan.
    rejection_last_uidvalidity: int = 0
    # A stretch of mail a reader has not finished (#1444), per reader: when it began, the
    # mailbox's UIDVALIDITY that its UIDs belong to, and the UIDs already read, which are
    # not downloaded again. ``since`` None means nothing is held.
    alerts_held_since: str | None = None
    alerts_held_uidvalidity: int = 0
    alerts_held_uids: tuple[int, ...] = ()
    rejection_held_since: str | None = None
    rejection_held_uidvalidity: int = 0
    rejection_held_uids: tuple[int, ...] = ()


def _is_count(value: object) -> bool:
    return type(value) is int and value >= 0


def _held_fields(payload: dict[str, Any], reader: Reader) -> dict[str, Any]:
    """A reader's held stretch from the state file. Anything unreadable is nothing held."""
    since = payload.get(f"{reader}_held_since")
    uidvalidity = payload.get(f"{reader}_held_uidvalidity")
    uids = payload.get(f"{reader}_held_uids")
    if not (parse_utc(since) and _is_count(uidvalidity) and isinstance(uids, list) and all(map(_is_count, uids))):
        return {}
    return {
        f"{reader}_held_since": since,
        f"{reader}_held_uidvalidity": uidvalidity,
        f"{reader}_held_uids": tuple(uids),
    }


def load_state() -> GmailState:
    """Return :class:`GmailState` or zero-state defaults if missing/unknown."""
    p = Path(GMAIL_STATE_PATH)
    if not p.exists():
        return GmailState()
    try:
        payload = json.loads(p.read_text())
    except json.JSONDecodeError:
        log_event("gmail_state_invalid", reason="json")
        return GmailState()
    except OSError as e:
        log_event("gmail_state_invalid", reason="read_error", error=str(e))
        return GmailState()
    if payload.get("_schema") != _SCHEMA_VERSION:
        log_event("gmail_state_invalid", reason="schema")
        return GmailState()
    return GmailState(
        last_uid=int(payload.get("last_uid", 0)),
        last_uidvalidity=int(payload.get("last_uidvalidity", 0)),
        auth_failure_streak=int(payload.get("auth_failure_streak", 0)),
        last_fetched_at=payload.get("last_fetched_at"),
        last_login_at=payload.get("last_login_at"),
        last_error=payload.get("last_error"),
        rejection_last_uid=int(payload.get("rejection_last_uid", 0)),
        rejection_backlog_scan_complete=bool(payload.get("rejection_backlog_scan_complete", False)),
        rejection_backlog_window_days=int(payload.get("rejection_backlog_window_days", 0)),
        rejection_last_uidvalidity=int(payload.get("rejection_last_uidvalidity", 0)),
        **_held_fields(payload, "alerts"),
        **_held_fields(payload, "rejection"),
    )


def save_state(state: GmailState) -> None:
    """Atomically persist :class:`GmailState`."""
    payload = {"_schema": _SCHEMA_VERSION, **asdict(state)}
    # State is non-secret, but match config posture for consistency.
    write_private(GMAIL_STATE_PATH, json.dumps(payload, indent=2))


def save_config(config: GmailConfig) -> None:
    """Atomically persist :class:`GmailConfig`, mode 0600 throughout."""
    payload = {
        "_schema": _SCHEMA_VERSION,
        "address": config.address,
        "app_password": config.app_password,
        "sender_allowlist": list(config.sender_allowlist),
        "configured_at": config.configured_at,
        "rejection_sender_allowlist": list(config.rejection_sender_allowlist),
    }
    write_private(GMAIL_CONFIG_PATH, json.dumps(payload, indent=2))


class TestResult(Enum):
    SUCCESS = "success"
    AUTH_FAILED = "auth_failed"
    CONNECTION_ERROR = "connection_error"
    INVALID_CONFIG = "invalid_config"


_AUTH_FAIL_MARKERS = (b"AUTHENTICATIONFAILED", b"Invalid credentials")


def _classify_error(exc: BaseException) -> TestResult:
    """Map an IMAP/network exception to a :class:`TestResult`.

    Authentication failures are bytes-matched against known markers in the
    IMAP error message. Unknown imaplib errors are treated as transient
    (CONNECTION_ERROR) so a single Gmail hiccup never trips the
    auth_failure_streak that drives the user-visible ntfy.
    """
    if isinstance(exc, imaplib.IMAP4.error):
        msg = exc.args[0] if exc.args else b""
        if isinstance(msg, str):
            msg = msg.encode("utf-8", errors="ignore")
        if any(marker in msg for marker in _AUTH_FAIL_MARKERS):
            return TestResult.AUTH_FAILED
        return TestResult.CONNECTION_ERROR
    if isinstance(exc, (socket.timeout, socket.gaierror, ConnectionError, ssl.SSLError, OSError)):
        return TestResult.CONNECTION_ERROR
    return TestResult.CONNECTION_ERROR


def _connect(config: GmailConfig) -> imaplib.IMAP4_SSL:
    """Return an authenticated IMAP4_SSL client.

    Caller MUST invoke ``.logout()`` in a finally block. Uses a 10-second
    socket timeout to bound the Test connection button's worst-case
    response time.

    If ``login()`` raises, the partial socket is cleaned up before re-raising
    so callers never see a half-open client.
    """
    client = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=10)
    try:
        client.login(config.address, config.app_password)
    except BaseException:
        try:
            client.logout()
        except Exception:
            pass
        raise
    return client


def test_login(config: GmailConfig) -> TestResult:
    """One-shot LOGIN/LOGOUT against Gmail. Returns the classified result.

    Used by the /config/gmail/test endpoint to surface auth status to the
    user without performing a fetch.
    """
    client = None
    try:
        client = _connect(config)
        return TestResult.SUCCESS
    except BaseException as exc:  # noqa: BLE001 — narrow inside _classify_error
        return _classify_error(exc)
    finally:
        if client is not None:
            try:
                client.logout()
            except Exception:
                pass


@dataclass(frozen=True)
class FetchOutcome:
    result: TestResult
    messages: list[tuple[str, bytes]] = field(default_factory=list)
    new_uid: int | None = None
    new_uidvalidity: int | None = None
    # True when the reader started over (a first read, or the mailbox's UIDVALIDITY
    # changed, #1435): new_uid is then a fresh position and may be lower than the old.
    uid_reset: bool = False
    # False when the server refused a search or an email. apply_read then keeps the old
    # position, unless the stretch has been held for HOLD_DAYS (#1444).
    finished: bool = True
    refused: int = 0
    # The mailbox's UIDVALIDITY, and every UID of this stretch read so far.
    uidvalidity: int = 0
    read_uids: tuple[int, ...] = ()


def _mailbox_end_uid(client: imaplib.IMAP4_SSL) -> int | None:
    """``UIDNEXT - 1`` from the last ``SELECT``, or ``None`` when the server sent none."""
    raw = client.untagged_responses.get("UIDNEXT", [None])[0]
    if isinstance(raw, tuple):
        raw = raw[0]
    try:
        uidnext = int(raw) if raw else 0
    except (TypeError, ValueError):
        return None
    return uidnext - 1 if uidnext > 0 else None


def _parse_search_uids(response: list) -> list[int]:
    """imaplib SEARCH returns a list of bytes; parse to a list of ints."""
    if not response:
        return []
    blob = response[0]
    if not blob:
        return []
    if isinstance(blob, bytes):
        return [int(x) for x in blob.split() if x]
    return []


_COLDSTART_WINDOW_DAYS = 30


_UID_IN_FETCH_RE = re.compile(rb"\bUID (\d+)")


_DATE_CHUNK = 200


def _internaldates(client: imaplib.IMAP4_SSL, uids: list[int]) -> dict[int, datetime]:
    """INTERNALDATE (UTC) for each UID, from ``UID FETCH a,b,c (UID INTERNALDATE)`` in chunks of 200.

    imaplib returns one bytes item per message (no literal, so no tuples), e.g.
    ``b'3 (UID 101 INTERNALDATE "01-Dec-2026 10:00:00 +0000")'``, in any order. A UID
    the server did not answer, or whose date cannot be parsed, is absent from the result,
    so the caller keeps it. A failed chunk logs ``gmail_alert_dates_unavailable``.
    """
    found: dict[int, datetime] = {}
    for i in range(0, len(uids), _DATE_CHUNK):
        chunk = uids[i : i + _DATE_CHUNK]
        try:
            typ, resp = client.uid("FETCH", ",".join(str(u) for u in chunk), "(UID INTERNALDATE)")
        except imaplib.IMAP4.error as exc:
            log_event("gmail_alert_dates_unavailable", reason=type(exc).__name__, count=len(chunk))
            continue
        if typ != "OK":
            log_event("gmail_alert_dates_unavailable", reason=f"response_{typ}", count=len(chunk))
            continue
        for entry in resp or []:
            raw = entry[0] if isinstance(entry, tuple) else entry
            if not isinstance(raw, bytes):
                continue
            m = _UID_IN_FETCH_RE.search(raw)
            if m is None:
                continue
            try:
                parsed = imaplib.Internaldate2tuple(raw)
                if parsed is None:
                    continue
                # Internaldate2tuple returns LOCAL time; mktime is its inverse.
                found[int(m.group(1))] = datetime.fromtimestamp(time.mktime(parsed), UTC)
            except Exception:  # noqa: BLE001 - an unknown month raises KeyError; keep that UID
                continue
    return found


def _held(state: GmailState, reader: Reader, uidvalidity: int) -> tuple[str, tuple[int, ...]] | None:
    """``(since, read UIDs)`` of the stretch a reader holds in this numbering, or None."""
    since = getattr(state, f"{reader}_held_since")
    if since is None or getattr(state, f"{reader}_held_uidvalidity") != uidvalidity:
        return None
    return since, getattr(state, f"{reader}_held_uids")


class _Stretch:
    """One run's emails: which to download, which were read and what the server refused (#1444).

    ``read`` starts with the UIDs an earlier run of a held stretch already read. ``after`` is
    the saved position of a ``UID n:*`` search. ``end`` is the mailbox end before the first
    search: an email that arrives later is left for the next run.
    """

    def __init__(
        self,
        client: imaplib.IMAP4_SSL,
        *,
        read: Iterable[int] = (),
        after: int | None = None,
        end: int | None = None,
    ) -> None:
        self._client = client
        self._after = after
        self._end = end
        self.read: set[int] = set(read)
        self._seen: set[int] = set(self.read)
        self.refused = 0

    def search(self, criteria: str) -> list[int]:
        """The UIDs this search adds to the run's downloads."""
        typ, resp = self._client.uid("SEARCH", criteria)
        if typ != "OK":
            self.refused += 1
            return []
        found = []
        for uid in _parse_search_uids(resp):
            # RFC 3501: ``n:*`` always returns the top message, even below n.
            if uid in self._seen or (self._after is not None and uid <= self._after):
                continue
            if self._end is not None and uid > self._end:
                continue
            self._seen.add(uid)
            found.append(uid)
        return found

    def fetch(self, uid: int) -> bytes | None:
        """The email, or None when the server did not give it."""
        typ, resp = self._client.uid("FETCH", str(uid), "(BODY.PEEK[])")
        if typ == "OK":
            # imaplib FETCH returns [(metadata, raw_bytes), b')'] — first tuple
            for entry in resp:
                if isinstance(entry, tuple) and len(entry) >= 2:
                    self.read.add(uid)
                    return entry[1]
        self.refused += 1
        return None

    def position(self, before: int, end: int | None, *, fresh: bool) -> int:
        """Where a complete run leaves the reader, ``end`` being the mailbox end.

        ``fresh`` is a first read or one after a renumbering: without an end the position
        stays 0, "not set", so the next read is limited to the recent window again.
        """
        if fresh:
            return end or 0
        if end is not None:
            return max(before, end)
        return max(before, max(self.read, default=0))


def _now() -> datetime:
    """The current time, aware UTC. A test seam."""
    return datetime.now(UTC)


def apply_read(state: GmailState, outcome: FetchOutcome, reader: Reader) -> GmailState:
    """The state after a successful read by ``reader``: its position and held stretch only (#1444).

    An unfinished read keeps the old position and validity number and remembers what was
    read, so the next run downloads only the rest. After HOLD_DAYS the position moves on
    as for a finished read, with one ``gmail_position_moved_on`` event.
    """
    if not outcome.finished:
        held = _held(state, reader, outcome.uidvalidity)
        now = _now()
        since = min((parse_utc(held[0]) if held else None) or now, now)
        if now - since < timedelta(days=HOLD_DAYS):
            hold: dict[str, Any] = {
                f"{reader}_held_since": since.isoformat().replace("+00:00", "Z"),
                f"{reader}_held_uidvalidity": outcome.uidvalidity,
                f"{reader}_held_uids": outcome.read_uids,
            }
            return replace(state, **hold)
        log_event("gmail_position_moved_on", reader=reader, count=outcome.refused)

    position, validity = (
        ("last_uid", "last_uidvalidity") if reader == "alerts" else ("rejection_last_uid", "rejection_last_uidvalidity")
    )
    changes: dict[str, Any] = {
        f"{reader}_held_since": None,
        f"{reader}_held_uidvalidity": 0,
        f"{reader}_held_uids": (),
    }
    # A position only moves back when the reader started over (#1435).
    if outcome.new_uid is not None and (outcome.uid_reset or outcome.new_uid > getattr(state, position)):
        changes[position] = outcome.new_uid
    if outcome.new_uidvalidity is not None:
        changes[validity] = outcome.new_uidvalidity
    return replace(state, **changes)


def fetch_new_messages(
    config: GmailConfig,
    state: GmailState,
    since_days: int | None = None,
    *,
    floor: Sequence[AlertFloor] | None = None,
) -> FetchOutcome:
    """Fetch unread-by-us messages from Gmail via incremental UID tracking.

    Behavior:
      - SELECTs INBOX read-only.
      - On UIDVALIDITY mismatch (cold-start: first authorize, or server-side
        mailbox reset): ``SEARCH SINCE <_COLDSTART_WINDOW_DAYS days ago>`` per
        sender, log ``gmail_uidvalidity_reset``. Bounds the initial sync so a
        long-lived inbox with years of LinkedIn / Indeed / ZipRecruiter alerts
        doesn't ingest thousands of stale jobs on first connect.
      - Otherwise: ``SEARCH (UID <last_uid+1>:* FROM "<sender>")`` per sender.
      - ``since_days`` overrides both paths with ``SEARCH SINCE <N days ago>``
        per sender (diagnostic/backfill use). Logs ``gmail_since_override``.
        State is still advanced to the highest UID found so the next
        incremental run picks up only new messages.
      - ``floor`` (#1469, the pause windows) drops, on the incremental and cold-start
        paths, every found alert whose INTERNALDATE is in any ``[skip_from, skip_before)``,
        without fetching its body (an email moved back into the inbox keeps its old date
        and is skipped if that date is inside the window);
        ``new_uid`` still covers the dropped UIDs so the checkpoint moves past them. One
        batched INTERNALDATE fetch per sender. A UID whose date cannot be read is kept.
        ``since_days`` (an explicit backfill) ignores ``floor``.
      - Fetches via ``BODY.PEEK[]`` so the \\Seen flag is never set.
      - Logs out in finally.
    """
    client: imaplib.IMAP4_SSL | None = None
    try:
        client = _connect(config)
        client.select("INBOX", readonly=True)

        uidvalidity_raw = client.untagged_responses.get("UIDVALIDITY", [b"0"])[0]
        # imaplib types UIDVALIDITY values as bytes | tuple[bytes, bytes], but the
        # IMAP RFC 3501 spec defines UIDVALIDITY as a single number, so the tuple
        # form does not occur in practice. Narrow defensively.
        if isinstance(uidvalidity_raw, tuple):
            uidvalidity_raw = uidvalidity_raw[0]
        current_uidvalidity = int(uidvalidity_raw) if uidvalidity_raw else 0

        override_since_date: str | None = None
        if since_days is not None:
            override_since_date = (datetime.now(UTC) - timedelta(days=since_days)).strftime("%d-%b-%Y")
            log_event("gmail_since_override", days=since_days, since_date=override_since_date)

        cold_start = override_since_date is None and current_uidvalidity != state.last_uidvalidity
        if cold_start:
            log_event(
                "gmail_uidvalidity_reset",
                old=state.last_uidvalidity,
                new=current_uidvalidity,
            )
            since_date = (datetime.now(UTC) - timedelta(days=_COLDSTART_WINDOW_DAYS)).strftime("%d-%b-%Y")

        all_messages: list[tuple[str, bytes]] = []
        seen_uids: set[int] = set()
        # A renumbered mailbox is read from its own start: the old position means nothing there.
        max_uid = 0 if cold_start else state.last_uid
        windows = tuple(floor or ()) if override_since_date is None else ()
        skipped = 0

        for sender in config.sender_allowlist:
            if override_since_date:
                criteria = f'(SINCE "{override_since_date}" FROM "{sender}")'
            elif cold_start:
                criteria = f'(SINCE "{since_date}" FROM "{sender}")'
            else:
                criteria = f'(UID {state.last_uid + 1}:* FROM "{sender}")'
            typ, search_resp = client.uid("SEARCH", criteria)
            if typ != "OK":
                continue
            uids = [u for u in _parse_search_uids(search_resp) if u not in seen_uids]
            if not override_since_date and not cold_start:
                # RFC 3501: ``n:*`` always returns the top message, even below n.
                uids = [u for u in uids if u > state.last_uid]
            dates = _internaldates(client, uids) if windows else {}
            for uid in uids:
                if uid in seen_uids:
                    continue
                seen_uids.add(uid)
                if windows and uid in dates and any(w.covers(dates[uid]) for w in windows):
                    skipped += 1
                    if uid > max_uid:
                        max_uid = uid
                    continue
                fetch_typ, fetch_resp = client.uid("FETCH", str(uid), "(BODY.PEEK[])")
                if fetch_typ != "OK":
                    continue
                # imaplib FETCH returns [(metadata, raw_bytes), b')'] — first tuple
                for entry in fetch_resp:
                    if isinstance(entry, tuple) and len(entry) >= 2:
                        all_messages.append((sender, entry[1]))
                        if uid > max_uid:
                            max_uid = uid
                        break

        if cold_start:
            end_uid = _mailbox_end_uid(client)
            if end_uid is not None:
                # After a bounded cold-start scan the position is the mailbox end, as the rejection
                # reader does (#1435): a 0 (nothing matched in 30 days) would make the next run
                # search the mailbox's whole history with UID 1:*.
                max_uid = max(max_uid, end_uid)
        if skipped:
            log_event("gmail_alerts_skipped", count=skipped)
        return FetchOutcome(
            result=TestResult.SUCCESS,
            messages=all_messages,
            new_uid=max_uid,
            new_uidvalidity=current_uidvalidity,
        )
    except BaseException as exc:  # noqa: BLE001
        return FetchOutcome(result=_classify_error(exc))
    finally:
        if client is not None:
            try:
                client.logout()
            except Exception:
                pass


def fetch_new_messages_for_rejection_scan(
    config: GmailConfig,
    state: GmailState,
    since_days: int | None = None,
    *,
    first_scan: bool = False,
) -> FetchOutcome:
    """Fetch new messages for rejection classification via two passes.

    Pass 1: ``FROM`` search per ``rejection_sender_allowlist`` — catches
    rejections from known ATS platforms (Greenhouse, Ashby, Lever, etc.).

    Pass 2 : ``BODY`` search per ``REJECTION_IMAP_BODY_MARKERS`` —
    catches rejections from any sender (company-owned domains, unknown
    ATS, etc.) by searching for rejection-specific phrases in the email
    body. Deduped against Pass 1 via UID set so no double-fetch.

    Read-only IMAP semantics (BODY.PEEK, no STORE/COPY/EXPUNGE/APPEND/
    MOVE/CREATE/DELETE). Maintains a separate UID checkpoint at
    ``state.rejection_last_uid``.

    Pass ``since_days`` for a scan of the last N days; logs ``rejection_scan_since_override``.
    ``first_scan`` marks the one that sets the position: it is then the end the mailbox had
    before the first search, whatever matched, so the next run neither searches the whole
    mailbox nor skips an email that arrived meanwhile (#1444). It is 0, "not set yet", when
    the server gave no mailbox end. When the server refused a search, ``finished`` is False
    and there is no new position. An email the server does not give is logged and left out.
    """
    client: imaplib.IMAP4_SSL | None = None
    try:
        client = _connect(config)
        client.select("INBOX", readonly=True)

        uidvalidity_raw = client.untagged_responses.get("UIDVALIDITY", [b"0"])[0]
        if isinstance(uidvalidity_raw, tuple):
            uidvalidity_raw = uidvalidity_raw[0]
        current_uidvalidity = int(uidvalidity_raw) if uidvalidity_raw else 0
        mailbox_end_uid = _mailbox_end_uid(client)

        override_since_date: str | None = None
        if since_days is not None:
            override_since_date = (datetime.now(UTC) - timedelta(days=since_days)).strftime("%d-%b-%Y")
            log_event("rejection_scan_since_override", days=since_days, since_date=override_since_date)

        # A different UIDVALIDITY means the saved UIDs no longer point into this mailbox
        # (#1435): start over from the last _COLDSTART_WINDOW_DAYS, as the job-alert
        # reader does. A stored 0 is "not recorded yet", so it is adopted, not a reset.
        uid_reset = state.rejection_last_uidvalidity not in (0, current_uidvalidity)
        if uid_reset:
            log_event("rejection_uidvalidity_reset", old=state.rejection_last_uidvalidity, new=current_uidvalidity)
            if override_since_date is None:
                override_since_date = (datetime.now(UTC) - timedelta(days=_COLDSTART_WINDOW_DAYS)).strftime("%d-%b-%Y")

        finished = True
        all_messages: list[tuple[str, bytes]] = []
        seen_uids: set[int] = set()
        max_uid = 0 if uid_reset else state.rejection_last_uid

        for sender in config.rejection_sender_allowlist:
            if override_since_date:
                criteria = f'(SINCE "{override_since_date}" FROM "{sender}")'
            else:
                criteria = f'(UID {state.rejection_last_uid + 1}:* FROM "{sender}")'
            typ, search_resp = client.uid("SEARCH", criteria)
            if typ != "OK":
                finished = False
                continue
            uids = _parse_search_uids(search_resp)
            for uid in uids:
                if uid in seen_uids:
                    continue
                seen_uids.add(uid)
                fetch_typ, fetch_resp = client.uid("FETCH", str(uid), "(BODY.PEEK[])")
                if fetch_typ != "OK":
                    # Does not count as unfinished: an email Gmail always refuses would repeat a first scan forever.
                    log_event("rejection_email_unreadable", uid=uid)
                    continue
                for entry in fetch_resp:
                    if isinstance(entry, tuple) and len(entry) >= 2:
                        all_messages.append((sender, entry[1]))
                        if uid > max_uid:
                            max_uid = uid
                        log_event("rejection_email_scanned", uid=uid, sender=sender)
                        break

        # Pass 2: IMAP BODY search for rejection marker phrases .
        # Catches rejections from any sender — company-owned domains,
        # unknown ATS, etc. — without per-company config. Deduped against
        # Pass 1 via seen_uids so ATS-sourced messages aren't re-fetched.
        for marker in REJECTION_IMAP_BODY_MARKERS:
            if override_since_date:
                criteria = f'(SINCE "{override_since_date}" BODY "{marker}")'
            else:
                criteria = f'(UID {state.rejection_last_uid + 1}:* BODY "{marker}")'
            typ, search_resp = client.uid("SEARCH", criteria)
            if typ != "OK":
                finished = False
                continue
            uids = _parse_search_uids(search_resp)
            for uid in uids:
                if uid in seen_uids:
                    continue
                seen_uids.add(uid)
                fetch_typ, fetch_resp = client.uid("FETCH", str(uid), "(BODY.PEEK[])")
                if fetch_typ != "OK":
                    # Does not count as unfinished: an email Gmail always refuses would repeat a first scan forever.
                    log_event("rejection_email_unreadable", uid=uid)
                    continue
                for entry in fetch_resp:
                    if isinstance(entry, tuple) and len(entry) >= 2:
                        all_messages.append(("_body_marker", entry[1]))
                        if uid > max_uid:
                            max_uid = uid
                        log_event("rejection_email_scanned", uid=uid, sender="_body_marker")
                        break

        if uid_reset and mailbox_end_uid is not None:
            # After a bounded reset scan the position is the mailbox end, not the
            # highest match: a 0 (nothing matched) would make the next run search
            # the mailbox's whole history with UID 1:*.
            max_uid = max(max_uid, mailbox_end_uid)
        if first_scan:
            max_uid = mailbox_end_uid or 0

        log_event("rejection_scan_completed", count=len(all_messages), max_uid=max_uid)
        return FetchOutcome(
            result=TestResult.SUCCESS,
            messages=all_messages,
            new_uid=max_uid if finished or not first_scan else None,
            new_uidvalidity=current_uidvalidity,
            uid_reset=uid_reset,
            finished=finished,
        )
    except BaseException as exc:  # noqa: BLE001
        return FetchOutcome(result=_classify_error(exc))
    finally:
        if client is not None:
            try:
                client.logout()
            except Exception:
                pass
