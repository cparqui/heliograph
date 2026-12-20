"""Campaign subgraph: closure pull with stage nodes, topological driver, awaited human gates."""
from __future__ import annotations

from pathlib import Path

from campaign import config, guide, report, store
from campaign.decisions import DecisionLog
from campaign.driver import run_campaign
from campaign.pull import pull
from campaign.types import Result
from fake_beads import FakeBeads

NOW = 1_800_000_000.0


def cfg(**over):
    base = {"initiative": "x", "campaign": {"max_items": 20, "max_work": 999}}
    return config.load(Path("/nonexistent"), {**base, **over})


def epic(b, id, kind="build", after=(), extra=(), init="x"):
    b.epic(id, f"epic {id}", [f"initiative:{init}", f"kind:{kind}", "rphase:0", *extra])
    for a in after:
        b.depends(id, a)
    return b


def gate(b, id, status="open", labels=()):
    b.issues[id] = {"id": id, "issue_type": "gate", "status": status, "labels": list(labels), "comments": [],
                    "title": f"gate {id}", "description": "", "dependent_count": 0}
    return b


def drafted(b, tmp, **over):
    camp = pull(tmp, cfg(**over), b, NOW)
    return camp, tmp / camp["id"]


def order(camp):
    return [i["id"] for i in camp["items"]]


def afters(camp):
    return {i["id"]: i["after"] for i in camp["items"]}


# ---- pull: closure ------------------------------------------------------------------------
def test_chain_is_pulled_whole_in_order(tmp_path):
    b = FakeBeads()
    epic(b, "A", init="other")
    epic(b, "B", after=["A"], init="other")
    epic(b, "C", after=["B"])
    camp, cdir = drafted(b, tmp_path)
    assert order(camp) == ["A", "B", "C"] and afters(camp) == {"A": [], "B": ["A"], "C": ["B"]}
    e = DecisionLog(cdir).entries()[0]
    assert e["seeds"][0] == {"epic": "C", "pulled_in": ["A", "B"], "why": e["seeds"][0]["why"]}   # recorded why


def test_diamond_shares_its_blocker(tmp_path):
    b = FakeBeads()
    epic(b, "A", init="o")
    epic(b, "B", after=["A"], init="o")
    epic(b, "C", after=["A"], init="o")
    epic(b, "D", after=["B", "C"])
    camp, _ = drafted(b, tmp_path)
    assert order(camp) == ["A", "B", "C", "D"] and afters(camp)["D"] == ["B", "C"]
    assert len(set(order(camp))) == 4


def test_closure_that_does_not_fit_is_skipped_and_a_smaller_one_may_fit(tmp_path):
    b = FakeBeads()
    epic(b, "A", init="o")
    epic(b, "B", after=["A"], init="o")
    epic(b, "C", after=["B"], extra=["rphase:0"])       # closure of 3: does not fit max_items 2
    b.issues["C"]["labels"] = [lb for lb in b.issues["C"]["labels"] if lb != "rphase:0"] + ["rphase:1"]
    epic(b, "S")                                         # a lone epic fits
    camp, cdir = drafted(b, tmp_path, campaign={"max_items": 2, "max_work": 999})
    assert order(camp) == ["S"]
    skipped = DecisionLog(cdir).entries()[0]["skipped"]
    assert skipped[0]["epic"] == "C" and "does not fit" in skipped[0]["why"]


def test_shared_blockers_count_once_against_the_cap(tmp_path):
    b = FakeBeads()
    epic(b, "A", init="o")
    epic(b, "B", after=["A"])
    epic(b, "C", after=["A"])
    camp, _ = drafted(b, tmp_path, campaign={"max_items": 3, "max_work": 999})
    assert sorted(order(camp)) == ["A", "B", "C"]


