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
    env_path = _env_file(tmp_path, "FJ_TEST_KEY=from-file\n# FJ_TEST_COMMENT=no\nFJ_TEST_QUOTED='q'\n")
    for name in ("FJ_TEST_KEY", "FJ_TEST_COMMENT", "FJ_TEST_QUOTED"):
        monkeypatch.setenv(name, "x")  # registers the undo, so main()'s writes are rolled back
        monkeypatch.delenv(name)
    calls = _run(["--", "true"], env_path)
    assert calls == [["true"]]
    assert os.environ["FJ_TEST_KEY"] == "from-file"
    assert os.environ["FJ_TEST_QUOTED"] == "q"
    assert "FJ_TEST_COMMENT" not in os.environ


def test_never_overrides_a_variable_already_set_even_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Compose's environment: block wins over the file, as it wins over env_file today."""
    env_path = _env_file(tmp_path, "FJ_TEST_SET=from-file\nFJ_TEST_EMPTY=from-file\n")
    monkeypatch.setenv("FJ_TEST_SET", "from-compose")
    monkeypatch.setenv("FJ_TEST_EMPTY", "")
    _run(["--", "true"], env_path)
    assert os.environ["FJ_TEST_SET"] == "from-compose"
    assert os.environ["FJ_TEST_EMPTY"] == ""


def test_an_empty_value_in_the_file_is_set_as_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_path = _env_file(tmp_path, "FJ_TEST_BLANK=\n")
    monkeypatch.setenv("FJ_TEST_BLANK", "x")
    monkeypatch.delenv("FJ_TEST_BLANK")
    _run(["--", "true"], env_path)
    assert os.environ["FJ_TEST_BLANK"] == ""


def test_a_missing_file_still_runs_the_command(tmp_path: Path) -> None:
    assert _run(["--", "true", "x"], tmp_path / "data" / ".env") == [["true", "x"]]


def test_the_separator_is_optional(tmp_path: Path) -> None:
    assert _run(["true", "--flag"], tmp_path / "nope") == [["true", "--flag"]]


def test_no_command_is_a_usage_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert env_exec.main(["--"], env_path=tmp_path / "nope") == 2
    assert "usage" in capsys.readouterr().err


def test_an_unreadable_file_fails_loudly_without_printing_contents(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Compose refuses to start on an unreadable env_file today; so does this, without running the command."""
    env_path = _env_file(tmp_path, "FJ_TEST_SECRET=hunter2\n")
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


@pytest.mark.parametrize("content", [b"=value\n", b"FJ_TEST_OK=1\nFJ_TEST_BAD=\xff\xfe\n"])
def test_a_malformed_file_fails_loudly_without_printing_contents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], content: bytes
) -> None:
    monkeypatch.setenv("FJ_TEST_OK", "x")
    monkeypatch.delenv("FJ_TEST_OK")
    env_path = tmp_path / ".env"
    env_path.write_bytes(content)
    with patch("findajob.env_exec.os.execvp", side_effect=AssertionError("must not exec")):
        assert env_exec.main(["--", "true"], env_path=env_path) == 1
    err = capsys.readouterr().err
    assert str(env_path) in err
    assert "value" not in err.replace(".env", "").replace("KEY=value", "")


def test_exec_keeps_the_pid_and_passes_the_variables(tmp_path: Path) -> None:
    """The entrypoint tracks uvicorn's PID for signals, so the wrapper must exec, not spawn."""
    _env_file(tmp_path, "FJ_TEST_REAL=loaded\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("FJ_TEST_")}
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
            "import os; print(os.getpid(), os.environ['FJ_TEST_REAL'])",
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
    assert any("-m findajob.env_exec -- python3 /app/scripts/render_crontab.py" in ln for ln in text.splitlines())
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
