"""The digest of a list a page showed, so a later post can tell that the list has moved.

It lives outside ``findajob.web`` because :mod:`findajob.actions` checks it too.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable


def list_digest(items: Iterable[str]) -> str:
    """A short digest of a set of strings; their order does not count."""
    return hashlib.sha256("\n".join(sorted(items)).encode()).hexdigest()[:16]
