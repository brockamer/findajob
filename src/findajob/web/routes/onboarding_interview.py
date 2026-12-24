"""In-app onboarding interview routes (#336 + #339).

Wires session_store + interview_runner + parser + injector into a chat
surface so non-technical users can complete onboarding without leaving
findajob's UI.

Routes always register (#339); the in-app affordance is gated at runtime
on an OpenRouter key being saved (Step 1 of /onboarding/ writes it to
``data/.env``). When no key is saved the routes return 503 with an
actionable error pointing the user back to /onboarding/ Step 1.

Cross-task constraints (from #336 Session 2026-05-01):
- Emission detection runs against the cumulative assistant transcript on every
  turn, driven by :data:`findajob.onboarding.parser.ALLOWED_FILENAMES` (NEVER
  hardcoded counts) so #212 / #283 changes land cleanly.
- Finalize reads the OpenRouter key saved in this instance's ``data/.env``
  (the process environment) when available (#339); the form-supplied key is
  a legacy safety net only.
"""

from __future__ import annotations

import json
import queue
import sqlite3
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

from findajob import rule_files
from findajob.audit import log_event
from findajob.cost_tracking import log_call
from findajob.db import connect
from findajob.llm import free_mode
from findajob.llm.openrouter import (
    FreeModelsPaused,
    LLMSpendCeilingExceeded,
    OpenRouterError,
    StreamCaptured,
    StreamError,
    StreamFinish,
    StreamUsage,
    complete_stream,
)
from findajob.onboarding import OnboardingSmokeCheckFailed, RulesUnusable, inject
from findajob.onboarding.interview_runner import InterviewRunnerError, _translate, run_turn
from findajob.onboarding.keys import current_keys
from findajob.onboarding.parser import ALLOWED_FILENAMES, parse_emission
from findajob.onboarding.session_store import (
    add_turn_cost,
    append_turn,
    clear_error,
    create_session,
    find_active,
    get_session,
    mark_complete,
    set_error,
    update_captured_blocks,
    upsert_turn_pair,
)
from findajob.spend_ceiling import check_call_gate
from findajob.web import voice_redact_flag
from findajob.web.htmx_guard import require_htmx
from findajob.web.launch_refusal import TOAST_DETAIL_HEADER
from findajob.web.markdown import render_chat_assistant_html
from findajob.web.middleware import SCOPE_KEY as _DISCONNECT_SCOPE_KEY

router = APIRouter()
# HX-Request gate for the HTMX-only POST routes in this module; see
# findajob.web.htmx_guard and tests/test_web_htmx_guard.py.
_HTMX = [Depends(require_htmx)]

_KICKOFF_USER_MESSAGE = "Begin the interview."

# Finalize runs inject() inside the request, and the voice redaction alone can
# take minutes (#1146). A session id is held here while its finalize runs, so a
# second click or a reload does not start a second, paid run. In-process is
# enough: the container runs one uvicorn process (ops/entrypoint.sh passes no
# --workers). Running several workers (e.g. WEB_CONCURRENCY) would bypass it.
_FINALIZING: set[str] = set()
_FINALIZING_LOCK = threading.Lock()
FINALIZE_RUNNING_MESSAGE = "Your setup is still being saved. Wait a few minutes, then reload this page."


def _claim_finalize(session_id: str) -> bool:
    """Hold ``session_id`` for one finalize run; ``False`` when one is already running."""
    with _FINALIZING_LOCK:
        if session_id in _FINALIZING:
            return False
        _FINALIZING.add(session_id)
        return True


def _release_finalize(session_id: str) -> None:
    with _FINALIZING_LOCK:
        _FINALIZING.discard(session_id)


def _resolved_chat_key() -> str:
    """Return this instance's OpenRouter key for chat-runner calls, or ``""``.

    The key is the one saved at /onboarding/ Step 1 (``data/.env`` and the
    process environment). The user pays for their own chat — there is no
    operator-funded fallback. An empty result makes the caller return a 503
    that links back to /onboarding/.
    """
    return current_keys()[0]


def _unavailable_503() -> HTTPException:
    """Consistent 503 surface for "in-app interview unavailable" cases.

    Detail message points the user at /onboarding/ Step 1 — the only path
    out of this state is to supply user credentials.
    """
    return HTTPException(
        status_code=503,
        detail=(
            "In-app interview unavailable: no OpenRouter key on file for this stack. "
            "Visit /onboarding/ to provide your API keys, then return here to begin "
            "the interview."
        ),
    )


def _conn(request: Request) -> sqlite3.Connection:
    db_path: Path = request.app.state.db_path
    conn = connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _captured_from_history(history: list[dict[str, str]]) -> dict[str, str]:
    """Run :func:`parse_emission` over the cumulative assistant transcript.

    LLMs occasionally split emission blocks across turns, so we re-scan
    the full assistant transcript on every turn rather than just the latest
    message. ``parse_emission`` is idempotent — re-running it cannot lose
    blocks that were captured earlier.
    """
    transcript = "\n\n".join(turn["content"] for turn in history if turn.get("role") == "assistant")
    return parse_emission(transcript).found


