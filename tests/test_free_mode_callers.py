"""Guard: every code path that can reach a free-mode model is listed and tested (#1355).

Free mode (#1355) lets a model call end in :class:`~findajob.llm.openrouter.FreeModelsPaused`
(daily cap, unavailable model, busy, no credit). That is a pause, never a failure: no
failed task row, no failure notice, nothing marked bad. Each caller of an LLM entry point
has to let the pause through to a place that records it as paused. This file lists every
such caller, names the test that proves it pauses, and fails when a new caller shows up
without one. A second check keeps a broad ``except Exception`` from swallowing the pause
in a ``try`` that wraps one of these calls.

Callers are found by AST, so a rename or a new call site cannot slip past.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# Entry points that reach a model. ``run`` is the company discoverer's ``run`` and is only
# recognised when imported from ``findajob.discoverer`` (the bare name is too common).
LISTED_CALLS = frozenset(
    {
        "complete",
        "complete_stream",
        "run_role",
        "research_company",
        "score_job",
        "score_job_llm",
        "redact_voice_samples",
        "process_voice_samples",
        "run_research",
        "run_turn",
    }
)
DISCOVERER_MODULE = "findajob.discoverer"

# The transport defines complete()/complete_stream(); its own internals are not callers.
EXCLUDED_FILES = frozenset({"src/findajob/llm/openrouter.py"})

# "path::enclosing function" -> the test that proves this caller pauses rather than fails.
FREE_MODE_CALLERS: dict[str, str] = {
    # LLM transport wrappers
    "src/findajob/llm/role_runner.py::_call_once": (
        "tests/test_role_runner_free_mode.py::test_run_role_reraises_free_models_paused"
    ),
    "src/findajob/scoring.py::_score_with_llm": (
        "tests/test_role_runner_free_mode.py::test_score_job_raises_free_models_paused_not_a_manual_review_dict"
    ),
    # Triage and rescoring
    "src/findajob/title_rule_audit.py::run_audit": (
        "tests/test_title_rule_audit_run.py::test_any_pause_stops_the_audit"
    ),
    "src/findajob/triage/orchestrator.py::_score_worker": (
        "tests/test_triage_free_mode.py::test_stopping_pause_cancels_pending_and_leaves_rest_enriched"
    ),
    "src/findajob/triage/null_score_retry.py::score_null_manual_review_rows": (
        "tests/test_triage_null_retry.py::test_null_retry_stops_on_first_pause_and_leaves_the_rest"
    ),
    "scripts/rescore_all.py::main": (
        "tests/test_triage_free_mode.py::test_rescore_all_stops_on_a_pause_and_prints_the_sentence"
    ),
    # Prep
    "src/findajob/prep/orchestrator.py::_run_prep_phase_a": (
        "tests/test_prep_phase_split.py::test_phase_a_free_pause_resets_to_scored_without_failing"
    ),
    "src/findajob/prep/orchestrator.py::research_company": (
        "tests/test_research_company.py::test_a_stop_before_there_is_a_briefing_passes_through"
    ),
    "src/findajob/prep/orchestrator.py::_run_prep_phase_b": (
        "tests/test_prep_phase_split.py::test_phase_b_free_pause_resets_to_briefing_ready_without_failing"
    ),
    "src/findajob/find_contacts.py::generate_outreach": (
        "tests/test_find_contacts.py::test_generate_outreach_lets_a_free_pause_propagate"
    ),
    # Posting tidier (#1512)
    "src/findajob/posting_tidy.py::tidy_posting": (
        "tests/test_posting_tidy.py::test_a_free_mode_pause_keeps_the_plain_layout_and_frees_the_claim"
    ),
    # Interview prep and study material (each step is a parametrized case of one test)
    "src/findajob/interview/orchestrator.py::_get_research": (
        "tests/test_interview_research_run.py::test_a_pause_in_each_half"
    ),
    "src/findajob/interview/orchestrator.py::_write_notes": (
        "tests/test_interview_prep_free_mode.py::test_a_pause_at_any_step_records_paused_and_sends_only_the_paused_notice"
    ),
    "src/findajob/interview/orchestrator.py::generate_study_guide_for_job": (
        "tests/test_interview_prep_free_mode.py::test_a_pause_at_any_step_records_paused_and_sends_only_the_paused_notice"
    ),
    "src/findajob/interview/orchestrator.py::generate_flashcards_for_job": (
        "tests/test_interview_prep_free_mode.py::test_a_pause_at_any_step_records_paused_and_sends_only_the_paused_notice"
    ),
    "src/findajob/interview/orchestrator.py::generate_podcast_for_job": (
        "tests/test_interview_prep_free_mode.py::test_generate_podcast_for_job_lets_a_pause_in_the_script_step_through"
    ),
    # Speculative research
    "src/findajob/speculative/runner.py::_invoke_role": (
        "tests/test_speculative_runner.py::test_a_pause_marks_the_request_paused_not_failed_and_reraises"
    ),
    "scripts/run_speculative_research.py::main": (
        "tests/test_speculative_script_free_mode.py::"
        "test_a_pause_leaves_the_request_and_the_task_paused_and_exits_with_the_paused_code"
    ),
    # Company discoverer
    "src/findajob/discoverer/runner.py::run": (
        "tests/discoverer/test_runner.py::test_a_pause_returns_a_paused_result_with_no_failure_ntfy_or_event"
    ),
    "scripts/discover_companies.py::main": (
        "tests/test_discover_companies_script_free_mode.py::test_a_pause_exits_zero_and_does_not_say_failed"
    ),
    # Onboarding
    "src/findajob/onboarding/interview_runner.py::run_turn": (
        "tests/test_interview_runner_free_mode.py::test_run_turn_translates_a_pause_to_the_sentence"
    ),
    "src/findajob/onboarding/voice_processor.py::redact_voice_samples": (
        "tests/test_onboarding_voice_processor.py::test_a_free_mode_pause_propagates_instead_of_dropping_the_samples"
    ),
    "src/findajob/onboarding/voice_processor.py::process_voice_samples": (
        "tests/test_onboarding_voice_processor.py::test_a_free_mode_pause_propagates_instead_of_dropping_the_samples"
    ),
    # inject() calls process_voice_samples and the discoverer; finalize shows the pause sentence.
    "src/findajob/onboarding/injector.py::inject": (
        "tests/test_onboarding_finalize_402.py::test_finalize_shows_the_pause_sentence_when_voice_redaction_is_paused"
    ),
    "src/findajob/web/routes/onboarding_interview.py::post_turn": (
        "tests/test_web_onboarding_interview_routes.py::test_turn_shows_the_pause_sentence_and_logs_no_error_event"
    ),
    "src/findajob/web/routes/onboarding_interview.py::_produce": (
        "tests/test_onboarding_interview_stream_route.py::test_a_pause_mid_stream_yields_an_sse_error_with_the_sentence"
    ),
}

# Broad handlers that wrap a model call but cannot swallow a pause. Each exemption names the
# function, the one listed callee its try wraps, and why. The AST cannot see the reason, so it
# is written down; a handler around any other listed call in the same function is still flagged,
# and an entry that no longer matches exactly one handler fails.
BROAD_EXCEPT_ALLOWED: dict[str, tuple[str, str]] = {
    "src/findajob/onboarding/injector.py::inject": (
        "run",
        "the try wraps only the discoverer's run(), which turns a pause into a paused RunResult and "
        "never raises it (see the discoverer entry in FREE_MODE_CALLERS)",
    ),
    "src/findajob/web/routes/onboarding_interview.py::_produce": (
        "complete_stream",
        "the handler queues the exception, pause included, and the consumer re-raises it into the "
        "`except FreeModelsPaused` in the turn-stream generator (onboarding_interview.py, ~line 751); "
        "removing that handler breaks this exemption (see the _produce entry in FREE_MODE_CALLERS)",
    ),
}

CLASSIFY_MESSAGE = (
    "classify this caller: make it pause on FreeModelsPaused and name its test in FREE_MODE_CALLERS "
    "(tests/test_free_mode_callers.py)"
)

_FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)


def _source_files() -> list[Path]:
    files = list((REPO / "src" / "findajob").rglob("*.py")) + list((REPO / "scripts").glob("*.py"))
    kept = []
    for path in files:
        rel = path.relative_to(REPO).as_posix()
        if rel in EXCLUDED_FILES or rel.startswith("scripts/diag/"):
            continue
        kept.append(path)
    return sorted(kept)


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    return {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}


def _import_aliases(tree: ast.AST) -> dict[str, str]:
    """Local name -> listed name, for ``from x import complete as c`` and the discoverer ``run``."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        for item in node.names:
            if item.name in LISTED_CALLS:
                aliases[item.asname or item.name] = item.name
            elif item.name == "run" and (node.module or "").startswith(DISCOVERER_MODULE):
                aliases[item.asname or item.name] = "run"
    return aliases


