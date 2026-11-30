"""The shipped example files carry no host-specific paths, product names or timezone default (#1168)."""

from __future__ import annotations

import base64
import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

_EXAMPLES = sorted(
    [*(REPO / "ops").glob("*.example"), *(REPO / "config").glob("*.example"), REPO / "data" / ".env.example"]
)

# A host path such as /opt/..., /home/...; in-container /app/... paths are allowed.
_HOST_PATH_RE = re.compile(r"(^|[^\w.])/(opt|home|srv|mnt|Users)/")
# A stack-manager product name, kept out of the example files; encoded so the name is not repeated here.
_STACK_MANAGER = base64.b64decode("ZG9ja2dl").decode()


def test_examples_were_found() -> None:
    assert (REPO / "ops" / "compose.yaml.example") in _EXAMPLES
    assert (REPO / "ops" / "stack.env.example") in _EXAMPLES
    assert (REPO / "config" / "search_settings.yaml.example") in _EXAMPLES


def test_examples_have_no_host_paths() -> None:
    hits = [
        f"{path.relative_to(REPO)}:{n}: {line.strip()}"
        for path in _EXAMPLES
        if path.exists()
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if _HOST_PATH_RE.search(line)
    ]
    assert hits == []


def test_examples_do_not_name_a_stack_manager() -> None:
    hits = [
        str(path.relative_to(REPO))
        for path in _EXAMPLES
        if path.exists() and _STACK_MANAGER in path.read_text(encoding="utf-8").lower()
    ]
    assert hits == []


def test_compose_example_defaults_to_utc() -> None:
    assert "${FINDAJOB_TZ:-UTC}" in (REPO / "ops" / "compose.yaml.example").read_text(encoding="utf-8")


def test_stack_env_example_defaults_to_utc() -> None:
    assert "FINDAJOB_TZ=UTC" in (REPO / "ops" / "stack.env.example").read_text(encoding="utf-8")
