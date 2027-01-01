"""Plan stage: architect task, gate:plan, approval, and append-only campaign extension (fakes only)."""
from __future__ import annotations

import dataclasses
from pathlib import Path

import yaml

from campaign import config, store
from campaign.decisions import DecisionLog
from campaign.driver import run_campaign
from campaign.handlers import plan as h
from campaign.types import Result
from fakes import World


def setup(tmp_path, n_kids=2, weights=None):
    w = World(tmp_path)
    (w.meta / ".claude" / "roles" / "architect.yaml").write_text("tools: [Bash]\n")
    (w.meta / ".claude" / "agents" / "ada").mkdir(parents=True)
    (w.meta / ".claude" / "agents" / "ada" / "roles.yaml").write_text("roles:\n  - name: architect\n")
    e = w.issues["E1"]
    e["labels"] += ["kind:build", "needs:plan"]
    e["title"], e["description"] = "Phase epic", "Do the big thing."
    plan_file = w.meta / "designs" / "demo" / "E1-plan.md"

    def architect_done(world, tid):
        plan_file.parent.mkdir(parents=True, exist_ok=True)
        plan_file.write_text("# plan\n")
        for k in range(1, n_kids + 1):
            if f"C{k}" not in world.issues:
                world.add(f"C{k}", "epic", labels=["initiative:demo", "kind:build", "plan:E1", "repo:heliograph"])
                world.issues[f"C{k}"]["description"] = "```campaign\ncost: {build_h: %s}\n```" % (weights or 2)
                world.issues[f"C{k}"]["title"] = f"Child {k}"
        world.issues[tid]["status"] = "ready_for_merge"

    w.plans["G1"] = [(30, architect_done), (30, architect_done)]
    return w


def gates(w):
    return [i for i in w.issues.values() if i["issue_type"] == "gate"]


def run(w, **kw):
    return h.run("E1", w.ctx(awaiting_ok=True, **kw))


def test_dispatch_creates_architect_task_once(tmp_path):
    w = setup(tmp_path)
    r = run(w)
    (t,) = [i for i in w.issues.values() if "role:architect" in i["labels"]]
    assert t["assignee"] == "ada" and "phase:plan" in t["labels"] and w.parent[t["id"]] == "E1"
    assert w.dispatched() == [t["id"]]
    run(w)
    run(w)
    assert len([i for i in w.issues.values() if "role:architect" in i["labels"]]) == 1
    assert w.dispatched() == [t["id"]] and len(gates(w)) == 1
    create = next(c for c in w.created if "role:architect" in c[c.index("--labels") + 1])
    assert "Do the big thing." in create[create.index("--description") + 1]
    assert r.status == "done"


def test_plan_identity_config_overrides_default(tmp_path):
    w = setup(tmp_path)
    (w.meta / ".claude" / "agents" / "zed").mkdir(parents=True)
    (w.meta / ".claude" / "agents" / "zed" / "roles.yaml").write_text("roles:\n  - name: architect\n")
    w.plans["G1"] = []
    run(w, budget={"plan_identity": "zed"})
    assert w.issues["G1"]["assignee"] == "zed"


def test_gate_lists_children_cost_and_total(tmp_path):
    w = setup(tmp_path, weights=3)
    r = run(w)
    (g,) = gates(w)
    assert "gate:plan" in g["labels"] and g["assignee"] == "tai" and r.awaiting == g["id"]
    desc = next(c for c in w.created if "gate:plan" in c[c.index("--labels") + 1])
    desc = desc[desc.index("--description") + 1]
    assert "designs/demo/E1-plan.md" in desc and "C1 — Child 1" in desc and "C2 — Child 2" in desc
    assert "est. work 3" in desc and "total estimated work 6" in desc


def test_no_children_or_no_plan_file_parks(tmp_path):
    w = setup(tmp_path, n_kids=0)
    r = run(w)
    assert r.status == "parked" and "no child epics" in r.reason and not gates(w)


