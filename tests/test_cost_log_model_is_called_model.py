"""Every cost_log writer logs the model the transport reports (#1169).

``CompletionResult.model`` / ``OpenRouterError.model`` / ``StreamFinish.model``
carry the id the request was sent to. A cost row logs that id, never a
re-read of the role file, so a role file edited while a call is in flight
cannot make the row name a model that was not called.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from findajob.llm.openrouter import CompletionResult, OpenRouterError, StreamFinish, StreamUsage
from tests.conftest import init_test_db

_REPO = Path(__file__).parent.parent
_SCORE_JSON = (
    '{"relevance_score": 7, "interview_likelihood": 6, "strengths_alignment": "good fit", '
    '"industry_sector": "infra", "comp_estimate": "competitive", "ai_notes": "ok", '
    '"remote_status": "Remote", "score_status": "scored"}'
)


class _Resp:
    def __init__(self, body: dict) -> None:
        self._body = json.dumps(body).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self):
        return self._body


def _body(content: str | None, *, cost: float = 0.01) -> dict:
    return {
        "id": "gen-1",
        "choices": [{"message": {"content": content}, "finish_reason": "stop" if content else "length"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": cost},
    }


@pytest.fixture
def roles(tmp_path: Path, monkeypatch) -> Path:
    """A tmp roles dir wired into the transport and into ``role_model``."""
    d = tmp_path / "roles"
    d.mkdir()
    (d / "r1.md").write_text("---\nmodel: openrouter:vendor/called-model\n---\nSYS\n")
    monkeypatch.setattr("findajob.llm.openrouter._DEFAULT_ROLES_DIR", d)
    monkeypatch.setattr("findajob.cost_tracking._ROLES_DIR", d)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-test")
    return d


@pytest.fixture
def conn(tmp_path: Path):
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def _models(c: sqlite3.Connection, operation: str) -> list[str]:
    return [r["model"] for r in c.execute("SELECT model FROM cost_log WHERE operation = ?", (operation,))]


def _rewrite_role(roles: Path) -> None:
    (roles / "r1.md").write_text("---\nmodel: openrouter:vendor/edited-later\n---\nSYS\n")


# ── role_runner ───────────────────────────────────────────────────────────


def test_run_role_logs_model_even_if_role_file_changes_mid_call(roles, conn):
    from findajob.llm.role_runner import run_role

    sent: dict = {}

    def _urlopen(req, timeout=None):
        sent["model"] = json.loads(req.data)["model"]
        _rewrite_role(roles)
        return _Resp(_body("done"))

    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_urlopen):
        run_role("r1", "hi", conn=conn, job_id="j1")

    assert _models(conn, "r1") == ["openrouter:" + sent["model"]]
    assert sent["model"] == "vendor/called-model"


def test_run_role_failure_row_logs_error_model(roles, conn):
    """The billed null-content failure logs the model the call used."""
    from findajob.llm.role_runner import run_role

    def _urlopen(req, timeout=None):
        _rewrite_role(roles)
        return _Resp(_body(None, cost=0.05))

    with patch("findajob.llm.openrouter.urllib.request.urlopen", side_effect=_urlopen):
        assert run_role("r1", "hi", conn=conn, job_id="j1") == ""

    assert _models(conn, "r1") == ["openrouter:vendor/called-model"]


def test_billed_error_without_model_emits_event_and_falls_back(roles, conn):
    """A billed error whose model is None is a bug: say so, then use the role file."""
    from findajob.llm.role_runner import run_role

    err = OpenRouterError("boom", kind="malformed", cost_usd=0.02, prompt_tokens=1, completion_tokens=1)
    with (
        patch("findajob.llm.role_runner.complete", side_effect=err),
        patch("findajob.cost_tracking.log_event") as ev,
    ):
        run_role("r1", "hi", conn=conn, job_id="j1")

    assert _models(conn, "r1") == ["openrouter:vendor/called-model"]
    assert [c.args[0] for c in ev.call_args_list] == ["cost_log_model_missing"]
    assert ev.call_args.kwargs["operation"] == "r1"


# ── find_contacts / speculative / voice_processor ────────────────────────


def _completion(model: str = "openrouter:vendor/called-model", text: str = "some text") -> CompletionResult:
    return CompletionResult(
        text=text,
        prompt_tokens=10,
        completion_tokens=5,
        cached_tokens=0,
        cost_usd=0.01,
        generation_id="g",
        model=model,
    )


def test_speculative_invoke_role_logs_completion_model(roles, conn):
    from findajob.speculative.runner import _invoke_role

    # A model that differs from the r1 role file, so a revert to role_model() fails.
    with patch("findajob.speculative.runner.complete", return_value=_completion("openrouter:vendor/other")):
        _invoke_role("r1", "hi", conn=conn)
    assert _models(conn, "r1") == ["openrouter:vendor/other"]


def test_voice_processor_logs_completion_model(roles, conn):
    from findajob.onboarding.voice_processor import redact_voice_samples

    with patch("findajob.onboarding.voice_processor.complete", return_value=_completion(text="redacted")):
        redact_voice_samples("cleaned text", conn=conn)
    assert _models(conn, "voice_processor") == ["openrouter:vendor/called-model"]


def test_find_contacts_logs_completion_model(roles, conn, tmp_path):
    from findajob.find_contacts import generate_outreach

    with patch("findajob.find_contacts.complete", return_value=_completion(text="Hi Pat")):
        generate_outreach(
            {
                "name": "Pat Smith",
                "first": "Pat",
                "title": "Director of Infra",
                "company": "Acme",
                "url": "https://linkedin.com/in/x",
                "connected_on": "2024-09-01",
            },
            "Acme",
            "JD",
            str(tmp_path),
            "profile",
            "pfx",
            "ts",
            "Cand",
            "",
            conn=conn,
            job_id="j1",
        )
    assert _models(conn, "outreach_drafter") == ["openrouter:vendor/called-model"]


# ── triage / rescore ──────────────────────────────────────────────────────


class _Adapter:
    name = "fake"

    def __init__(self, title: str) -> None:
        self._title = title

    def fetch(self, queries: list[str]) -> list[dict]:
        return [
            {
                "title": self._title,
                "company": "Acme",
                "location": "Remote",
                "url": "https://example.com/job1",
                "source": "manual",
            }
        ]


def _run_triage(tmp_path: Path, monkeypatch, title: str) -> list[str]:
    from findajob.triage import orchestrator

    db = tmp_path / "pipeline.db"
    init_test_db(db)
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / ".onboarding-complete").write_text("2026-01-01T00:00:00Z\n")
    profile = tmp_path / "profile.md"
    profile.write_text("Test candidate profile.\n")
    monkeypatch.setattr(orchestrator, "BASE", str(tmp_path))
    monkeypatch.setattr(orchestrator, "DB_PATH", str(db))
    monkeypatch.setattr(orchestrator, "PROFILE_PATH", str(profile))
    monkeypatch.setattr(orchestrator, "iter_configured_adapters", lambda: iter([_Adapter(title)]))
    monkeypatch.setattr(orchestrator, "fetch_jd", lambda job: "A usable job description. " * 10)
    monkeypatch.setattr(orchestrator, "find_contacts", lambda company: [])
    orchestrator.main()
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    try:
        return _models(c, "score")
    finally:
        c.close()


def test_triage_row_logs_completion_model(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "findajob.scoring.complete", lambda **kw: _completion("openrouter:vendor/called-model", _SCORE_JSON)
    )
    assert _run_triage(tmp_path, monkeypatch, "Product Manager") == ["openrouter:vendor/called-model"]


def test_triage_billed_failure_row_logs_error_model(tmp_path, monkeypatch):
    def _raise(**kw):
        raise OpenRouterError(
            "null content",
            kind="malformed",
            finish_reason="length",
            prompt_tokens=1,
            completion_tokens=2,
            cost_usd=0.03,
            model="openrouter:vendor/called-model",
        )

    monkeypatch.setattr("findajob.scoring.complete", _raise)
    # The failed row is retried in the same run by the null-score pass, and the
    # retry is billed too: every row names the model the failed call used.
    models = _run_triage(tmp_path, monkeypatch, "Product Manager")
    assert models and set(models) == {"openrouter:vendor/called-model"}


def test_triage_prefilter_row_logs_resolved_model(tmp_path, monkeypatch):
    """No completion (hard reject, no LLM call): the row names the scorer's role-file model."""
    from findajob.cost_tracking import role_model

    assert _run_triage(tmp_path, monkeypatch, "Software Engineer") == [role_model("job_scorer")]


