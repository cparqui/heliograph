"""A build epic whose merge gate is approved and merged is closed, so the builds behind it start; and a campaign that
waits only on an unclosed epic says so."""
from __future__ import annotations

import json

import pytest

from campaign import config, guide, store
from campaign.driver import run_campaign, run_epic
from campaign.tick import tick
from campaign.types import Result

from fake_beads import FakeBeads

NOW = 1_800_000_000.0
PR = "https://github.com/acme/tool/pull/6"


def gh(state):
    return lambda args: json.dumps({"state": state})


def world(prs=(PR,), reason=None, kind="build"):
    """`b1` with its merge gate (`b1.3`) and integrate task, and `b2` waiting on it."""
    b = FakeBeads()
    for e, k in (("b1", kind), ("b2", "build")):
        b.epic(e, f"Build {e}", ["initiative:demo", f"kind:{k}"])
    b.depends("b2", "b1")
    b.child("b1.1", "b1", status="closed").child("b1.2", "b1")
    b.issues["b1.2"]["labels"] = ["role:integrator"]
    b.child("b1.3", "b1")
    b.issues["b1.3"].update(issue_type="gate", labels=["gate:build-to-deploy", "initiative:demo"], assignee="tai",
                            description="## What's being approved\n\nMerge " + " and ".join(prs))
    if reason:
        b.close("b1.3", reason)
        b.issues["b1.3"]["close_reason"] = reason
    return b


def states(b):
    return [b.issues[i]["status"] for i in ("b1.3", "b1.2", "b1")]


def approve(b, state="MERGED", closed=None):
    return guide.approve_merged_gates(b, gh(state), closed=closed)


def test_merging_closes_the_integrate_task_and_the_epic():
    b, closed = world(), []
    assert [g["id"] for g, _ in approve(b, closed=closed)] == ["b1.3"]
    assert states(b) == ["closed"] * 3
    assert [(g["id"], e) for g, e in closed] == [("b1.3", "b1")]


def test_nothing_closes_until_every_pr_of_the_gate_is_merged():
    b = world(prs=(PR, "https://github.com/acme/other/pull/2"), reason="approved: ok")
    guide.approve_merged_gates(b, lambda a: json.dumps({"state": "OPEN" if "2" in a else "MERGED"}))
    assert states(b) == ["closed", "open", "open"]
    approve(b)
    assert states(b) == ["closed"] * 3


def test_open_work_or_another_merge_gate_keeps_the_epic_open():
    for extra in ({"issue_type": "task"}, {"issue_type": "gate", "labels": ["gate:build-to-deploy"]}):
        b = world()
        b.child("b1.4", "b1").issues["b1.4"].update(extra)
        approve(b)
        assert states(b) == ["closed", "open", "open"]


def test_a_reopened_epic_is_not_closed_again():
    b = world()
    approve(b)
    b.issues["b1"]["status"] = "open"
    approve(b)
    assert b.issues["b1"]["status"] == "open"


def test_a_revise_close_leaves_the_epic_open():
    b = world(reason="revise: no")
    approve(b)
    assert b.issues["b1"]["status"] == "open"


def campaign(tmp_path):
    root = tmp_path / "campaigns"
    cdir = root / "c-1"
    items = [{"id": e, "kind": "build", "epic": e, "after": a, "work": 1.0} for e, a in (("b1", []), ("b2", ["b1"]))]
    store.save_campaign(cdir, {"id": "c-1", "items": items})
    store.save_state(cdir, {"status": "draft", "items": {}})
    store.approve(cdir, "tai", "t")
    return root, cdir


def run(tmp_path, b, state, **over):
    root, cdir = campaign(tmp_path)
    t = [NOW]
    ran, told = [], []

    def build(epic, ctx):
        ran.append(epic)
        return Result("done", "ok", artifacts=["gate:b1.3"], awaiting="b1.3") if epic == "b1" else Result("done", "ok")

    cfg = config.load(tmp_path, {"budget": {"gh": gh(state)}, "sync": {"enabled": False}, "wait_gate_h": 0.1,
                                 "report": {"notify_cmd": f"cat >> {tmp_path}/notes"}, **over})
    st = run_campaign(cdir, tmp_path, cfg, b, {"build": build}, now=lambda: t[0],
                      sleep=lambda s: t.__setitem__(0, t[0] + s))
    return root, cdir, st, ran


