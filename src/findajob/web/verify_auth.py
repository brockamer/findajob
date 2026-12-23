"""Self-verifies the basic-auth gate from inside the running container (#487).

Run after every `docker compose up -d`:

    docker exec <container> python -m findajob.web.verify_auth

Exit codes:
    0  auth gate is healthy
    2  no complete FINDAJOB_AUTH_USER / FINDAJOB_AUTH_PASS pair in data/.env or
       the container env (read with the web process's own rule)
    3  anonymous probe did not return 401 + WWW-Authenticate: Basic
    4  authenticated probe with configured creds did not return 200, or
       FINDAJOB_AUTH_USER contains ':' (Basic Auth cannot carry it)
    5  no usable answer from the local app: it could not be reached, it took
       longer than the time limit (the message then says "too slow"), or
       another unexpected exception

The probe targets 127.0.0.1 on ``FINDAJOB_INTERNAL_PORT`` (default 8090),
matching the port uvicorn is bound to by ``ops/entrypoint.sh``. It requests
``PROBE_PATH``. That page sits behind the same gate as every other page, but it
reads no database and calls no other service, so a large database cannot make a
healthy gate fail (#1593).

Hard-rule contract: any non-zero exit must trigger
`cd <stack-dir> && docker compose down`. See CLAUDE.md
"Auth Gate Must Be Verified Post-Deploy".
"""

from __future__ import annotations

import base64
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

_DEFAULT_INTERNAL_PORT = "8090"
_TIMEOUT = 10.0
# Must stay behind the sign-in: a public page here would prove nothing. Pinned by
# tests/test_verify_auth_probe_page.py.
PROBE_PATH = "/about/"


def _probe_url() -> str:
    """Build the probe URL against the port the app is actually served on.

    ``ops/entrypoint.sh`` binds uvicorn to ``${FINDAJOB_INTERNAL_PORT:-8090}``
    (#1011) — web-launched Fly apps set it to 8080 — so a probe pinned to 8090
    returns a false exit 5 against a perfectly healthy gate (#1062). Shell
    ``:-`` falls back when the variable is unset *or* empty; the ``or`` below
    keeps parity so a set-but-empty value can't probe a port nothing bound.

    Resolved at call time rather than import time so that ``main()``'s
    ``load_env()`` — which reads ``data/.env`` — is honored.
    """
    port = os.environ.get("FINDAJOB_INTERNAL_PORT", "").strip() or _DEFAULT_INTERNAL_PORT
    return f"http://127.0.0.1:{port}{PROBE_PATH}"


def _probe(headers: dict[str, str]) -> tuple[int, dict[str, str]]:
    req = urllib.request.Request(_probe_url(), headers=headers)
    try:
        r = urllib.request.urlopen(req, timeout=_TIMEOUT)  # noqa: S310
        return r.status, dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers)


def _no_answer(which: str, exc: Exception) -> str:
    """The exit-5 message. A timeout is told apart from an app that cannot be reached.

    ``urlopen`` raises ``TimeoutError`` while it waits for the answer, and wraps it in
    ``URLError`` when the connection itself times out.
    """
    if isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError):
        return (
            f"FAIL: too slow: no answer to the {which} probe within {_TIMEOUT:g} seconds. "
            "The sign-in was not shown to be wrong, but it was not verified either."
        )
    return f"FAIL: {which} probe raised {type(exc).__name__}: {exc}"


def main() -> int:
    # Resolve the pair with the same rule the web process uses at start-up
    # (findajob.web.auth_env.resolve_auth_pair: data/.env first, then the
    # environment), and before load_env() below rewrites os.environ from the
    # file. Whatever this finds, the anonymous probe is what proves the live
    # process enforces a gate: a process that enforces none answers it 200.
    from findajob import paths
    from findajob.web.auth_env import resolve_auth_pair

    pair = resolve_auth_pair(Path(paths.BASE))
    user, password = pair.user, pair.password

    # data/.env can also carry FINDAJOB_INTERNAL_PORT for the probe URL.
    try:
        paths.load_env()
    except Exception:  # noqa: BLE001
        pass  # best-effort; the port may already be in the environment

    if not pair.complete:
        if pair.env_file_unreadable:
            print(
                "FAIL: data/.env could not be read and FINDAJOB_AUTH_USER/FINDAJOB_AUTH_PASS "
                "are not set in container env",
                file=sys.stderr,
            )
        else:
            print(
                "FAIL: FINDAJOB_AUTH_USER and/or FINDAJOB_AUTH_PASS not set in container env or data/.env",
                file=sys.stderr,
            )
        return 2

    try:
        anon_code, anon_headers = _probe({})
    except Exception as exc:  # noqa: BLE001
        print(_no_answer("anonymous", exc), file=sys.stderr)
        return 5

    www_auth = anon_headers.get("WWW-Authenticate") or anon_headers.get("www-authenticate") or ""
    if anon_code != 401 or not www_auth.lower().startswith("basic"):
        print(
            f"FAIL: anonymous probe expected 401 + WWW-Authenticate: Basic, "
            f"got {anon_code} (www-authenticate={www_auth!r})",
            file=sys.stderr,
        )
        return 3

    if ":" in user:
        # Basic Auth sends "user:password" and the server splits at the first
        # colon, so these credentials can never log in.
        print(
            "FAIL: FINDAJOB_AUTH_USER contains ':', which HTTP Basic Auth cannot carry; "
            "no login can succeed. Set a username without ':'.",
            file=sys.stderr,
        )
        return 4

    auth_header = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    try:
        authed_code, _ = _probe({"Authorization": auth_header})
    except Exception as exc:  # noqa: BLE001
        print(_no_answer("authenticated", exc), file=sys.stderr)
        return 5

    if authed_code != 200:
        print(f"FAIL: authenticated probe expected 200, got {authed_code}", file=sys.stderr)
        return 4

    print("OK: auth gate healthy")
    return 0


if __name__ == "__main__":
    sys.exit(main())
