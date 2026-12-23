"""The container smoke script's page check still matches the app (#1583).

``scripts/test_container_integration.sh`` needs Docker and live keys, so the suite does not run it.
These tests read the address and text it checks from the script and request them from the real app,
and run the script's page-check block with bash against a small local server.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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


# path -> (status, body, bytes promised in Content-Length beyond the body)
REPLIES = {
    "/healthy": (200, PAGE_TEXT, 0),
    "/server-error": (500, PAGE_TEXT, 0),
    "/redirect": (302, PAGE_TEXT, 0),
    "/wrong-page": (200, "<h1>Next steps</h1>", 0),
    "/cut-short": (200, PAGE_TEXT, 100),
}


class _Replies(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        status, body, missing = REPLIES[self.path]
        self.send_response(status)
        if status == 302:
            self.send_header("Location", "/healthy")
        self.send_header("Content-Length", str(len(body.encode()) + missing))
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture(scope="module")
def port() -> Iterator[int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Replies)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def _run_block(port: int, path: str) -> subprocess.CompletedProcess[str]:
    """The script's own page-check lines, under the script's shell options."""
    script = SCRIPT.read_text(encoding="utf-8")
    block = script.split("# [page-check]\n", 1)[1].split("# [/page-check]", 1)[0]
    setup = f"VIEWER_PORT={port}\nPAGE_PATH='{path}'\nPAGE_TEXT='{PAGE_TEXT}'\n"
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", setup + block],
        env={"PATH": os.environ["PATH"]},  # no proxy variables between curl and the local server
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_page_check_block_passes_a_healthy_page(port: int) -> None:
    result = _run_block(port, "/healthy")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("path", "reported"),
    [
        ("/server-error", "curl exit 0, answered '500 "),
        ("/redirect", "curl exit 0, answered '302 http://localhost:"),
        ("/wrong-page", "curl exit 0, answered '200 "),
        ("/cut-short", "curl exit 18, answered '200 "),
    ],
)
def test_page_check_block_fails(port: int, path: str, reported: str) -> None:
    result = _run_block(port, path)
    assert result.returncode == 1
    assert reported in result.stderr
