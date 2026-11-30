"""One model per role, end to end: called = reported = priced = logged (#1169).

Every piece is the real one: the Models page POST writes the override file, and
the resolver, the transport (``complete()``), ``run_role``, ``role_model``,
``compute_projection``, the page GET and ``log_call`` all read it back. Only
``urllib.request.urlopen`` is faked, once, and it answers both the chat
completion and OpenRouter's model list (the recorded 2026-11-29 fixture).
"""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from findajob import openrouter_models
from findajob.cost_tracking import role_model
from findajob.db.migrate import apply_pending
from findajob.llm import openrouter
from findajob.llm.role_runner import run_role
from findajob.onboarding import mark_complete
from findajob.openrouter_models import fetch_models
from findajob.prep.cost_projection import compute_projection
from findajob.web.app import create_app
from findajob.web.routes.settings_models import format_cost
from tests.test_llm_openrouter import _success_body

REPO = Path(__file__).resolve().parent.parent
FIXTURE = REPO / "tests" / "fixtures" / "llm" / "openrouter_models_list.json"
_REAL_FETCH = openrouter_models._fetch  # captured at import, before conftest's autouse fixture replaces it

OPUS = "anthropic/claude-opus-5.5"  # the shipped default of resume_tailor and briefing_writer
DEEPSEEK = "deepseek/deepseek-v3.2"
SONNET = "anthropic/claude-sonnet-5.5"
HAIKU = "anthropic/claude-haiku-5.5"
FREE = "liquid/lfm-3-1.7b:free"

DENY = {"data_collection": "deny"}
CALL_COST = 0.001234  # what the fake chat response reports as usage.cost


class _Resp:
    def __init__(self, body: bytes) -> None:
        self._buf = io.BytesIO(body)

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self, n: int | None = None) -> bytes:
        return self._buf.read() if n is None else self._buf.read(n)


class Rig:
    """A tmp base wired to the real app, with one fake ``urlopen`` for chat and the model list."""

    def __init__(self, base: Path, client: TestClient) -> None:
        self.base = base
        self.config = base / "config"
        self.db_path = base / "pipeline.db"
        self.client = client
        self.chat_bodies: list[dict[str, Any]] = []  # every chat payload sent, parsed
        self.models_fetches = 0
        self.during_chat: Callable[[], None] | None = None
        self.events: list[tuple[str, dict[str, Any]]] = []

    def urlopen(self, req: Any, timeout: float | None = None) -> _Resp:
        url = req.full_url
        if url == openrouter.OPENROUTER_API_URL:
            self.chat_bodies.append(json.loads(req.data.decode("utf-8")))
            if self.during_chat is not None:
                hook, self.during_chat = self.during_chat, None
                hook()
            return _Resp(json.dumps(_success_body(cost=CALL_COST)).encode("utf-8"))
        if url == openrouter_models._MODELS_URL:
            self.models_fetches += 1
            return _Resp(FIXTURE.read_bytes())
        if url.endswith("/auth/key"):  # the nav's credit chip: unreachable, which the app tolerates
            raise urllib.error.URLError("no network in tests")
        raise AssertionError(f"a test reached an unexpected URL: {url}")

    def save(self, role: str, model: str) -> None:
        r = self.client.post("/settings/models/", data={"action": "save", "role": role, "model": model})
        assert r.status_code == 200, r.text
        assert "Couldn't save" not in r.text and 'role="alert"' not in r.text, r.text

    def role_page_row(self, role: str) -> str:
        page = self.client.get("/settings/models/").text
        start = page.index(f'<li id="row-{role}"')
        return page[start : page.index("</li>", start)]

    def panel(self, role: str) -> str:
        return str(self.client.get(f"/settings/models/{role}/panel").text)

    def conn(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self.db_path))

    def seed_default_model_call(self, role: str) -> None:
        """One past call on the shipped default, so a model nobody ran yet can be priced from its rates."""
        conn = self.conn()
        try:
            conn.execute(
                """INSERT INTO cost_log
                   (job_id, operation, model, input_tokens, output_tokens, cost_usd, success, logged_at)
                   VALUES (NULL, ?, ?, 100000, 50000, 1.4, 1, datetime('now', '-1 days'))""",
                (role, f"openrouter:{OPUS}"),
            )
            conn.commit()
        finally:
            conn.close()

    def cost_rows(self, role: str) -> list[tuple[str, float]]:
        conn = self.conn()
        try:
            return conn.execute(
                "SELECT model, cost_usd FROM cost_log WHERE operation=? AND cost_usd=? ORDER BY id",
                (role, CALL_COST),
            ).fetchall()
        finally:
            conn.close()


