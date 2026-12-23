"""The approved charter commit reaches the series branch."""
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "heliograph" / "lib"))
from experiment import driver as xd  # noqa: E402

D = "workflows/experiment/series/s1"


def git(lab, *a):
    return subprocess.run(["git", "-C", str(lab), *a], capture_output=True, text=True, check=True).stdout.strip()


def put(lab, rel, text):
    (lab / rel).parent.mkdir(parents=True, exist_ok=True)
    (lab / rel).write_text(text)


@pytest.fixture
def lab(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.email", "t@example.com")
    git(tmp_path, "config", "user.name", "t")
    put(tmp_path, "README", "x")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "init")
    git(tmp_path, "checkout", "-q", "-b", "charter/s1")
    put(tmp_path, f"{D}/goals.yaml", "approved")
    put(tmp_path, f"{D}/protected/score.py", "scorer")
    put(tmp_path, "outside.txt", "not part of the series")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "charter")
    git(tmp_path, "checkout", "-q", "-b", "exp/s1", "main")
    return tmp_path


def test_brings_only_the_approved_series_files_once(lab):
    sha = git(lab, "rev-parse", "charter/s1")
    git(lab, "checkout", "-q", "charter/s1")        # a later, unapproved commit must not come along
    put(lab, f"{D}/goals.yaml", "unapproved")
    git(lab, "commit", "-qam", "later")
    git(lab, "checkout", "-q", "exp/s1")
    s = xd.Series(lab, "s1", "exp/s1")
    assert xd.apply_charter(s, sha)
    assert s.goals_file.read_text() == "approved" and (s.dir / "protected/score.py").read_text() == "scorer"
    assert not (lab / "outside.txt").exists() and not git(lab, "status", "--porcelain")
    put(lab, f"{D}/goals.yaml", "owner edit")
    git(lab, "commit", "-qam", "edit")
    assert not xd.apply_charter(s, sha) and s.goals_file.read_text() == "owner edit"


@pytest.mark.parametrize("commit", [True, False])
def test_conflict_or_dirty_tree_changes_nothing(lab, commit):
    put(lab, f"{D}/goals.yaml" if commit else "README", "mine")
    if commit:
        git(lab, "add", "-A")
        git(lab, "commit", "-qm", "mine")
    head = git(lab, "rev-parse", "HEAD")
    with pytest.raises(xd.Refused, match="conflicts" if commit else "uncommitted"):
        xd.apply_charter(xd.Series(lab, "s1", "exp/s1"), git(lab, "rev-parse", "charter/s1"))
    assert git(lab, "rev-parse", "HEAD") == head and not (lab / D / "protected").exists()