def test_triage_has_no_run_scoped_scorer_model_cache():
    import inspect

    from findajob.triage import orchestrator

    assert "scorer_model" not in inspect.getsource(orchestrator.main)


def _insert_manual_review_job(c: sqlite3.Connection, job_id: str, title: str) -> None:
    from datetime import UTC, datetime

    now = datetime.now(UTC).isoformat()
    c.execute(
        "INSERT INTO jobs (id, fingerprint, url, source, title, company, location, raw_jd_text,"
        " stage, stage_updated, updated_at) VALUES (?, ?, ?, 'manual', ?, 'Acme', 'Remote', ?, 'manual_review', ?, ?)",
        (job_id, "fp-" + job_id, f"https://example.com/{job_id}", title, "A usable job description. " * 10, now, now),
    )
    c.commit()


def test_null_score_retry_writes_a_cost_row_with_the_completion_model(tmp_path, monkeypatch):
    from findajob.triage.null_score_retry import score_null_manual_review_rows

    db = tmp_path / "pipeline.db"
    init_test_db(db)
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row

    _insert_manual_review_job(c, "j1", "Product Manager")
    c.commit()
    monkeypatch.setattr(
        "findajob.scoring.complete", lambda **kw: _completion("openrouter:vendor/called-model", _SCORE_JSON)
    )

    assert score_null_manual_review_rows(c, "profile", "") == 1

    rows = c.execute(
        "SELECT job_id, model, cost_usd, input_tokens, output_tokens FROM cost_log WHERE operation='score'"
    ).fetchall()
    assert [tuple(r) for r in rows] == [("j1", "openrouter:vendor/called-model", 0.01, 10, 5)]
    c.close()


