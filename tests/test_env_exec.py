"""Tests for findajob.env_exec — the app loads data/.env itself, so Compose need not read it (#1393)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from findajob import env_exec

REPO = Path(__file__).resolve().parent.parent


def _env_file(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "data" / ".env"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o600)
    return path


def _run(argv: list[str], env_path: Path) -> list[list[str]]:
    """Call main() with execvp captured; return the exec calls."""
    calls: list[list[str]] = []

    def fake_execvp(file: str, args: list[str]) -> None:
        calls.append([file, *args[1:]])
        raise SystemExit(0)

    with patch("findajob.env_exec.os.execvp", side_effect=fake_execvp), pytest.raises(SystemExit):
        env_exec.main(argv, env_path=env_path)
    return calls


def test_sets_variables_the_environment_does_not_have(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_path = _env_file(tmp_path, "NTFY_TOPIC=from-file\n# GEMINI_API_KEY=no\nRAPIDAPI_KEY='q'\n")
    for name in ("NTFY_TOPIC", "GEMINI_API_KEY", "RAPIDAPI_KEY"):
        monkeypatch.setenv(name, "x")  # registers the undo, so main()'s writes are rolled back
        monkeypatch.delenv(name)
    calls = _run(["--", "true"], env_path)
    assert calls == [["true"]]
    assert os.environ["NTFY_TOPIC"] == "from-file"
    assert os.environ["RAPIDAPI_KEY"] == "q"
    assert "GEMINI_API_KEY" not in os.environ


def test_never_overrides_a_variable_already_set_even_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Compose's environment: block wins over the file, as it wins over env_file today."""
    env_path = _env_file(tmp_path, "NTFY_TOPIC=from-file\nRAPIDAPI_KEY=from-file\n")
    monkeypatch.setenv("NTFY_TOPIC", "from-compose")
    monkeypatch.setenv("RAPIDAPI_KEY", "")
    _run(["--", "true"], env_path)
    assert os.environ["NTFY_TOPIC"] == "from-compose"
    assert os.environ["RAPIDAPI_KEY"] == ""


def test_an_empty_value_in_the_file_is_set_as_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_path = _env_file(tmp_path, "NTFY_TOPIC=\n")
    monkeypatch.setenv("NTFY_TOPIC", "x")
    monkeypatch.delenv("NTFY_TOPIC")
    _run(["--", "true"], env_path)
    assert os.environ["NTFY_TOPIC"] == ""


def test_a_missing_file_still_runs_the_command(tmp_path: Path) -> None:
    assert _run(["--", "true", "x"], tmp_path / "data" / ".env") == [["true", "x"]]


def test_a_line_that_is_not_a_setting_is_skipped_and_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env_path = _env_file(
        tmp_path, "FJ_OTHER=some-value\nFINDAJOB_TRIAGE_TIMEOUT=soon\nNTFY_TOPIC=from-file\nabcDEF123==\n"
    )
    for name in ("FJ_OTHER", "FINDAJOB_TRIAGE_TIMEOUT", "NTFY_TOPIC"):
        monkeypatch.setenv(name, "x")
        monkeypatch.delenv(name)
    assert _run(["--", "true"], env_path) == [["true"]]
    assert "FJ_OTHER" not in os.environ
    assert "FINDAJOB_TRIAGE_TIMEOUT" not in os.environ
    assert os.environ["NTFY_TOPIC"] == "from-file"
    err = capsys.readouterr().err
    assert "FJ_OTHER is not a findajob setting" in err
    assert "FINDAJOB_TRIAGE_TIMEOUT has a value findajob cannot use" in err
    for hidden in ("some-value", "soon", "from-file", "abcDEF123"):
        assert hidden not in err


def test_the_separator_is_optional(tmp_path: Path) -> None:
    assert _run(["true", "--flag"], tmp_path / "nope") == [["true", "--flag"]]


def test_no_command_is_a_usage_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert env_exec.main(["--"], env_path=tmp_path / "nope") == 2
    assert "usage" in capsys.readouterr().err


