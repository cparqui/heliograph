import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1] / "heliograph" / "lib"
sys.path.insert(0, str(LIB))
import clean  # noqa: E402


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.delenv(clean.LOG_ENV, raising=False)
    r = tmp_path / "lab"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "t@example.com")
    git(r, "config", "user.name", "t")
    (r / "pyproject.toml").write_text("a\n")
    (r / ".gitignore").write_text("*.log\n")
    git(r, "add", "-A")
    git(r, "commit", "-qm", "init")
    return r


def status(r):
    return git(r, "status", "--porcelain")


def rescued(r, path):
    name = git(r, "for-each-ref", "--format=%(refname)", "refs/heads/rescue").split()[0]
    return git(r, "show", f"{name}:{path}")


@pytest.mark.parametrize("error", [None, RuntimeError, subprocess.TimeoutExpired("x", 1)])
def test_leftovers_are_rescued_and_ignored_files_stay(repo, error):
    said = []
    try:
        with clean.guard([repo], "step", said.append):
            (repo / "pyproject.toml").write_text("torch\n")
            (repo / "docs").mkdir()
            (repo / "docs" / "e0.md").write_text("notes\n")
            (repo / "run.log").write_text("ignored\n")
            if error:
                raise error if isinstance(error, Exception) else error("boom")
    except (RuntimeError, subprocess.TimeoutExpired):
        pass
    assert status(repo) == "" and not (repo / "docs").exists()
    assert (repo / "run.log").exists()
    assert rescued(repo, "pyproject.toml") == "torch\n" and rescued(repo, "docs/e0.md") == "notes\n"
    assert git(repo, "log", "--format=%s", "main").strip() == "init"
    assert "Left by this step: docs/e0.md, pyproject.toml." in said[0]


def test_dirty_before_is_reported_as_such_and_staged_content_is_kept(repo):
    (repo / "pyproject.toml").write_text("staged\n")
    git(repo, "add", "pyproject.toml")
    (repo / "pyproject.toml").write_text("working\n")
    said = []
    with clean.guard([repo], "step", said.append):
        (repo / "new.txt").write_text("n\n")
    assert "Already uncommitted before this step: pyproject.toml." in said[0]
    assert "Left by this step: new.txt." in said[0]
    assert status(repo) == ""
    assert rescued(repo, "pyproject.toml") == "working\n"
    name = git(repo, "for-each-ref", "--format=%(refname)", "refs/heads/rescue").split()[0]
    assert git(repo, "show", f"{name}~1:pyproject.toml") == "staged\n"


def test_failed_switch_and_switch_back(repo):
    git(repo, "branch", "other")
    git(repo, "checkout", "-q", "other")
    (repo / "pyproject.toml").write_text("other\n")
    git(repo, "commit", "-qam", "other")
    git(repo, "checkout", "-q", "main")
    said = []
    with clean.guard([repo], "switch", said.append):
        (repo / "pyproject.toml").write_text("blocking\n")
        with pytest.raises(subprocess.CalledProcessError):
            git(repo, "checkout", "-q", "other")
    git(repo, "checkout", "-q", "other")  # no longer blocked
    git(repo, "checkout", "-q", "main")
    with clean.guard([repo], "step", said.append):
        git(repo, "checkout", "-q", "other")
    assert git(repo, "branch", "--show-current").strip() == "main"
    assert "switched back to main" in said[-1]


def test_own_files_are_committed_off_main_and_nested_guards_clean(repo):
    git(repo, "checkout", "-qb", "series")
    said = []
    with clean.guard([repo], "outer", said.append):
        with clean.guard([repo], "inner", said.append, own=("docs",)):
            (repo / "docs").mkdir()
            (repo / "docs" / "log.md").write_text("x\n")
    assert said == [] and status(repo) == ""
    assert git(repo, "show", "series:docs/log.md") == "x\n"


def test_cleanup_waits_for_another_live_step_and_is_logged(repo, tmp_path, monkeypatch):
    log = tmp_path / "cleanups.jsonl"
    monkeypatch.setenv(clean.LOG_ENV, str(log))
    other = subprocess.Popen(["sleep", "30"])
    try:
        theirs = clean.snapshot(repo, pid=other.pid)
        mine = clean.snapshot(repo)
        (repo / "wip.txt").write_text("x\n")
        assert clean.restore(mine, "mine") is None and (repo / "wip.txt").exists()
    finally:
        other.kill()
        other.wait()
    assert "wip.txt" in clean.restore(theirs, "theirs")
    assert json.loads(log.read_text())["label"] == "theirs"


def test_run_worker_cleans_after_a_failing_worker(repo, tmp_path):
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "claude").write_text(f"#!/bin/sh\necho x > '{repo}/left.txt'\nexit 1\n")
    (fake / "claude").chmod(0o755)
    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}", "HELIOGRAPH_CLEAN_REPOS": str(repo),
           "HELIOGRAPH_BUDGET_WAIT": "0"}
    for k in ("HELIOGRAPH_TASK_ID", "HELIOGRAPH_REAP", clean.LOG_ENV):
        env.pop(k, None)
    script = LIB.parent / "skills" / "dispatch" / "run_worker.sh"
    log = tmp_path / "w.log"
    p = subprocess.run(["bash", str(script), str(tmp_path / "w.result.json"), str(log)], env=env, timeout=60)
    assert p.returncode == 1
    assert status(repo) == "" and rescued(repo, "left.txt") == "x\n"
    assert "left.txt" in log.read_text()
