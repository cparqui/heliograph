import json

import pytest

from campaign.handlers import REGISTRY
from campaign.handlers import build
from fakes import World


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def run(w, **kw):
    return build.run("E1", w.ctx(**kw))


def test_registry():
    assert REGISTRY["build"] is build.run


def test_no_tasks_parks_needs_plan(w):
    r = run(w)
    assert r.status == "parked" and "needs plan" in r.reason
    assert w.dispatched() == []


def test_gate_blocked_epic_dependency(w):
    w.task("E1.1")
    w.add("GATE1", "gate", assignee="tai")
    w.deps["E1"] = [("GATE1", "blocks")]
    r = run(w)
    assert r.status == "parked" and "GATE1" in r.reason and "gate:GATE1" in r.artifacts
    assert w.dispatched() == []


def test_gate_blocked_task_dependency(w):
    w.task("E1.1", deps=[("GATE1", "blocks")])
    w.add("GATE1", "gate", assignee="tai")
    r = run(w)
    assert r.status == "parked" and "GATE1" in r.reason


def test_dispatch_in_dependency_order_and_integrator(w):
    # E1.3 depends on E1.2 depends on E1.1; ids deliberately scrambled vs priority
    w.task("E1.1", priority=3)
    w.task("E1.2", assignee="bob", deps=[("E1.1", "blocks")], priority=0)
    w.task("E1.3", deps=[("E1.2", "blocks")], priority=0)
    w.task("E1.9", assignee="ivy")
    # engineer tasks finish ready_for_merge; integrator closes the deps => model "merged"
    for t in ("E1.1", "E1.2", "E1.3"):
        w.plans[t] = [w.ready()]
    w.plans["E1.9"] = [w.ready()]
    # dep must be closed to proceed -> allow unmerged deps for this chain
    r = run(w, budget={"unmerged_deps": "proceed"})
    assert w.dispatched() == ["E1.1", "E1.2", "E1.3", "E1.9"]
    assert r.status == "parked" and "no PR url" in r.reason     # integrator done, nothing recorded


def test_unmerged_dep_parks_by_default(w):
    w.task("E1.1")
    w.task("E1.2", assignee="bob", deps=[("E1.1", "blocks")])
    w.plans["E1.1"] = [w.ready()]
    r = run(w)
    assert w.dispatched() == ["E1.1"]
    assert r.status == "parked" and "unmerged:E1.1" in r.reason


def test_closed_dep_is_satisfied(w):
    w.task("E1.1", status="closed")
    w.task("E1.2", deps=[("E1.1", "blocks")])
    w.plans["E1.2"] = [w.ready()]
    r = run(w)
    assert w.dispatched() == ["E1.2"]
    assert "needs integrator task" in r.reason


def test_capacity_retry_with_backoff(w):
    w.task("E1.1")
    w.plans["E1.1"] = [w.ready()]
    w.refuse = [{"ok": False, "returncode": 1, "stderr": "ann is at capacity"}] * 2
    r = run(w)
    sleeps = [c[1] for c in w.calls if c[0] == "sleep"]
    assert sleeps[:2] == [5, 10]                       # exponential backoff
    assert w.dispatched() == ["E1.1"] * 3           # 2 refusals + 1 accepted attempt
    assert [e for e, _ in w.logs].count("capacity_wait") == 2
    assert r.status == "parked" and "needs integrator" in r.reason


def test_capacity_gives_up(w):
    w.task("E1.1")
    w.refuse = [{"ok": False, "returncode": 1, "stderr": "capacity"}] * 50
    r = run(w)
    assert r.status == "parked" and "capacity" in r.reason


def test_hard_dispatch_refusal_fails(w):
    w.task("E1.1")
    w.refuse = [{"ok": False, "returncode": 1, "stderr": "dispatch.sh: ERROR: bank not found"}]
    r = run(w)
    assert r.status == "failed" and "bank not found" in r.reason


def test_blocked_with_gate_parks_with_gate_id(w):
    w.task("E1.1")
    w.add("G77", "gate", assignee="tai")
    def fn(world, tid):
        world.comment(tid, "ann", "QUESTION: need decision, filed G77")
        world.issues[tid]["status"] = "blocked"
    w.plans["E1.1"] = [(20, fn)]
    r = run(w)
    assert r.status == "parked" and "G77" in r.reason and "gate:G77" in r.artifacts
    assert "E1.1" in r.reason


