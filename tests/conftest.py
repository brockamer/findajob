"""Global test fixtures.

Redirects findajob.config_loader to read from tests/fixtures/config/
instead of the production config directory, and resets its cache before
each test so a test's config edits don't leak into the next test.
"""

from __future__ import annotations

import copy
import os
import shutil
import sqlite3
import time
from pathlib import Path

import fastapi.routing
import pytest
from fastapi.datastructures import DefaultPlaceholder

from findajob import config_loader
from tests.db_template import db_template, migrate

_TZNAME = time.tzname
FIXTURES = Path(__file__).parent / "fixtures" / "config"


def init_test_db(db_path: Path) -> None:
    """Create a fresh ``pipeline.db`` at ``db_path`` with the production
    migration chain applied (mirrors ``scripts/init_db.py`` → ``apply_pending``).

    Test fixtures that need a SQLite pipeline DB call this helper instead
    of hand-rolling schema. Hand-rolled CREATE-TABLE statements were a
    documented anti-pattern (#721): every migration that introduced a new
    table (e.g. 0005's ``view_prefs``) silently broke every fixture that
    hit a route touching the new table, requiring a whack-a-mole
    ``ensure_<table>_table()`` helper. Routing schema setup through the
    real migration runner eliminates that fragility class — fixtures
    inherit every future table automatically.

    The chain runs once in a test process; each later new file is a copy
    of that result (#1207). A path that already holds a database is
    migrated in place, so calling twice is harmless.
    """
    if db_path.exists():
        migrate(db_path)
    else:
        shutil.copyfile(db_template(), db_path)


def _reuse_built_routes() -> None:
    """Build each web route once in a test process instead of once for every test app (#1207).

    ``create_app`` includes the same routers each time, and FastAPI analyses every route's
    parameters again: about 230 routes, the largest cost of the web tests. Here the first app
    builds them as usual. Each later app gets copies whose request handler is made again for
    that app, because the handler is what holds the app's ``dependency_overrides``.
    """
    include = fastapi.routing.APIRouter.include_router
    if include.__module__ != fastapi.routing.__name__:
        return  # some tests import this file as ``tests.conftest`` too, so it runs twice
    changed = (
        "A router changed after the first test app was built, or FastAPI includes routers in a new way: "
        "see _reuse_built_routes in tests/conftest.py"
    )
    built: dict[tuple[int, int], tuple[fastapi.routing.APIRouter, list[fastapi.routing.APIRoute]]] = {}

    def include_router(self, router, **options):
        app = self.dependency_overrides_provider
        set_here = {k: v for k, v in options.items() if v and not isinstance(v, DefaultPlaceholder)}
        plain = set_here in ({}, {"include_in_schema": True}) and options.get("include_in_schema", True)
        if app is None or not plain or self.prefix or self.dependencies or self.tags or self.responses:
            return include(self, router, **options)
        key = (id(router), len(router.routes))  # the router is kept in the value, so its id is not used again
        if key not in built:
            before = len(self.routes)
            include(self, router, **options)
            built[key] = (router, [r for r in self.routes[before:] if isinstance(r, fastapi.routing.APIRoute)])
            return None
        ready = iter(built[key][1])

        def add_api_route(path, endpoint, **now):
            route = copy.copy(next(ready, None))
            same = ("dependencies", "methods", "name", "response_class", "responses", "status_code")
            if (
                route is None
                or (route.path, route.endpoint) != (path, endpoint)
                or any(getattr(route, k) != now[k] for k in same)
            ):
                raise RuntimeError(changed)
            route.dependency_overrides_provider = app
            route.app = fastapi.routing.request_response(route.get_route_handler())
            self.routes.append(route)

        self.add_api_route = add_api_route
        try:
            include(self, router, **options)
        finally:
            del self.add_api_route
        if next(ready, None) is not None:
            raise RuntimeError(changed)

    fastapi.routing.APIRouter.include_router = include_router


_reuse_built_routes()


@pytest.fixture(scope="session")
def _quota_db_template() -> Path:
    return db_template()