def test_approved_gate_removes_needs_plan(tmp_path):
    w = setup(tmp_path)
    run(w)
    (g,) = gates(w)
    g.update(status="closed", close_reason="approved: ship it")
    r = run(w)
    assert r.status == "done" and "needs:plan" not in w.issues["E1"]["labels"] and "plan:approved" in w.issues["E1"]["labels"]
    assert w.dispatched() == ["G1"]


def test_revise_redispatches_architect_once(tmp_path):
    w = setup(tmp_path)
    run(w)
    (g,) = gates(w)
    w.comment(g["id"], "tai", "revise: split C1")
    r = run(w)
    assert w.dispatched() == ["G1", "G1"] and len(gates(w)) == 2 and r.awaiting == "G3"
    assert g["status"] == "closed"
    assert any("revise: split C1" in c["text"] for c in w.issues["G1"]["comments"])
    w.comment("G3", "tai", "revise: more")
    r = run(w)
    assert r.status == "parked" and "revision limit" in r.reason and w.dispatched() == ["G1", "G1"]


# ---- campaign extension ----------------------------------------------------------------------
def cfg(**over):
    base = {"initiative": "demo", "campaign": {"max_items": 20, "max_work": 12}}
    return config.load(Path("/nonexistent"), {**base, **over})


def campaign(w, tmp_path):
    cdir = tmp_path / "campaigns" / "c-1"
    items = [
        {"id": "E1#plan", "kind": "plan", "stage": "plan", "epic": "E1", "after": [], "work": 1.0},
        {"id": "E1#plan-gate", "kind": "gate", "stage": "plan", "of": "E1#plan", "epic": "E1", "after": ["E1#plan"], "work": 0.0},
        {"id": "E1", "kind": "build", "epic": "E1", "after": ["E1#plan-gate"], "work": 1.0}]
    store.save_campaign(cdir, {"id": "c-1", "policy": "manual", "budget": {}, "items": items, "total_work": 2.0})
    store.save_state(cdir, {"status": "draft", "items": {}})
    store.approve(cdir, "me", "t")
    return cdir


def drive(w, cdir, over=None, build=None):
    def plan(e, ctx):
        return h.run(e, dataclasses.replace(ctx, dispatch=w.dispatch, sleep=w.sleep, now=w.now))
    ran = []

    def rec(e, ctx):
        ran.append(e)
        return Result("done", "ok")
    reg = {"plan": plan, "build": build or rec}
    return run_campaign(cdir, w.meta, cfg(**(over or {})), w.br, reg, now=w.now, sleep=w.sleep), ran


def approve_at(w, delay=200):
    def human(world, _):
        for g in gates(world):
            if g["status"] == "open":
                g.update(status="closed", close_reason="approved: go")
    w.events.append((w.t + delay, "human", human))


def test_approval_appends_children_and_records_the_extension(tmp_path):
    w = setup(tmp_path)
    cdir = campaign(w, tmp_path)
    approved_before = store.load_campaign(cdir)["approved"]["hash"]
    approve_at(w)
    st, ran = drive(w, cdir)
    camp = store.load_campaign(cdir)
    assert [i["id"] for i in camp["items"]][-2:] == ["C1", "C2"]
    assert "needs:plan" not in w.issues["E1"]["labels"] and "plan:approved" in w.issues["E1"]["labels"]
    assert camp["approved"]["hash"] == approved_before and store.is_approved(camp)
    (ext,) = camp["extensions"]
    assert ext["added"] == ["C1", "C2"] and ext["gate"] == "G2" and ext["prefix_hash"] == approved_before
    assert ext["hash"] == store.items_hash(camp["items"])
    ev = [e for e in DecisionLog(cdir).entries() if e.get("kind") == "campaign_extended"]
    assert len(ev) == 1 and ev[0]["authority"] == "G2" and ev[0]["added"] == ["C1", "C2"] and ev[0]["hash"] == ext["hash"]
    assert ran == ["E1", "C1", "C2"] and st["status"] == "done"