def _called_name(call: ast.Call, aliases: dict[str, str]) -> str | None:
    func = call.func
    if isinstance(func, ast.Name):
        if func.id in aliases:
            return aliases[func.id]
        return func.id if func.id in LISTED_CALLS else None
    if isinstance(func, ast.Attribute):
        if func.attr in LISTED_CALLS:
            return func.attr
        # ``discoverer.run(...)`` through the package
        if func.attr == "run" and isinstance(func.value, ast.Name) and func.value.id == "discoverer":
            return "run"
    return None


def _enclosing_function(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    while node in parents:
        node = parents[node]
        if isinstance(node, _FUNCTION_NODES):
            return node.name
    return "<module>"


def find_callers(source: str, rel_path: str) -> set[str]:
    """Return ``{"path::function"}`` for every call to a listed entry point in ``source``."""
    tree = ast.parse(source)
    aliases = _import_aliases(tree)
    parents = _parents(tree)
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _called_name(node, aliases):
            found.add(f"{rel_path}::{_enclosing_function(node, parents)}")
    return found


def scan_callers() -> set[str]:
    found: set[str] = set()
    for path in _source_files():
        found |= find_callers(path.read_text(), path.relative_to(REPO).as_posix())
    return found


# ── second check: a broad except must not swallow the pause ──────────────────


def _handler_names(handler: ast.ExceptHandler) -> set[str]:
    """Exception names a handler catches. A bare ``except:`` counts as BaseException."""
    if handler.type is None:
        return {"BaseException"}
    nodes = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    names = set()
    for node in nodes:
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
    return names


def _reraises(handler: ast.ExceptHandler) -> bool:
    """True for a bare ``raise`` or ``raise <the handler's bound name>`` only.

    ``raise Other(...) from exc`` wraps the pause in a different exception, which is a failure.
    """
    for stmt in handler.body:
        for node in ast.walk(stmt):
            if not isinstance(node, ast.Raise):
                continue
            if node.exc is None or (isinstance(node.exc, ast.Name) and node.exc.id == handler.name):
                return True
    return False


def _walk_without_nested_functions(nodes: list[ast.stmt]):
    stack = list(nodes)
    while stack:
        node = stack.pop()
        yield node
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, _FUNCTION_NODES):
                stack.append(child)