@pytest.fixture()
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_override_file: None) -> Rig:
    conn = sqlite3.connect(str(tmp_path / "pipeline.db"))
    try:
        apply_pending(conn)
    finally:
        conn.close()
    (tmp_path / "companies").mkdir()
    mark_complete(tmp_path)
    roles = tmp_path / "config" / "roles"
    roles.mkdir(parents=True)
    for name in ("resume_tailor", "briefing_writer"):
        shutil.copy(REPO / "config" / "roles" / f"{name}.md", roles / f"{name}.md")

    monkeypatch.setattr("findajob.paths.BASE", str(tmp_path))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-test")
    monkeypatch.setattr(openrouter.time, "sleep", lambda _: None)
    monkeypatch.setattr(openrouter_models, "_fetch", _REAL_FETCH)  # conftest stubs it; the fake urlopen serves it
    openrouter_models.reset_cache_for_tests()

    client = TestClient(
        create_app(companies_root=tmp_path / "companies", db_path=tmp_path / "pipeline.db", base_root=tmp_path),
        headers={"HX-Request": "true"},
    )
    r = Rig(tmp_path, client)
    monkeypatch.setattr(urllib.request, "urlopen", r.urlopen)
    monkeypatch.setattr(openrouter, "log_event", lambda name, **kw: r.events.append((name, kw)))
    return r


def _models() -> openrouter_models.ModelList:
    models = fetch_models()
    assert models is not None
    return models


def test_called_reported_priced_logged_agree_on_the_override(rig: Rig) -> None:
    models = _models()
    rig.seed_default_model_call("resume_tailor")
    rig.save("resume_tailor", DEEPSEEK)
    want = f"openrouter:{DEEPSEEK}"

    # Called: the wire carries the override. Unpinned, so the only provider setting is the b34 deny.
    conn = rig.conn()
    try:
        run_role("resume_tailor", "Tailor this.", conn=conn)
    finally:
        conn.close()
    assert len(rig.chat_bodies) == 1
    sent = rig.chat_bodies[0]
    assert sent["model"] == DEEPSEEK
    assert sent["provider"] == DENY  # b34: every overridden call carries the data-collection deny

    # Reported.
    assert role_model("resume_tailor") == want

    # Priced: the projection and the page both follow the override. The call just logged one row on
    # it, so both now read that history (the rates path is the next test).
    conn = rig.conn()
    try:
        projection = compute_projection(conn, models=models)
    finally:
        conn.close()
    tailor = next(p for p in projection.per_role if p.role == "resume_tailor")
    assert tailor.model == want
    assert tailor.median_usd == pytest.approx(CALL_COST)
    row = rig.role_page_row("resume_tailor")
    assert "DeepSeek V3.2" in row and "Your choice" in row
    assert f"about {format_cost(CALL_COST)}" in row
    details = rig.panel("resume_tailor")
    assert DEEPSEEK in details
    assert "$0.26 in / $0.38 out per million tokens" in details
    assert "$4 in / $20 out" not in details

    # Logged: one row, on the model that was sent.
    assert rig.cost_rows("resume_tailor") == [(want, CALL_COST)]


