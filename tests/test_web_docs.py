"""/docs/ user-facing docs viewer (#224)."""

from __future__ import annotations

import base64
import re
import sqlite3
import textwrap
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob.web.app import create_app
from findajob.web.markdown import render_chat_assistant_html, render_markdown

USAGE_MD = textwrap.dedent(
    """\
    # Usage

    This page walks through the daily workflow. If you're setting up for the first
    time, read [`getting-started/README.md`](getting-started/README.md) first.

    ## Dashboard

    See the [GitHub repo](https://github.com/brockamer/findajob) for source.

    Jump to the [next section](#applied) for post-application flow.

    ## Applied
    """
)


TROUBLESHOOTING_MD = textwrap.dedent(
    """\
    # Troubleshooting

    See [`getting-started/README.md`](getting-started/README.md) and [`usage.md`](usage.md).
    """
)


GETTING_STARTED_README_MD = textwrap.dedent(
    """\
    # Getting started

    ## 1. Prerequisites → [`prerequisites.md`](prerequisites.md)

    ## 2. Install → [`install-docker.md`](../operations/install-docker.md)

    Also see [`../troubleshooting.md`](../troubleshooting.md).
    """
)


GETTING_STARTED_PREREQ_MD = "# Prerequisites\n\nNeeded before install.\n"
# Stale copies of the Fly pages removed in #1103: on disk, but not in _PAGES.
GETTING_STARTED_START_HERE_FLY_MD = "# Start Here (Fly)\n\nThe beginner Fly install.\n"
GETTING_STARTED_INSTALL_FLY_MD = "# Install on Fly\n\nThe CLI-tier Fly install.\n"

# getting-started/README.md maps to slug "getting-started" — the img src must
# resolve against the source FILE's dir, not the slug's.
GETTING_STARTED_README_IMG = "\n![Readme shot](shots/01-shot.png)\n"

# Smallest valid PNG (1x1, transparent).
_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)
GETTING_STARTED_API_KEYS_MD = (
    "# API Keys\n\nSign up for OpenRouter.\n\n"
    "![Dashboard](shots/01-shot.png)\n\n"
    "![Remote](https://example.com/remote.png)\n"
)
GETTING_STARTED_COST_MD = "# Cost\n\nWhat this costs to run.\n"
GETTING_STARTED_GMAIL_MD = "# Gmail\n\nGmail integration setup.\n"
GETTING_STARTED_NOTIFICATIONS_MD = "# Notifications\n\nntfy setup.\n"
GETTING_STARTED_INSTALL_DOCKER_MD = "# Install with Docker\n\nThe primary install path.\n"
CONFIG_REFERENCE_MD = "# Config Reference\n\nFile-by-file config walkthrough.\n"
TUNING_MD = "# Tuning\n\nHow to tune the scorer.\n"
OPERATIONS_README_MD = "# Operations\n\nManual commands, log rotation, restore.\n"
OPERATIONS_INTERNET_EXPOSURE_MD = "# Exposing findajob to the public internet\n\nBasic auth pattern.\n"


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    db = tmp_path / "pipeline.db"
    sqlite3.connect(db).close()
    companies = tmp_path / "companies"
    companies.mkdir()

    # Seed docs/ under tmp_path so app.state.image_root=tmp_path finds them.
    # image_root (#771) is the code-path root — docs/ is image-bound, not
    # volume-bound, so the docs route reads through image_root, not base_root.
    docs = tmp_path / "docs"
    (docs / "getting-started").mkdir(parents=True)
    (docs / "operations").mkdir(parents=True)
    (docs / "usage.md").write_text(USAGE_MD)
    (docs / "tuning.md").write_text(TUNING_MD)
    (docs / "troubleshooting.md").write_text(TROUBLESHOOTING_MD)
    (docs / "getting-started" / "README.md").write_text(GETTING_STARTED_README_MD + GETTING_STARTED_README_IMG)
    (docs / "getting-started" / "prerequisites.md").write_text(GETTING_STARTED_PREREQ_MD)
    (docs / "getting-started" / "start-here-fly.md").write_text(GETTING_STARTED_START_HERE_FLY_MD)
    (docs / "getting-started" / "install-fly.md").write_text(GETTING_STARTED_INSTALL_FLY_MD)
    (docs / "operations" / "fly-deploy.md").write_text("# Fly deploy\n\nRemoved in #1103.\n")
    (docs / "getting-started" / "shots").mkdir(parents=True)
    (docs / "getting-started" / "shots" / "01-shot.png").write_bytes(_PNG_1X1)
    # Outside docs_root — the traversal guard must keep this unreachable.
    (tmp_path / "outside.png").write_bytes(_PNG_1X1)
    (docs / "getting-started" / "api-keys.md").write_text(GETTING_STARTED_API_KEYS_MD)
    (docs / "getting-started" / "cost.md").write_text(GETTING_STARTED_COST_MD)
    (docs / "getting-started" / "gmail.md").write_text(GETTING_STARTED_GMAIL_MD)
    (docs / "getting-started" / "notifications.md").write_text(GETTING_STARTED_NOTIFICATIONS_MD)
    (docs / "operations" / "install-docker.md").write_text(GETTING_STARTED_INSTALL_DOCKER_MD)
    (docs / "operations" / "config-reference.md").write_text(CONFIG_REFERENCE_MD)
    (docs / "operations" / "README.md").write_text(OPERATIONS_README_MD)
    (docs / "operations" / "internet-exposure.md").write_text(OPERATIONS_INTERNET_EXPOSURE_MD)
    (docs / "operations" / "data-handling.md").write_text("# Data handling for operator-run instances\n\nBody.\n")

    return TestClient(create_app(companies_root=companies, db_path=db, base_root=tmp_path, image_root=tmp_path))