def test_null_score_retry_prefilter_hit_logs_zero_cost_row(tmp_path, monkeypatch):
    """A retry the prefilter settles without an LLM call still leaves an explicit zero row."""
    from findajob.cost_tracking import role_model
    from findajob.triage.null_score_retry import score_null_manual_review_rows

    db = tmp_path / "pipeline.db"
    init_test_db(db)
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    _insert_manual_review_job(c, "j2", "Software Engineer")
    c.commit()
    score_null_manual_review_rows(c, "profile", "")
    rows = c.execute("SELECT model, cost_usd FROM cost_log WHERE operation='score'").fetchall()
    assert [tuple(r) for r in rows] == [(role_model("job_scorer"), 0.0)]
    c.close()


def test_rescore_all_has_no_import_time_scorer_model():
    assert "SCORER_MODEL" not in (_REPO / "scripts" / "rescore_all.py").read_text()


# ── onboarding interview ──────────────────────────────────────────────────


def test_run_turn_usage_reports_the_called_model(monkeypatch):
    from findajob.onboarding.interview_runner import run_turn

    with patch(
        "findajob.onboarding.interview_runner.complete", return_value=_completion("openrouter:vendor/called-model")
    ):
        _, usage = run_turn("sk-or-v1-x", [], "hi")
    assert usage["model"] == "openrouter:vendor/called-model"


