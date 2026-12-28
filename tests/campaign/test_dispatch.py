"""dispatch.sh against a repo with many worktrees, and its report of unexpected exits."""
import os
import subprocess

import pytest

from test_feature_mode import ROOT, dispatch, git, needs_jq

SCRIPT = str(ROOT / "heliograph/skills/dispatch/dispatch.sh")


def rerun(tmp_path, meta, *args):
    """Run dispatch.sh again in the meta repo and stubs that `dispatch` set up."""
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "HELIOGRAPH_META_REPO": str(meta),
           "HELIOGRAPH_SYNC": "0"}
    return subprocess.run(["bash", SCRIPT, *args, "E1.1"], env=env, cwd=meta, capture_output=True, text=True)


@needs_jq
@pytest.mark.parametrize("action", ["revise", "resume"])
def test_dispatch_reuses_worktree_among_many(tmp_path, action):
    p, meta = dispatch(tmp_path, "plain")
    assert p.returncode == 0, p.stderr
    git(meta, "branch", "epic/E1")
    git(meta, "worktree", "add", "-q", "-b", "agent-ann/task-E1.1", str(meta / ".worktrees/meta/E1.1"), "epic/E1")
    # Listed after the task's worktree, and enough output that git is still writing once it has been found.
    for i in range(60):
        git(meta, "worktree", "add", "-q", "--detach", str(meta / f".worktrees/meta/z{i:02d}-{'x' * 100}"))
    for _ in range(5):
        p = rerun(tmp_path, meta, "--dry-run", "--action", action)
        assert p.returncode == 0, f"exit {p.returncode}: {p.stderr}"
        assert f"ACTION: {action}" in p.stdout


@needs_jq
def test_dispatch_reports_unexpected_exit(tmp_path):
    p, meta = dispatch(tmp_path, "plain")
    assert p.returncode == 0, p.stderr
    (tmp_path / "bin" / "jq").write_text("#!/bin/sh\nexit 7\n")
    (tmp_path / "bin" / "jq").chmod(0o755)
    p = rerun(tmp_path, meta)
    assert p.returncode == 7
    assert "dispatch.sh: ERROR: unexpected failure (exit 7) at line" in p.stderr
    assert "jq -nc" in p.stderr


def test_dispatch_expected_error_is_reported_once(tmp_path):
    p, meta = dispatch(tmp_path, "plain")
    p = rerun(tmp_path, meta, "--action", "nonsense")
    assert p.returncode == 1
    assert "invalid --action" in p.stderr and "unexpected failure" not in p.stderr


@needs_jq
def test_budget_resume_is_marked_in_the_audit_comment(tmp_path, monkeypatch):
    p, meta = dispatch(tmp_path, "plain")
    assert p.returncode == 0, p.stderr
    git(meta, "branch", "epic/E1")
    git(meta, "worktree", "add", "-q", "-b", "agent-ann/task-E1.1", str(meta / ".worktrees/meta/E1.1"), "epic/E1")
    br, said = tmp_path / "bin" / "br", tmp_path / "said"
    br.rename(tmp_path / "bin" / "br.real")
    br.write_text(f'#!/bin/sh\n[ "$1 $2" = "comments add" ] && echo "$@" >> {said}\nexec {br}.real "$@"\n')
    br.chmod(0o755)
    monkeypatch.setenv("HELIOGRAPH_BUDGET_RESUME", "1")
    p = rerun(tmp_path, meta, "--action", "resume", "--pm", "pm")
    assert p.returncode == 0, p.stderr
    assert "(budget resume)" in said.read_text()