def test_index_lists_guides(client: TestClient) -> None:
    r = client.get("/docs/")
    assert r.status_code == 200
    assert 'href="/docs/getting-started"' in r.text
    assert 'href="/docs/usage"' in r.text
    assert 'href="/docs/operations"' in r.text
    assert 'href="/docs/troubleshooting"' in r.text
    # One-line descriptions surface on the index.
    assert "Daily workflow" in r.text


def test_index_omits_removed_updating_guide(client: TestClient) -> None:
    """The Updating guide was folded into the Docker install guide (2026-10 docs prune)."""
    r = client.get("/docs/")
    assert r.status_code == 200
    assert 'href="/docs/updating"' not in r.text
    assert client.get("/docs/updating").status_code == 404


def test_index_omits_removed_tuning_guide(client: TestClient) -> None:
    """#1058: the Tuning guide was removed with the stats pages it described."""
    r = client.get("/docs/")
    assert r.status_code == 200
    assert 'href="/docs/tuning"' not in r.text


def test_index_does_not_require_onboarding(tmp_path: Path) -> None:
    # No mark_complete() call — /docs/ must stay reachable mid-onboarding.
    db = tmp_path / "pipeline.db"
    sqlite3.connect(db).close()
    companies = tmp_path / "companies"
    companies.mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "usage.md").write_text("# Usage\n")
    c = TestClient(create_app(companies_root=companies, db_path=db, base_root=tmp_path, image_root=tmp_path))
    r = c.get("/docs/", follow_redirects=False)
    assert r.status_code == 200


def test_usage_renders(client: TestClient) -> None:
    r = client.get("/docs/usage")
    assert r.status_code == 200
    assert ">Usage</h1>" in r.text


def test_troubleshooting_renders(client: TestClient) -> None:
    r = client.get("/docs/troubleshooting")
    assert r.status_code == 200
    assert ">Troubleshooting</h1>" in r.text


def test_getting_started_readme_renders(client: TestClient) -> None:
    r = client.get("/docs/getting-started")
    assert r.status_code == 200
    assert ">Getting started</h1>" in r.text


def test_operations_install_docker_renders(client: TestClient) -> None:
    r = client.get("/docs/operations/install-docker")
    assert r.status_code == 200
    assert "Install with Docker" in r.text