def test_approved_prefix_hash_unchanged_and_tampering_detected(tmp_path):
    w = setup(tmp_path)
    cdir = campaign(w, tmp_path)
    original = store.load_campaign(cdir)["items"]
    approve_at(w)
    drive(w, cdir)
    camp = store.load_campaign(cdir)
    assert store.items_hash(camp["items"][:3]) == camp["approved"]["hash"] and camp["items"][:3] == original
    camp["items"][0]["work"] = 9.0                       # editing the approved prefix breaks the chain
    assert not store.is_approved(camp)
    camp = store.load_campaign(cdir)
    camp["items"][-1]["work"] = 9.0                      # so does editing an extension
    assert not store.is_approved(camp)


def test_extension_over_the_cap_is_refused_with_a_reason(tmp_path):
    w = setup(tmp_path, weights=5)                       # children cost 5 each; campaign holds 2 already
    cdir = campaign(w, tmp_path)
    approve_at(w)
    st, ran = drive(w, cdir, {"extend_max_work": 6})
    camp = store.load_campaign(cdir)
    assert [i["id"] for i in camp["items"]] == ["E1#plan", "E1#plan-gate", "E1"] and not camp.get("extensions")
    assert store.is_approved(camp)
    (e,) = [e for e in DecisionLog(cdir).entries() if e.get("kind") == "extend_refused"]
    assert e["authority"] == "G2" and "extension cap" in e["rationale"] and "extend_max_work 6" in e["rationale"]
    assert ran == ["E1"] and "needs:plan" not in w.issues["E1"]["labels"]


def test_default_cap_is_twice_max_work(tmp_path):
    w = setup(tmp_path, weights=12)                      # cap 2 x 12 = 24: 2 + 12 fits one child, 2 + 24 does not
    cdir = campaign(w, tmp_path)
    approve_at(w)
    drive(w, cdir)
    assert [i["id"] for i in store.load_campaign(cdir)["items"]][3:] == ["C1"]


def test_outside_a_campaign_nothing_is_extended(tmp_path):
    w = setup(tmp_path)
    run(w)
    (g,) = gates(w)
    g.update(status="closed", close_reason="approved: ok")
    run(w)
    assert not (tmp_path / "campaigns").exists() and "plan:approved" in w.issues["E1"]["labels"]


def test_umbrella_is_done_when_children_are_closed(tmp_path):
    from campaign.handlers import build
    w = setup(tmp_path)
    run(w)
    w.issues["E1"]["labels"].remove("needs:plan")
    r = build.run("E1", w.ctx())
    assert r.status == "done" and "waiting for 2 of 2" in r.summary and r.artifacts == ["child:C1", "child:C2"]
    assert w.issues["E1"]["status"] == "open"
    w.issues["C1"]["status"] = w.issues["C2"]["status"] = "closed"
    r = build.run("E1", w.ctx())
    assert r.status == "done" and "all 2 child epic(s) closed" in r.summary and w.issues["E1"]["status"] == "closed"


def test_driver_waits_for_umbrella_children_then_closes_it(tmp_path):
    from campaign.handlers import build
    w = setup(tmp_path)
    cdir = campaign(w, tmp_path)
    approve_at(w)

    def umbrella_then_children(e, ctx):
        if e == "E1":
            return build.run(e, dataclasses.replace(ctx, dispatch=w.dispatch, sleep=w.sleep, now=w.now))
        w.issues[e]["status"] = "closed"
        return Result("done", "ok")
    st, _ = drive(w, cdir, build=umbrella_then_children)
    assert st["status"] == "done" and w.issues["E1"]["status"] == "closed"


def test_plan_stage_end_to_end_against_strict_br(tmp_path):
    """The fake rejects flags real br lacks (e.g. `create --design`), so this fails if plan.py regresses."""
    w = setup(tmp_path)
    cdir = campaign(w, tmp_path)
    approve_at(w)
    st, ran = drive(w, cdir)
    t = w.issues["G1"]                                    # plan task: created, then given its design
    assert t["status"] == "ready_for_merge" and t["design"].startswith("Done when designs/demo/E1-plan.md exists")
    assert all("--design" not in c for c in w.created)
    assert any(c[0] == "update" and c[1] == "G1" and any(a.startswith("--design=") for a in c[2:])
               for k, c in (x for x in w.calls if x[0] == "br"))
    assert w.dispatched() == ["G1"]
    (g,) = [i for i in gates(w) if "gate:plan" in i["labels"]]
    assert g["status"] == "closed"
    assert [i["id"] for i in store.load_campaign(cdir)["items"]][-2:] == ["C1", "C2"] and st["status"] == "done"


