"""Keep the Gmail setup-link token out of every log line that records a request path (#1077).

The segment after ``/gmail-link/`` is a live single-use credential. Anywhere the app or
uvicorn logs a path, that segment must read ``<redacted>``. This module imports only
``logging`` and ``re`` so the pure-ASGI middlewares can import it without a cycle.
"""

from __future__ import annotations

import logging
import re

_LINK_TOKEN_RE = re.compile(r"(/gmail-link/)[^/\s\"?#]+")
_REDACTED = r"\1<redacted>"


def redact_link_path(path: str) -> str:
    """Return ``path`` with the token segment after ``/gmail-link/`` replaced by ``<redacted>``."""
    return _LINK_TOKEN_RE.sub(_REDACTED, path)


class LinkTokenRedactor(logging.Filter):
    """Rewrite string ``msg`` and string ``args`` of a record so no link token survives."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_link_path(record.msg)
        args = record.args
        if isinstance(args, tuple):
            record.args = tuple(redact_link_path(a) if isinstance(a, str) else a for a in args)
        elif isinstance(args, dict):
            record.args = {k: redact_link_path(v) if isinstance(v, str) else v for k, v in args.items()}
        return True


def install_access_log_redaction() -> None:
    """Add :class:`LinkTokenRedactor` to the ``uvicorn.access`` logger, once however often it is called."""
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, LinkTokenRedactor) for f in access.filters):
        access.addFilter(LinkTokenRedactor())