@pytest.fixture(autouse=True)
def rapidapi_quota_notices(monkeypatch, tmp_path, _quota_db_template) -> list:
    """Point the quota gate at a per-test copy of a migrated DB (copied on first use) and record notices."""
    from findajob.fetchers import rapidapi_quota

    target = tmp_path / "quota-pipeline.db"

    def _path() -> Path:
        if not target.exists():
            shutil.copyfile(_quota_db_template, target)
        return target

    notices: list = []
    monkeypatch.setattr(rapidapi_quota, "_db_path", _path)
    monkeypatch.setattr(rapidapi_quota, "_send_pause_notice", notices.append)
    rapidapi_quota.reset_run_state()
    yield notices
    rapidapi_quota.reset_run_state()


def seed_stored_keys(
    db_path: Path,
    *,
    openrouter: str | None = None,
    rapidapi: str | None = None,
    gemini: str | None = None,
) -> str:
    """Add an ``onboarding_sessions`` row holding API keys in the legacy key columns.

    findajob no longer writes these columns. Tests use this helper to build the
    state an older version left behind (a live DB before the upgrade, or an old
    backup). ``secure_delete`` is OFF, so a test can tell whether a later clear
    really removed the bytes. Returns the new row's id.
    """
    from findajob.onboarding.session_store import create_session

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA secure_delete = OFF")
        sid = create_session(conn)
        conn.execute(
            """UPDATE onboarding_sessions
               SET user_openrouter_key = ?, user_rapidapi_key = ?, user_gemini_api_key = ?
               WHERE id = ?""",
            (openrouter, rapidapi, gemini, sid),
        )
        conn.commit()
    finally:
        conn.close()
    return sid


@pytest.fixture(autouse=True)
def _learned_worker_idle(monkeypatch, tmp_path):  # params pin teardown order: this runs before both are undone
    """After each test, let the learned-score worker finish so no thread writes into a deleted tmp_path (#1552)."""
    yield
    from findajob import learned_worker

    learned_worker.reset_for_tests()


@pytest.fixture(autouse=True)
def _prep_queue_worker_stopped(monkeypatch, tmp_path):  # params pin teardown order, as above
    """After each test, end the prep queue's thread if the test started one (#1523)."""
    yield
    from findajob import prep_queue_worker

    prep_queue_worker.reset_for_tests()


@pytest.fixture(autouse=True)
def _use_fixture_configs(monkeypatch):
    monkeypatch.setattr(config_loader, "_RULES_PATH", FIXTURES / "prefilter_rules.yaml")
    monkeypatch.setattr(config_loader, "_IN_DOMAIN_PATH", FIXTURES / "in_domain_patterns.yaml")
    monkeypatch.setattr(config_loader, "_TARGET_COMPANIES_PATH", FIXTURES / "target_companies.md")
    monkeypatch.setattr(config_loader, "_EXCLUDED_EMPLOYERS_PATH", FIXTURES / "excluded_employers.yaml")
    monkeypatch.setattr(config_loader, "_SPEND_CEILING_PATH", FIXTURES / "spend_ceiling.txt")
    config_loader._reset_cache()
    yield
    config_loader._reset_cache()


@pytest.fixture(autouse=True)
def _location_gate_off(monkeypatch):
    """Start every test with the #1217 location gate off: no target file, no switch.

    Tests that exercise the gate point ``_TARGET_LOCATIONS_PATH`` at a tmp file.
    Without this, a developer's own ``config/target_locations.txt`` would turn
    the gate on and change prefilter results across the suite.
    """
    from findajob import location_gate

    monkeypatch.setattr(location_gate, "_TARGET_LOCATIONS_PATH", FIXTURES / "target_locations.absent")
    monkeypatch.delenv("FINDAJOB_LOCATION_GATE", raising=False)
    monkeypatch.delenv("FINDAJOB_LEARNED_ADJUSTMENT", raising=False)


@pytest.fixture(autouse=True)
def _classic_pages_switch(request, monkeypatch):
    """Run with the production default (old pages redirect, #1406) unless the test is marked ``classic_pages``.

    A marked test sets ``FINDAJOB_CLASSIC_PAGES=1`` so the old page renders. Every other test starts
    with the variable unset, so neither a developer's shell nor an earlier test can change the answer.
    """
    monkeypatch.delenv("FINDAJOB_CLASSIC_PAGES", raising=False)
    if request.node.get_closest_marker("classic_pages") is not None:
        monkeypatch.setenv("FINDAJOB_CLASSIC_PAGES", "1")