def test_fake_br_rejects_unknown_and_bare_design_flags(tmp_path):
    import pytest
    w = setup(tmp_path)
    with pytest.raises(AssertionError, match="unknown flag --design"):
        w.br("create", "x", "--type", "task", "--design", "d")
    with pytest.raises(AssertionError, match="must be passed as --design="):
        w.br("update", "E1", "--design", "d")
    w.br("update", "E1", "--design=-starts with dash", "--actor", "pm", json=False)
    assert w.issues["E1"]["design"] == "-starts with dash"


# ---- child task assignment on approval -------------------------------------------------------
def kid_tasks(w, kid, eng_assignee=None):
    w.add(f"{kid}.1", "task", assignee=eng_assignee, parent=kid, labels=["role:engineer"])
    w.add(f"{kid}.2", "task", parent=kid, labels=["role:integrator"])


def test_approval_assigns_unassigned_child_tasks_round_robin(tmp_path):
    w = setup(tmp_path)
    run(w)
    kid_tasks(w, "C1")
    kid_tasks(w, "C2")
    w.add("C2.3", "task", assignee="zed", parent="C2", labels=["role:engineer"])   # already assigned: untouched
    (g,) = gates(w)
    g.update(status="closed", close_reason="approved: ship it")
    run(w)
    assert (w.issues["C1.1"]["assignee"], w.issues["C2.1"]["assignee"]) == ("ann", "bob")
    assert w.issues["C1.2"]["assignee"] == w.issues["C2.2"]["assignee"] == "ivy"
    assert w.issues["C2.3"]["assignee"] == "zed"
    ev = [d for e, d in w.logs if e == "task_assigned"]
    assert {(d["task"], d["identity"]) for d in ev} == {("C1.1", "ann"), ("C2.1", "bob"), ("C1.2", "ivy"), ("C2.2", "ivy")}


def test_assignment_is_idempotent(tmp_path):
    w = setup(tmp_path)
    run(w)
    kid_tasks(w, "C1")
    kid_tasks(w, "C2", eng_assignee="bob")
    (g,) = gates(w)
    g.update(status="closed", close_reason="approved: ok")
    run(w)
    snap = {k: v["assignee"] for k, v in w.issues.items()}
    assert snap["C1.1"] == "ann" and snap["C2.1"] == "bob"
    assert h.assign_children(w.br, w.meta, "E1") == []
    run(w)
    assert {k: v["assignee"] for k, v in w.issues.items()} == snap


def test_architect_task_says_children_may_be_unassigned(tmp_path):
    w = setup(tmp_path)
    run(w)
    create = next(c for c in w.created if "role:architect" in c[c.index("--labels") + 1])
    assert "may be left unassigned" in create[create.index("--description") + 1]


def test_plan_approval_in_a_running_campaign_assigns_child_tasks_also_of_refused_children(tmp_path):
    w = setup(tmp_path, weights=5)
    (at, architect_done), again = w.plans["G1"]

    def with_tasks(world, tid):
        architect_done(world, tid)
        kid_tasks(world, "C1")
        kid_tasks(world, "C2")
    w.plans["G1"] = [(at, with_tasks), again]
    cdir = campaign(w, tmp_path)
    approve_at(w)
    drive(w, cdir, {"extend_max_work": 8})               # room for C1 only: C2 is refused, and assigned all the same
    assert [i["id"] for i in store.load_campaign(cdir)["items"]][3:] == ["C1"]
    assert (w.issues["C1.1"]["assignee"], w.issues["C2.1"]["assignee"]) == ("ann", "bob")
    assert w.issues["C1.2"]["assignee"] == w.issues["C2.2"]["assignee"] == "ivy"