def _log_runner_error(*, session_id: str, route: str, err: InterviewRunnerError) -> None:
    """Emit a structured pipeline.jsonl event for every runner failure.

    Failure modes here are upstream (operator credit, rate limit, network)
    — surfacing them in the same log used for triage / scoring lets the
    operator correlate "interview died at 14:02" with other infra signals.

    A free-mode pause (#1355) is not an error: it logs ``onboarding_interview_paused``.
    """
    if err.kind == "free_paused":
        log_event("onboarding_interview_paused", session_id=session_id, route=route)
        return
    log_event(
        "onboarding_interview_error",
        session_id=session_id,
        route=route,
        error_kind=err.kind,
        status_code=err.status_code,
    )


def _render_error_partial(
    request: Request,
    *,
    session_id: str,
    last_message: str,
    err: InterviewRunnerError,
) -> HTMLResponse:
    """Render the per-turn error partial (HTMX-appended into #messages).

    Status code is intentionally 200: HTMX's default config silently
    drops 4xx/5xx responses — using 200 lets the swap go through and the
    user sees the actionable error bubble + Try Again button.
    """
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="onboarding/_turn_error.html",
        context={
            "session_id": session_id,
            "last_message": last_message,
            "error_kind": err.kind,
            "error_message": err.user_message,
            "status_code": err.status_code,
        },
    )


def _keys_collected_for() -> tuple[bool, str]:
    """Return ``(keys_collected, openrouter_last4)`` for finalize-form rendering.

    True iff an OpenRouter key is saved for this instance. Templates use it
    to hide the finalize key input when Step 1 already has the key.
    """
    key = current_keys()[0]
    return (True, key[-4:]) if key else (False, "")


def _render_history(history: list[dict[str, str]]) -> list[dict[str, str]]:
    """Return a copy of history where each assistant turn has ``rendered_content``.

    User turns are passed through unchanged (the template auto-escapes them).
    Assistant turns get ``rendered_content`` set to the output of
    :func:`render_chat_assistant_html` — FILE blocks become badge spans and
    the text is rendered through Python-Markdown.

    Parser invariant: this is render-only.  The parser reads ``session.history``
    (the raw stored turns), not this rendered list.
    """
    result: list[dict[str, str]] = []
    for turn in history:
        if turn.get("role") == "assistant":
            result.append({**turn, "rendered_content": render_chat_assistant_html(turn["content"])})
        else:
            result.append(turn)
    return result


def _render_chat(
    request: Request,
    *,
    session_id: str,
    history: list[dict[str, str]],
    captured: dict[str, str],
    keys_collected: bool = False,
    openrouter_last4: str = "",
    cumulative_cost_usd: float = 0.0,
    error: str | None = None,
    error_is_notice: bool = False,
    status_code: int = 200,
) -> HTMLResponse:
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="onboarding/interview.html",
        context={
            "session_id": session_id,
            "history": _render_history(history),
            "captured_count": sum(1 for name in ALLOWED_FILENAMES if name in captured),
            "required_count": len(ALLOWED_FILENAMES),
            "finalize_ready": all(name in captured for name in ALLOWED_FILENAMES),
            "keys_collected": keys_collected,
            "openrouter_last4": openrouter_last4,
            "cumulative_cost_usd": cumulative_cost_usd,
            "error": error,
            # #1355: a free-mode pause is shown as its sentence alone, with no
            # "Something went wrong" heading: nothing failed and nothing was lost.
            "error_is_notice": error_is_notice,
            # #755: the chat page's JS auto-fires this kickoff message
            # against /turn-stream when history is empty. Constant lives in
            # this module (server-authoritative) and is exposed via
            # data-kickoff-message on the chat container — no JS copy.
            "kickoff_message": _KICKOFF_USER_MESSAGE,
        },
        status_code=status_code,
    )


@router.post("/onboarding/interview/start", response_model=None)
def start_interview(request: Request) -> RedirectResponse:
    """Create (or reuse) the interview session, redirect to chat.

    #755: the greeting LLM call is deferred to ``/turn-stream`` — auto-fired
    by the chat page on load. ``/start`` is now a fast session-resolve + 303
    (<1s) instead of blocking on the synchronous run_turn() that previously
    generated the first assistant message (~25-28s cold-model latency).

    Step 1 (API-key collection at ``/onboarding/keys``) is still mandatory:
    the OpenRouter key comes from this instance's ``data/.env`` / environment,
    and if none is saved, 503 back to /onboarding/. Start reuses the active
    session when one exists and creates one otherwise.
    """
    conn = _conn(request)
    try:
        # Check the key first so a 503 never leaves an empty session row behind.
        if not _resolved_chat_key():
            raise _unavailable_503()
        active = find_active(conn)
        # Step 1 no longer creates a row (keys live in data/.env), so a fresh
        # instance has none: create the interview session here.
        session_id = active.id if active is not None else create_session(conn)
    finally:
        conn.close()

    return RedirectResponse(url=f"/onboarding/interview/{session_id}", status_code=303)