def test_needs_plan_expands_to_plan_gate_epic_with_blockers_and_chain(tmp_path):
    b = FakeBeads()
    epic(b, "A", init="o")
    epic(b, "B", after=["A"], extra=["needs:plan"])
    epic(b, "C", after=["B"])
    camp, _ = drafted(b, tmp_path)
    assert order(camp)[-1] == "C" and set(order(camp)) == {"A", "B", "B#plan", "B#plan-gate", "C"}
    pos = {n: i for i, n in enumerate(order(camp))}
    a = afters(camp)
    assert a["B#plan"] == [] and a["B#plan-gate"] == ["B#plan"] and a["B"] == ["B#plan-gate", "A"]
    assert all(pos[d] < pos[n] for n, deps in a.items() for d in deps)       # topological
    kinds = {i["id"]: i["kind"] for i in camp["items"]}
    assert kinds["B#plan"] == "plan" and kinds["B#plan-gate"] == "gate"


def test_needs_charter_expands_likewise_and_plan_precedes_charter(tmp_path):
    b = FakeBeads()
    epic(b, "E", "experiment", extra=["needs:charter"])
    epic(b, "P", "experiment", extra=["needs:plan", "needs:charter"])
    camp, _ = drafted(b, tmp_path)
    a = afters(camp)
    assert a["E#charter"] == [] and a["E#charter-gate"] == ["E#charter"] and a["E"] == ["E#charter-gate"]
    assert a["P#charter"] == ["P#plan-gate"] and a["P"] == ["P#charter-gate"]


def test_hold_kindless_and_unknown_kind_are_excluded_with_a_reason(tmp_path):
    b = FakeBeads()
    epic(b, "ok")
    epic(b, "held", extra=["hold"])
    b.epic("nokind", "n", ["initiative:x", "rphase:0"])
    epic(b, "weird", kind="quantum")
    epic(b, "dep", after=["held"])                       # depends on an excluded epic: not pulled either
    camp, cdir = drafted(b, tmp_path)
    assert order(camp) == ["ok"]
    e = DecisionLog(cdir).entries()[0]
    assert e["left_out"] == {"held": "label hold", "nokind": "no kind: label", "weird": "unknown kind 'quantum'"}
    assert "excluded" in e["skipped"][0]["why"] and e["skipped"][0]["epic"] == "dep"


def test_approval_hash_covers_after(tmp_path):
    b = FakeBeads()
    epic(b, "A", init="o")
    epic(b, "B", after=["A"])
    camp, cdir = drafted(b, tmp_path)
    store.approve(cdir, "me", "t")
    assert store.is_approved(store.load_campaign(cdir))
    c2 = store.load_campaign(cdir)
    c2["items"][1]["after"] = []
    store.save_campaign(cdir, c2)
    assert not store.is_approved(store.load_campaign(cdir))


# ---- driver --------------------------------------------------------------------------------
class Clock:
    def __init__(self, hook=None):
        self.t, self.hook, self.polls = NOW, hook, 0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s
        self.polls += 1
        if self.hook:
            self.hook(self)


def mk(tmp, items):
    cdir = tmp / "c-1"
    store.save_campaign(cdir, {"id": "c-1", "policy": "manual", "budget": {}, "items": items})
    store.save_state(cdir, {"status": "draft", "items": {}})
    store.approve(cdir, "me", "t")
    return cdir


def node(id, kind, after=(), **kw):
    return {"id": id, "kind": kind, "epic": kw.pop("epic", id), "after": list(after), **kw}


class Recorder:
    """Handlers that record their order; `script` maps node epic -> Result (default done)."""

    def __init__(self, script=None):
        self.ran, self.script = [], script or {}

    def __call__(self, epic_id, ctx):
        self.ran.append(epic_id)
        r = self.script.get(epic_id, Result("done", "ok"))
        return r(epic_id, ctx) if callable(r) else r


def drive(cdir, b, rec, clock=None, **over):
    clock = clock or Clock()
    reg = {k: rec for k in ("build", "experiment", "plan", "charter")}
    return run_campaign(cdir, cdir.parent, cfg(**over), b, reg, now=clock.now, sleep=clock.sleep)


def stage_items():
    return [node("E#plan", "plan", epic="E", stage="plan"),
            node("E#plan-gate", "gate", ["E#plan"], epic="E", stage="plan", of="E#plan"),
            node("E", "experiment", ["E#plan-gate"])]