@pytest.fixture(autouse=True)
def _search_settings_absent(monkeypatch):
    """Start every test with no ``config/search_settings.yaml`` (#1168).

    Tests that exercise it point ``_SETTINGS_PATH`` at a tmp file. Without this,
    a developer's own file would change matching keys and adapter parameters
    across the suite.
    """
    from findajob import search_settings

    monkeypatch.setattr(search_settings, "_SETTINGS_PATH", FIXTURES / "search_settings.absent.yaml")
    search_settings._reset_cache()
    yield
    search_settings._reset_cache()


@pytest.fixture(autouse=True)
def _model_overrides_absent(monkeypatch):
    """Start every test with no operator model overrides (#1169).

    The resolver reads ``config/<OVERRIDES_FILENAME>`` on every call. Point the
    file name at one that never exists, so a developer's own
    ``config/model_overrides.yaml`` can never change which model a test calls,
    and clear the resolver's once-per-file event memory. A test that exercises
    overrides asks for ``real_override_file``.
    """
    from findajob.llm import model_resolver

    monkeypatch.setattr(model_resolver, "OVERRIDES_FILENAME", "model_overrides.absent.yaml")
    model_resolver._reset_event_memory()
    yield
    model_resolver._reset_event_memory()


@pytest.fixture(autouse=True)
def _free_mode_absent(monkeypatch, tmp_path):
    """Start every test with free mode off and no free-mode pause (#1355).

    Point the flag file name at one that never exists, so a developer's own
    ``config/free_mode.yaml`` can never switch a test onto free models. Point the
    pause file at ``tmp_path`` too: a call that reads the pause with no explicit
    ``base`` must not see (or leave) a pause under the real ``BASE``. A test that
    sets ``findajob.paths.BASE`` itself keeps its own pause location. A test that
    needs free mode on asks for ``free_mode_on``.
    """
    import findajob.paths
    from findajob.llm import free_mode, model_resolver

    monkeypatch.setattr(model_resolver, "FREE_MODE_FILENAME", "free_mode.absent.yaml")
    real_base = findajob.paths.BASE
    real_pause_path = free_mode._pause_path

    def _pause_path(base):
        if base is None and findajob.paths.BASE == real_base:
            base = tmp_path
        return real_pause_path(base)

    monkeypatch.setattr(free_mode, "_pause_path", _pause_path)


@pytest.fixture(autouse=True)
def _search_pause_isolated(monkeypatch, tmp_path):
    """Keep a developer's own ``config/search_pause.json`` out of every test (#1467).

    A call that reads the pause with no explicit ``base`` while ``paths.BASE`` is
    the real BASE looks under ``tmp_path`` instead. A test that sets
    ``findajob.paths.BASE`` itself, or passes ``base``, keeps its own location.
    """
    import findajob.paths
    from findajob import search_pause

    real_base = findajob.paths.BASE
    real_pause_path = search_pause._pause_path

    def _pause_path(base):
        if base is None and findajob.paths.BASE == real_base:
            base = tmp_path
        return real_pause_path(base)

    monkeypatch.setattr(search_pause, "_pause_path", _pause_path)
    search_pause._reset_unreadable_state()
    yield
    search_pause._reset_unreadable_state()


@pytest.fixture
def free_mode_on(tmp_path, monkeypatch):
    """A tmp ``config/`` dir with free mode on: roles, a free list and the flag file.

    Returns the config dir. Roles ``alpha`` and ``beta`` default to a paid model;
    ``alpha`` has a free id in ``free_models.yaml`` and ``beta`` is ``paid_only``.
    Ids are fake (``vendorx/...``).
    """
    from findajob.llm import model_resolver

    cfg = tmp_path / "free-mode-config"
    roles = cfg / "roles"
    roles.mkdir(parents=True)
    for role in ("alpha", "beta"):
        (roles / f"{role}.md").write_text("---\nmodel: openrouter:vendorx/paid-model\n---\nBODY\n")
    (cfg / model_resolver.FREE_MODELS_FILENAME).write_text(
        "free_models:\n  alpha: vendorx/model-a:free\npaid_only: [beta]\n", encoding="utf-8"
    )
    monkeypatch.setattr(model_resolver, "FREE_MODE_FILENAME", "free_mode.yaml")
    (cfg / "free_mode.yaml").write_text("enabled: true\n", encoding="utf-8")
    return cfg


