"""Charter stage of the experiment handler and the needs:charter epic filter (fakes only)."""
import subprocess
from pathlib import Path

from campaign import config
from campaign.handlers import experiment as h
from campaign.pull import pull
from campaign.types import Ctx
from experiment import driver as xd
from fake_beads import FakeBeads
from fakes import World


def setup(tmp_path, researcher=True, charter=False):
    w = World(tmp_path)
    (w.meta / ".claude" / "agents" / "rae").mkdir(parents=True)
    (w.meta / ".claude" / "agents" / "rae" / "roles.yaml").write_text("roles:\n  - name: researcher\n")
    (w.meta / ".claude" / "roles" / "researcher.yaml").write_text("tools: [Bash]\n")
    lab = tmp_path / "lab"
    lab.mkdir()
    subprocess.run(["git", "init", "-q", str(lab)], check=True)
    series = xd.Series(lab, "s1")
    if charter:
        write_charter(series)
    if researcher:
        w.task("E1.1", assignee="rae", labels=["role:researcher"])
    return w, series


def write_charter(series):
    (series.dir / "protected").mkdir(parents=True, exist_ok=True)
    series.goals_file.write_text("goal: x\n")
    (series.dir / "protected" / "score.py").write_text("print(1)\n")


def run(w, lab, **kw):
    ctx = w.ctx(budget={"series": "s1", "lab_root": str(lab), "gate_assignee": "tai", "pm_identity": "pm1"}, **kw)
    return h.run("E1", ctx)


def gates(w):
    return [i for i in w.issues.values() if i["issue_type"] == "gate"]


def test_charter_dispatches_researcher_files_gate_and_parks(tmp_path):
    w, series = setup(tmp_path)
    w.plans["E1.1"] = [World.ready()]
    r = run(w, series.lab_root)
    assert w.dispatched() == ["E1.1"]
    (g,) = gates(w)
    assert "gate:charter" in g["labels"] and g["assignee"] == "tai"
    assert r.status == "parked" and r.retry and r.reason == f"awaiting gate:charter {g['id']}"


def test_open_gate_parks_without_redispatch(tmp_path):
    w, series = setup(tmp_path)
    w.plans["E1.1"] = [World.ready()]
    run(w, series.lab_root)
    r = run(w, series.lab_root)
    assert w.dispatched() == ["E1.1"] and len(gates(w)) == 1
    assert r.retry and r.reason.startswith("awaiting gate:charter")


def test_approved_gate_proceeds_to_series_run(tmp_path, monkeypatch):
    w, series = setup(tmp_path)
    w.plans["E1.1"] = [World.ready()]
    run(w, series.lab_root)
    write_charter(series)                                   # researcher's commit is in the lab
    (g,) = gates(w)
    g.update(status="closed", close_reason="approved: looks good")
    called = []
    subprocess.run(["git", "-C", str(series.lab_root), "checkout", "-q", "-B", "work"], check=True)
    monkeypatch.setattr(h, "_launch", lambda s, c, p: (called.append(s.name), (0, ""))[1])
    monkeypatch.setattr(xd.Series, "load_state", lambda self: {"halted": {"reason": "SUCCESS: all met"}, "round": 1})
    r = run(w, series.lab_root)
    assert r.status == "done" and w.dispatched() == ["E1.1"]


def test_revise_gate_redispatches_researcher_once(tmp_path):
    w, series = setup(tmp_path)
    w.plans["E1.1"] = [World.ready(), World.ready()]
    run(w, series.lab_root)
    (g,) = gates(w)
    g.update(status="closed", close_reason="revise: threshold is 0.8 not 0.9")
    r = run(w, series.lab_root)
    assert w.dispatched() == ["E1.1", "E1.1"]
    assert [c[2] for c in w.calls if c[0] == "dispatch"] == ["start", "revise"]
    assert any("threshold is 0.8" in c["text"] for c in w.issues["E1.1"]["comments"])
    new = [x for x in gates(w) if x["status"] == "open"]
    assert len(new) == 1 and r.retry and new[0]["id"] in r.reason
    # a second revise is refused: one automatic revision only
    new[0].update(status="closed", close_reason="revise: again")
    r = run(w, series.lab_root)
    assert r.status == "parked" and not r.retry and w.dispatched() == ["E1.1", "E1.1"]


