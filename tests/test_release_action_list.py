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

    def commit(self, subject: str, day: int) -> str:
        """Add a commit and return its id."""
        self.git("commit", "-q", "--allow-empty", "-m", subject, day=day)
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.path, env=self.env, check=True, capture_output=True
        )
        return head.stdout.decode().strip()

    def listed(self, prev: str, current: str, *labelled: tuple[str, int, str]) -> list[str]:
        result = self.run(
            prev, current, "".join(f"{commit}\t{number}\t{title}\n" for commit, number, title in labelled)
        )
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


Pr = tuple[str, int, str]


@pytest.fixture()
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


@pytest.fixture()
def prs(repo: Repo) -> list[Pr]:
    """v0.1.0, then #10 on main, then v0.1.1 cut LATER on a maintenance branch, then #12 and v0.2.0.

    The labelled PRs, newest first. The subject of #10 ends with its issue's number.
    """
    first = repo.commit("feat: first (#1)", day=1)
    repo.git("tag", "v0.1.0")
    column = repo.commit("feat: new column (#9)", day=2)
    repo.git("checkout", "-q", "-b", "release/0.1.x", "v0.1.0")
    urgent = repo.commit("fix: urgent (#11)", day=3)
    repo.git("tag", "v0.1.1")
    repo.git("checkout", "-q", "main")
    setting = repo.commit("feat: new setting (#12)", day=4)
    repo.git("tag", "v0.2.0")
    return [(setting, 12, "feat: new setting"), (urgent, 11, "fix: urgent"), (column, 10, "feat: new column")] + [
        (first, 1, "feat: first")
    ]


def test_a_pr_merged_before_a_maintenance_tag_is_listed(repo: Repo, prs: list[Pr]) -> None:
    assert repo.listed("v0.1.1", "v0.2.0", *prs) == ["- #12 feat: new setting", "- #10 feat: new column"]


def test_a_maintenance_release_lists_only_its_own_prs(repo: Repo, prs: list[Pr]) -> None:
    assert repo.listed("v0.1.0", "v0.1.1", *prs) == ["- #11 fix: urgent"]


def test_a_first_release_counts_the_whole_history(repo: Repo, prs: list[Pr]) -> None:
    assert repo.listed("", "v0.1.0", *prs) == ["- #1 feat: first"]


def test_no_labelled_pr_gives_an_empty_list(repo: Repo, prs: list[Pr]) -> None:
    assert repo.listed("v0.1.1", "v0.2.0") == []


def test_a_number_in_a_subject_lists_nothing(repo: Repo, prs: list[Pr]) -> None:
    """The subject of #10 names #9: a labelled PR #9 from another release is not in this one."""
    assert repo.listed("v0.1.1", "v0.2.0", ("0" * 40, 9, "old")) == []


def test_a_pr_without_a_known_commit_does_not_stop_the_others(repo: Repo, prs: list[Pr]) -> None:
    assert repo.listed("v0.1.1", "v0.2.0", ("unknown", 5, "odd"), prs[0]) == ["- #12 feat: new setting"]


def test_a_title_is_printed_as_it_is(repo: Repo, prs: list[Pr]) -> None:
    title = r"feat: `$(touch pwned)` 100% \n *bold*"
    assert repo.listed("v0.1.1", "v0.2.0", (prs[0][0], 12, title)) == [f"- #12 {title}"]
    assert not (repo.path / "pwned").exists()


def test_an_unknown_tag_fails(repo: Repo, prs: list[Pr]) -> None:
    result = repo.run("v9.9.9", "v0.2.0", f"{prs[0][0]}\t12\tfeat\n")
    assert result.returncode != 0
    assert result.stdout == ""


def test_the_workflow_uses_the_script_and_no_date() -> None:
    text = WORKFLOW.read_text()
    assert 'action_required.sh "$PREV" "$CURRENT"' in text
    assert "merged:>" not in text
    assert "--label migration-required" in text
    assert "mergeCommit" in text
