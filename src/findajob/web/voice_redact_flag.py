"""The one-shot ``voice_redact_failed`` value carried through the onboarding steps.

Finalize sets it when the writing samples were not saved (#634), and each
step after it passes it on so the banner shows on the page the user lands
on. Its value says which banner: :data:`FAILED` for any failure, and
:data:`TOO_LONG` when the redaction reply was cut off at its token limit, so the
banner can ask for a shorter paste (#1146). ``0`` shows no banner.
"""

from __future__ import annotations

FAILED = 1
TOO_LONG = 2


def level(value: int) -> int:
    """``0``, :data:`FAILED` or :data:`TOO_LONG`. Any other non-zero value reads as :data:`FAILED`."""
    if value == TOO_LONG:
        return TOO_LONG
    return FAILED if value else 0


def query(value: int) -> str:
    """``?voice_redact_failed=<level>`` for a redirect, or ``""`` when there is no banner."""
    n = level(value)
    return f"?voice_redact_failed={n}" if n else ""