def test_an_unreadable_file_fails_loudly_without_printing_contents(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Compose refuses to start on an unreadable env_file today; so does this, without running the command."""
    env_path = _env_file(tmp_path, "NTFY_TOPIC=hunter2\n")
    with (
        patch("findajob.env_exec.parse_env_file", side_effect=PermissionError(13, "Permission denied")),
        patch("findajob.env_exec.os.execvp", side_effect=AssertionError("must not exec")),
    ):
        assert env_exec.main(["--", "true"], env_path=env_path) == 1
    err = capsys.readouterr().err
    assert str(env_path) in err
    assert "hunter2" not in err


def test_a_directory_at_the_path_fails_loudly(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env_path = tmp_path / "data" / ".env"
    env_path.mkdir(parents=True)
    with patch("findajob.env_exec.os.execvp", side_effect=AssertionError("must not exec")):
        assert env_exec.main(["--", "true"], env_path=env_path) == 1
    assert str(env_path) in capsys.readouterr().err


@pytest.mark.parametrize("content", [b"=value\n", b"NTFY_TOPIC=1\nRAPIDAPI_KEY=\xff\xfe\n"])
def test_a_malformed_file_fails_loudly_without_printing_contents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], content: bytes
) -> None:
    monkeypatch.setenv("NTFY_TOPIC", "x")
    monkeypatch.delenv("NTFY_TOPIC")
    env_path = tmp_path / ".env"
    env_path.write_bytes(content)
    with patch("findajob.env_exec.os.execvp", side_effect=AssertionError("must not exec")):
        assert env_exec.main(["--", "true"], env_path=env_path) == 1
    err = capsys.readouterr().err
    assert str(env_path) in err
    assert "value" not in err.replace(".env", "").replace("KEY=value", "")


def test_exec_keeps_the_pid_and_passes_the_variables(tmp_path: Path) -> None:
    """The entrypoint tracks uvicorn's PID for signals, so the wrapper must exec, not spawn."""
    _env_file(tmp_path, "NTFY_TOPIC=loaded\n")
    env = {k: v for k, v in os.environ.items() if k != "NTFY_TOPIC"}
    env["JSP_BASE"] = str(tmp_path)
    env["PYTHONPATH"] = str(REPO / "src")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "findajob.env_exec",
            "--",
            sys.executable,
            "-c",
            "import os; print(os.getpid(), os.environ['NTFY_TOPIC'])",
        ],
        env=env,
        stdout=subprocess.PIPE,
        text=True,
    )
    out, _ = proc.communicate(timeout=60)
    assert proc.returncode == 0
    pid, value = out.split()
    assert int(pid) == proc.pid
    assert value == "loaded"


# --- wiring: the image starts both processes through env_exec; compose no longer reads the file ----


def test_entrypoint_starts_uvicorn_and_the_command_through_env_exec() -> None:
    text = (REPO / "ops" / "entrypoint.sh").read_text()
    uvicorn_lines = [ln for ln in text.splitlines() if "uvicorn" in ln and not ln.lstrip().startswith("#")]
    assert uvicorn_lines and all("-m findajob.env_exec --" in ln for ln in uvicorn_lines)
    # Every line that loads data/.env does it as the app user.
    loads = [ln for ln in text.splitlines() if "findajob.env_exec" in ln and not ln.lstrip().startswith("#")]
    assert len(loads) == 3
    assert all(
        ln.removeprefix("exec ").startswith('gosu "$PUID:$PGID" python3 -m findajob.env_exec -- ') for ln in loads
    )
    (crontab_line,) = [ln for ln in loads if "/app/scripts/render_crontab.py" in ln]
    after = text.split(crontab_line, 1)[1].splitlines()[1]
    assert after.strip() == "--input /app/scheduled-jobs.yaml >/app/crontab"
    (uvicorn_line,) = [ln for ln in uvicorn_lines if ln.startswith("gosu")]
    assert "sh -c 'exec python3 -m uvicorn" in uvicorn_line  # port expanded after data/.env is loaded
    exec_lines = [ln for ln in text.splitlines() if ln.startswith("exec gosu")]
    assert exec_lines == ['exec gosu "$PUID:$PGID" python3 -m findajob.env_exec -- "$@"']


def test_compose_example_does_not_read_data_env() -> None:
    text = (REPO / "ops" / "compose.yaml.example").read_text()
    active = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    assert not any("env_file" in ln for ln in active)


# --- entry points an operator may run with docker exec load data/.env themselves ----------------


def test_discover_companies_loads_data_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "discover_companies_script", REPO / "scripts" / "discover_companies.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls: list[int] = []
    monkeypatch.setattr(module, "load_env", lambda *a, **k: calls.append(1) or {})
    monkeypatch.setattr(module, "_onboarding_is_complete", lambda _base: False)
    monkeypatch.setattr(sys, "argv", ["discover_companies.py", "--no-ntfy"])
    assert module.main() == 0
    assert calls == [1]


def test_run_speculative_research_loads_data_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "run_speculative_research_script", REPO / "scripts" / "run_speculative_research.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls: list[int] = []
    monkeypatch.setattr(module, "load_env", lambda *a, **k: calls.append(1) or {})
    assert module.main(["run_speculative_research.py", "not-a-number"]) == 2
    assert calls == [1]