def test_blocked_without_gate_parks_with_comment(w):
    w.task("E1.1")
    w.plans["E1.1"] = [w.blocked("QUESTION: which db?")]
    r = run(w)
    assert r.status == "parked" and "QUESTION: which db?" in r.reason
    assert r.kind == "question" and "task:E1.1" in r.artifacts


def test_timeout_parks(w):
    w.task("E1.1")                       # worker never finishes
    r = run(w)
    assert r.status == "parked" and r.reason.startswith("timeout")
    assert w.dispatched() == ["E1.1"]


def test_worker_exit_without_transition_parks_early(w):
    w.task("E1.1")
    w.plans["E1.1"] = [(20, lambda world, tid: None)]    # exits, status unchanged
    r = run(w)
    assert r.status == "parked" and "exited" in r.reason
    assert w.t - 1_800_000_000.0 < 100                   # did not wait the whole timeout


def _revise_plan(w, n_requests):
    """integrator bounces engineer E1.1 back n_requests times."""
    w.task("E1.1")
    w.task("E1.9", assignee="ivy")
    w.plans["E1.1"] = [w.ready() for _ in range(5)]
    def bounce(world, tid):
        world.comment("E1.1", "ivy", "revise: fix X")
        world.issues["E1.1"]["status"] = "in_progress"
        world.issues[tid]["status"] = "in_progress"      # integrator parks itself after review
    w.plans["E1.9"] = [(20, bounce)] * n_requests + [w.ready()]


def test_revise_once_then_complete(w):
    _revise_plan(w, 1)
    w.issues["E1"]["comments"].append({"author": "ivy", "text": "PR https://github.com/o/r/pull/7"})
    w.add("G1", "gate", assignee="tai", parent="E1", labels=["gate:build-to-deploy"])
    r = run(w)
    assert w.dispatched() == ["E1.1", "E1.9", "E1.1", "E1.9"]
    acts = [c[2] for c in w.calls if c[0] == "dispatch"]
    assert acts == ["start", "start", "revise", "resume"]
    assert r.status == "done"
    assert r.artifacts == ["branch:epic/E1", "pr:https://github.com/o/r/pull/7", "gate:G1"]


def test_revise_twice_parks(w):
    _revise_plan(w, 3)
    r = run(w)
    assert r.status == "parked" and "limit reached" in r.reason
    assert r.kind == "review"
    assert [c[2] for c in w.calls if c[0] == "dispatch" and c[1] == "E1.1"] == ["start", "revise"]


def test_needs_integrator_task(w):
    w.task("E1.1")
    w.plans["E1.1"] = [w.ready()]
    r = run(w)
    assert r.status == "parked" and r.reason.startswith("needs integrator task")


def test_integrator_step_done_files_gate_when_missing(w):
    w.task("E1.1")
    w.task("E1.9", assignee="ivy")
    w.plans["E1.1"], w.plans["E1.9"] = [w.ready()], [w.ready()]
    w.issues["E1.9"]["comments"].append({"author": "ivy", "text": "opened https://github.com/o/r/pull/12"})
    r = run(w, budget={"pm_identity": "pm1"})
    assert r.status == "done"
    create = w.created[0]
    assert "--type" in create and "gate" in create and "tai" in create
    assert "gate:build-to-deploy,initiative:demo,repo:heliograph" in create
    assert create[create.index("--parent") + 1] == "E1"
    assert w.dispatched() == ["E1.1", "E1.9"]
    assert "gate:G1" in r.artifacts


def test_existing_gate_not_refiled(w):
    w.task("E1.1")
    w.task("E1.9", assignee="ivy")
    w.add("G5", "gate", assignee="tai", parent="E1", labels=["gate:build-to-deploy"])
    w.plans["E1.1"], w.plans["E1.9"] = [w.ready()], [w.ready()]
    r = run(w)
    assert r.status == "done" and w.created == [] and "gate:G5" in r.artifacts
    # the final gate must not count as a blocker
    assert w.dispatched() == ["E1.1", "E1.9"]