def test_operations_readme_renders(client: TestClient) -> None:
    r = client.get("/docs/operations")
    assert r.status_code == 200
    assert ">Operations</h1>" in r.text


def test_data_handling_subpage_renders(client: TestClient) -> None:
    r = client.get("/docs/operations/data-handling")
    assert r.status_code == 200
    assert "Data handling for operator-run instances" in r.text


def test_internet_exposure_subpage_renders(client: TestClient) -> None:
    """#327: pattern doc reachable in-app under operations/ via the docs viewer's slug allowlist."""
    r = client.get("/docs/operations/internet-exposure")
    assert r.status_code == 200
    assert "Exposing findajob to the public internet" in r.text


def test_unknown_slug_404s(client: TestClient) -> None:
    r = client.get("/docs/does-not-exist")
    assert r.status_code == 404


def test_md_sibling_links_rewrite(client: TestClient) -> None:
    # usage.md → getting-started/README.md ends up as /docs/getting-started (README stripped).
    r = client.get("/docs/usage")
    assert 'href="/docs/getting-started"' in r.text
    assert 'href="getting-started/README.md"' not in r.text


def test_md_parent_links_rewrite(client: TestClient) -> None:
    # getting-started/README.md → ../troubleshooting.md ends up as /docs/troubleshooting.
    r = client.get("/docs/getting-started")
    assert 'href="/docs/troubleshooting"' in r.text
    assert 'href="../troubleshooting.md"' not in r.text


def test_md_relative_subpage_links_rewrite(client: TestClient) -> None:
    # getting-started/README.md → prerequisites.md ends up as /docs/getting-started/prerequisites.
    r = client.get("/docs/getting-started")
    assert 'href="/docs/getting-started/prerequisites"' in r.text
    assert 'href="/docs/operations/install-docker"' in r.text


def test_troubleshooting_cross_links_rewrite(client: TestClient) -> None:
    r = client.get("/docs/troubleshooting")
    assert 'href="/docs/getting-started"' in r.text
    assert 'href="/docs/usage"' in r.text


def test_external_links_get_target_blank(client: TestClient) -> None:
    r = client.get("/docs/usage")
    assert 'href="https://github.com/brockamer/findajob"' in r.text
    assert 'target="_blank"' in r.text
    assert 'rel="noopener noreferrer"' in r.text


def test_anchor_fragment_links_pass_through(client: TestClient) -> None:
    r = client.get("/docs/usage")
    # In-page anchors stay as-is; the `toc` extension auto-generates heading IDs.
    assert 'href="#applied"' in r.text
    assert 'id="applied"' in r.text


def test_index_has_getting_started_cta(client: TestClient) -> None:
    r = client.get("/docs/")
    assert 'href="/docs/getting-started">New here?' in r.text


def test_breadcrumbs_on_subpage(client: TestClient) -> None:
    r = client.get("/docs/getting-started/api-keys")
    assert r.status_code == 200
    assert 'href="/docs/"' in r.text
    assert 'href="/docs/getting-started"' in r.text
    assert "Api Keys" in r.text


def test_breadcrumbs_on_top_level_page(client: TestClient) -> None:
    r = client.get("/docs/usage")
    assert r.status_code == 200
    assert 'href="/docs/"' in r.text
    assert "Usage" in r.text


@pytest.mark.parametrize(
    ("slug", "next_slug"),
    [
        ("getting-started", "operations/install-docker"),
        ("operations/install-docker", "getting-started/api-keys"),
    ],
)
def test_next_step_on_sequential_page(client: TestClient, slug: str, next_slug: str) -> None:
    """#1103: the getting-started chain runs through the Docker install."""
    r = client.get(f"/docs/{slug}")
    assert r.status_code == 200
    assert f'href="/docs/{next_slug}"' in r.text
    assert "Next:" in r.text


@pytest.mark.parametrize(
    "slug", ["getting-started/start-here-fly", "getting-started/install-fly", "operations/fly-deploy"]
)
def test_removed_fly_doc_slugs_404(client: TestClient, slug: str) -> None:
    """#1103: the Fly pages are out of _PAGES, so they 404 even with a stale file on disk."""
    r = client.get(f"/docs/{slug}")
    assert r.status_code == 404


