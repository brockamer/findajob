"""Tag rules for the GHCR image (#1378), driven through the real bash helper."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / ".github" / "scripts" / "image_tags.sh"


def run(args, stdin="", env_extra=None):
    env = {"PATH": os.environ["PATH"], **(env_extra or {})}
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def decision(pushed, existing):
    result = run(["latest-decision", pushed], "\n".join(existing) + ("\n" if existing else ""))
    assert result.returncode == 0, result.stderr
    verdict, _, reason = result.stdout.strip().partition(": ")
    assert reason, result.stdout
    return verdict


def test_highest_tag_moves_latest():
    assert decision("v0.39.1", ["v0.38.0", "v0.39.0", "v0.39.1"]) == "yes"


def test_older_series_patch_does_not_move_latest():
    assert decision("v0.38.4", ["v0.38.3", "v0.38.4", "v0.39.1"]) == "no"


def test_first_ever_tag_moves_latest():
    assert decision("v0.1.0", []) == "yes"


def test_pushed_tag_counts_when_absent_from_the_list():
    assert decision("v0.2.0", ["v0.1.0"]) == "yes"


def test_repushed_highest_tag_moves_latest():
    assert decision("v0.39.1", ["v0.39.0", "v0.39.1"]) == "yes"


def test_release_candidate_never_moves_latest():
    assert decision("v0.40.0-rc1", ["v0.39.1", "v0.40.0-rc1"]) == "no"


def test_rc_tag_in_the_list_does_not_block_a_plain_release():
    assert decision("v0.39.2", ["v0.39.1", "v0.40.0-rc1"]) == "yes"


def test_multi_digit_versions_order_numerically():
    assert decision("v0.10.0", ["v0.9.0", "v0.10.0"]) == "yes"
    assert decision("v0.9.1", ["v0.9.1", "v0.10.0"]) == "no"


def test_decision_reason_names_the_higher_tag():
    result = run(["latest-decision", "v0.38.4"], "v0.39.1\n")
    assert "v0.39.1" in result.stdout


def test_unknown_subcommand_is_a_usage_error():
    result = run(["nope"])
    assert result.returncode == 2


TAGS = "v0.38.0\nv0.39.0\nv0.39.1\nv0.40.0-rc1\n"


def retag(tag, stdin=TAGS, inspect="true"):
    return run(
        ["validate-retag", tag],
        stdin,
        {"IMAGE_OWNER": "someowner", "IMAGE_INSPECT": inspect},
    )


def test_retag_accepts_an_older_release_whose_image_exists():
    result = retag("v0.38.0")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "bad",
    ["v0.40.0-rc1", "main", "v1.2", "latest", "v1.2.3; echo x", "", "v0.39.1\nv0.39.0"],
)
def test_retag_refuses_anything_but_a_plain_release_tag(bad):
    result = retag(bad)
    assert result.returncode != 0
    assert "refusing" in result.stderr


def test_retag_refuses_a_tag_not_in_the_repository():
    result = retag("v9.9.9")
    assert result.returncode != 0
    assert "no such tag" in result.stderr


def test_retag_refuses_when_the_image_is_missing():
    result = retag("v0.39.0", inspect="false")
    assert result.returncode != 0
    assert "no image" in result.stderr


def test_retag_checks_the_tag_shape_before_running_the_inspect_command(tmp_path):
    marker = tmp_path / "ran"
    result = retag("v1.2.3; echo x", inspect=f"touch {marker}")
    assert result.returncode != 0
    assert not marker.exists()


def test_retag_passes_the_full_image_reference_to_the_inspect_command(tmp_path):
    out = tmp_path / "args"
    fake = tmp_path / "fake_inspect.sh"
    fake.write_text(f'#!/usr/bin/env bash\necho "$1" > {out}\n')
    result = retag("v0.39.0", inspect=f"bash {fake}")
    assert result.returncode == 0, result.stderr
    assert out.read_text().strip() == "ghcr.io/someowner/findajob:v0.39.0"