def test_running_campaign_starts_the_next_build_after_the_merge(tmp_path):
    b = world()
    _, _, st, ran = run(tmp_path, b, "MERGED")
    assert ran == ["b1", "b2"] and st["status"] == "done"
    assert b.issues["b1"]["status"] == "closed"


def test_campaign_waiting_only_on_an_unclosed_epic_says_so(tmp_path):
    b = world(reason="approved: ok")          # approved by hand, the PR not merged: nothing closes the epic
    root, cdir, st, ran = run(tmp_path, b, "OPEN")
    assert ran == ["b1"] and st["halted"]["reason"] == "awaiting human"
    todo = guide.build_todo(root, tmp_path, b, gh("OPEN"), "tai")
    (item,) = [i for i in todo.needs if i.kind == "unclosed"]
    assert item.ref == "b1" and "still open" in item.title and "br close b1" in "\n".join(item.steps)
    assert [e["kind"] for e in (json.loads(x) for x in (cdir / "decisions.jsonl").read_text().splitlines())
            if e.get("kind") == "awaiting_unclosed"] == ["awaiting_unclosed"]
    b.issues["b1"]["status"] = "closed"
    assert not [i for i in guide.build_todo(root, tmp_path, b, gh("OPEN"), "tai").needs if i.kind == "unclosed"]


def test_tick_closes_the_epic(tmp_path):
    b = world()
    cfg = config.load(tmp_path, {"initiative": "nothing", "budget": {"gh": gh("MERGED")}})
    notes = tick(tmp_path, cfg, b, NOW, spawn=lambda d: 1)
    assert states(b) == ["closed"] * 3 and "closed b1: gate b1.3 is merged" in notes


def test_run_epic_closes_the_epic(tmp_path):
    b = world()
    run_epic("b2", tmp_path / "campaigns", tmp_path, config.load(tmp_path, {"budget": {"gh": gh("MERGED")}}), b,
             {"build": lambda e, c: Result("done", "ok")}, probe=lambda: {})
    assert states(b) == ["closed"] * 3


def test_bot_refresh_closes_the_epic_of_a_gate_approved_earlier(tmp_path):
    from channels.bridge import Bridge
    from channels.base import FileChannel
    b = world(reason="approved: ok")
    bridge = Bridge(FileChannel(tmp_path / "out"), b, "tai", tmp_path / "state.json", tmp_path / "campaigns",
                    meta=tmp_path, gh=gh("MERGED"), now=lambda: NOW, initiatives=["demo"])
    woken = []
    bridge._wake = lambda gid=None, ref=None: woken.append(gid)
    bridge.approve_merged()
    assert b.issues["b1"]["status"] == "closed" and woken == ["b1.3"]


# -- features ---------------------------------------------------------------
def test_a_merged_feature_closes_its_final_integration_and_epic():
    b, closed = world(kind="feature"), []
    approve(b, closed=closed)
    assert states(b) == ["closed"] * 3 and [e for _, e in closed] == ["b1"]


@pytest.mark.parametrize("reason,state,extra", [
    ("revise: no", "MERGED", None),
    ("approved: ok", "OPEN", None),
    ("approved: ok", "MERGED", {"issue_type": "epic", "labels": ["kind:round"]}),
    ("approved: ok", "MERGED", {"issue_type": "task", "labels": ["role:engineer"]}),
    ("approved: ok", "MERGED", {"issue_type": "gate", "labels": ["gate:decision"]}),
])
def test_a_feature_that_is_not_finished_stays_open(reason, state, extra):
    b = world(reason=reason, kind="feature")
    if extra:
        b.child("b1.4", "b1").issues["b1.4"].update(extra)
    approve(b, state)
    assert states(b) == ["closed", "open", "open"]


def test_running_campaign_starts_the_build_behind_a_merged_feature(tmp_path):
    b = world(kind="feature")
    _, _, st, ran = run(tmp_path, b, "MERGED")
    assert ran == ["b1", "b2"] and st["status"] == "done" and b.issues["b1"]["status"] == "closed"


def test_campaign_waiting_on_an_unclosed_feature_says_so(tmp_path):
    b = world(reason="approved: ok", kind="feature")
    root, _, _, ran = run(tmp_path, b, "OPEN")
    (item,) = [i for i in guide.build_todo(root, tmp_path, b, gh("OPEN"), "tai").needs if i.kind == "unclosed"]
    assert ran == ["b1"] and item.ref == "b1" and "still open" in item.title