def test_gate_wait_then_approve_proceeds(tmp_path):
    b = FakeBeads()
    epic(b, "E", "experiment")
    gate(b, "g1")
    seen = []

    def human(clock):
        seen.append(store.load_state(tmp_path / "c-1")["status"])
        if clock.polls == 3:
            b.close("g1", "approved: looks good")

    rec = Recorder({"E#plan": None})
    rec.script = {"E": Result("done", "ran")}
    plan = lambda e, ctx: Result("done", "drafted", awaiting="g1")  # noqa: E731
    cdir = mk(tmp_path, stage_items())
    reg = {"plan": plan, "experiment": rec}
    clock = Clock(human)
    st = run_campaign(cdir, tmp_path, cfg(), b, reg, now=clock.now, sleep=clock.sleep)
    assert st["status"] == "done" and rec.ran == ["E"]
    assert clock.polls == 3 and set(seen) == {"waiting"}
    assert st["items"]["E#plan-gate"]["status"] == "done" and st["items"]["E"]["status"] == "done"
    assert "awaited" not in st


def test_revise_comment_redispatches_the_stage_once(tmp_path):
    b = FakeBeads()
    epic(b, "E", "experiment")
    gate(b, "g1")
    gate(b, "g2")
    calls = []

    def plan(e, ctx):
        calls.append(e)
        return Result("done", "drafted", awaiting="g1" if len(calls) == 1 else "g2")

    def human(clock):
        if clock.polls == 1:
            b.issues["g1"]["comments"].append({"text": "revise: tighten scope"})
        if clock.polls == 2:
            b.issues["g2"]["comments"].append({"text": "revise: again"})     # a second revise is not honoured
        if clock.polls == 4:
            b.close("g2", "approved: fine")

    rec = Recorder()
    cdir = mk(tmp_path, stage_items())
    clock = Clock(human)
    st = run_campaign(cdir, tmp_path, cfg(), b, {"plan": plan, "experiment": rec}, now=clock.now, sleep=clock.sleep)
    assert len(calls) == 2 and rec.ran == ["E"] and st["status"] == "done"


def test_closed_with_revise_redispatches_once_then_parks(tmp_path):
    b = FakeBeads()
    epic(b, "E", "experiment")
    gate(b, "g1")
    gate(b, "g2")
    calls = []

    def plan(e, ctx):
        calls.append(1)
        return Result("done", "d", awaiting=f"g{len(calls)}")

    def human(clock):
        b.close(f"g{len(calls)}", "revise: nope") if b.issues[f"g{len(calls)}"]["status"] == "open" else None

    rec = Recorder()
    cdir = mk(tmp_path, stage_items())
    clock = Clock(human)
    st = run_campaign(cdir, tmp_path, cfg(), b, {"plan": plan, "experiment": rec}, now=clock.now, sleep=clock.sleep)
    assert len(calls) == 2 and rec.ran == []
    assert st["items"]["E#plan-gate"]["status"] == "parked" and st["items"]["E"]["status"] == "blocked"


def test_campaign_waits_then_halts_awaiting_human_and_resumes(tmp_path):
    b = FakeBeads()
    epic(b, "E", "experiment")
    gate(b, "g1")
    notified = []
    rec = Recorder()
    plan = lambda e, ctx: Result("done", "drafted", awaiting="g1")  # noqa: E731
    cdir = mk(tmp_path, stage_items())
    clock = Clock()
    import campaign.report as rp
    orig = rp.notify
    rp.notify = lambda cmd, path, text: notified.append(text)
    try:
        st = run_campaign(cdir, tmp_path, cfg(gate_poll_s=600, wait_gate_h=1), b, {"plan": plan, "experiment": rec},
                          now=clock.now, sleep=clock.sleep)
    finally:
        rp.notify = orig
    assert st["status"] == "halted" and st["halted"]["reason"] == "awaiting human" and rec.ran == []
    assert 6 <= clock.polls <= 8 and len(notified) == 1 and "g1" in notified[0]       # notified once per gate
    assert st["items"]["E#plan"]["status"] == "done" and st["awaited"][0]["unblocks"] == ["E"]
    assert store.awaiting_human(st) and "E" in store.active_item_ids(tmp_path)         # not parked, not released
    b.close("g1", "approved: ok")
    st = run_campaign(cdir, tmp_path, cfg(), b, {"plan": plan, "experiment": rec}, now=clock.now, sleep=clock.sleep)
    assert st["status"] == "done" and rec.ran == ["E"]


