"""Shared Gmail validate / test / write helpers (#1077).

One path for every screen that takes a Gmail address and app password: the
operator's ``/config/gmail/`` card and the single-use link page where a
mailbox owner enters their own app password. No web imports, so both can use
it and the tests run without an app.
"""

from __future__ import annotations

import unicodedata
from dataclasses import replace
from datetime import UTC, datetime

from findajob import gmail_imap

DEFAULT_SENDER = "jobalerts-noreply@linkedin.com"

_ADDRESS_ERROR = "Enter a valid email address."
_SENDER_ERROR = "Each sender must be a valid email address. Max 20."
_PASSWORD_ERROR_OPERATOR = "App password must be 16 characters. Generate one at myaccount.google.com/apppasswords."
_PASSWORD_ERROR_OWNER = (
    "The app password is 16 letters. Spaces don't count. Create one at myaccount.google.com/apppasswords."
)
_PASSWORD_BLANK = "Enter the app password."
_MAX_SENDERS = 20
_BAD_ADDRESS_CHARS = frozenset('"\\')


def now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def normalize_password(raw: str) -> str:
    """Remove all whitespace: Google shows four groups, and a paste may carry newlines."""
    return "".join(raw.split())


def validate_address(address: str) -> str | None:
    """Return an error message, or ``None`` when the address is acceptable.

    Beyond ``@`` and the length cap, a non-ASCII character, a space, a double
    quote, a backslash or a control character is refused. Senders are later sent
    to IMAP ``SEARCH`` inside a quoted string, which escapes only ``"`` and ``\\``;
    the Gmail address goes to ``LOGIN`` as an unquoted atom (``imaplib`` quotes only
    the password), so whitespace, quotes and backslashes must never reach it. An
    apostrophe is allowed (Google Workspace accepts it in a username), and it is
    legal in both an IMAP quoted string and an atom.
    """
    if "@" not in address or len(address) > 254 or not address.isascii():
        return _ADDRESS_ERROR
    for ch in address:
        if ch.isspace() or ch in _BAD_ADDRESS_CHARS or unicodedata.category(ch) == "Cc":
            return _ADDRESS_ERROR
    return None


def validate_credentials(
    address: str,
    app_password: str,
    *,
    allow_blank_password: bool,
    owner: bool = False,
) -> str | None:
    """Return the first error message, or ``None``.

    ``allow_blank_password`` skips the password check when the field is empty
    (the caller keeps a saved password); with it off, a blank or whitespace-only
    password gets "Enter the app password." ``owner`` selects the wording shown to
    a mailbox owner on the link page for a wrong-length password.
    """
    err = validate_address(address)
    if err:
        return err
    pw = normalize_password(app_password)
    if not pw and allow_blank_password:
        return None
    if not pw:
        return _PASSWORD_BLANK
    if len(pw) != 16 or not (pw.isascii() and pw.isalnum()):
        return _PASSWORD_ERROR_OWNER if owner else _PASSWORD_ERROR_OPERATOR
    return None


def parse_senders(text: str) -> tuple[list[str], str | None]:
    """Split a one-per-line sender list. Returns ``(senders, error)``."""
    senders = [line.strip() for line in text.splitlines() if line.strip()]
    if not senders or len(senders) > _MAX_SENDERS or any(validate_address(s) for s in senders):
        return [], _SENDER_ERROR
    return senders, None


def creds_changed(old: gmail_imap.GmailConfig | None, new: gmail_imap.GmailConfig) -> bool:
    """True when address or app_password differs from what was previously saved."""
    if old is None:
        return True
    return old.address != new.address or old.app_password != new.app_password


def rejection_senders(old: gmail_imap.GmailConfig | None) -> list[str]:
    """The rejection senders a Save writes: those already in use, or the built-in ones on a first save.

    No page has a field for them, so a sender someone added to the file by hand is lost
    unless each Save carries the list over (#1633).
    """
    return list(old.rejection_sender_allowlist if old else gmail_imap.DEFAULT_REJECTION_ALLOWLIST)


def run_login_test(cfg: gmail_imap.GmailConfig) -> str:
    """Run the live IMAP login test and persist state. Returns the new status."""
    result = gmail_imap.test_login(cfg)
    state = gmail_imap.load_state()
    if result == gmail_imap.TestResult.SUCCESS:
        gmail_imap.save_state(replace(state, last_login_at=now_iso(), last_error=None))
        return "authorized"
    if result == gmail_imap.TestResult.AUTH_FAILED:
        gmail_imap.save_state(replace(state, last_error="auth_failed"))
        return "login_failed"
    return "connection_error"


def check_login_only(address: str, password: str, senders: list[str]) -> gmail_imap.TestResult:
    """Try one IMAP login with these credentials. Writes nothing."""
    cfg = gmail_imap.GmailConfig(
        address=address,
        app_password=password,
        sender_allowlist=list(senders),
        configured_at=now_iso(),
    )
    return gmail_imap.test_login(cfg)


def write_verified(address: str, password: str, senders: list[str]) -> None:
    """Persist credentials that already passed a login test, with a fresh state.

    The fresh state (cursors at zero, no error, ``last_login_at`` now) means a
    new mailbox is never read from the previous mailbox's UID position. State
    goes first: if the config write fails, nothing points at the new mailbox,
    and the old config (if any) still pairs with a state that only forces a
    cold-start sync. Either write may raise ``OSError``; the caller handles it.
    """
    old = gmail_imap.load_config()
    gmail_imap.save_state(gmail_imap.GmailState(last_login_at=now_iso()))
    gmail_imap.save_config(
        gmail_imap.GmailConfig(
            address=address,
            app_password=password,
            sender_allowlist=list(senders),
            configured_at=now_iso(),
            rejection_sender_allowlist=rejection_senders(old),
        )
    )
