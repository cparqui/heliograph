"""kind:feature handler: charter validation, gate:charter and hash checks."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from campaign import charter as fc
from campaign import config
from campaign.handlers import REGISTRY
from campaign.handlers import feature as h
from campaign.types import Result
from fakes import World

TEMPLATE = Path(h.__file__).resolve().parents[1] / "feature_charter_template"
SANDBOX = "default: default\nprofiles:\n  default: {image: 'python:3.12'}\n"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def commit_sandbox(repo, text):
    (repo / ".heliograph").mkdir(exist_ok=True)
    (repo / ".heliograph" / "sandbox.yaml").write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "sandbox")


@pytest.fixture
def w(tmp_path):
    w = World(tmp_path)
    (w.meta / ".claude" / "agents" / "rae").mkdir(parents=True)
    (w.meta / ".claude" / "agents" / "rae" / "roles.yaml").write_text("roles:\n  - name: researcher\n")
    (w.meta / ".claude" / "roles" / "researcher.yaml").write_text("tools: [Bash]\n")
    w.repo = w.meta / "service-a"
    subprocess.run(["git", "init", "-q", "-b", "main", str(w.repo)], check=True)
    commit_sandbox(w.repo, SANDBOX)
    w.task("E1.1", assignee="rae", labels=["role:researcher"])
    w.plans["E1.1"] = [World.ready(), World.ready()]
    w.dir = w.meta / "features" / "E1"
    shutil.copytree(TEMPLATE, w.dir)
    return w


def run(w, **kw):
    return h.run("E1", w.ctx(budget={"gate_assignee": "tai", "pm_identity": "pm1"}, **kw))


def gates(w):
    return [i for i in w.issues.values() if i["issue_type"] == "gate"]


def close(w, reason):
    g = [g for g in gates(w) if g["status"] == "open"][0]
    g.update(status="closed", close_reason=reason)
    return g


def test_feature_kind_is_pulled_and_routed():
    assert "feature" in config.load(Path("/nonexistent"), {"initiative": "x"})["kinds"]
    assert REGISTRY["feature"] is h.run


def test_drafts_files_gate_and_waits(w):
    r = run(w)
    (g,) = gates(w)
    assert w.dispatched() == ["E1.1"] and "gate:charter" in g["labels"] and g["assignee"] == "tai"
    assert "Charter hashes: " in g["description"]
    assert r.status == "parked" and r.retry and g["id"] in r.reason
    assert run(w).retry and len(gates(w)) == 1 and w.dispatched() == ["E1.1"]


def test_invalid_charter_files_no_gate_until_fixed(w):
    good = (w.dir / "charter.yaml").read_text()
    (w.dir / "charter.yaml").write_text("goal: x\n")
    r = run(w)
    assert r.status == "parked" and "missing keys" in r.reason and not gates(w)
    (w.dir / "charter.yaml").write_text(good)
    assert run(w).retry and len(gates(w)) == 1


@pytest.mark.parametrize("key,value,why", [
    ("repos", {"nope": {"sandbox": "default"}}, "not a git repo"),
    ("repos", {"service-a": {"sandbox": "vm"}}, "unknown profile"),
    ("acceptance", [{"id": "A1", "behaviour": "b", "check": "charter.yaml"}], "under protected/"),
    ("stop", {"max_rounds": 0, "plateau_rounds": 1, "quiet_rounds": 1}, "positive"),
    ("surprise", 1, "unknown keys"),
])
def test_validation_errors(w, key, value, why):
    doc = yaml.safe_load((w.dir / "charter.yaml").read_text())
    doc[key] = value
    (w.dir / "charter.yaml").write_text(yaml.safe_dump(doc))
    with pytest.raises(fc.CharterError, match=why):
        fc.validate(w.dir, w.meta)


def test_symlink_in_protected_refused(w):
    (w.dir / "protected" / "link").symlink_to(w.dir / "charter.yaml")
    with pytest.raises(fc.CharterError, match="symlink"):
        fc.validate(w.dir, w.meta)


def test_approved_records_hashes_and_creates_branch(w, monkeypatch):
    monkeypatch.setattr(h.build, "run", lambda epic, ctx: Result("parked", "stub", "build stub"))
    run(w)
    g = close(w, "approved: ok")
    r = run(w)
    state = json.loads((w.dir / "state.json").read_text())["charter"]
    assert state == {"gate": g["id"], "hashes": fc.hashes(w.dir, w.meta)}
    assert set(state["hashes"]) == {"charter.yaml", "protected/cases/a1.sh", "sandbox:service-a"}
    assert git(w.repo, "rev-parse", "feature/E1") == git(w.repo, "rev-parse", "main")
    assert r.status == "parked" and r.reason == "build stub"  # on to the build loop (test_feature_loop.py)


@pytest.mark.parametrize("what", ["charter", "protected", "added", "sandbox"])
@pytest.mark.parametrize("when", ["before_approval", "after_approval"])
def test_any_later_change_is_refused(w, what, when):
    run(w)
    if when == "after_approval":
        close(w, "approved: ok")
        run(w)
    if what == "sandbox":
        commit_sandbox(w.repo, SANDBOX + "# looser\n")
    else:
        rel = {"charter": "charter.yaml", "protected": "protected/cases/a1.sh", "added": "protected/new"}[what]
        with (w.dir / rel).open("a") as f:
            f.write("# changed\n")
    if when == "before_approval":
        close(w, "approved: ok")
    r = run(w)
    assert r.status == "parked" and not r.retry and "charter changed" in r.reason


def test_hand_filed_gate_without_hashes_is_refused(w):
    run(w)
    close(w, "approved: ok")["description"] = ""
    assert "no charter hashes" in run(w).reason and not (w.dir / "state.json").exists()


def test_revise_redispatches_once(w):
    run(w)
    close(w, "revise: add a case")
    r = run(w)
    assert [c[2] for c in w.calls if c[0] == "dispatch"] == ["start", "revise"] and r.retry and len(gates(w)) == 2
    close(w, "revise: again")
    r = run(w)
    assert r.status == "parked" and not r.retry and len(w.dispatched()) == 2


def test_revised_draft_fixed_after_failing_validation(w):
    run(w)
    close(w, "revise: add a case")
    good = (w.dir / "charter.yaml").read_text()
    (w.dir / "charter.yaml").write_text("goal: x\n")
    assert "invalid charter" in run(w).reason
    (w.dir / "charter.yaml").write_text(good)
    assert run(w).retry and len(gates(w)) == 2 and len(w.dispatched()) == 2


def test_dry_run_changes_nothing(w):
    r = run(w, dry_run=True)
    assert r.status == "done" and not gates(w) and not w.dispatched()