@router.post("/onboarding/interview/turn", response_class=HTMLResponse, dependencies=_HTMX)
def post_turn(
    request: Request,
    session_id: str = Form(...),
    message: str = Form(...),
) -> HTMLResponse:
    """Append a user turn, call ``run_turn``, persist + scan the assistant reply."""
    conn = _conn(request)
    try:
        sess = get_session(conn, session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail="session not found")

        chat_key = _resolved_chat_key()
        if not chat_key:
            raise _unavailable_503()

        try:
            assistant_text, usage = run_turn(
                api_key=chat_key,
                history=sess.history,
                user_message=message,
            )
        except InterviewRunnerError as e:
            set_error(conn, session_id, e.user_message)
            _log_runner_error(session_id=session_id, route="turn", err=e)
            return _render_error_partial(
                request,
                session_id=session_id,
                last_message=message,
                err=e,
            )

        # #623: clear any prior error_state so /resume no longer renders
        # the stale banner now that this turn has self-corrected.
        clear_error(conn, session_id)
        add_turn_cost(conn, session_id, usage)
        # Write cost_log row — subsumes #463 for onboarding turns. The model is read
        # outside the try, so a run_turn that breaks its contract fails loudly.
        model = usage["model"]
        try:
            log_call(
                conn,
                job_id=None,
                operation="onboarding_interviewer",
                model=model,
                input_text=message,
                output_text=assistant_text,
                latency_ms=None,
                success=True,
                cost_usd_override=float(usage.get("cost") or 0.0),
                input_tokens_override=int(usage.get("prompt_tokens") or 0),
                output_tokens_override=int(usage.get("completion_tokens") or 0),
            )
            conn.commit()
        except Exception as e:  # noqa: BLE001
            log_event(
                "cost_log_failed",
                operation="onboarding_interviewer",
                route="turn",
                error=f"{type(e).__name__}: {e}",
            )
        append_turn(conn, session_id, "user", message)
        append_turn(conn, session_id, "assistant", assistant_text)

        new_history = sess.history + [
            {"role": "user", "content": message},
            {"role": "assistant", "content": assistant_text},
        ]
        captured = _captured_from_history(new_history)
        if captured != sess.captured_blocks:
            update_captured_blocks(conn, session_id, captured)

        keys_collected, openrouter_last4 = _keys_collected_for()
        # Re-read the session to pick up the cumulative cost we just added.
        refreshed = get_session(conn, session_id)
        cumulative_cost = refreshed.cumulative_cost_usd if refreshed else 0.0

        templates = request.app.state.templates
        return templates.TemplateResponse(
            request=request,
            name="onboarding/_turn.html",
            context={
                "session_id": session_id,
                "user_message": message,
                "assistant_message": assistant_text,
                "assistant_message_html": render_chat_assistant_html(assistant_text),
                "captured_count": sum(1 for name in ALLOWED_FILENAMES if name in captured),
                "required_count": len(ALLOWED_FILENAMES),
                "finalize_ready": all(name in captured for name in ALLOWED_FILENAMES),
                "keys_collected": keys_collected,
                "openrouter_last4": openrouter_last4,
                "cumulative_cost_usd": cumulative_cost,
            },
        )
    finally:
        conn.close()


# ── SSE streaming variant ─────────────────────────────────────────────────────


def _sse_event(event_type: str, data: dict) -> bytes:
    """Format a Server-Sent Event line block.

    Each event is: ``event: <type>\\ndata: <json>\\n\\n``
    """
    return f"event: {event_type}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()


def _kickoff_error_kind(was_kickoff: bool, original_kind: str) -> dict[str, str]:
    """Return the kind discriminator fields for an SSE error event.

    #755: when the kickoff turn (the very first /turn-stream call against an
    empty-history session — auto-fired by the chat page on load) errors out,
    the SSE ``kind`` is promoted to ``'kickoff_failed'`` so the JS handler
    can render a "Retry greeting" affordance instead of a generic banner.
    The underlying cause is preserved as ``original_kind`` for the UI to
    surface inside the retry affordance.

    For post-kickoff turns, ``kind`` is the original error kind and
    ``original_kind`` is omitted (no semantic content for the JS).
    """
    if was_kickoff:
        return {"kind": "kickoff_failed", "original_kind": original_kind}
    return {"kind": original_kind}


# #1127: idle-timeout reverse proxies (nginx's proxy_read_timeout defaults to
# 60s) close a connection that carries no bytes for that long, and a long FILE
# block can take longer than that to write. The route sends an SSE comment
# frame on a timer while a turn runs. Clients ignore comment frames
# (onboarding-stream.js only dispatches frames that carry a data: line).
_KEEPALIVE_S = 15.0
_KEEPALIVE_FRAME = b": keepalive\n\n"


