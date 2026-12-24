"""#1207: the shortcuts in ``conftest.py`` give each test what the real setup gives it."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import fastapi
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from findajob.db.migrate import apply_pending
from tests.conftest import init_test_db
from tests.job_page_seed import client_for, make_base, seed_job


def _app(folder: Path, name: str, monkeypatch: pytest.MonkeyPatch) -> fastapi.FastAPI:
    folder = folder / name
    folder.mkdir()
    base = make_base(folder, monkeypatch)
    seed_job(base, fingerprint=name, title=f"Job of {name}")
    app = client_for(base).app
    assert isinstance(app, fastapi.FastAPI)
    return app


def _described(route: APIRoute) -> tuple:
    names = [d.call for d in route._flat_dependant.dependencies]
    fields = [f.name for f in (*route.dependant.query_params, *route.dependant.path_params)]
    body = route.body_field.name if route.body_field else None
    return (route.path, route.methods, route.endpoint, route.name, route.status_code, names, fields, body)


def test_a_reused_route_is_the_route_fastapi_builds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from findajob.web.routes import onboarding_interview, router

    _app(tmp_path, "first", monkeypatch)
    reused = _app(tmp_path, "second", monkeypatch)
    # A tag makes conftest step aside, so these are built by FastAPI itself.
    built = fastapi.FastAPI()
    for each in (router, onboarding_interview.router):
        built.include_router(each, tags=["built"])

    ours = [_described(r) for r in reused.routes if isinstance(r, APIRoute)]
    assert len(ours) > 200
    # A few pages are registered on the app itself, outside the two routers.
    theirs = [_described(r) for r in built.routes if isinstance(r, APIRoute)]
    assert [r for r in ours if r in theirs] == theirs


def test_each_app_has_its_own_routes_and_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = _app(tmp_path, "first", monkeypatch), _app(tmp_path, "second", monkeypatch)
    for app in (first, second):
        assert all(r.dependency_overrides_provider is app for r in app.routes if isinstance(r, APIRoute))

    pages = [TestClient(app).get("/jobs/").text for app in (first, second)]

    assert "Job of first" in pages[0] and "Job of second" not in pages[0]
    assert "Job of second" in pages[1] and "Job of first" not in pages[1]


def test_the_second_app_reuses_what_the_first_one_built(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without this, a FastAPI update could switch the reuse off and only make the suite slow."""
    apps = [_app(tmp_path, name, monkeypatch) for name in ("first", "second")]
    first, second = ([r for r in app.routes if isinstance(r, APIRoute)] for app in apps)

    shared = [a for a, b in zip(first, second, strict=True) if a.dependant is b.dependant]

    assert len(shared) > 200
    assert not any(a is b or a.app is b.app for a, b in zip(first, second, strict=True))


def test_a_router_changed_after_the_first_app_is_an_error() -> None:
    router = fastapi.APIRouter()
    router.add_api_route("/x", lambda: None, dependencies=[fastapi.Depends(lambda: None)])
    fastapi.FastAPI().include_router(router)
    route = router.routes[0]
    assert isinstance(route, APIRoute)
    route.dependencies = []

    with pytest.raises(RuntimeError, match="A router changed"):
        fastapi.FastAPI().include_router(router)


def test_a_copied_database_is_the_migrated_one(tmp_path: Path) -> None:
    init_test_db(tmp_path / "copied.db")
    copied, migrated = sqlite3.connect(tmp_path / "copied.db"), sqlite3.connect(tmp_path / "migrated.db")
    apply_pending(migrated)
    schema = "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
    assert copied.execute(schema).fetchall() == migrated.execute(schema).fetchall()
    assert apply_pending(copied) == []
    copied.close()
    migrated.close()


def test_init_test_db_migrates_a_database_that_is_already_there(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE mine (a)")
    conn.commit()
    conn.close()

    init_test_db(path)

    conn = sqlite3.connect(path)
    assert {"mine", "jobs"} <= {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
