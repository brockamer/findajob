"""The "Action required" list of a release page (#1434), driven through the real bash helper."""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".github" / "scripts" / "action_required.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "create-release.yml"


class Repo:
    """A throwaway git history. Each commit gets the date it is given."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(path),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str, day: int = 1) -> None:
        date = f"2026-01-{day:02d}T12:00:00Z"
        env = {**self.env, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
        subprocess.run(["git", *args], cwd=self.path, env=env, check=True, capture_output=True)

    def commit(self, subject: str, day: int) -> None:
        self.git("commit", "-q", "--allow-empty", "-m", subject, day=day)

    def listed(self, prev: str, current: str, *labelled: tuple[int, str]) -> list[str]:
        result = self.run(prev, current, "".join(f"{number}\t{title}\n" for number, title in labelled))
        assert result.returncode == 0, result.stderr
        return result.stdout.splitlines()

    def run(self, prev: str, current: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(SCRIPT), prev, current],
            cwd=self.path,
            env=self.env,
            input=stdin,
            capture_output=True,
            text=True,
            check=False,
        )


@pytest.fixture()
def repo(tmp_path: Path) -> Repo:
    """v0.1.0, then #10 on main, then v0.1.1 cut LATER on a maintenance branch, then #12 and v0.2.0."""
    repo = Repo(tmp_path)
    repo.commit("feat: first (#1)", day=1)
    repo.git("tag", "v0.1.0")
    repo.commit("feat: new column (#9) (#10)", day=2)
    repo.git("checkout", "-q", "-b", "release/0.1.x", "v0.1.0")
    repo.commit("fix: urgent (#11)", day=3)
    repo.git("tag", "v0.1.1")
    repo.git("checkout", "-q", "main")
    repo.commit("feat: new setting (#12)", day=4)
    repo.git("tag", "v0.2.0")
    return repo


LABELLED = ((12, "feat: new setting"), (11, "fix: urgent"), (10, "feat: new column"), (1, "feat: first"))


def test_a_pr_merged_before_a_maintenance_tag_is_listed(repo: Repo) -> None:
    assert repo.listed("v0.1.1", "v0.2.0", *LABELLED) == ["- #12 feat: new setting", "- #10 feat: new column"]


def test_a_maintenance_release_lists_only_its_own_prs(repo: Repo) -> None:
    assert repo.listed("v0.1.0", "v0.1.1", *LABELLED) == ["- #11 fix: urgent"]


def test_a_first_release_counts_the_whole_history(repo: Repo) -> None:
    assert repo.listed("", "v0.1.0", *LABELLED) == ["- #1 feat: first"]


def test_only_labelled_prs_are_listed(repo: Repo) -> None:
    assert repo.listed("v0.1.1", "v0.2.0", (12, "feat: new setting")) == ["- #12 feat: new setting"]
    assert repo.listed("v0.1.1", "v0.2.0") == []


def test_a_number_matches_whole_and_only_as_the_commits_own_pr(repo: Repo) -> None:
    repo.commit('Revert "feat: old (#7)" (#120)', day=5)
    repo.commit('Revert "feat: new setting (#12)"', day=6)
    repo.git("tag", "v0.3.0")
    assert repo.listed("v0.2.0", "v0.3.0", (7, "old"), (12, "new setting"), (20, "other")) == []
    assert repo.listed("v0.2.0", "v0.3.0", (120, "revert")) == ["- #120 revert"]


def test_a_merge_commit_counts(repo: Repo) -> None:
    repo.commit("Merge pull request #30 from someone/branch", day=5)
    repo.git("tag", "v0.3.0")
    assert repo.listed("v0.2.0", "v0.3.0", (30, "merged")) == ["- #30 merged"]


def test_a_title_is_printed_as_it_is(repo: Repo) -> None:
    title = r"feat: `$(touch pwned)` 100% \n *bold*"
    assert repo.listed("v0.1.1", "v0.2.0", (12, title)) == [f"- #12 {title}"]
    assert not (repo.path / "pwned").exists()


def test_an_unknown_tag_fails(repo: Repo) -> None:
    result = repo.run("v9.9.9", "v0.2.0", "12\tfeat\n")
    assert result.returncode != 0
    assert result.stdout == ""


def test_the_workflow_uses_the_script_and_no_date() -> None:
    text = WORKFLOW.read_text()
    assert 'action_required.sh "$PREV" "$CURRENT"' in text
    assert "merged:>" not in text
    assert "--label migration-required" in text