def _partial_saved_message(saved: int) -> str:
    """Error-state text for a turn that stopped after ``saved`` completed files."""
    noun = "file" if saved == 1 else "files"
    return (
        f"The response stopped before it finished. The {saved} {noun} completed before the stop "
        'are saved. Send "continue" and the interviewer will write the remaining files.'
    )


def _record_turn_cost(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    message: str,
    assistant_text: str,
    usage: StreamUsage,
    generation_id: str | None,
    model: str,
) -> None:
    """Write the turn's cost to the session total and to ``cost_log``."""
    # Translate StreamUsage shape → run_turn-shape dict so add_turn_cost can
    # read the "cost" key it expects.
    usage_compat: dict = {
        "prompt_tokens": usage["prompt_tokens"],
        "completion_tokens": usage["completion_tokens"],
        "cached_tokens": usage["cached_tokens"],
        "cost": usage["cost_usd"],
        "generation_id": generation_id,
    }
    add_turn_cost(conn, session_id, usage_compat)

    try:
        log_call(
            conn,
            job_id=None,
            operation="onboarding_interviewer",
            model=model,
            input_text=message,
            output_text=assistant_text,
            latency_ms=None,
            success=True,
            cost_usd_override=float(usage["cost_usd"]),
            input_tokens_override=int(usage["prompt_tokens"]),
            output_tokens_override=int(usage["completion_tokens"]),
        )
        conn.commit()
    except Exception as e:  # noqa: BLE001
        log_event(
            "cost_log_failed",
            operation="onboarding_interviewer",
            route="turn-stream",
            error=f"{type(e).__name__}: {e}",
        )


