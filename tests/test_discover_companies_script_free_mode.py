"""``scripts/discover_companies.py`` under a free-mode pause (#1355).

A pause is not a failure: the script says so and exits 0 (as triage does), and
a real failure still exits 1.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from findajob.discoverer import RunResult

SCRIPT = Path(__file__).parent.parent / "scripts" / "discover_companies.py"


def _run_main(result: RunResult, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> int:
    spec = importlib.util.spec_from_file_location("discover_companies_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "BASE", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["discover_companies.py"])
    with (
        patch.object(module, "_onboarding_is_complete", return_value=True),
        patch.object(module, "run_discovery", return_value=result),
        patch.object(module, "cron_event_span"),
    ):
        return module.main()


def test_a_pause_exits_zero_and_does_not_say_failed(monkeypatch, tmp_path, capsys):
    sentence = "Free models are busy right now, so nothing was lost. Try again in a few minutes."
    code = _run_main(
        RunResult(success=False, count=0, error=sentence, cost_usd=None, paused=True), monkeypatch, tmp_path
    )
    out = capsys.readouterr()
    assert code == 0
    assert sentence in out.out
    assert "paused" in out.out
    assert "FAILED" not in out.out + out.err


def test_a_failure_still_exits_one(monkeypatch, tmp_path, capsys):
    code = _run_main(RunResult(success=False, count=0, error="boom", cost_usd=None), monkeypatch, tmp_path)
    assert code == 1
    assert "FAILED" in capsys.readouterr().err
