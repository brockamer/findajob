"""Smoke-check a user-supplied OpenRouter API key (#328).

Single-purpose module: makes a 1-token chat-completions call against
OpenRouter and reports whether the call succeeded. Used by the
onboarding injector to refuse to write the sentinel when the user's
collected key is invalid — failing loudly here is far better than
letting the pipeline silently fail on first scheduled triage.

Pure stdlib (urllib + json) — no new dependencies.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request

from findajob.audit import log_event
from findajob.llm.model_resolver import ModelConfigError, default_model
from findajob.llm.openrouter import _body_says_data_policy, _body_says_model_unavailable, error_excerpt
from findajob.secret_header import is_sendable_secret

OPENROUTER_API_URL = "https://openrouter.ai/api/v1/chat/completions"

SMOKE_TIMEOUT_S = 30

# The check tests the key with the model findajob ships for the first step a
# scheduled run calls: the job scorer's default, from its role file. It ignores
# any choice made on the Models page, so the result does not depend on a model
# the operator picked and the "findajob uses to score jobs" messages below are
# true (#1169, D8).
SMOKE_ROLE = "job_scorer"

# When OpenRouter accepts the key but refuses the model, one sentence per cause.
MSG_OUR_SIDE = "findajob couldn't check your key because of a problem on our side. Please try again later."
MSG_PRIVACY_BLOCKS_MODEL = (
    "Your OpenRouter key works, but the model findajob uses to score jobs can't be used privately right now. "
    "Check openrouter.ai/settings/privacy, then try again. If that doesn't help, the problem is on findajob's side."
)
MSG_MODEL_NOT_AVAILABLE = (
    "Your OpenRouter key works, but the model findajob uses to score jobs isn't available on OpenRouter "
    "right now. Try again later."
)
MSG_KEY_UNUSABLE = (
    "This key has a space, a line break or a curly quote in it, so findajob can't use it. "
    "Copy it again from openrouter.ai/settings/keys and paste it."
)
MSG_CHECK_FAILED = (
    "Couldn't check the key right now. Try again in a minute, or check it at openrouter.ai/settings/keys."
)


def verify_openrouter_key(api_key: str) -> tuple[bool, str | None]:
    """Verify the key by issuing a 1-token completion.

    Returns ``(True, None)`` on success, ``(False, error_message)`` on
    failure. Never raises — every failure mode returns a human-readable
    string suitable for rendering directly in the onboarding UI.
    """
    if not api_key or not api_key.strip():
        return False, "OpenRouter API key is empty."
    if not is_sendable_secret(api_key.strip()):
        # Refuse before any request: http.client would raise with the key in the message.
        return False, MSG_KEY_UNUSABLE

    model: str | None
    problem: Exception = ModelConfigError(f"Role '{SMOKE_ROLE}' has no model: in frontmatter.")
    try:
        model = default_model(SMOKE_ROLE)
    except Exception as exc:  # noqa: BLE001 - this function never raises
        model, problem = None, exc
    if not model:
        if isinstance(problem, ModelConfigError):
            # Our config is at fault, not the key: say so plainly; the log keeps the detail.
            try:
                log_event("onboarding_smoke_no_model", error=f"{type(problem).__name__}: {str(problem)[:200]}")
            except Exception:  # noqa: BLE001, S110 - this function never raises
                pass
            return False, MSG_OUR_SIDE
        return False, (
            f"Unexpected error verifying OpenRouter key: {type(problem).__name__}: {str(problem)[:200]}. "
            "Verify the key at https://openrouter.ai/settings/keys."
        )

    payload = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 1,
            # Route as every real call does (#1354), so a key that passes can run triage.
            "provider": {"data_collection": "deny"},
        }
    ).encode("utf-8")

    req = urllib.request.Request(  # noqa: S310 — POSTing to a fixed https URL
        OPENROUTER_API_URL,
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key.strip()}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/brockamer/findajob",
            "X-Title": "findajob onboarding smoke check",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=SMOKE_TIMEOUT_S) as resp:  # noqa: S310
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        try:
            error_body = e.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            error_body = ""
        if e.code == 401:
            return False, (
                "OpenRouter rejected the key (401 Unauthorized). Check that the key is "
                "valid and was copied without extra whitespace."
            )
        if e.code == 402:
            return False, (
                "OpenRouter rejected the request (402 Payment Required). Add prepaid "
                "credit to your OpenRouter account at https://openrouter.ai/credits and "
                "re-paste."
            )
        if e.code == 429:
            return False, ("OpenRouter rate-limited the verification request. Wait a minute and re-paste.")
        if e.code in (400, 404):
            # The key reached OpenRouter and was accepted; the model it was asked for is the problem.
            refused = (
                MSG_PRIVACY_BLOCKS_MODEL
                if _body_says_data_policy(error_body)
                else MSG_MODEL_NOT_AVAILABLE
                if _body_says_model_unavailable(error_body)
                else None
            )
            if refused is not None:
                # So a default model that has been dropped or blocked shows up in the logs.
                # The check never raises, and the except Exception below does not cover this
                # handler, so a failed log write is dropped here.
                try:
                    log_event(
                        "onboarding_smoke_model_refused",
                        http_code=e.code,
                        model=model,
                        excerpt=error_excerpt(error_body),
                    )
                except Exception:  # noqa: BLE001, S110
                    pass
                return False, refused
        return False, (
            f"OpenRouter returned HTTP {e.code}: {error_excerpt(error_body)}. "
            "Verify the key at https://openrouter.ai/settings/keys and check OpenRouter status at https://status.openrouter.ai/."
        )
    except urllib.error.URLError as e:
        return False, (
            f"Could not reach OpenRouter ({e.reason}). Check that the container has network access and re-paste."
        )
    except Exception as e:  # noqa: BLE001
        # The type name only, and only in the log: a transport error's text can hold the request headers.
        try:
            log_event("onboarding_smoke_transport_error", error_type=type(e).__name__)
        except Exception:  # noqa: BLE001, S110 - this function never raises
            pass
        return False, MSG_CHECK_FAILED

    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        logging.getLogger(__name__).warning("OpenRouter key smoke: non-JSON response: %s", error_excerpt(body))
        return False, (
            "OpenRouter sent back a response findajob couldn't read — this "
            "usually means OpenRouter is having a problem. Check its status "
            "at https://status.openrouter.ai/ and try again."
        )

    if not isinstance(data, dict) or not data.get("choices"):
        logging.getLogger(__name__).warning("OpenRouter key smoke: unexpected response shape: %s", error_excerpt(body))
        return False, (
            "OpenRouter sent back an unexpected response — this usually means "
            "OpenRouter is having a problem. Check its status at "
            "https://status.openrouter.ai/ and try again."
        )

    return True, None


class OnboardingSmokeCheckFailed(Exception):
    """Raised by the injector when verify_openrouter_key returns False.

    Carries the human-readable error so the onboarding route can render it
    verbatim to the user, plus an HTTP status_code so the route propagates
    402 PaymentRequired distinctly from the catch-all 400 (#631). Default
    400 keeps every non-payment failure mode (401, 429, network) at the
    legacy status.
    """

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.user_message = message
        self.status_code = status_code