def _stream_turn(
    *,
    db_path: Path,
    session_id: str,
    chat_key: str,
    message: str,
    sess_history: list[dict],
    sess_captured: dict,
    is_cancelled: Callable[[], bool] | None = None,
    keepalive_s: float = _KEEPALIVE_S,
) -> Iterator[bytes]:
    """Drive ``complete_stream()`` and yield formatted SSE events.

    Opens its own SQLite connection — the outer route's connection is closed
    in ``finally`` before ``StreamingResponse`` iterates this generator.

    ``complete_stream`` runs in a producer thread that feeds a queue (#1127).
    This generator waits on the queue for at most ``keepalive_s`` seconds at a
    time and yields a keepalive comment frame whenever the wait runs out, so
    bytes reach the client during a slow connect, a retry backoff or a long
    FILE block. Every SQLite call stays on this side of the queue.

    Chunk sequence:

    - A keepalive comment frame first, then one whenever ``keepalive_s``
      passes with no other chunk.
    - ``captured`` SSE event for each :class:`~findajob.llm.openrouter.StreamCaptured`
      chunk. BEFORE the event is yielded, the user message and the assistant
      text through that block's close marker are saved as the turn, and
      ``captured_blocks`` is recomputed from the history (#1127). A stream
      that stops at any later point keeps every completed block.
    - ``finish`` SSE event with pre-rendered ``assistant_html``, cost, and
      progress fields on success — writes cost_log and replaces the saved
      partial turn with the full assistant text.
    - ``error`` SSE event (and ``set_error``) on failure paths: mid-stream
      error chunk, or ``finish_reason == "length"``. A ``length`` finish
      records its cost (upstream reports usage on that path) and keeps the
      completed blocks.

    Client disconnect (#743): Starlette cancels the response task and stops
    iterating this generator at a ``yield``; ``DisconnectStateMiddleware``
    sets the ``is_cancelled`` flag, which the producer's cancel callback
    reads, so the upstream socket is closed at the next upstream chunk. The
    generator itself may be closed only later, when it is collected; its
    ``finally`` then sets the stop flag and logs, and does no database work.
    Each partial save also writes the "N files saved" error state, so that
    state is in place before any disconnect. Upstream
    usage arrives only in the last chunk, so a cancelled turn has no cost to
    record; the ``stream_cancelled`` event carries the ``generation_id`` so
    the charge can be found upstream.
    """
    # check_same_thread=False: Starlette resumes this sync generator through
    # a threadpool, so consecutive next() calls can run on different worker
    # threads. Only one thread drives the generator at a time.
    conn = connect(db_path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    saw_terminal = False
    closed_by_consumer = False
    # #1127 partial-save state. ``turn_pos`` is where this turn's user/assistant
    # pair sits in the history once the first save writes it.
    turn_pos = len(sess_history)
    current_captured = dict(sess_captured)
    saved_blocks = 0
    generation_id: str | None = None
    stop = threading.Event()
    # #755 kickoff discriminator: an LLM call against an empty-history session
    # IS the kickoff turn (the chat page auto-fires this on load). Any error
    # path below promotes its SSE ``kind`` to ``'kickoff_failed'`` so the JS
    # can render a "Retry greeting" affordance. Captured once before the
    # complete_stream loop so persistence below (which mutates history)
    # doesn't flip the meaning mid-stream.
    was_kickoff = not sess_history

    def _save_partial(text: str) -> None:
        """Save the turn through the latest completed block, before its event is yielded.

        The error state is written here too, not at disconnect: a dropped
        connection can leave this generator unclosed until it is collected,
        on whatever thread collects it, so ``finally`` does no database work.
        A finish clears it. A failed save is logged and the stream goes on;
        finish saves the whole turn again.
        """
        nonlocal turn_pos, current_captured, saved_blocks
        try:
            new_history, turn_pos = upsert_turn_pair(
                conn,
                session_id,
                base_len=turn_pos,
                user_content=message,
                assistant_content=text,
            )
            captured = _captured_from_history(new_history)
            if captured != current_captured:
                update_captured_blocks(conn, session_id, captured)
                current_captured = captured
            saved_blocks += 1
            set_error(conn, session_id, _partial_saved_message(saved_blocks))
        except Exception as e:  # noqa: BLE001 — a lost partial save must not end the stream
            log_event(
                "partial_save_failed",
                route="turn-stream",
                session_id=session_id,
                error=f"{type(e).__name__}: {e}",
            )

    try:
        try:
            # #755 kickoff-replay guard: defense-in-depth idempotency check
            # for the chat page's auto-fire kickoff. The page only auto-fires
            # when history is empty, but a concurrent second-tab fire (or
            # back/forward nav mid-stream) can race past that client-side
            # check. The session row's history is the canonical lock — if
            # it already carries turns, the kickoff has already fired and
            # the second attempt is a replay. Refuse without touching the
            # LLM or persisting anything; the existing greeting is already
            # in history and will re-render on the next page load.
            if message == _KICKOFF_USER_MESSAGE and sess_history:
                saw_terminal = True
                yield _sse_event(
                    "error",
                    {
                        "kind": "kickoff_replay",
                        "user_message": message,
                        "message": "The interview has already begun.",
                    },
                )
                return

            q: queue.Queue[tuple[str, object]] = queue.Queue()

            def _cancelled() -> bool:
                return stop.is_set() or (is_cancelled is not None and is_cancelled())

            def _produce() -> None:
                try:
                    for produced in complete_stream(
                        role="onboarding_interviewer",
                        prompt=message,
                        cache_system=True,
                        pin_provider="anthropic",
                        history=sess_history,
                        api_key=chat_key,
                        is_cancelled=_cancelled,
                    ):
                        q.put(("chunk", produced))
                        if stop.is_set():
                            return
                except BaseException as exc:  # noqa: BLE001 — re-raised on the consumer side
                    q.put(("exc", exc))
                finally:
                    q.put(("done", None))

            threading.Thread(target=_produce, name="onboarding-turn-stream", daemon=True).start()

            # First bytes at once: the response headers go out and the proxy's
            # idle timer starts from a live connection.
            yield _KEEPALIVE_FRAME

            while True:
                try:
                    item_kind, item = q.get(timeout=keepalive_s)
                except queue.Empty:
                    yield _KEEPALIVE_FRAME
                    continue
                if item_kind == "done":
                    break
                if item_kind == "exc":
                    raise cast(BaseException, item)

                chunk = cast(StreamCaptured | StreamFinish | StreamError, item)
                chunk_type = chunk["type"]

                if chunk_type == "captured":
                    captured_chunk = cast(StreamCaptured, chunk)
                    if captured_chunk.get("generation_id"):
                        generation_id = captured_chunk.get("generation_id")
                    partial_text = captured_chunk.get("text")
                    # #1127 write-ahead: save before the yield. A dropped
                    # connection abandons this generator at a yield, so code
                    # after the loop is not guaranteed to run.
                    if partial_text is not None:
                        _save_partial(partial_text)
                    yield _sse_event("captured", {"name": captured_chunk["name"]})

                elif chunk_type == "finish":
                    saw_terminal = True
                    finish_chunk = cast(StreamFinish, chunk)
                    finish_reason = finish_chunk.get("finish_reason")
                    assistant_text = finish_chunk["text"]
                    usage = finish_chunk["usage"]  # StreamUsage TypedDict

                    # finish_reason="length" mirrors run_turn's refusal to save
                    # the truncated text as a turn. #1127: the blocks completed
                    # before the cap stay saved, and the cost upstream reported
                    # is recorded.
                    if finish_reason == "length":
                        _record_turn_cost(
                            conn,
                            session_id=session_id,
                            message=message,
                            assistant_text=assistant_text,
                            usage=usage,
                            generation_id=finish_chunk.get("generation_id"),
                            model=finish_chunk["model"],
                        )
                        err = _translate(OpenRouterError("max_tokens cap hit", kind="length"))
                        user_message = _partial_saved_message(saved_blocks) if saved_blocks else err.user_message
                        set_error(conn, session_id, user_message)
                        conn.commit()
                        yield _sse_event(
                            "error",
                            {
                                **_kickoff_error_kind(was_kickoff, "length"),
                                "user_message": message,
                                "message": user_message,
                            },
                        )
                        return

                    # --- Successful finish: persist turn + costs ---

                    # Clear any prior error_state (#623 parity with /turn).
                    clear_error(conn, session_id)

                    _record_turn_cost(
                        conn,
                        session_id=session_id,
                        message=message,
                        assistant_text=assistant_text,
                        usage=usage,
                        generation_id=finish_chunk.get("generation_id"),
                        model=finish_chunk["model"],
                    )

                    # Replaces the partial pair written at a captured event,
                    # or appends the pair when nothing was saved yet.
                    new_history, turn_pos = upsert_turn_pair(
                        conn,
                        session_id,
                        base_len=turn_pos,
                        user_content=message,
                        assistant_content=assistant_text,
                    )
                    captured = _captured_from_history(new_history)
                    if captured != current_captured:
                        update_captured_blocks(conn, session_id, captured)
                        current_captured = captured
                    conn.commit()

                    # Re-read session to get the updated cumulative cost.
                    refreshed = get_session(conn, session_id)
                    cumulative_cost = refreshed.cumulative_cost_usd if refreshed else 0.0

                    keys_collected, openrouter_last4 = _keys_collected_for()

                    yield _sse_event(
                        "finish",
                        {
                            "user_message": message,
                            "assistant_html": render_chat_assistant_html(assistant_text),
                            "captured_count": sum(1 for name in ALLOWED_FILENAMES if name in captured),
                            "required_count": len(ALLOWED_FILENAMES),
                            "finalize_ready": all(name in captured for name in ALLOWED_FILENAMES),
                            "keys_collected": keys_collected,
                            "openrouter_last4": openrouter_last4,
                            "cumulative_cost_usd": cumulative_cost,
                        },
                    )

                elif chunk_type == "error":
                    saw_terminal = True
                    error_chunk = cast(StreamError, chunk)
                    translated = _translate(OpenRouterError(error_chunk["message"], kind=error_chunk["kind"]))
                    user_message = (
                        f"{translated.user_message} {_partial_saved_message(saved_blocks)}"
                        if saved_blocks
                        else translated.user_message
                    )
                    set_error(conn, session_id, user_message)
                    conn.commit()
                    yield _sse_event(
                        "error",
                        {
                            **_kickoff_error_kind(was_kickoff, translated.kind),
                            "user_message": message,
                            "message": user_message,
                        },
                    )
        except FreeModelsPaused as e:
            # #1355: the free-model limit stopped the turn. Same SSE error shape as
            # the spend-ceiling guard below, with the user's sentence.
            saw_terminal = True
            translated = _translate(e)
            log_event("onboarding_interview_paused", session_id=session_id, route="turn-stream", reason=e.reason)
            yield _sse_event(
                "error",
                {
                    **_kickoff_error_kind(was_kickoff, translated.kind),
                    "user_message": message,
                    "message": translated.user_message,
                },
            )
        except LLMSpendCeilingExceeded as e:
            # Defensive guard: complete_stream's internal _check_call_gate()
            # ran in a TOCTOU window after the route's gate passed. Yield an
            # SSE error event rather than letting the exception propagate
            # naked (which would close the response with no client signal).
            saw_terminal = True
            translated = _translate(e)
            yield _sse_event(
                "error",
                {
                    **_kickoff_error_kind(was_kickoff, translated.kind),
                    "user_message": message,
                    "message": translated.user_message,
                },
            )
    except GeneratorExit:
        # The generator was closed before a terminal chunk (an explicit close,
        # or garbage collection after the response task was cancelled).
        closed_by_consumer = True
        raise
    finally:
        # Tell the producer thread to close the upstream socket at its next chunk.
        stop.set()
        # #743: log stream_cancelled iff the stream ended without a terminal
        # chunk AND the consumer went away (a closed generator, or the
        # disconnect flag). That distinguishes cancellation from an unexpected
        # exception exiting the generator. No database work here: this block
        # can run late and on any thread. The blocks saved before the stop and
        # the error state telling the user how to continue were written by
        # _save_partial (#1127).
        cancelled = closed_by_consumer or (is_cancelled is not None and is_cancelled())
        if not saw_terminal and cancelled:
            try:
                log_event(
                    "stream_cancelled",
                    route="turn-stream",
                    session_id=session_id,
                    reason="client_disconnect",
                    generation_id=generation_id,
                    saved_blocks=saved_blocks,
                )
            except Exception:  # noqa: BLE001 — never mask the close
                pass
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


@router.post("/onboarding/interview/turn-stream", response_model=None)
def post_turn_stream(
    request: Request,
    session_id: str = Form(...),
    message: str = Form(...),
) -> StreamingResponse | JSONResponse:
    """SSE streaming variant of ``POST /onboarding/interview/turn``.

    Returns an ``text/event-stream`` response that drives
    :func:`~findajob.llm.openrouter.complete_stream` and emits:

    - ``event: captured`` — one per file block close marker seen mid-stream.
    - ``event: finish`` — final event on success; carries pre-rendered
      ``assistant_html``, cost, and finalize-readiness fields.
    - ``event: error`` — on LLM error or ``finish_reason="length"``.

    Pre-flight checks (missing session, no key, spend ceiling) return
    non-streaming HTTP errors (404 / 503 / 402) BEFORE the SSE response
    is opened so the client can handle them as normal HTTP failures.
    """
    db_path: Path = request.app.state.db_path
    conn = connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        sess = get_session(conn, session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail="session not found")

        chat_key = _resolved_chat_key()
        if not chat_key:
            raise _unavailable_503()

        # Spend ceiling gate — must run BEFORE opening the SSE response so the
        # client receives a normal 402 JSON response it can handle separately
        # from mid-stream SSE error events.
        try:
            check_call_gate()
        except LLMSpendCeilingExceeded as e:
            translated = _translate(e)
            return JSONResponse(
                status_code=402,
                content={"detail": translated.user_message},
            )

        # Free-mode gate (#1355): a daily-limit pause, or a paid-only role with no
        # credit, refuses the turn before the stream opens. Same status and ``detail``
        # shape as the 402 above, which onboarding-stream.js already shows.
        # The TOAST_DETAIL_HEADER marker tells onboarding-stream.js this ``detail`` is a
        # free-mode sentence, shown without a "something failed" heading.
        refusal = free_mode.launch_refusal("onboarding_interview")
        if refusal is not None:
            return JSONResponse(status_code=402, content={"detail": refusal}, headers={TOAST_DETAIL_HEADER: "1"})

        # Snapshot session state — the generator runs AFTER this function
        # returns (StreamingResponse defers iteration) so we must pass in the
        # values now, not read them lazily from a closed connection.
        sess_history = list(sess.history)
        sess_captured = dict(sess.captured_blocks)
    finally:
        conn.close()

    # #743: callback reads the flag set by DisconnectStateMiddleware. Synchronous
    # read of scope dict — safe to call from the sync generator running inside
    # complete_stream's urllib loop. No threading, no async/sync impedance,
    # no race with Starlette's listen_for_disconnect (the middleware records
    # disconnect BEFORE that listener sees it).
    scope = request.scope

    def _client_disconnected() -> bool:
        return bool(scope.get(_DISCONNECT_SCOPE_KEY, False))

    return StreamingResponse(
        _stream_turn(
            db_path=db_path,
            session_id=session_id,
            chat_key=chat_key,
            message=message,
            sess_history=sess_history,
            sess_captured=sess_captured,
            is_cancelled=_client_disconnected,
        ),
        media_type="text/event-stream",
        headers={
            "X-Accel-Buffering": "no",
            "Cache-Control": "no-cache",
        },
    )


@router.get("/onboarding/interview/{session_id}", response_class=HTMLResponse)
def resume_interview(request: Request, session_id: str) -> HTMLResponse:
    """Render the full chat UI seeded with the persisted history."""
    conn = _conn(request)
    try:
        sess = get_session(conn, session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail="session not found")
        keys_collected, openrouter_last4 = _keys_collected_for()
    finally:
        conn.close()
    return _render_chat(
        request,
        session_id=session_id,
        history=sess.history,
        captured=sess.captured_blocks,
        keys_collected=keys_collected,
        openrouter_last4=openrouter_last4,
        cumulative_cost_usd=sess.cumulative_cost_usd,
        error=sess.error_state,
    )


@router.post("/onboarding/interview/{session_id}/finalize", response_model=None)
def finalize_interview(
    request: Request,
    session_id: str,
) -> HTMLResponse | RedirectResponse:
    """Validate captured blocks, run :func:`inject`, mark session complete.

    Keys come from this instance's ``data/.env`` / environment, saved at
    /onboarding/ Step 1 — the single collection point. The earlier form-input
    fallback existed for the paste-back path; it has been retired in
    favor of mandatory Step 1.
    """
    conn = _conn(request)
    try:
        sess = get_session(conn, session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail="session not found")

        keys_collected, openrouter_last4 = _keys_collected_for()
        cumulative_cost = sess.cumulative_cost_usd

        missing = [name for name in ALLOWED_FILENAMES if name not in sess.captured_blocks]
        if missing:
            return _render_chat(
                request,
                session_id=session_id,
                history=sess.history,
                captured=sess.captured_blocks,
                keys_collected=keys_collected,
                openrouter_last4=openrouter_last4,
                cumulative_cost_usd=cumulative_cost,
                error=(
                    f"Interview not yet complete — still missing {len(missing)} of "
                    f"{len(ALLOWED_FILENAMES)} required blocks: {', '.join(missing)}. "
                    "Continue the conversation until every block has been emitted."
                ),
                status_code=400,
            )

        openrouter_key, rapidapi_key, gemini_key = current_keys()
        if not openrouter_key:
            return _render_chat(
                request,
                session_id=session_id,
                history=sess.history,
                captured=sess.captured_blocks,
                keys_collected=False,
                openrouter_last4="",
                cumulative_cost_usd=cumulative_cost,
                error=(
                    "No OpenRouter key is saved for this findajob. Go back to "
                    "/onboarding/ Step 1, save your keys, then return here and "
                    "click Finalize."
                ),
                status_code=400,
            )

        base_root: Path = request.app.state.base_root
        if not _claim_finalize(session_id):
            log_event("onboarding_finalize_already_running", session_id=session_id)
            return _render_chat(
                request,
                session_id=session_id,
                history=sess.history,
                captured=sess.captured_blocks,
                keys_collected=keys_collected,
                openrouter_last4=openrouter_last4,
                cumulative_cost_usd=cumulative_cost,
                error=FINALIZE_RUNNING_MESSAGE,
                error_is_notice=True,
                status_code=409,
            )
        try:
            # Already saved (#1146): a reload or a second click after a run that
            # finished moves on instead of saving again. Read under the claim, so a
            # run that finished after the read above is seen too.
            fresh = get_session(conn, session_id)
            if fresh is not None and fresh.completed_at is not None:
                log_event("onboarding_finalize_already_complete", session_id=session_id)
                return RedirectResponse(f"/onboarding/feed-check/{session_id}/", status_code=303)
            try:
                inject_result = inject(
                    base_root,
                    sess.captured_blocks,
                    openrouter_api_key=openrouter_key,
                    rapidapi_key=rapidapi_key,
                    gemini_api_key=gemini_key,
                    conn=conn,
                )
            except FreeModelsPaused as e:
                # #1355: voice redaction inside inject() was paused by free mode. inject()
                # rolled back every staged file; the session stays open and nothing is
                # recorded as failed. Same response path as the smoke-check failure below.
                log_event("onboarding_finalize_paused", session_id=session_id, reason=e.reason, role=e.role)
                return _render_chat(
                    request,
                    session_id=session_id,
                    history=sess.history,
                    captured=sess.captured_blocks,
                    keys_collected=keys_collected,
                    openrouter_last4=openrouter_last4,
                    cumulative_cost_usd=cumulative_cost,
                    error=free_mode.message_for(e),
                    error_is_notice=True,
                    status_code=402,
                )
            except RulesUnusable as e:
                # Nothing was written and no key was tested; the session stays open, and the last rules the
                # interview writes count, so asking for them again repairs it (#1420).
                log_event("onboarding_rules_unusable", session_id=session_id)
                return _render_chat(
                    request,
                    session_id=session_id,
                    history=sess.history,
                    captured=sess.captured_blocks,
                    keys_collected=keys_collected,
                    openrouter_last4=openrouter_last4,
                    cumulative_cost_usd=cumulative_cost,
                    error=rule_files.interview_message(e.problem),
                    status_code=400,
                )
            except OnboardingSmokeCheckFailed as e:
                # #631: 402 PaymentRequired gets its own status code + recovery
                # copy. Every other auth/throttle failure keeps the legacy 400 +
                # "change your key" framing.
                if e.status_code == 402:
                    error_msg = (
                        f"{e.user_message} Once credits land, return here and "
                        "click Finalize again — no config files were written, "
                        "so the retry runs from a clean state."
                    )
                else:
                    error_msg = (
                        "OpenRouter rejected the key when we tried to verify it. "
                        f"{e.user_message} Use 'Change keys' on /onboarding/ to "
                        "supply a different key, then return here and click Finalize."
                    )
                return _render_chat(
                    request,
                    session_id=session_id,
                    history=sess.history,
                    captured=sess.captured_blocks,
                    keys_collected=keys_collected,
                    openrouter_last4=openrouter_last4,
                    cumulative_cost_usd=cumulative_cost,
                    error=error_msg,
                    status_code=e.status_code,
                )

            mark_complete(conn, session_id)
        finally:
            _release_finalize(session_id)
    finally:
        conn.close()

    # When the chosen adapter's env var is missing, gate to the feed-config
    # step where the user can enter the key and run a live test. From there
    # the user proceeds to the Gmail-config gate (#407), then to the
    # connections gate (#571), which is the terminal step that writes the
    # sentinel.
    #
    # When the writing samples were not saved during inject() (#634), append
    # ?voice_redact_failed=1 to the immediate redirect target, or =2 when the
    # redaction reply was cut off because the samples were too long (#1146;
    # findajob.web.voice_redact_flag). Every later step, /finish included,
    # passes the value on unchanged, and each page that shows the banner
    # renders the text for that value.
    # Redirect to the feed-check step (#984), which probes the emitted
    # feed_urls.txt ATS slugs for liveness (non-blocking) before the
    # timezone-confirmation step (#989), the spend-ceiling step (#671), and the
    # feed-config vs gmail-config decision. voice_redact_failed is propagated
    # transparently through feed-check and timezone so it reaches the immediate
    # next page after the gate decision.
    if inject_result.voice_samples_too_long:
        redact_param = voice_redact_flag.query(voice_redact_flag.TOO_LONG)
    elif inject_result.voice_samples_redact_failed:
        redact_param = voice_redact_flag.query(voice_redact_flag.FAILED)
    else:
        redact_param = ""
    return RedirectResponse(f"/onboarding/feed-check/{session_id}/{redact_param}", status_code=303)
