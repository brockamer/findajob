from findajob.version import is_newer, version_tuple


def test_version_tuple_parses_and_strips_v():
    assert version_tuple("0.33.0") == (0, 33, 0)
    assert version_tuple("v0.33.0") == (0, 33, 0)


def test_version_tuple_none_on_garbage():
    assert version_tuple("unknown") is None
    assert version_tuple("0.33.0-rc1") is None
    assert version_tuple("") is None


def test_is_newer_true_only_when_strictly_greater():
    assert is_newer("0.34.0", "0.33.0") is True
    assert is_newer("0.33.1", "0.33.0") is True
    assert is_newer("0.33.0", "0.33.0") is False
    assert is_newer("0.32.0", "0.33.0") is False


def test_is_newer_failclosed_on_unparseable():
    assert is_newer("unknown", "0.33.0") is False
    assert is_newer("0.34.0", "unknown") is False


def test_is_newer_handles_differing_segment_counts():
    # padding: (0,33) vs (0,33,0) must be equal, not "newer"
    assert is_newer("0.33", "0.33.0") is False
    assert is_newer("0.33.0", "0.33") is False


def test_findajob_version_reads_image_root_not_base(tmp_path):
    """#1061: CHANGELOG.md is image-bundled, so the version comes from IMAGE_ROOT.

    The image bakes CHANGELOG.md at /app (IMAGE_ROOT); a JSP_BASE state root
    has none. Run in a fresh interpreter (as test_paths_image_root does) with
    JSP_BASE on an empty dir: the lookup must still find the real version.
    """
    import os
    import re
    import subprocess
    import sys
    from pathlib import Path

    changelog = Path(__file__).resolve().parents[1] / "CHANGELOG.md"
    expected = next(
        m.group(1) for m in (re.match(r"## \[(\d[^\]]*)\]", ln) for ln in changelog.read_text().splitlines()) if m
    )
    state = tmp_path / "state"
    state.mkdir()

    out = subprocess.run(
        [sys.executable, "-c", "from findajob.version import findajob_version; print(findajob_version())"],
        env={**os.environ, "JSP_BASE": str(state)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == expected
    assert version_tuple(out.stdout.strip()) is not None