def test_the_price_before_the_first_call_is_the_overrides_rate(rig: Rig) -> None:
    """With no call on the override yet, the page and the projection price it from its own rates."""
    models = _models()
    rig.seed_default_model_call("resume_tailor")
    rig.save("resume_tailor", DEEPSEEK)
    info = models[DEEPSEEK]
    expected = 100_000 * info.input_per_mtok / 1e6 + 50_000 * info.output_per_mtok / 1e6
    dear = 100_000 * models[OPUS].input_per_mtok / 1e6 + 50_000 * models[OPUS].output_per_mtok / 1e6
    assert format_cost(expected) != format_cost(dear)

    row = rig.role_page_row("resume_tailor")
    assert f"about {format_cost(expected)}" in row
    assert f"about {format_cost(dear)}" not in row

    conn = rig.conn()
    try:
        projection = compute_projection(conn, models=models)
    finally:
        conn.close()
    tailor = next(p for p in projection.per_role if p.role == "resume_tailor")
    assert tailor.model == f"openrouter:{DEEPSEEK}"
    assert tailor.median_usd == pytest.approx(expected)


def test_a_save_during_a_call_leaves_the_row_on_the_id_that_was_sent(rig: Rig) -> None:
    rig.save("resume_tailor", DEEPSEEK)
    rig.during_chat = lambda: rig.save("resume_tailor", SONNET)

    conn = rig.conn()
    try:
        run_role("resume_tailor", "Tailor this.", conn=conn)
    finally:
        conn.close()

    assert [b["model"] for b in rig.chat_bodies] == [DEEPSEEK]
    assert rig.cost_rows("resume_tailor") == [(f"openrouter:{DEEPSEEK}", CALL_COST)]
    assert role_model("resume_tailor") == f"openrouter:{SONNET}"

    conn = rig.conn()
    try:
        run_role("resume_tailor", "Tailor this again.", conn=conn)
    finally:
        conn.close()
    assert [b["model"] for b in rig.chat_bodies] == [DEEPSEEK, SONNET]
    assert [m for m, _ in rig.cost_rows("resume_tailor")] == [f"openrouter:{DEEPSEEK}", f"openrouter:{SONNET}"]


def _pin_dropped(rig: Rig) -> list[dict[str, Any]]:
    return [kw for name, kw in rig.events if name == "openrouter_pin_dropped"]


def test_pinned_role_overridden_to_another_vendor_drops_the_pin_and_keeps_the_deny(rig: Rig) -> None:
    """b34 over D2: the pin (``only``) is dropped, and the deny stays."""
    rig.save("briefing_writer", DEEPSEEK)
    run_role("briefing_writer", "Brief me.", pin_provider="anthropic")

    sent = rig.chat_bodies[0]
    assert sent["model"] == DEEPSEEK
    assert sent["provider"] == DENY  # exactly: no "only", no pin key
    assert _pin_dropped(rig) == [{"role": "briefing_writer", "model": DEEPSEEK, "pin": "anthropic"}]


def test_pinned_role_overridden_to_an_explicit_free_model_goes_without_a_provider_block(rig: Rig) -> None:
    rig.save("briefing_writer", FREE)
    run_role("briefing_writer", "Brief me.", pin_provider="anthropic")

    sent = rig.chat_bodies[0]
    assert sent["model"] == FREE
    assert "provider" not in sent
    assert _pin_dropped(rig) == [{"role": "briefing_writer", "model": FREE, "pin": "anthropic"}]


def test_pinned_role_overridden_within_its_own_vendor_keeps_the_pin_and_gains_the_deny(rig: Rig) -> None:
    rig.save("briefing_writer", HAIKU)
    run_role("briefing_writer", "Brief me.", pin_provider="anthropic")

    sent = rig.chat_bodies[0]
    assert sent["model"] == HAIKU
    assert sent["provider"] == {"only": ["anthropic"], "data_collection": "deny"}
    assert _pin_dropped(rig) == []


def test_pinned_role_on_its_shipped_default_still_sends_its_pin(rig: Rig) -> None:
    run_role("briefing_writer", "Brief me.", pin_provider="anthropic")

    sent = rig.chat_bodies[0]
    assert sent["model"] == OPUS
    assert sent["provider"]["only"] == ["anthropic"]  # deny on defaults is #1354: not asserted here
    assert _pin_dropped(rig) == []