@pytest.fixture
def real_override_file(monkeypatch):
    """Opt a test back in to the real override file name (see ``_model_overrides_absent``)."""
    from findajob.llm import model_resolver

    monkeypatch.setattr(model_resolver, "OVERRIDES_FILENAME", "model_overrides.yaml")


@pytest.fixture(autouse=True)
def _no_live_update_check():
    """Stop the #1016 update-availability check from firing a live GitHub call
    when tests hit ``/board/dashboard``. That route schedules a ``BackgroundTasks``
    refresh when the update cache is stale, and Starlette's ``TestClient`` runs
    background tasks synchronously — so a cold module cache would make ~every
    dashboard test reach ``api.github.com`` (green only because the check is
    fail-open) and leak a fetched ``latest`` across tests. Fresh-stamp the cache
    (not stale) with no known latest, so no refresh is scheduled and no banner
    shows by default. Tests that exercise the banner set ``update_check._cache``
    explicitly after this fixture runs.
    """
    from findajob.web import update_check

    update_check._cache["checked_at"] = update_check._now()
    update_check._cache["latest"] = None
    yield


@pytest.fixture(autouse=True)
def _no_live_ntfy_post(monkeypatch):
    """Stop any test from posting a notification to a real ntfy server.

    ``send()`` posts only when a topic is configured, and ``BASE`` follows the
    checkout, so a test run from a checkout whose ``data/.env`` holds a topic
    would push to it. ``_post`` is the module's only network call: replace it
    with one that raises ``AssertionError``. ``send()`` catches only
    ``requests`` errors, so a test that reaches the network fails loudly
    instead of recording a quiet failed delivery. Tests that exercise the
    transport set ``ntfy._post`` themselves.
    """
    from findajob.notifications import ntfy

    def _blocked(url, **kw):
        raise AssertionError("a test reached ntfy._post; patch it or leave NTFY_TOPIC unset")

    monkeypatch.setattr(ntfy, "_post", _blocked)


@pytest.fixture(autouse=True)
def _no_live_model_list(monkeypatch):
    """Stop any test from fetching OpenRouter's public model list (#1169).

    Prep Phase A asks for the list when it projects a cost, so every test that
    runs it would otherwise make a live GET. The one live call is
    ``openrouter_models._fetch``: replace it with "the list is unavailable"
    (``None``, the fail-closed answer) and clear the in-process cache around
    each test. A test that needs a list patches ``fetch_models`` where its code
    under test looks it up; ``tests/test_openrouter_models.py`` restores the real
    ``_fetch`` in its own autouse fixture and patches ``urlopen`` instead.
    """
    from findajob import openrouter_models

    openrouter_models.reset_cache_for_tests()
    monkeypatch.setattr(openrouter_models, "_fetch", lambda: None)
    yield
    openrouter_models.reset_cache_for_tests()


_API_KEY_ENV = ("OPENROUTER_API_KEY", "RAPIDAPI_KEY", "GEMINI_API_KEY")


@pytest.fixture(autouse=True)
def _isolate_api_key_env():
    """Start every test with no API keys in ``os.environ``; restore the caller's afterwards.

    Onboarding Step 1 writes the keys into ``os.environ`` and its gate reads them
    there. Without this, a key set by one test, or exported in the developer's
    shell, would change the result of another test.
    """
    saved = {name: os.environ.pop(name, None) for name in _API_KEY_ENV}
    yield
    for name, value in saved.items():
        os.environ.pop(name, None)
        if value is not None:
            os.environ[name] = value


@pytest.fixture(autouse=True)
def _restore_time_zone():
    """Put ``TZ`` and the C library's zone back: saving a time zone changes both for the process (#1134)."""
    saved = os.environ.get("TZ")
    yield
    if os.environ.get("TZ") != saved or time.tzname != _TZNAME:
        if saved is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = saved
        time.tzset()


@pytest.fixture
def title_rule_audit_on():
    """Opt a test in to the real title rule audit step in triage (#1474); see ``_title_rule_audit_off``."""


@pytest.fixture(autouse=True)
def _title_rule_audit_off(request, monkeypatch):
    """Triage tests that never mention the audit must not reach the scorer for it: no-op the step."""
    if "title_rule_audit_on" in request.fixturenames:
        return
    from findajob.triage import orchestrator

    monkeypatch.setattr(orchestrator, "_run_title_rule_audit", lambda conn, candidate_profile, job_ids: None)
