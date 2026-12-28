import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from campaign.epic import branching
from campaign.handlers import build
from fakes import World

ROOT = Path(__file__).resolve().parents[2]
needs_jq = pytest.mark.skipif(not shutil.which("jq"), reason="dispatch.sh and run_worker.sh need jq")
FEATURE = "```campaign\nbase: feature/f1\nmode: feature\n```"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def make_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "commit", "-q", "--allow-empty", "-m", "c0")
    return path


def test_branching_settings():
    assert branching(None) == (None, False)
    assert branching("```campaign\ncost: {build_h: 2}\n```") == (None, False)
    assert branching("```campaign\nbase: release/1\n```") == ("release/1", False)
    assert branching(FEATURE) == ("feature/f1", True)
    assert branching("```campaign\ncost: [\n```") == (None, False)      # broken, but sets neither


@pytest.mark.parametrize("body", ["mode: feature", "base: main\nmode: feature", "base: f\nmode: other",
                                  "base: -x", "base: origin/x", "base: a b", "base: f\ncost: ["])
def test_branching_rejects(body):
    with pytest.raises(ValueError):
        branching(f"```campaign\n{body}\n```")


# -- build handler -----------------------------------------------------------
def finished_world(tmp_path, merged):
    w = World(tmp_path)
    w.issues["E1"]["description"] = FEATURE
    repo = make_repo(w.meta / "heliograph")
    git(repo, "branch", "feature/f1")
    git(repo, "checkout", "-q", "-b", "epic/E1")
    git(repo, "commit", "-q", "--allow-empty", "-m", "work")
    if merged:
        git(repo, "checkout", "-q", "feature/f1")
        git(repo, "merge", "-q", "--no-ff", "-m", "m", "epic/E1")
    w.task("E1.1", status="closed", labels=["repo:heliograph"])
    w.task("E1.9", assignee="ivy", status="closed")
    return w


def test_feature_epic_done_without_pr_or_gate(tmp_path):
    w = finished_world(tmp_path, merged=True)
    r = build.run("E1", w.ctx(awaiting_ok=True))
    assert r.status == "done" and r.awaiting is None and w.created == []
    assert r.artifacts == ["branch:epic/E1", "base:feature/f1"]


def test_feature_epic_not_merged_parks(tmp_path):
    w = finished_world(tmp_path, merged=False)
    r = build.run("E1", w.ctx())
    assert r.status == "parked" and "not merged into feature/f1" in r.reason and w.created == []


def test_invalid_setting_parks_before_dispatch(tmp_path):
    w = World(tmp_path)
    w.issues["E1"]["description"] = "```campaign\nmode: feature\n```"
    w.task("E1.1")
    r = build.run("E1", w.ctx())
    assert r.status == "parked" and "invalid campaign block" in r.reason and w.dispatched() == []


# -- dispatch.sh -------------------------------------------------------------
def dispatch(tmp_path, description, role="engineer", dry=True, base=True):
    """Run the real dispatch.sh in a throwaway meta repo with stub br/curl/claude."""
    meta = make_repo(tmp_path / "meta")
    if base:
        git(meta, "checkout", "-q", "-b", "feature/f1")
        git(meta, "commit", "-q", "--allow-empty", "-m", "on feature")
        git(meta, "checkout", "-q", "main")
    (meta / ".claude" / "roles").mkdir(parents=True)
    (meta / ".claude" / "roles" / f"{role}.yaml").write_text("tools: [Bash]\n")
    who = meta / ".claude" / "agents" / "ann"
    who.mkdir(parents=True)
    (who / "identity.md").write_text("ann\n")
    (who / "roles.yaml").write_text(f"roles:\n  - name: {role}\n")
    issues = {"E1": {"id": "E1", "description": description, "labels": ["initiative:demo"]},
              "E1.1": {"id": "E1.1", "title": "t", "status": "open", "assignee": "ann", "parent": "E1"}}
    for name, value in issues.items():
        (tmp_path / f"{name}.json").write_text(json.dumps([value]))
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    banks = json.dumps({"banks": [{"bank_id": "ann::meta"}]})
    stubs = {"br": f'[ "$1" = show ] && cat "{tmp_path}/$2.json"; exit 0',
             "curl": f"printf '%s\\n__HTTP_STATUS__:200' '{banks}'",
             "claude": "exit 0"}
    for name, body in stubs.items():
        (bin_ / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin_ / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "HELIOGRAPH_META_REPO": str(meta),
           "HELIOGRAPH_SYNC": "0"}
    cmd = ["bash", str(ROOT / "heliograph/skills/dispatch/dispatch.sh"), *(["--dry-run"] if dry else []), "E1.1"]
    return subprocess.run(cmd, env=env, cwd=meta, capture_output=True, text=True), meta


@needs_jq
def test_dispatch_default_base_unchanged(tmp_path):
    p, _ = dispatch(tmp_path, "plain", role="integrator")
    assert p.returncode == 0, p.stderr
    assert "off main" in p.stderr
    assert "BASE_BRANCH" not in p.stdout and "MODE:" not in p.stdout and "Feature mode" not in p.stdout


@needs_jq
@pytest.mark.parametrize("role", ["engineer", "integrator"])
def test_dispatch_feature_envelope(tmp_path, role):
    p, _ = dispatch(tmp_path, FEATURE, role=role)
    assert p.returncode == 0, p.stderr
    assert "off feature/f1" in p.stderr
    assert "BASE_BRANCH: feature/f1\nMODE: feature\n" in p.stdout
    assert "Do NOT open a pull request" in p.stdout
    assert ("git merge --no-ff epic/E1" in p.stdout) == (role == "integrator")


def test_dispatch_cuts_epic_branch_from_base(tmp_path):
    if not subprocess.run("command -v jq && command -v setsid", shell=True, capture_output=True).returncode == 0:
        pytest.skip("needs jq and setsid")
    p, meta = dispatch(tmp_path, FEATURE, dry=False)
    assert p.returncode == 0, p.stderr
    assert git(meta, "rev-parse", "epic/E1") == git(meta, "rev-parse", "feature/f1") != git(meta, "rev-parse", "main")


@pytest.mark.parametrize("description,base", [(FEATURE, False), ("```campaign\nmode: feature\n```", True)])
def test_dispatch_refuses_bad_base(tmp_path, description, base):
    p, meta = dispatch(tmp_path, description, base=base)
    assert p.returncode != 0 and "base" in p.stderr