def broad_excepts_that_could_swallow_a_pause(source: str, rel_path: str) -> list[tuple[str, int, frozenset[str]]]:
    """``("path::function", line, listed callees the try wraps)`` for each broad handler on a
    ``try`` whose body calls a listed entry point and that neither follows a ``FreeModelsPaused``
    handler nor re-raises."""
    tree = ast.parse(source)
    aliases = _import_aliases(tree)
    parents = _parents(tree)
    offenders: list[tuple[str, int, frozenset[str]]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        callees = frozenset(
            name
            for inner in _walk_without_nested_functions(node.body)
            if isinstance(inner, ast.Call) and (name := _called_name(inner, aliases))
        )
        if not callees:
            continue
        pause_handled = False
        for handler in node.handlers:
            names = _handler_names(handler)
            if "FreeModelsPaused" in names:
                pause_handled = True
            elif names & {"Exception", "BaseException"} and not pause_handled and not _reraises(handler):
                offenders.append((f"{rel_path}::{_enclosing_function(node, parents)}", handler.lineno, callees))
    return offenders


def _is_exempt(where: str, callees: frozenset[str]) -> bool:
    allowed = BROAD_EXCEPT_ALLOWED.get(where)
    return allowed is not None and callees == {allowed[0]}


# ── node-id check (AST, no pytest subprocess) ────────────────────────────────


def node_id_exists(node_id: str) -> bool:
    """``path::func`` or ``path::Class::func`` names a test defined in that file."""
    path_part, *names = node_id.split("::")
    path = REPO / path_part
    if not path.is_file() or not 1 <= len(names) <= 2:
        return False
    scope: list[ast.stmt] = ast.parse(path.read_text()).body
    for index, name in enumerate(names):
        last = index == len(names) - 1
        wanted = _FUNCTION_NODES if last else (ast.ClassDef,)
        match = next((n for n in scope if isinstance(n, wanted) and n.name == name), None)
        if match is None:
            return False
        scope = match.body
    return True


# ── tests ────────────────────────────────────────────────────────────────────


def test_every_free_mode_caller_is_classified() -> None:
    found = scan_callers()
    unclassified = sorted(found - FREE_MODE_CALLERS.keys())
    assert not unclassified, f"{CLASSIFY_MESSAGE}: {unclassified}"


def test_every_listed_caller_still_exists() -> None:
    gone = sorted(FREE_MODE_CALLERS.keys() - scan_callers())
    assert not gone, f"listed caller no longer calls a model entry point; remove it from FREE_MODE_CALLERS: {gone}"


def test_every_named_test_exists() -> None:
    missing = sorted(
        f"{caller} -> {node_id}" for caller, node_id in FREE_MODE_CALLERS.items() if not node_id_exists(node_id)
    )
    assert not missing, f"named pause test does not exist: {missing}"


def _broad_except_offenders() -> list[tuple[str, int, frozenset[str]]]:
    modules = sorted({caller.split("::")[0] for caller in FREE_MODE_CALLERS})
    offenders: list[tuple[str, int, frozenset[str]]] = []
    for rel in modules:
        offenders += broad_excepts_that_could_swallow_a_pause((REPO / rel).read_text(), rel)
    return offenders


def test_no_broad_except_swallows_a_pause_in_a_listed_module() -> None:
    offenders = [
        f"{where}:{line} (wraps {sorted(callees)})"
        for where, line, callees in _broad_except_offenders()
        if not _is_exempt(where, callees)
    ]
    assert not offenders, (
        "a broad except wraps a model call without an `except FreeModelsPaused` handler before it "
        f"(or a bare re-raise), so a free-mode pause would be treated as a failure: {offenders}"
    )


def test_every_broad_except_exemption_matches_exactly_one_handler() -> None:
    offenders = _broad_except_offenders()
    wrong = {
        where: sum(1 for w, _line, callees in offenders if w == where and _is_exempt(w, callees))
        for where in BROAD_EXCEPT_ALLOWED
    }
    wrong = {where: n for where, n in wrong.items() if n != 1}
    assert not wrong, f"each BROAD_EXCEPT_ALLOWED entry must match exactly one handler (found: {wrong})"


# ── the scanner and checks, on a known case (they must not be vacuous) ───────

_SAMPLE = """
from findajob.llm.openrouter import complete as c, FreeModelsPaused
from findajob.discoverer import run as run_discovery


def one():
    return c(role="x", prompt="y")


def two(openrouter):
    return openrouter.complete_stream()


class K:
    def three(self):
        run_discovery(1)


def safe():
    try:
        c()
    except FreeModelsPaused:
        raise
    except Exception:
        pass


def unsafe():
    try:
        c()
    except Exception:
        pass


def rethrows():
    try:
        c()
    except Exception:
        raise


def unrelated():
    try:
        print("no model here")
    except Exception:
        pass


def wraps_the_pause():
    try:
        c()
    except FreeModelsPaused:
        raise
    except Exception as exc:
        raise exc


def converts_the_pause():
    try:
        c()
    except Exception as exc:
        raise RuntimeError("failed") from exc


def two_handlers():
    try:
        run_discovery(1)
    except Exception:
        pass
    try:
        c()
    except Exception:
        pass
"""


def test_scanner_finds_aliased_attribute_method_and_discoverer_calls() -> None:
    assert find_callers(_SAMPLE, "m.py") >= {
        "m.py::one",
        "m.py::two",
        "m.py::three",
        "m.py::safe",
        "m.py::unsafe",
        "m.py::rethrows",
    }
    assert "m.py::unrelated" not in find_callers(_SAMPLE, "m.py")


def test_broad_except_check_flags_only_the_unsafe_try() -> None:
    offenders = broad_excepts_that_could_swallow_a_pause(_SAMPLE, "m.py")
    flagged = {where for where, _line, _callees in offenders}
    assert "m.py::unsafe" in flagged
    assert not flagged & {"m.py::safe", "m.py::rethrows", "m.py::unrelated", "m.py::wraps_the_pause"}
    line = next(line for where, line, _ in offenders if where == "m.py::unsafe")
    assert _SAMPLE.splitlines()[line - 1].strip() == "except Exception:"


def test_a_wrapping_raise_is_not_a_re_raise() -> None:
    """``raise Other(...) from exc`` turns the pause into a failure; ``raise`` / ``raise exc`` do not."""
    flagged = {where for where, _l, _c in broad_excepts_that_could_swallow_a_pause(_SAMPLE, "m.py")}
    assert "m.py::converts_the_pause" in flagged
    assert "m.py::rethrows" not in flagged
    assert "m.py::wraps_the_pause" not in flagged


def test_a_second_broad_handler_in_an_exempted_function_is_flagged(monkeypatch) -> None:
    """An exemption covers the one wrapped callee, not the whole function."""
    monkeypatch.setitem(BROAD_EXCEPT_ALLOWED, "m.py::two_handlers", ("run", "sample"))
    offenders = [o for o in broad_excepts_that_could_swallow_a_pause(_SAMPLE, "m.py") if o[0] == "m.py::two_handlers"]
    assert len(offenders) == 2
    unexempted = [o for o in offenders if not _is_exempt(o[0], o[2])]
    assert [sorted(o[2]) for o in unexempted] == [["complete"]]
    assert sum(1 for o in offenders if _is_exempt(o[0], o[2])) == 1


def test_node_id_check_rejects_a_missing_test_and_accepts_a_class_method() -> None:
    assert node_id_exists("tests/test_free_mode_callers.py::test_every_named_test_exists")
    assert not node_id_exists("tests/test_free_mode_callers.py::test_no_such_test")
    assert not node_id_exists("tests/no_such_file.py::test_x")
    assert node_id_exists(
        "tests/test_onboarding_voice_processor.py::TestProcessVoiceSamples::test_redact_disabled_skips_llm_call"
    )