def test_no_researcher_task_parks(tmp_path):
    w, series = setup(tmp_path, researcher=False)
    r = run(w, series.lab_root)
    assert r.status == "parked" and "role:researcher" in r.reason and not gates(w)


def test_existing_charter_without_gate_skips_stage(tmp_path, monkeypatch):
    w, series = setup(tmp_path, charter=True)
    subprocess.run(["git", "-C", str(series.lab_root), "checkout", "-q", "-B", "work"], check=True)
    monkeypatch.setattr(h, "_launch", lambda s, c, p: (0, ""))
    monkeypatch.setattr(xd.Series, "load_state", lambda self: {"halted": {"reason": "SUCCESS: ok"}, "round": 1})
    assert run(w, series.lab_root).status == "done" and not w.dispatched()


# ---- needs:charter filter ----------------------------------------------------
def pulled(b):
    cfg = config.load(Path("/nonexistent"), {"initiative": "amoeba", "campaign": {"max_items": 9, "max_work": 999, "target_hours": 999}})
    camp = pull(Path("/tmp/unused-charter-test"), cfg, b, 1_800_000_000.0, save=False)
    return [i["epic"] for i in camp["items"]] if camp else []


def charter_beads():
    b = FakeBeads()
    for e, extra in (("none", []), ("drafted", ["charter:drafted"]), ("task", []), ("closedtask", [])):
        b.epic(e, e, ["initiative:amoeba", "kind:experiment", "rphase:0", "needs:charter", *extra])
    b.child("task.1", "task")
    b.issues["task.1"]["labels"] = ["role:researcher"]
    b.child("closedtask.1", "closedtask", status="closed")
    b.issues["closedtask.1"]["labels"] = ["role:researcher"]
    return b


def test_needs_charter_epics_are_pulled_with_a_charter_stage():
    camp = pull(Path("/tmp/unused-charter-test"), config.load(Path("/nonexistent"), {
        "initiative": "amoeba", "campaign": {"max_items": 9, "max_work": 999, "target_hours": 999}}), charter_beads(), 1_800_000_000.0, save=False)
    ids = [i["id"] for i in camp["items"]]
    assert {"none", "none#charter", "none#charter-gate", "drafted#charter"} <= set(ids)


# ---- campaign charter stage node: the gate is awaited, not parked --------------------------
def run_stage(w, lab):
    ctx = w.ctx(budget={"series": "s1", "lab_root": str(lab), "gate_assignee": "tai", "pm_identity": "pm1"})
    return h.run_charter("E1", ctx)


def test_charter_stage_returns_awaiting_gate_and_is_idempotent(tmp_path):
    w, series = setup(tmp_path)
    w.plans["E1.1"] = [World.ready()]
    r = run_stage(w, series.lab_root)
    (g,) = gates(w)
    assert r.status == "done" and r.awaiting == g["id"] and not r.retry
    r2 = run_stage(w, series.lab_root)                       # open gate: same gate, nothing re-dispatched
    assert r2.awaiting == g["id"] and w.dispatched() == ["E1.1"] and len(gates(w)) == 1


def test_charter_stage_done_without_gate_when_charter_exists(tmp_path):
    w, series = setup(tmp_path, charter=True)
    r = run_stage(w, series.lab_root)
    assert r.status == "done" and r.awaiting is None and not gates(w)


def test_charter_registered_for_stage_nodes():
    from campaign.handlers import REGISTRY
    assert REGISTRY["charter"].__name__ == "run_charter_stage" and REGISTRY["plan"]


# ---- charter waits for the experiment's build blockers ---------------------------------
def ordering_beads(blocker_kind="build", blocker_labels=()):
    b = FakeBeads()
    b.epic("X", "x", ["initiative:amoeba", "kind:experiment", "rphase:0", "needs:charter", "needs:plan"])
    b.epic("B", "b", ["initiative:amoeba", f"kind:{blocker_kind}", "rphase:0", *blocker_labels])
    b.depends("X", "B")
    return b


def nodes(cfg_over=None, **kw):
    cfg = config.load(Path("/nonexistent"), {"initiative": "amoeba", "campaign": {"max_items": 9, "max_work": 999, "target_hours": 999},
                                             **(cfg_over or {})})
    camp = pull(Path("/tmp/unused-charter-test"), cfg, ordering_beads(**kw), 1_800_000_000.0, save=False)
    return {i["id"]: i for i in camp["items"]}


