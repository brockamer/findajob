"""The container smoke script's page check still matches the app (#1583).

``scripts/test_container_integration.sh`` needs Docker and live keys, so the suite does not run it.
These tests read the address and text it checks from the script and request them from the real app.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import audit
from findajob.onboarding import mark_complete
from findajob.web.switch_over import TARGETS
from tests.conftest import init_test_db
from tests.job_page_seed import client_for, make_base, seed_job

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "test_container_integration.sh"


def _script_value(name: str) -> str:
    found = re.findall(rf"^{name}='([^']+)'$", SCRIPT.read_text(encoding="utf-8"), re.MULTILINE)
    assert len(found) == 1, f"expected one {name}='...' line in {SCRIPT.name}"
    return str(found[0])


PAGE_PATH = _script_value("PAGE_PATH")
PAGE_TEXT = _script_value("PAGE_TEXT")


def _passes(client: TestClient, path: str, text: str) -> bool:
    """The script's rule: status 200, redirects not followed, and the text in the body."""
    response = client.get(path, follow_redirects=False)
    return response.status_code == 200 and text in response.text


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


def test_script_checks_the_page_that_replaced_materials() -> None:
    # The replacement's address does not depend on the request.
    assert PAGE_PATH == TARGETS["/materials/"](None)  # type: ignore[arg-type]


@pytest.mark.parametrize("stages", [(), ("scored",), ("materials_drafted",)], ids=["empty", "scored", "ready"])
def test_checked_page_answers_200_with_the_text(base: Path, stages: tuple[str, ...]) -> None:
    for stage in stages:
        seed_job(base, stage=stage)
    assert _passes(client_for(base), PAGE_PATH, PAGE_TEXT)


def test_old_materials_check_does_not_pass(base: Path) -> None:
    seed_job(base, stage="materials_drafted")
    client = client_for(base)
    assert not _passes(client, "/materials/", "In flight")
    assert "In flight" not in client.get(PAGE_PATH).text


@pytest.mark.parametrize("other", ["/next/", "/no-such-page"])
def test_text_is_not_on_other_pages(base: Path, other: str) -> None:
    assert PAGE_TEXT not in client_for(base).get(other).text


def test_stack_without_onboarding_does_not_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    init_test_db(tmp_path / "pipeline.db")
    (tmp_path / "companies").mkdir()
    client = client_for(tmp_path)
    assert not _passes(client, PAGE_PATH, PAGE_TEXT)
    assert PAGE_TEXT not in client.get(PAGE_PATH).text  # the onboarding page, redirect followed
    mark_complete(tmp_path)
    assert _passes(client_for(tmp_path), PAGE_PATH, PAGE_TEXT)
