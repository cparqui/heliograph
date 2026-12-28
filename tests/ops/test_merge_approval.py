"""Merging a merge gate's PR(s) approves the gate; anything else leaves it alone."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "heliograph" / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "campaign"))

from fake_beads import FakeBeads  # noqa: E402

from campaign import config, driver, guide, tick  # noqa: E402
from campaign.types import Result  # noqa: E402
from ops import set_dry_run  # noqa: E402
from ops.gates import approve_merged, covered_prs  # noqa: E402

URL = "https://github.com/acme/app/pull/{}".format
APP, LIB = URL(1), "https://github.com/acme/lib/pull/2"


def world(desc=f"Merge PR {APP}", labels=("gate:build-to-deploy", "repo:app"), title="Gate: build-to-deploy", comments=()):
    b = FakeBeads()
    b.issues["g1"] = {"id": "g1", "title": title, "issue_type": "gate", "status": "open", "labels": list(labels),
                      "description": desc, "comments": [{"text": c} for c in comments], "dependent_count": 0}
    return b


def gh_of(**states):
    """gh fake: `gh_of(p1="MERGED")` -> PR 1 is merged. Unlisted PRs cannot be read."""
    calls = []

    def gh(args):
        calls.append(args)
        state = states.get(f"p{args[2]}")
        return None if state is None else json.dumps({"state": state})
    gh.calls = calls
    return gh


def closes(b):
    return [c for c in b.calls if c[0] == "close"]


def test_merged_pr_approves_with_its_url():
    b, gh = world(), gh_of(p1="MERGED")
    assert [g["id"] for g, _ in approve_merged(b, gh)] == ["g1"]
    assert b.issues["g1"]["close_reason"] == f"approved: merged PR {APP}"
    assert driver.gate_verdict(b, "g1")[0] == "approved"
    assert all(c[:2] == ["pr", "view"] for c in gh.calls)          # reads only: never merges
    assert approve_merged(b, gh) == [] and len(closes(b)) == 1


@pytest.mark.parametrize("state", ["OPEN", "CLOSED", None])
def test_open_closed_unmerged_or_unreadable_pr_leaves_the_gate(state):
    b = world()
    assert approve_merged(b, gh_of(p1=state)) == []
    assert b.issues["g1"]["status"] == "open" and not closes(b) and not b.issues["g1"]["comments"]


@pytest.mark.parametrize("second,approved", [("OPEN", False), ("CLOSED", False), ("MERGED", True)])
def test_several_prs_need_all_merged(second, approved):
    b = world(f"1. app: {APP}\n2. lib: {LIB}", ("gate:build-to-deploy", "repo:app", "repo:lib"))
    assert bool(approve_merged(b, gh_of(p1="MERGED", p2=second))) is approved
    if approved:
        assert b.issues["g1"]["close_reason"] == f"approved: merged PR {APP}, {LIB}"


def test_pr_recorded_in_a_comment_counts_but_mentions_do_not():
    b = world("Merge it. Merge after PR #7.", comments=[f"see https://github.com/acme/app/pull/9", f"PR app {APP}"])
    assert covered_prs(b.issues["g1"]) == [("acme/app", "1")]


@pytest.mark.parametrize("kw", [
    {"desc": "no link"},
    {"labels": ("gate:build-to-deploy", "repo:app", "repo:lib")},       # a repo with no PR recorded
    {"title": "Gate: build-to-deploy (app PR #5)"},                     # the gate's own PR has no URL
    {"labels": ("gate:charter", "repo:app")},
])
def test_unclear_coverage_and_other_gates_are_left(kw):
    b = world(**kw)
    assert approve_merged(b, gh_of(p1="MERGED")) == [] and b.issues["g1"]["status"] == "open"


def test_blocked_gate_stays_open_and_dry_run_changes_nothing(monkeypatch):
    b = world()
    b.issues["x"] = {"id": "x", "status": "open"}
    b.depends("g1", "x")
    assert approve_merged(b, gh_of(p1="MERGED")) == [] and b.issues["g1"]["status"] == "open"
    b = world()
    monkeypatch.setenv("HELIOGRAPH_DRY_RUN", "0")
    set_dry_run(True)
    assert approve_merged(b, gh_of(p1="MERGED")) == [] and not closes(b)


def test_run_epic_approves_before_running(tmp_path, monkeypatch):
    b = world().epic("e1", labels=["kind:build"])
    monkeypatch.setattr(guide, "default_gh", gh_of(p1="MERGED"))
    seen = []

    def handler(epic, ctx):
        seen.append(b.issues["g1"]["status"])
        return Result("done", "ok")
    driver.run_epic("e1", tmp_path / "campaigns", tmp_path, config.load(tmp_path), b, {"build": handler},
                    probe=lambda: {})
    assert seen == ["closed"]


def test_tick_and_todo_approve_with_no_run_live(tmp_path, monkeypatch):
    monkeypatch.setattr(guide, "default_gh", gh_of(p1="MERGED"))
    b = world(labels=("gate:build-to-deploy", "initiative:x"))
    notes = tick.tick(tmp_path, config.load(tmp_path, {"initiative": "x"}), b, 0.0, spawn=lambda cdir: 1)
    assert f"gate g1 approved: merged PR {APP}" in notes
    b = world(labels=("gate:build-to-deploy", "initiative:x"))
    assert guide.approve_merged_gates(b, initiatives=["y"]) == []
    assert guide.approve_merged_gates(b, initiatives=["x"])
