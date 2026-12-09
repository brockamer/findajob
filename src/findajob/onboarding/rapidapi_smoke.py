"""Smoke-check a user-supplied RapidAPI key at onboarding Step 1 (#689).

Single-purpose module: issues one minimal-query call against the
jobs-api14 RapidAPI endpoint and reports whether the key authenticates.
Used by the onboarding form to refuse to write the credentials row when
the user's key is invalid — failing loudly here is far better than
letting the pipeline silently fail on the first scheduled triage.

The request goes through the quota gate (``rapidapi_quota.rapidapi_get``,
purpose ``key_check``, #1094), so a paused key is never called. The result
is three-valued: ``(True, None)`` the key works, ``(False, message)`` it
failed with a user-actionable string, ``(None, None)`` it could not be
checked. A pause counts as "works" only when a request already succeeded
in the current period; otherwise it is unchecked. Callers treat unchecked
as "no evidence against the key": onboarding saves it, and the retired
source swap holds off.

Accepts the candidate key as a parameter (not an env var) and never raises. Only a failure
carries a message; works and unchecked carry ``None``. The module needs ``requests`` (it is not
stdlib-only), because it sends through the quota gate.

The endpoint + host constants are imported from ``JobsApi14Adapter`` so
the smoke probe stays in sync with the upstream the adapter actually
uses; the call itself does not instantiate the adapter — Step 1 runs
before the candidate's ``target_locations.txt`` exists, which the
adapter's ``live_test`` requires.
"""

from __future__ import annotations

import requests

from findajob.audit import log_event
from findajob.fetchers import rapidapi_quota
from findajob.fetchers.adapters.jobs_api14 import JobsApi14Adapter
from findajob.secret_header import is_sendable_secret

SMOKE_TIMEOUT_S = 30

MSG_KEY_UNUSABLE = (
    "This key has a space, a line break or a curly quote in it, so findajob can't use it. "
    "Copy it again from rapidapi.com/developer/security and paste it."
)
MSG_CHECK_FAILED = (
    "Couldn't check the key right now. Try again in a minute, or check it at rapidapi.com/developer/security."
)

# Single representative query/location for the auth probe. The semantics
# we care about are "does the key authenticate?" — 401/403 fires before
# any query interpretation. Values mirror the adapter's defaults so the
# upstream sees a well-formed request and returns 200 or 4xx cleanly.
_PROBE_PARAMS = {
    "query": "engineer",
    "location": "United States",
    "datePosted": "day",
    "employmentTypes": "fulltime",
}


def verify_rapidapi_key(api_key: str) -> tuple[bool | None, str | None]:
    """Verify the RapidAPI key by issuing one minimal jobs-api14 query through the quota gate.

    Returns ``(True, None)`` when the key works, ``(False, error_message)`` when it
    failed, and ``(None, None)`` when it could not be checked (the gate paused the
    request and no request has succeeded this period, or the gate itself failed).
    Never raises. Only the failed result carries a message, a human-readable string
    suitable for rendering directly in the onboarding UI.
    """
    if not api_key or not api_key.strip():
        return False, "RapidAPI key is empty."
    if not is_sendable_secret(api_key.strip()):
        # Refuse before any request: the HTTP layer would raise with the key in the message.
        return False, MSG_KEY_UNUSABLE

    try:
        response = rapidapi_quota.rapidapi_get(
            JobsApi14Adapter._ENDPOINT,
            api_key=api_key.strip(),
            params=_PROBE_PARAMS,
            timeout=SMOKE_TIMEOUT_S,
            purpose="key_check",
        )
    except rapidapi_quota.RapidAPIQuotaPaused as exc:
        # Only a success from this period proves the key; a pause alone proves nothing.
        return (True, None) if exc.success_this_period else (None, None)
    except (requests.ConnectionError, requests.Timeout) as e:
        # The type name only: a transport error's text can hold the request headers.
        return False, (
            f"Could not reach RapidAPI ({type(e).__name__}). Check that the container has network access and re-paste."
        )
    except Exception as e:  # noqa: BLE001
        # The type name only, and only in the log: a transport error's text can hold the request headers.
        try:
            log_event("onboarding_rapidapi_smoke_transport_error", error_type=type(e).__name__)
        except Exception:  # noqa: BLE001, S110 - this function never raises
            pass
        return False, MSG_CHECK_FAILED

    status = response.status_code
    if status == 401:
        return False, (
            "RapidAPI rejected the key (HTTP 401 Unauthorized). The key is invalid or "
            "has been revoked. Verify it at https://rapidapi.com/developer/security and "
            "re-paste."
        )
    if status == 403:
        # 403 from jobs-api14 is multi-cause: invalid key, not subscribed
        # to the jobs-api14 API, OR the deployment's egress IP is region-
        # blocked (#679 — observed on Fly egress IPs 2026-05-15). Surface
        # all three so Fly testers don't burn time chasing the wrong cause.
        # body_excerpt mirrors the adapter's jobsapi_403 log event.
        excerpt = response.text[:200].strip()
        excerpt_clause = f' Response body: "{excerpt}".' if excerpt else ""
        return False, (
            f"RapidAPI rejected the request (HTTP 403 Forbidden).{excerpt_clause} "
            "This usually means one of: (1) the key is invalid — verify at "
            "https://rapidapi.com/developer/security; (2) you are not subscribed to "
            "jobs-api14 — subscribe at "
            "https://rapidapi.com/letscrape-6bRBa3QguO5/api/jobs-api14 (free Basic plan "
            "works); (3) your deployment's outbound IP is region-blocked by jobs-api14 "
            "(observed on some Fly egress IPs — see issue #679)."
        )
    if status == 429:
        return False, "RapidAPI rate-limited the verification request. Wait a minute and re-paste."
    if 500 <= status < 600:
        return False, (
            f"RapidAPI returned HTTP {status}: {response.text[:200]}. "
            "Check RapidAPI status and try again in a few minutes."
        )
    if not 200 <= status < 300:
        return False, (
            f"RapidAPI returned HTTP {status}: {response.text[:200]}. "
            "Verify the key at https://rapidapi.com/developer/security."
        )

    try:
        data = response.json()
    except ValueError:
        return False, (
            f"RapidAPI returned non-JSON response: {response.text[:200]}. Check RapidAPI status and try again."
        )

    # jobs-api14 reports auth/subscription problems via a 200 body with
    # ``hasError: true`` (mirrors the live_test branch in the adapter).
    if isinstance(data, dict) and data.get("hasError"):
        return False, (
            f"RapidAPI accepted the request but reported an error: {data.get('errors')}. "
            "This usually means the key is valid but you are not subscribed to the "
            "jobs-api14 API. Subscribe at "
            "https://rapidapi.com/letscrape-6bRBa3QguO5/api/jobs-api14."
        )

    return True, None