def test_charter_waits_for_build_blocker_completion():
    n = nodes(blocker_labels=["needs:plan"])
    assert n["X#charter"]["after"] == ["X#plan-gate", "B"]      # B, not B#plan-gate: the build must finish
    assert n["X#plan"]["after"] == []                           # plan stage unchanged


def test_charter_without_plan_stage_waits_only_for_build():
    b = ordering_beads()
    b.issues["X"]["labels"].remove("needs:plan")
    cfg = config.load(Path("/nonexistent"), {"initiative": "amoeba", "campaign": {"max_items": 9, "max_work": 999, "target_hours": 999}})
    items = {i["id"]: i for i in pull(Path("/tmp/unused-charter-test"), cfg, b, 1_800_000_000.0, save=False)["items"]}
    assert items["X#charter"]["after"] == ["B"]


def test_charter_waits_can_be_switched_off():
    assert nodes({"charter_waits_for": []})["X#charter"]["after"] == ["X#plan-gate"]


def test_charter_ignores_design_blocker_by_default():
    assert nodes(blocker_kind="design")["X#charter"]["after"] == ["X#plan-gate"]


def test_charter_waits_for_experiment_blocker_only_when_its_result_is_required():
    assert nodes(blocker_kind="experiment")["X#charter"]["after"] == ["X#plan-gate", "B"]
    n = nodes({"satisfied_by_done_kinds": []}, blocker_kind="experiment")
    assert n["X#charter"]["after"] == ["X#plan-gate"]


def _git(lab, *a):
    return subprocess.run(["git", "-C", str(lab), "-c", "user.email=a@b", "-c", "user.name=a", *a],
                          capture_output=True, text=True, check=True).stdout.strip()


def _lab_with_task_branch(series):
    lab = series.lab_root
    _git(lab, "commit", "--allow-empty", "-m", "init")
    _git(lab, "checkout", "-q", "-b", "agent-rae/task-E1.1")
    write_charter(series)
    _git(lab, "add", "-A")
    _git(lab, "commit", "-m", "charter")
    _git(lab, "checkout", "-q", "-")
    return lab


def test_gate_creates_and_moves_charter_branch(tmp_path):
    w, series = setup(tmp_path)
    lab = _lab_with_task_branch(series)
    w.plans["E1.1"] = [World.ready()]
    run(w, lab)
    (g,) = gates(w)
    tip = _git(lab, "rev-parse", "agent-rae/task-E1.1")
    assert _git(lab, "rev-parse", "charter/s1") == tip
    q0 = h._Charter("E1", w.ctx(budget={"series": "s1"}), series)
    q0.load()
    summ = q0.diff_summary()
    assert "branch charter/s1 (local, not pushed)" in summ and "goals.yaml" in summ
    assert "Researcher branch: agent-rae/task-E1.1" in summ
    # revised charter: task branch advances, ref follows
    _git(lab, "checkout", "-q", "agent-rae/task-E1.1")
    (series.dir / "CHARTER.md").write_text("v2\n")
    _git(lab, "add", "-A")
    _git(lab, "commit", "-m", "rev")
    _git(lab, "checkout", "-q", "-")
    new = _git(lab, "rev-parse", "agent-rae/task-E1.1")
    q = h._Charter("E1", w.ctx(budget={"series": "s1"}), series)
    q.load()
    assert q.sync_charter_branch() == "" and _git(lab, "rev-parse", "charter/s1") == new != tip


def test_checked_out_charter_branch_is_not_moved(tmp_path):
    w, series = setup(tmp_path)
    lab = _lab_with_task_branch(series)
    _git(lab, "branch", "charter/s1", "HEAD")
    old = _git(lab, "rev-parse", "charter/s1")
    _git(lab, "checkout", "-q", "charter/s1")
    q = h._Charter("E1", w.ctx(budget={"series": "s1"}), series)
    q.load()
    assert "checked out" in q.sync_charter_branch()
    assert _git(lab, "rev-parse", "charter/s1") == old