def test_pause_is_honoured_while_waiting(tmp_path):
    b = FakeBeads()
    epic(b, "E", "experiment")
    gate(b, "g1")
    plan = lambda e, ctx: Result("done", "d", awaiting="g1")  # noqa: E731
    cdir = mk(tmp_path, stage_items())
    clock = Clock(lambda c: (cdir / "PAUSE").write_text("") if c.polls == 2 else None)
    st = run_campaign(cdir, tmp_path, cfg(), b, {"plan": plan, "experiment": Recorder()}, now=clock.now, sleep=clock.sleep)
    assert st["status"] == "paused" and clock.polls == 2


def test_blocker_parks_dependents_are_blocked_not_dispatched_not_counted(tmp_path):
    b = FakeBeads()
    items = [node("A", "build"), node("B", "build", ["A"]), node("C", "build", ["B"]), node("D", "build")]
    cdir = mk(tmp_path, items)
    rec = Recorder({"A": Result("parked", "needs human", reason="r")})
    st = drive(cdir, b, rec, max_consecutive_failures=1)
    assert rec.ran == ["A", "D"]
    assert st["items"]["B"]["reason"] == "blocked-by A" and st["items"]["C"]["reason"] == "blocked-by B"
    assert st["status"] == "done"


def test_failed_blocker_counts_once_dependents_do_not(tmp_path):
    b = FakeBeads()
    items = [node("A", "build"), node("B", "build", ["A"]), node("C", "build", ["B"]), node("D", "build")]
    rec = Recorder({"A": Result("failed", "boom", reason="r")})
    st = drive(mk(tmp_path, items), b, rec, max_consecutive_failures=2)
    assert rec.ran == ["A", "D"] and st["status"] == "done"      # blocked B, C are not failures


def test_build_blocker_at_gate_waits_until_the_epic_is_closed(tmp_path):
    b = FakeBeads()
    epic(b, "A")
    epic(b, "D", "experiment", after=["A"])
    gate(b, "gb", labels=["gate:build-to-deploy"])
    items = [node("A", "build"), node("D", "experiment", ["A"])]
    rec = Recorder({"A": Result("done", "at gate", awaiting="gb")})
    ran_when = []

    def human(clock):
        if clock.polls == 2:
            b.close("gb", "approved: merged")          # gate approved, but the epic is still open in beads
        if clock.polls == 5:
            assert rec.ran == ["A"]                     # still not dispatched: its code is not on main
            b.issues["A"]["status"] = "closed"

    clock = Clock(human)
    cdir = mk(tmp_path, items)
    st = run_campaign(cdir, tmp_path, cfg(), b, {"build": rec, "experiment": rec}, now=clock.now, sleep=clock.sleep)
    assert rec.ran == ["A", "D"] and clock.polls == 5 and st["status"] == "done"


def test_experiment_blocker_done_unblocks_immediately(tmp_path):
    b = FakeBeads()
    epic(b, "X", "experiment")
    epic(b, "D", "build", after=["X"])
    rec = Recorder()
    clock = Clock()
    st = drive(mk(tmp_path, [node("X", "experiment"), node("D", "build", ["X"])]), b, rec, clock)
    assert rec.ran == ["X", "D"] and clock.polls == 0 and st["status"] == "done"


def test_ready_nodes_keep_running_while_others_wait(tmp_path):
    b = FakeBeads()
    epic(b, "E", "experiment")
    epic(b, "F", "experiment")
    gate(b, "g1")
    items = stage_items() + [node("F", "experiment")]
    plan = lambda e, ctx: Result("done", "d", awaiting="g1")  # noqa: E731
    rec = Recorder()
    clock = Clock(lambda c: b.close("g1", "approved: ok"))
    st = run_campaign(mk(tmp_path, items), tmp_path, cfg(), b, {"plan": plan, "experiment": rec}, now=clock.now, sleep=clock.sleep)
    assert rec.ran == ["F", "E"] and st["status"] == "done"


