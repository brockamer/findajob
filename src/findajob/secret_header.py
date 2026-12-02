"""Can this secret go in an HTTP header as it is?

Every place that puts an API key or token in a request header checks it here
first and refuses a value that fails, rather than stripping it. A pasted line
break, space or curly quote makes ``http.client`` / ``requests`` raise with the
whole header value in the exception text, so such a value must never reach a
request. Callers also keep transport-exception text out of every message, log
line and response: see the call sites.
"""

from __future__ import annotations


def is_sendable_secret(value: str) -> bool:
    """True for a non-empty value of printable ASCII only (0x21-0x7E: no space, tab, CR, LF or non-ASCII)."""
    return bool(value) and all("!" <= ch <= "~" for ch in value)