def test_charter_only_on_its_branch_reaches_the_series_and_a_parked_item_retries(tmp_path, monkeypatch):
    w, series = setup(tmp_path)
    lab = series.lab_root
    g_ = lambda *a: subprocess.run(["git", "-C", str(lab), *a], capture_output=True, text=True, check=True).stdout.strip()  # noqa: E731
    g_("config", "user.email", "t@example.com")
    g_("config", "user.name", "t")
    g_("commit", "-q", "--allow-empty", "-m", "init")
    g_("checkout", "-q", "-b", "agent-rae/task-E1.1")
    write_charter(series)
    g_("add", "-A")
    g_("commit", "-qm", "charter")
    sha = g_("rev-parse", "HEAD")
    g_("checkout", "-q", "-b", "exp/s1", "HEAD~1")
    assert not series.goals_file.exists()
    w.plans["E1.1"] = [World.ready()]
    run(w, lab)
    (g,) = gates(w)
    assert f"Charter commit: {sha}" in g["description"]
    g.update(status="closed", close_reason="approved: ok")
    seen = []
    monkeypatch.setattr(h, "_launch", lambda s, c, p: (seen.append(s.goals_file.read_text()), (1, "boom"))[1])
    assert run(w, lab).reason == "boom" and seen == ["goal: x\n"]
    assert run(w, lab).reason == "boom" and len(g_("log", "--format=%H", "exp/s1").split()) == 2   # brought over once


def test_gate_filed_without_a_commit_refuses_a_branch_changed_after_approval(tmp_path):
    w, series = setup(tmp_path)
    lab = series.lab_root
    g_ = lambda *a: subprocess.run(["git", "-C", str(lab), *a], capture_output=True, text=True, check=True)  # noqa: E731
    g_("config", "user.email", "t@example.com")
    g_("config", "user.name", "t")
    g_("commit", "-q", "--allow-empty", "-m", "init")
    g_("branch", "charter/s1")
    w.plans["E1.1"] = [World.ready()]
    run(w, lab)
    (g,) = gates(w)
    g.update(status="closed", close_reason="approved: ok", closed_at="2001-01-01T00:00:00.123456789Z",
             description="filed before commits were recorded")
    r = run(w, lab)
    assert r.status == "parked" and "changed after" in r.reason
def _blocked_and_answered(tmp_path):
    w, series = setup(tmp_path)
    w.issues["E1.1"]["status"] = "blocked"
    w.comment("E1.1", "ann", "QUESTION: which scorer?")
    w.comment("E1.1", "tai", "OWNER ANSWER: the protected one")
    return w, series


def test_answered_task_is_redispatched_and_waited_for(tmp_path):
    w, series = _blocked_and_answered(tmp_path)
    w.plans["E1.1"] = [World.ready()]          # status stays blocked until the worker finishes
    r = run(w, series.lab_root)
    assert w.dispatched() == ["E1.1"] and r.reason.startswith("awaiting gate:charter")


def test_new_question_after_redispatch_is_kind_question(tmp_path):
    w, series = _blocked_and_answered(tmp_path)
    w.plans["E1.1"] = [World.blocked("QUESTION: which baseline?")]
    r = run(w, series.lab_root)
    assert r.status == "parked" and r.kind == "question" and "which baseline?" in r.reason


def test_owner_comment_is_never_the_block_reason(tmp_path):
    w, series = _blocked_and_answered(tmp_path)
    w.plans["E1.1"] = [(30, lambda world, tid: None)]     # worker exits without a word
    r = run(w, series.lab_root)
    assert r.kind == "question" and "which scorer?" in r.reason and "OWNER" not in r.reason


def test_worker_already_dispatched_by_the_owner_is_not_doubled(tmp_path):
    w, series = _blocked_and_answered(tmp_path)
    w.plans["E1.1"] = [World.ready()]
    w.dispatch("E1.1", action="revise")        # what the bridge does when the owner answers
    r = run(w, series.lab_root)
    assert w.dispatched() == ["E1.1"] and r.reason.startswith("awaiting gate:charter")


def test_series_change_gate_is_filed_once_and_is_not_a_charter_gate(tmp_path):
    import pytest

    from experiment import loop as xl

    w, series = setup(tmp_path, charter=True)
    ctx = w.ctx(budget={"series": "s1", "lab_root": str(series.lab_root), "gate_assignee": "tai", "pm_identity": "pm1"})

    def ask():
        charter = h._Charter("E1", ctx, series)
        charter.load()
        charter.approve_change(series, "abcdef0123456789", "new gold data")
        return charter

    for _ in range(2):
        with pytest.raises(xl.Park) as e:
            ask()
        assert e.value.retry and len(gates(w)) == 1
    (g,) = gates(w)
    g.update(status="closed", close_reason="approved: fine")
    assert ask().charter_gates() == []
