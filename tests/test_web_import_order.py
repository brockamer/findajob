"""Each page module imports on its own in a fresh process (#1406).

The app imports the routes package first, which hides a cycle that a fresh process importing one
page module first would hit. A worker, a script or a test file that imports one of these alone
must not fail.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

MODULES = (
    "findajob.web.next_steps",
    "findajob.web.spending",
    "findajob.web.learned",
    "findajob.web.decide",
    "findajob.web.all_jobs",
    "findajob.web.routes.about",
    "findajob.notifications.feedback_review",
)


@pytest.mark.parametrize("module", MODULES)
def test_module_imports_first_in_a_fresh_process(module: str) -> None:
    result = subprocess.run([sys.executable, "-c", f"import {module}"], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr[-2000:]