def test_never_closes_or_updates(w):
    w.task("E1.1")
    w.task("E1.9", assignee="ivy")
    w.plans["E1.1"], w.plans["E1.9"] = [w.ready()], [w.ready()]
    run(w)
    cmds = {c[1][0] for c in w.calls if c[0] == "br"}
    assert cmds <= {"show", "list", "create"}


def test_resume_half_finished_epic(w):
    w.task("E1.1", status="closed")
    w.task("E1.2", status="ready_for_merge")
    # E1.3: in_progress with a live worker started 60s ago
    w.task("E1.3", assignee="bob", status="in_progress")
    did = w.stamp()
    w.comment("E1.3", "pm", f"dispatch start → bob:x. dispatch_id={did}.")
    log = w.meta / ".claude/dispatch-logs" / f"{did}-bob-E1.3.log"
    log.write_text("")
    log.with_suffix(".meta.json").write_text(json.dumps(
        dict(dispatch_id=did, worker="bob", task_id="E1.3", log=str(log))))
    w.t += 60
    w.events.append((w.t + 30, "E1.3", w.ready()[1]))
    w.task("E1.4")                       # still open
    w.plans["E1.4"] = [w.ready()]
    w.task("E1.9", assignee="ivy")
    w.plans["E1.9"] = [w.ready()]
    r = run(w)
    assert w.dispatched() == ["E1.4", "E1.9"]            # E1.3 not re-dispatched
    assert r.status == "parked" and "no PR url" in r.reason


def test_resume_dead_worker_uses_resume_action(w):
    w.task("E1.1", status="in_progress")
    w.comment("E1.1", "pm", "dispatch start → ann:x. dispatch_id=old.")
    w.plans["E1.1"] = [w.ready()]
    run(w)
    assert [c[2] for c in w.calls if c[0] == "dispatch"] == ["resume"]


@pytest.mark.parametrize("name,reason", [("PAUSE", "paused"), ("STOP", "stopped")])
def test_pause_stop_before_dispatch(w, name, reason):
    w.task("E1.1")
    (w.camp / name).write_text("")
    r = run(w)
    assert r.status == "parked" and r.reason == reason
    assert w.dispatched() == []


def test_pause_between_tasks(w):
    w.task("E1.1")
    w.task("E1.2", assignee="bob")
    def pause(world, tid):
        world.issues[tid]["status"] = "ready_for_merge"
        (world.camp / "PAUSE").write_text("")
    w.plans["E1.1"] = [(10, pause)]
    r = run(w)
    assert r.reason == "paused" and w.dispatched() == ["E1.1"]


def test_dry_run_no_side_effects(w):
    w.task("E1.1")
    w.task("E1.2", assignee="bob", deps=[("E1.1", "blocks")])
    w.task("E1.9", assignee="ivy")
    r = run(w, dry_run=True)
    assert r.status == "done" and "E1.1" in r.summary
    assert w.dispatched() == []
    assert [c[1] for c in w.calls if c[0] == "dispatch" and c[3]] == ["E1.1", "E1.2", "E1.9"]
    assert not any(c[0] == "sleep" for c in w.calls) and w.created == []


def test_dry_run_flags_missing_integrator(w):
    w.task("E1.1")
    r = run(w, dry_run=True)
    assert r.status == "parked" and "integrator" in r.summary


def test_cycle_parks(w):
    w.task("E1.1", deps=[("E1.2", "blocks")])
    w.task("E1.2", deps=[("E1.1", "blocks")])
    r = run(w)
    assert r.status == "parked" and "cycle" in r.reason


def test_logs_every_decision(w):
    w.task("E1.1")
    w.plans["E1.1"] = [w.ready()]
    w.refuse = [{"ok": False, "returncode": 1, "stderr": "capacity"}]
    run(w)
    events = {e for e, _ in w.logs}
    assert {"plan", "capacity_wait", "dispatch", "wait", "park"} <= events


# ---- pause / usage / review-loop (pl-heliograph-8zox.1) ---------------------------------------
from usage import UsageHalt, UsageInterrupted  # noqa: E402


def test_pause_park_is_retryable(w):
    w.task("E1.1")
    (w.camp / "PAUSE").write_text("")
    r = run(w)
    assert r.status == "parked" and r.retry is True