def test_onboarding_interview_has_no_import_time_model_cache():
    from findajob.web.routes import onboarding_interview

    assert not hasattr(onboarding_interview, "_INTERVIEWER_MODEL")


def _stream_client(tmp_path: Path):
    from fastapi.testclient import TestClient

    from findajob.db.migrate import apply_pending
    from findajob.web.app import create_app

    (tmp_path / "data").mkdir()
    (tmp_path / "companies").mkdir()
    (tmp_path / "candidate_context").mkdir()
    (tmp_path / "config" / "roles").mkdir(parents=True)
    shutil.copy(_REPO / "config" / "roles" / "onboarding_interviewer.md", tmp_path / "config" / "roles")
    db = tmp_path / "data" / "pipeline.db"
    c = sqlite3.connect(db)
    apply_pending(c)
    c.close()
    app = create_app(companies_root=tmp_path / "companies", db_path=db, base_root=tmp_path)
    return TestClient(app, follow_redirects=False, headers={"HX-Request": "true"}), db


@pytest.mark.parametrize("finish_reason", ["stop", "length"])
def test_onboarding_interview_logs_streamed_model(tmp_path, monkeypatch, finish_reason):
    """Both branches of the stream route (success and the length cap) log finish_chunk['model']."""
    from findajob.onboarding.session_store import create_session

    client, db = _stream_client(tmp_path)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-stream-test")
    c = sqlite3.connect(db)
    sid = create_session(c)
    c.close()

    def _fake(**_kw):
        yield StreamFinish(
            type="finish",
            text="hello",
            finish_reason=finish_reason,
            usage=StreamUsage(prompt_tokens=10, completion_tokens=20, cached_tokens=0, cost_usd=0.001),
            generation_id="gen-1",
            model="openrouter:vendor/streamed-model",
        )

    monkeypatch.setattr("findajob.web.routes.onboarding_interview.complete_stream", _fake)
    resp = client.post("/onboarding/interview/turn-stream", data={"session_id": sid, "message": "hello"})
    assert resp.status_code == 200

    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    try:
        assert _models(c, "onboarding_interviewer") == ["openrouter:vendor/streamed-model"]
    finally:
        c.close()


def test_onboarding_turn_route_logs_run_turn_usage_model(tmp_path, monkeypatch):
    from findajob.onboarding.session_store import create_session

    client, db = _stream_client(tmp_path)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-stream-test")
    c = sqlite3.connect(db)
    sid = create_session(c)
    c.close()
    usage = {"prompt_tokens": 1, "completion_tokens": 2, "cost": 0.001, "model": "openrouter:vendor/turn-model"}
    monkeypatch.setattr("findajob.web.routes.onboarding_interview.run_turn", lambda **kw: ("hi there", usage))
    resp = client.post("/onboarding/interview/turn", data={"session_id": sid, "message": "hello"})
    assert resp.status_code == 200

    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    try:
        assert _models(c, "onboarding_interviewer") == ["openrouter:vendor/turn-model"]
    finally:
        c.close()


# ── discoverer ────────────────────────────────────────────────────────────


def test_discoverer_header_and_row_use_called_model(tmp_path):
    from findajob.discoverer import runner
    from tests.discoverer.test_runner import VALID_LLM_OUTPUT, _setup_cost_log_db, _setup_profile

    _setup_profile(tmp_path)
    (tmp_path / "data").mkdir(exist_ok=True)
    db = tmp_path / "pipeline.db"
    _setup_cost_log_db(db)
    result = _completion("openrouter:vendor/called-model", VALID_LLM_OUTPUT)
    with patch("findajob.discoverer.runner.complete", return_value=result):
        out = runner.run(tmp_path, ntfy_enabled=False, db_path=db)
    assert out.success

    payload = json.loads((tmp_path / "candidate_context" / "discovered_companies.json").read_text())
    assert payload["model"] == "openrouter:vendor/called-model"
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    try:
        assert _models(c, "company_discoverer") == ["openrouter:vendor/called-model"]
    finally:
        c.close()