def test_pre_existing_gate_node_is_awaited(tmp_path):
    b = FakeBeads()
    epic(b, "E", "experiment", after=[])
    gate(b, "g9")
    items = [node("g9", "gate"), node("E", "experiment", ["g9"])]
    rec = Recorder()
    clock = Clock(lambda c: b.close("g9", "approved: go"))
    st = run_campaign(mk(tmp_path, items), tmp_path, cfg(), b, {"experiment": rec}, now=clock.now, sleep=clock.sleep)
    assert rec.ran == ["E"] and st["status"] == "done"


def test_plan_stub_parks_and_blocks_the_epic(tmp_path):
    from campaign.handlers import REGISTRY
    b = FakeBeads()
    epic(b, "E", "experiment", extra=["needs:plan"])
    camp, cdir = drafted(b, tmp_path)
    store.approve(cdir, "me", "t")
    rec = Recorder()
    st = run_campaign(cdir, tmp_path, cfg(), b, {**REGISTRY, "experiment": rec})
    assert st["items"]["E#plan"]["reason"] == "plan handler not installed" and rec.ran == []
    assert st["items"]["E"]["reason"] == "blocked-by E#plan-gate"


def test_pulled_closure_runs_end_to_end(tmp_path):
    b = FakeBeads()
    epic(b, "A", "experiment", init="o")
    epic(b, "B", "experiment", after=["A"], extra=["needs:plan"])
    gate(b, "gp")
    camp, cdir = drafted(b, tmp_path)
    store.approve(cdir, "me", "t")
    rec = Recorder()
    clock = Clock(lambda c: b.close("gp", "approved: ok"))
    st = run_campaign(cdir, tmp_path, cfg(), b, {"plan": lambda e, c: Result("done", "d", awaiting="gp"),
                                                 "experiment": rec}, now=clock.now, sleep=clock.sleep)
    assert rec.ran == ["A", "B"] and st["status"] == "done"


# ---- reporting -----------------------------------------------------------------------------
AWAITED = [{"gate": "g-7", "node": "E#charter-gate", "epic": "E", "label": "charter", "unblocks": ["E"]},
           {"gate": "g-9", "node": "A", "epic": "A", "label": "build-to-deploy", "unblocks": ["D", "F"]},
           {"gate": None, "node": "B", "epic": "B", "label": "", "unblocks": ["C"]}]

GOLDEN = """\
1. gate g-7 (charter) holds E#charter-gate
   do: `br close g-7 --reason "approved: <note>" --actor tai`; or request changes with `br comments add g-7 --message "revise: <what to change>" --actor tai`
   unblocks: E
2. gate g-9 (build-to-deploy) holds A
   do: merge the PR on GitHub, then `br close g-9 --reason "approved: <note>" --actor tai`; or request changes with `br comments add g-9 --message "revise: <what to change>" --actor tai`
   unblocks: D, F
3. epic B is not closed yet
   do: merge its work, then `br close B --reason "merged" --actor tai`
   unblocks: C"""


def test_awaiting_text_golden():
    assert report.render_awaiting(AWAITED) == GOLDEN
    assert report.render_awaiting([]) == "Nothing is awaited."


def test_todo_lists_awaited_gates_with_what_they_unblock(tmp_path):
    b = FakeBeads()
    epic(b, "E", "experiment")
    gate(b, "g1")
    b.issues["g1"]["assignee"] = "someone-else"
    plan = lambda e, ctx: Result("done", "d", awaiting="g1")  # noqa: E731
    cdir = mk(tmp_path, stage_items())
    clock = Clock()
    st = run_campaign(cdir, tmp_path, cfg(wait_gate_h=0.01, gate_poll_s=60), b, {"plan": plan, "experiment": Recorder()},
                      now=clock.now, sleep=clock.sleep)
    assert st["status"] == "halted"
    items = guide.collect(tmp_path, tmp_path, b, lambda a: None, "tai")
    g = next(i for i in items if i.ref == "g1")
    assert any("br close g1" in s for s in g.steps) and any(s == "Unblocks in campaign c-1: E" for s in g.steps)
    text = report.build_digest(tmp_path, NOW - 1, NOW + 10, b)
    assert "g1" in text