def test_usage_gate_called_before_every_dispatch_incl_capacity_retry(w):
    w.task("E1.1")
    w.plans["E1.1"] = [w.ready()]
    w.refuse = [{"ok": False, "capacity": True, "stderr": "capacity"}]
    calls = []
    r = run(w, usage_gate=lambda: calls.append(len(w.dispatched())))
    assert len(calls) == 2 and r.status == "parked"        # refused attempt + real dispatch (then no integrator)


def test_usage_halt_parks_retryable_without_dispatch(w):
    w.task("E1.1")
    def gate():
        raise UsageHalt("weekly usage 71% reached the ceiling 70%")
    r = run(w, usage_gate=gate)
    assert r.status == "parked" and r.reason.startswith("usage ceiling:") and r.retry
    assert w.dispatched() == []


def test_usage_interrupted_by_pause(w):
    w.task("E1.1")
    def gate():
        raise UsageInterrupted("paused")
    r = run(w, usage_gate=gate)
    assert r.reason == "paused" and r.retry and w.dispatched() == []


def test_dispatch_passes_call_guard_env(monkeypatch, w):
    seen = {}

    def fake_run(cmd, **kw):
        seen["env"] = kw["env"]
        import types
        return types.SimpleNamespace(returncode=0, stdout="id1\n", stderr="")
    monkeypatch.setattr(build.subprocess, "run", fake_run)
    ctx = w.ctx(budget={"call_guard_usd": 3})
    build.default_dispatch(ctx, None)("E1.1", action="start")
    assert seen["env"]["HELIOGRAPH_WORKER_BUDGET_USD"] == "3"


def _zf7e(w, bounces):
    """Real shapes of pl-heliograph-zf7e: integrator comments on the engineer, sets it back to
    in_progress and sets ITSELF blocked."""
    w.task("E1.1")
    w.task("E1.2", assignee="ivy", deps=[("E1.1", "blocks")])
    w.plans["E1.1"] = [w.ready() for _ in range(5)]

    def review(world, tid):
        world.comment("E1.1", "ivy", "changes needed: fix X")
        world.issues["E1.1"]["status"] = "in_progress"
        world.issues[tid]["status"] = "blocked"
    w.plans["E1.2"] = [(20, review)] * bounces + [w.ready()]


def test_integrator_blocked_with_revise_request_redispatches_engineer(w):
    _zf7e(w, 1)
    w.add("G1", "gate", assignee="tai", parent="E1", labels=["gate:build-to-deploy"])
    w.issues["E1"]["comments"].append({"author": "ivy", "text": "PR https://github.com/o/r/pull/7"})
    r = run(w, budget={"unmerged_deps": "proceed"})
    assert [(c[1], c[2]) for c in w.calls if c[0] == "dispatch"] == [
        ("E1.1", "start"), ("E1.2", "start"), ("E1.1", "revise"), ("E1.2", "start")]
    assert any(c[0] == "br" and c[1][:4] == ("update", "E1.2", "--status", "open") for c in w.calls)
    assert r.status == "done"


def test_integrator_blocked_beyond_revision_limit_parks(w):
    _zf7e(w, 3)
    r = run(w, budget={"unmerged_deps": "proceed"})
    assert r.status == "parked" and "limit reached" in r.reason


def test_integrator_blocked_without_revise_request_parks_as_before(w):
    w.task("E1.1")
    w.task("E1.2", assignee="ivy")
    w.plans["E1.1"] = [w.ready()]
    w.plans["E1.2"] = [w.blocked("need a human decision")]
    r = run(w)
    assert r.status == "parked" and "blocked: need a human decision" in r.reason
    assert r.kind == "other"        # blocked without a QUESTION: not answerable from the bot
    assert not any(c[0] == "br" and c[1][0] == "update" for c in w.calls)


def test_gate_is_awaited_only_inside_a_campaign(w):
    _revise_plan(w, 0)
    w.issues["E1"]["comments"].append({"author": "ivy", "text": "PR https://github.com/o/r/pull/7"})
    w.add("G1", "gate", assignee="tai", parent="E1", labels=["gate:build-to-deploy"])
    assert run(w).awaiting is None                      # standalone behaviour is unchanged
    r = run(w, awaiting_ok=True)                        # driver-run: dependents wait on the gate and on the epic closing
    assert r.status == "done" and r.awaiting == "G1"