def test_no_next_step_on_terminal_page(client: TestClient) -> None:
    r = client.get("/docs/usage")
    assert "Next:" not in r.text


@pytest.mark.parametrize("slug", ["tuning", "usage/stats"])
def test_removed_stats_doc_slugs_404(client: TestClient, slug: str) -> None:
    """#1058: the stats-platform doc pages are out of the _PAGES allowlist, so
    they 404 even when a stale file is present on disk (tuning.md is seeded)."""
    r = client.get(f"/docs/{slug}")
    assert r.status_code == 404


# --- embedded doc images (#1053) -------------------------------------------


def test_doc_image_serves_through_viewer(client: TestClient) -> None:
    r = client.get("/docs/getting-started/shots/01-shot.png")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/")
    assert r.content == _PNG_1X1


def test_img_src_rewritten_to_docs_url(client: TestClient) -> None:
    r = client.get("/docs/getting-started/api-keys")
    assert r.status_code == 200
    assert 'src="/docs/getting-started/shots/01-shot.png"' in r.text
    assert 'src="shots/01-shot.png"' not in r.text


def test_img_src_resolves_against_source_file_dir_not_slug(client: TestClient) -> None:
    # Slug "getting-started" maps to getting-started/README.md. Resolving
    # against the slug would yield /docs/shots/01-shot.png.
    r = client.get("/docs/getting-started")
    assert r.status_code == 200
    assert 'src="/docs/getting-started/shots/01-shot.png"' in r.text


def test_external_img_src_untouched(client: TestClient) -> None:
    r = client.get("/docs/getting-started/api-keys")
    assert 'src="https://example.com/remote.png"' in r.text


def test_image_traversal_outside_docs_root_is_blocked(client: TestClient) -> None:
    # Without the relative_to() guard this resolves to tmp_path/outside.png,
    # which exists — so a 200 here means the guard is gone.
    r = client.get("/docs/getting-started/%2e%2e/%2e%2e/outside.png")
    assert r.status_code == 404


def test_markdown_source_is_not_served_as_an_asset(client: TestClient) -> None:
    # The _PAGES allowlist stays the only way to reach a .md file.
    r = client.get("/docs/getting-started/api-keys.md")
    assert r.status_code == 404


IMAGE_FORMS = (
    "Before ![shot](shot.png) after.",
    "Before ![shot](https://example.com/shot.png) after.",
    'Before <img src="https://example.com/shot.png" alt="shot"> after.',
    'Before\n\n<div markdown="1">\n![shot](shot.png)\n</div>\n\nafter.',
)


@pytest.mark.parametrize("text", IMAGE_FORMS)
@pytest.mark.parametrize("render", [render_markdown, render_chat_assistant_html])
def test_generated_text_renders_without_images(render, text: str) -> None:
    # Materials and the setup chat.
    html = render(text)
    assert "<img" not in html
    assert "shot.png" not in html
    assert "Before" in html and "after" in html


@pytest.mark.parametrize("text", IMAGE_FORMS)
def test_docs_render_keeps_images(text: str) -> None:
    assert "<img" in render_markdown(text, source="usage/README.md")


def test_served_docs_render_markdown_inside_collapsible_sections() -> None:
    """A raw `<details>` block without markdown="1" is passed through as HTML:
    its backticks, lists and links show as literal text, and `<placeholder>`
    words are parsed as tags and vanish from the page."""
    from findajob.web.routes.docs import _PAGES

    docs_root = Path(__file__).resolve().parent.parent / "docs"
    for rel in sorted(set(_PAGES.values())):
        path = docs_root / rel
        if not path.is_file():
            continue
        rendered = render_markdown(path.read_text(encoding="utf-8"), source=rel)
        for body in re.findall(r"<details>(.*?)</details>", rendered, re.S):
            prose = re.sub(r"<(pre|code)>.*?</\1>", "", body, flags=re.S)
            assert "`" not in prose, f'{rel}: Markdown inside <details> is not rendered; add markdown="1"'
