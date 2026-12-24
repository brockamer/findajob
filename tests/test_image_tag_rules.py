"""Tag rules for the GHCR image (#1378), driven through the real bash helper."""

import os
import re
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


@pytest.mark.parametrize(
    ("tag", "plain"),
    [("v0.39.1", True), ("v10.0.0", True), ("v1.0.0-rc1", False), ("v1.2.3.4", False), ("vx.y.z", False)],
)
def test_is_plain_separates_releases_from_pre_releases(tag, plain):
    assert (run(["is-plain", tag]).returncode == 0) is plain


# The workflows are YAML around the script; these guards pin the parts of them
# that the script tests cannot reach.
WORKFLOWS = SCRIPT.parent.parent / "workflows"


def _steps(name):
    import yaml

    doc = yaml.safe_load((WORKFLOWS / name).read_text())
    return [step for job in doc["jobs"].values() for step in job["steps"]]


LATEST = re.compile(r":latest\b")  # any spelling of a :latest reference


def _code(run):
    """A run block without its comment lines, so prose about :latest is ignored."""
    return "\n".join(line for line in run.splitlines() if not line.lstrip().startswith("#"))


def test_main_pushes_publish_edge_and_never_latest():
    compute = _code(next(s for s in _steps("build-image.yml") if s.get("id") == "tags")["run"])
    main_branch = compute.split("refs/heads/main ]]; then", 1)[1].split("elif", 1)[0]
    assert "${IMAGE}:edge" in main_branch
    assert not LATEST.search(compute)


def test_only_the_move_step_publishes_latest_and_it_asks_the_script():
    steps = _steps("build-image.yml")
    writers = [s.get("name") for s in steps if LATEST.search(_code(s.get("run", "")))]
    assert writers == ["Move :latest"]
    move = _code(next(s for s in steps if s.get("name") == "Move :latest")["run"])
    assert "set -eo pipefail" in move
    # The script decides from the remote tag list, piped straight in.
    assert re.search(
        r"git ls-remote --tags --refs origin 'v\*' \\\n\s*\| sed [^\n]*\\\n"
        r"\s*\| bash \.github/scripts/image_tags\.sh latest-decision ",
        move,
    )
    # The one copy to :latest sits directly under the "yes" gate.
    assert move.count("imagetools create") == 1
    assert re.search(
        r'if \[\[ "\$\{DECISION\}" == yes:\* \]\]; then\n'
        r'\s*docker buildx imagetools create -t "\$\{IMAGE\}:latest" "\$\{IMAGE\}:\$\{VERSION\}"\n',
        move,
    )


def test_move_runs_after_the_push_and_only_for_a_tag_build():
    steps = _steps("build-image.yml")
    names = [s.get("name") for s in steps]
    assert names.index("Move :latest") > names.index("Build and push")
    move = steps[names.index("Move :latest")]
    assert "steps.tags.outputs.version != ''" in move["if"]
    assert "env.IS_FORK_PR != 'true'" in move["if"]


def test_a_release_build_skips_the_cache_and_other_builds_do_not():
    """With a cached `apt-get` step, a release could ship old Debian packages (#1593)."""
    build = next(s for s in _steps("build-image.yml") if s.get("name") == "Build and push")
    assert build["with"]["no-cache"] == "${{ startsWith(github.ref, 'refs/tags/v') }}"


def test_the_ci_smoke_build_does_not_write_the_shared_cache():
    """It builds amd64 only and finishes last, so its write would drop the arm64 cache (#1593)."""
    build = next(s for s in _steps("ci.yml") if s.get("name") == "Build image (no push)")
    assert build["with"]["cache-from"] == "type=gha"
    assert "cache-to" not in build["with"]


def test_no_build_step_comes_after_the_build_sha():
    """It differs in every build, so a `RUN` after it would run again each time (#1593)."""
    dockerfile = (Path(__file__).parent.parent / "Dockerfile").read_text()
    assert dockerfile.count("ARG BUILD_SHA") == 1
    after = dockerfile.split("ARG BUILD_SHA", 1)[1]
    assert "FINDAJOB_BUILD_SHA=${BUILD_SHA}" in after
    assert not re.search(r"^(RUN|COPY|ADD) ", after, re.MULTILINE)


def test_retag_workflow_validates_with_the_script():
    runs = " ".join(s.get("run", "") for s in _steps("retag-latest.yml"))
    assert "image_tags.sh validate-retag" in runs


@pytest.mark.parametrize("name", ["build-image.yml", "retag-latest.yml"])
def test_no_run_block_interpolates_workflow_inputs(name):
    for step in _steps(name):
        body = step.get("run", "")
        assert "${{ inputs." not in body
        assert "${{ github.event.inputs." not in body
