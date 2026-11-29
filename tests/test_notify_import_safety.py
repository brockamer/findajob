"""Characterization test: importing `findajob.notifications.*` is side-effect-free.

Pre-extraction (PR #539-era), `scripts/notify.py` ran `_env = load_env()`
at module import — which silently parsed `data/.env` every time the
notification suite was loaded. Three test files (`test_notify_dejargon`,
`test_notify_persistence`, `test_companies_of_interest_consumers`) had
to rely on that file existing or being a no-op.

After this PR, env loading lives behind a `functools.cache`-d
`_runtime()` accessor in `ntfy.py` — first call into a code path that
needs it triggers the read; importing the modules does not.

This test fails if any module re-introduces module-load env reads or
ntfy POSTs.
"""

from __future__ import annotations

import importlib
import sys

import pytest


def _reimport(monkeypatch, name: str):
    """Force a fresh import so module-level code runs under our spies.

    Both changes go through ``monkeypatch``, so the original module is back in
    ``sys.modules`` and on its parent package after the test. Without that,
    later tests patch the fresh module while code that imported names from
    the original keeps calling it, unpatched (the conftest ntfy guard among
    them).
    """
    parent, _, child = name.rpartition(".")
    if parent and parent in sys.modules and hasattr(sys.modules[parent], child):
        monkeypatch.setattr(sys.modules[parent], child, getattr(sys.modules[parent], child))
    monkeypatch.delitem(sys.modules, name, raising=False)
    return importlib.import_module(name)


def test_reimport_restores_the_original_module():
    """After a test, ``sys.modules`` and the package hold the original ntfy again.

    Modules bound ``send`` from the original at import. If a fresh copy stayed
    in place, the conftest guard would patch the copy and leave their ``send``
    on the real network call.
    """
    import findajob.notifications
    from findajob.notifications import ntfy as original

    with pytest.MonkeyPatch.context() as mp:
        fresh = _reimport(mp, "findajob.notifications.ntfy")
        assert fresh is not original

    assert sys.modules["findajob.notifications.ntfy"] is original
    assert findajob.notifications.ntfy is original


def test_ntfy_module_loads_without_env_read(monkeypatch):
    """Importing `findajob.notifications.ntfy` must NOT call `load_env()`.

    The original notify.py ran `_env = load_env()` at module load to seed
    `NTFY_TOPIC` and `WEB_BASE_URL`. After extraction those values come
    from a lazy `_runtime()` accessor, so import is silent.
    """
    calls: list[object] = []

    import findajob.paths

    monkeypatch.setattr(findajob.paths, "load_env", lambda *a, **kw: calls.append(("load_env", a, kw)) or {})

    _reimport(monkeypatch, "findajob.notifications.ntfy")

    assert calls == [], (
        f"Importing findajob.notifications.ntfy called load_env() {len(calls)} time(s); "
        "expected 0. Env-derived globals must come from `_runtime()` (lazy)."
    )


def test_runtime_accessor_caches(monkeypatch):
    """`_runtime()` is `functools.cache`-d — load_env runs at most once per process."""
    from findajob.notifications import ntfy

    # Clear the cache so the first call below is a real fetch
    ntfy._runtime.cache_clear()

    counter = {"n": 0}
    real_load_env = ntfy.load_env

    def _spy(*a, **kw):
        counter["n"] += 1
        return real_load_env(*a, **kw)

    monkeypatch.setattr(ntfy, "load_env", _spy)

    a = ntfy._runtime()
    b = ntfy._runtime()
    c = ntfy._runtime()

    assert a is b is c, "_runtime() should return the same dict instance on every call"
    assert counter["n"] == 1, f"load_env called {counter['n']} times; expected 1 (cached)"


def test_each_command_module_loads_without_db_or_ntfy(monkeypatch):
    """Per-command modules must import cleanly without DB or ntfy reachable."""
    for module_name in (
        "findajob.notifications.daily_stats",
        "findajob.notifications.apply_reminder",
        "findajob.notifications.feedback_review",
        "findajob.notifications.health_check",
        "findajob.notifications.send_raw",
    ):
        _reimport(monkeypatch, module_name)


def test_cli_dispatch_table_is_complete():
    """COMMANDS dict must list every public subcommand the cronfile uses.

    Mirrors `tests/test_crontab_notify_alignment.py` from a different
    angle — that test asserts crontab subcommands all exist in COMMANDS;
    this one asserts the dispatch entry points stay typed and importable.
    """
    from findajob.notifications.cli import COMMANDS

    expected = {
        "daily-stats",
        "health-check",
        "apply-reminder",
        "feedback-review",
        "send-raw",
    }
    assert set(COMMANDS.keys()) == expected, f"COMMANDS keys drifted: {set(COMMANDS.keys()) ^ expected}"
    for key, fn in COMMANDS.items():
        assert callable(fn), f"COMMANDS[{key!r}] is not callable"


def test_notification_kinds_taxonomy_intact():
    """Closed-set kind taxonomy must include every kind referenced in production.

    Mirrors the assertion in `tests/test_notify_persistence.py` so the
    contract survives even if that test gets refactored later.
    """
    from findajob.notifications.ntfy import NOTIFICATION_KINDS

    expected = {
        "daily_stats",
        "apply_reminder",
        "feedback_review",
        "health_check",
        "send_raw",
        "discovery_run",
        "gmail_auth_failure",
        "rejection_detected",
        "waitlist_resurface",
        "prep_briefing_ready",
        "prep_drafts_ready",
        "prep_failure",
        "interview_prep_ready",
        "interview_prep_failed",
        "study_guide_failed",
        "flashcard_failed",
        "podcast_ready",
        "podcast_failed",
        "spend_ceiling_warning",
        "spend_ceiling_reached",
    }
    assert set(NOTIFICATION_KINDS) == expected
