"""``scripts/run_speculative_research.py`` under a free-mode pause (#1355).

The request ends ``paused`` (the script's catch-all must not overwrite it with
``failed``), the background task ends ``paused``, and the script exits with the
paused code. A real failure still ends ``failed``.
"""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from findajob import audit
from findajob.background_tasks import PAUSED_EXIT_CODE, TASK_ID_ENV_VAR, record_start
from findajob.llm import free_mode
from findajob.llm.openrouter import FreeModelsPaused
from tests.conftest import init_test_db

SCRIPT = Path(__file__).parent.parent / "scripts" / "run_speculative_research.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("run_speculative_research_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    (tmp_path / "data").mkdir()
    db_path = tmp_path / "data" / "pipeline.db"
    init_test_db(db_path)
    db = sqlite3.connect(db_path)
    db.execute("INSERT INTO speculative_requests (company, status) VALUES ('PSI', 'researching')")
    db.commit()
    task_id = record_start(db, job_id="1", kind="speculative_research")
    db.close()
    monkeypatch.setenv(TASK_ID_ENV_VAR, str(task_id))
    module = _load_script()
    monkeypatch.setattr(module, "BASE", str(tmp_path))
    return module, db_path, task_id


def _rows(db_path: Path, task_id: int):
    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    try:
        req = db.execute("SELECT status, error_message FROM speculative_requests WHERE id=1").fetchone()
        task = db.execute("SELECT status, error_message FROM background_tasks WHERE id=?", (task_id,)).fetchone()
        return req, task
    finally:
        db.close()


@pytest.mark.parametrize("reason", ["daily_cap", "model_unavailable", "busy"])
def test_a_pause_leaves_the_request_and_the_task_paused_and_exits_with_the_paused_code(stack, reason):
    module, db_path, task_id = stack
    exc = FreeModelsPaused(reason=reason, role="candidate_led_briefing")
    with patch("findajob.speculative.runner.complete", side_effect=exc):
        code = module.main(["run_speculative_research.py", "1"])

    assert code == PAUSED_EXIT_CODE
    req, task = _rows(db_path, task_id)
    assert req["status"] == "paused"
    assert req["error_message"] == free_mode.message_for(exc)
    assert task["status"] == "paused"
    assert task["error_message"] == free_mode.message_for(exc)


def test_a_pause_logs_no_uncaught_exception_event(stack, tmp_path):
    module, _db_path, _task_id = stack
    exc = FreeModelsPaused(reason="busy", role="candidate_led_briefing")
    with patch("findajob.speculative.runner.complete", side_effect=exc):
        module.main(["run_speculative_research.py", "1"])
    log = (tmp_path / "events.jsonl").read_text()
    assert "speculative_research_paused" in log
    assert "uncaught_exception" not in log
    assert "speculative_research_failed" not in log


def test_a_real_failure_still_ends_failed(stack):
    module, db_path, task_id = stack
    with patch("findajob.speculative.runner.complete", side_effect=RuntimeError("boom")):
        code = module.main(["run_speculative_research.py", "1"])
    assert code == 0  # run_research records a known failure on the row and returns
    req, _task = _rows(db_path, task_id)
    assert req["status"] == "failed"


def test_an_unexpected_error_in_the_script_still_overwrites_to_failed(stack):
    module, db_path, task_id = stack
    with patch.object(module, "run_research", side_effect=RuntimeError("db gone")):
        with pytest.raises(RuntimeError):
            module.main(["run_speculative_research.py", "1"])
    req, task = _rows(db_path, task_id)
    assert req["status"] == "failed"
    assert task["status"] == "failed"
