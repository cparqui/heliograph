from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from campaign import config, guide, policies, report, store
from campaign.decisions import DecisionLog
from campaign.driver import run_campaign
from campaign.epic import candidate, parse_block, work_of
from campaign.pull import pull
from campaign.ranking import rank
from campaign.tick import tick
from campaign.types import Result
from channels.cli import resolve_initiatives
from fake_beads import FakeBeads

NOW = 1_800_000_000.0
W = config.DEFAULTS["work_weights"]


def cfg(**over):
    return config.load(Path("/nonexistent"), over)


class Clk:
    """Fake clock: sleeping advances time, so a campaign that waits on its owner ends quickly."""
    def __init__(self):
        self.t = NOW

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def run_stopping(cdir, tmp_path, b, reg, **over):
    """Run a campaign that is expected to stop an item and then wait for the owner (ends halted: awaiting human)."""
    clk = Clk()
    return run_campaign(cdir, tmp_path, cfg(wait_gate_h=0.001, **over), b, reg, now=clk.now, sleep=clk.sleep)


def beads():
    b = FakeBeads()
    b.epic("e1", "A0.0.1 vote", ["initiative:amoeba", "kind:experiment", "track:A", "rphase:0", "roadmap:A0.0.1"],
           description="```campaign\nseries: e0.0.1-vote\ncost: {gpu_h: 4, claude: 0.1}\n```")
    b.epic("d1", "waits for e1", ["initiative:other", "kind:build"]).depends("d1", "e1")
    b.epic("d2", "also waits for e1", ["initiative:other", "kind:build"]).depends("d2", "e1")
    b.child("e1.1", "e1")
    b.epic("e2", "B0 latent scorer", ["initiative:amoeba", "kind:experiment", "track:B", "rphase:0", "roadmap:B0"],
           description="```campaign\ncost: {gpu_h: 30}\n```")
    b.epic("e3", "A1.1 curve", ["initiative:amoeba", "kind:experiment", "track:A", "rphase:1"])
    b.epic("x", "other initiative", ["initiative:other", "kind:build"])
    return b


# --- epic / ranking -------------------------------------------------------------------------
def test_parse_block_and_work():
    blk = parse_block("intro\n```campaign\nseries: s\ncost: {gpu_h: 2, claude: 0.5}\n```\n")
    assert blk["series"] == "s"
    assert work_of(blk["cost"], W) == (12.0, True)
    assert work_of(None, W) == (1.0, False)
    assert parse_block("no block") == {}


def test_rank_phase_first_then_alternates_tracks():
    b = beads()
    cands = [candidate(b.issues[i], W) for i in ("e1", "e2", "e3")]
    r = rank(cands, history=[])
    assert [x.cand.id for x in r][-1] == "e3"          # phase 1 after phase 0
    # A has had lots of work, so B goes first inside phase 0
    r = rank(cands, history=[{"track": "A", "work": 10}])
    assert [x.cand.id for x in r][:2] == ["e2", "e1"]
    # no alternation: more unblocked first
    r = rank(cands, history=[{"track": "A", "work": 10}], alternate=False)
    assert [x.cand.id for x in r][:2] == ["e1", "e2"]


# --- pull -----------------------------------------------------------------------------------
def test_pull_drafts_and_logs(tmp_path):
    c = cfg(initiative="amoeba", campaign={"max_items": 2, "max_work": 100, "target_hours": 999})
    camp = pull(tmp_path, c, beads(), NOW)
    assert [i["epic"] for i in camp["items"]] == ["e1", "e2"]
    cdir = tmp_path / camp["id"]
    assert store.load_state(cdir)["status"] == "draft"
    entry = DecisionLog(cdir).entries()[0]
    assert entry["kind"] == "pull" and {x["epic"] for x in entry["candidates"]} == {"e1", "e2", "e3"}
    assert entry["skipped"] == [{"epic": "e3", "why": "campaign size cap"}]
    assert entry["seeds"][0]["epic"] == "e1" and entry["nodes"] == ["e1", "e2"]


def test_pull_fills_to_the_target_hours_and_excludes_active(tmp_path):
    c = cfg(initiative="amoeba", campaign={"target_hours": 16})        # an experiment defaults to 8 h
    first = pull(tmp_path, c, beads(), NOW)
    assert [i["hours"] for i in first["items"]] == [8.0, 8.0] and first["total_hours"] == 16
    assert first["hours"] == {"target": 16, "experiment_cap": 10.0}
    second = pull(tmp_path, c, beads(), NOW + 1)                   # draft still active: its items are excluded
    assert not {i["epic"] for i in first["items"]} & {i["epic"] for i in second["items"]}


def test_an_item_bigger_than_the_target_is_taken_alone(tmp_path):
    camp = pull(tmp_path, cfg(initiative="amoeba", campaign={"target_hours": 1}), beads(), NOW)
    assert len(camp["items"]) == 1 and camp["total_hours"] == 8


def test_epic_with_open_children_is_pullable_and_blockers_are_pulled_with_it(tmp_path):
    b = beads()
    b.epic("blocked", "waits", ["initiative:amoeba", "kind:build", "rphase:0"]).depends("blocked", "e1")
    b.epic("gated", "waits for a gate", ["initiative:amoeba", "kind:experiment", "rphase:0"])
    b.issues["g"] = {"id": "g", "issue_type": "gate", "status": "open", "labels": [], "comments": [], "title": "g"}
    b.depends("gated", "g")
    c = cfg(initiative="amoeba", campaign={"max_items": 9, "max_work": 999, "target_hours": 999})
    items = {i["id"]: i for i in pull(tmp_path, c, b, NOW)["items"]}
    assert "e1" in items                                    # e1 has an open child task: still pullable
    assert items["blocked"]["after"] == ["e1"]              # not unblocked, but pulled after its blocker
    assert items["gated"]["after"] == ["g"] and items["g"]["kind"] == "gate"   # an open gate becomes a gate node
    ids = list(items)
    assert ids.index("e1") < ids.index("blocked") and ids.index("g") < ids.index("gated")


def test_unblocks_counts_real_dependents_not_children():
    b = beads()
    from campaign.pull import ready_candidates
    cands = {c.id: c for c in ready_candidates(b, cfg(initiative="amoeba"), set())}
    # e1 has dependents d1, d2 (blocks) and a child e1.1 (parent-child): only the two real ones count
    assert cands["e1"].unblocks == 2
    full = b("show", "e1")[0]
    assert len(full["dependents"]) == 3


def test_done_and_parked_epics_are_not_pulled_again(tmp_path):
    c = cfg(initiative="amoeba", campaign={"max_items": 1, "max_work": 100, "target_hours": 999})
    b = beads()
    first = pull(tmp_path, c, b, NOW)
    cdir = tmp_path / first["id"]
    store.approve(cdir, "me", "t")
    run_campaign(cdir, tmp_path, cfg(), b, {"experiment": lambda e, x: Result("done", "ok")})
    second = pull(tmp_path, c, b, NOW + 10)
    assert second["items"][0]["epic"] != first["items"][0]["epic"]         # e1 is open in beads but already done
    assert store.excluded_epics(tmp_path) >= {first["items"][0]["epic"]}
    # parked epics: excluded unless retry_parked
    cdir2 = tmp_path / second["id"]
    store.approve(cdir2, "me", "t")
    run_stopping(cdir2, tmp_path, b, {"experiment": lambda e, x: Result("parked", "needs human", reason="r")})
    parked = second["items"][0]["epic"]
    assert parked in store.excluded_epics(tmp_path)         # its campaign still waits for the owner: active
    st2 = store.load_state(cdir2)
    st2["status"] = "done"                                  # the owner closed the campaign out
    store.save_state(cdir2, st2)
    assert parked in store.excluded_epics(tmp_path) and parked not in store.excluded_epics(tmp_path, retry_parked=True)


def test_pull_nothing_ready(tmp_path):
    assert pull(tmp_path, cfg(initiative="nope"), beads(), NOW) is None


def test_pull_requires_initiative_and_skips_kindless_epics(tmp_path):
    with pytest.raises(SystemExit):
        pull(tmp_path, cfg(), beads(), NOW)
    b = beads()
    b.epic("nokind", "no kind", ["initiative:amoeba", "rphase:0"])
    camp = pull(tmp_path, cfg(initiative="amoeba", campaign={"max_items": 9, "max_work": 999, "target_hours": 999}), b, NOW)
    assert "nokind" not in [i["epic"] for i in camp["items"]]


def test_pull_dry_run_saves_nothing(tmp_path):
    pull(tmp_path, cfg(initiative="amoeba"), beads(), NOW, save=False)
    assert store.list_ids(tmp_path) == []


# --- approval + driver ----------------------------------------------------------------------
def drafted(tmp_path, **over):
    camp = pull(tmp_path, cfg(initiative="amoeba", campaign={"max_items": 3, "max_work": 100, "target_hours": 999}, **over), beads(), NOW)
    return tmp_path / camp["id"], camp


def test_run_refuses_unapproved_or_tampered(tmp_path):
    cdir, camp = drafted(tmp_path)
    with pytest.raises(SystemExit):
        run_campaign(cdir, tmp_path, cfg(), beads(), {})
    store.approve(cdir, "me", "t")
    c = store.load_campaign(cdir)
    c["items"][0]["epic"] = "zzz"
    store.save_campaign(cdir, c)
    with pytest.raises(SystemExit):
        run_campaign(cdir, tmp_path, cfg(), beads(), {})


def test_driver_records_results_and_parks_unknown_kind(tmp_path):
    cdir, camp = drafted(tmp_path)
    store.approve(cdir, "me", "t")
    b = beads()
    seen = []

    def exp(epic, ctx):
        seen.append((epic, ctx.budget["series"]))
        return Result("done", "series finished", artifacts=["pr:1"])

    c = store.load_campaign(cdir)
    c["items"][2]["kind"] = "weird"
    store.save_campaign(cdir, c)
    store.approve(cdir, "me", "t")      # re-freeze after the edit
    st = run_stopping(cdir, tmp_path, b, {"experiment": exp, "weird2": exp})
    assert st["status"] == "halted" and st["halted"]["reason"] == "awaiting human"   # e3 stopped: the owner is awaited
    assert [s[0] for s in seen] == ["e1", "e2"] and seen[0][1] == "e0.0.1-vote"
    assert st["items"]["e3"]["status"] == "parked" and "no handler" in st["items"]["e3"]["reason"]
    assert "campaign" in b.issues["e1"]["comments"][-1]["text"]
    kinds = [e["kind"] for e in DecisionLog(cdir).entries() if e["type"] == "decision"]
    assert kinds.count("item_done") == 2 and "halt" in kinds and "finish" not in kinds


def test_driver_resumes_and_skips_terminal_items(tmp_path):
    cdir, _ = drafted(tmp_path)
    store.approve(cdir, "me", "t")
    calls = []

    def h(epic, ctx):
        calls.append(epic)
        if epic == "e2" and calls.count("e2") == 1 and (cdir / "PAUSE").exists() is False:
            (cdir / "PAUSE").write_text("x")      # operator pauses during e2
        return Result("done", "ok")

    st = run_campaign(cdir, tmp_path, cfg(), beads(), {"experiment": h})
    assert st["status"] == "paused" and calls == ["e1", "e2"]
    (cdir / "PAUSE").unlink()
    st = run_campaign(cdir, tmp_path, cfg(), beads(), {"experiment": h})
    assert calls == ["e1", "e2", "e3"]                      # e1, e2 were terminal: not re-run
    assert st["status"] == "done" and st["items"]["e3"]["status"] == "done"


def test_driver_halts_after_consecutive_failures_and_catches_crashes(tmp_path):
    cdir, _ = drafted(tmp_path)
    store.approve(cdir, "me", "t")

    def boom(epic, ctx):
        raise RuntimeError("kaput")

    st = run_stopping(cdir, tmp_path, beads(), {"experiment": boom}, max_consecutive_failures=2)
    assert st["status"] == "halted" and "2 failures" in st["halted"]["reason"]
    assert st["items"]["e1"]["status"] == "failed" and "kaput" in st["items"]["e1"]["summary"]
    assert st["items"]["e3"]["status"] == "retry_wait"       # crashes are retried once before they count


def test_driver_stop_file_halts(tmp_path):
    cdir, _ = drafted(tmp_path)
    store.approve(cdir, "me", "t")
    (cdir / "STOP").write_text("x")
    st = run_campaign(cdir, tmp_path, cfg(), beads(), {"experiment": lambda e, c: Result("done", "ok")})
    assert st["status"] == "halted" and st["items"] == {}


# --- policies -------------------------------------------------------------------------------
def env(tmp_path, b, policy, **kw):
    cdir, _ = drafted(tmp_path)
    return policies.Env(root=tmp_path, cdir=cdir, cfg=cfg(initiative="amoeba", continuation={"policy": policy, **kw}),
                        br=b, now=NOW + 60, log=DecisionLog(cdir))


def test_manual_waits(tmp_path):
    assert policies.get("manual").evaluate(env(tmp_path, beads(), "manual")).action == "wait"


def test_gate_files_once_then_follows_the_answer(tmp_path):
    b = beads()
    e = env(tmp_path, b, "gate")
    p = policies.get("gate")
    assert p.evaluate(e).action == "wait"
    assert p.evaluate(e).action == "wait"
    gates = [i for i in b.issues.values() if i["issue_type"] == "gate"]
    assert len(gates) == 1 and "gate:campaign-next" in gates[0]["labels"]
    b.close(gates[0]["id"], "approved: go")
    assert p.evaluate(e).action == "start"
    b.issues[gates[0]["id"]]["comments"].append({"text": "revise: smaller"})
    d = p.evaluate(e)
    assert d.action == "reject" and "smaller" in d.reason


def test_timeout_auto_approves_unless_vetoed(tmp_path):
    b = beads()
    e = env(tmp_path, b, "timeout", timeout_h=1)
    assert policies.get("timeout").evaluate(e).action == "wait"          # drafted at NOW, env.now = NOW+60
    e.now = NOW + 3700
    assert policies.get("timeout").evaluate(e).action == "start"
    g = next(i for i in b.issues.values() if i["issue_type"] == "gate")
    b.close(g["id"], "revise: no")
    assert policies.get("timeout").evaluate(e).action == "reject"


def test_auto_respects_daily_cap(tmp_path):
    e = env(tmp_path, beads(), "auto", max_campaigns_per_day=1)
    assert policies.get("auto").evaluate(e).action == "start"
    e.started_today = 1
    assert policies.get("auto").evaluate(e).action == "wait"


# --- tick + report --------------------------------------------------------------------------
def test_tick_pulls_approves_and_spawns_with_auto(tmp_path):
    c = cfg(initiative="amoeba", continuation={"policy": "auto"})
    meta = tmp_path / "meta"
    spawned = []
    notes = tick(meta, c, beads(), NOW, spawn=lambda d: spawned.append(d.name) or os.getpid())
    root = config.campaigns_root(meta, c)
    cid = store.list_ids(root)[0]
    assert spawned == [cid] and store.is_approved(store.load_campaign(root / cid))
    assert any("digest written" in n for n in notes)
    # the runner is "alive" (our own pid) and marked running: next tick leaves it alone and reports nothing new
    st = store.load_state(root / cid)
    st.update(status="running", pid=os.getpid())
    store.save_state(root / cid, st)
    notes = tick(meta, c, beads(), NOW + 60, spawn=lambda d: spawned.append("again") or 1)
    assert spawned == [cid] and notes == [f"running: {cid}"]


def test_tick_restarts_a_crashed_runner(tmp_path):
    c = cfg(initiative="amoeba", continuation={"policy": "auto"})
    meta = tmp_path / "meta"
    spawned = []
    tick(meta, c, beads(), NOW, spawn=lambda d: spawned.append(d.name) or 1)
    root = config.campaigns_root(meta, c)
    cid = store.list_ids(root)[0]
    st = store.load_state(root / cid)
    st.update(status="running", pid=2 ** 22 + 12345)       # dead pid
    store.save_state(root / cid, st)
    tick(meta, c, beads(), NOW + 60, spawn=lambda d: spawned.append(d.name) or 1)
    assert spawned == [cid, cid]


def test_tick_manual_drafts_once_and_waits(tmp_path):
    c = cfg(initiative="amoeba")
    meta = tmp_path / "meta"
    n1 = tick(meta, c, beads(), NOW, spawn=lambda d: 1)
    n2 = tick(meta, c, beads(), NOW + 10, spawn=lambda d: 1)
    root = config.campaigns_root(meta, c)
    assert len(store.list_ids(root)) == 1
    assert any("waiting on" in n for n in n1) and any("waiting on" in n for n in n2)


def test_tick_rejected_draft_is_replaced(tmp_path):
    c = cfg(initiative="amoeba", continuation={"policy": "gate"})
    meta = tmp_path / "meta"
    b = beads()
    tick(meta, c, b, NOW, spawn=lambda d: 1)
    g = next(i for i in b.issues.values() if i["issue_type"] == "gate")
    b.close(g["id"], "revise: pick B0 first")
    notes = tick(meta, c, b, NOW + 10, spawn=lambda d: 1)
    assert any(n.startswith("rejected") for n in notes)
    tick(meta, c, b, NOW + 20, spawn=lambda d: 1)
    root = config.campaigns_root(meta, c)
    assert len(store.list_ids(root)) == 2


def test_report_digest_sections(tmp_path):
    cdir, camp = drafted(tmp_path)
    store.approve(cdir, "me", "2026-12-20T00:00:00Z")
    b = beads()
    run_stopping(cdir, tmp_path, b, {"experiment": lambda e, c: Result("done", "ok") if e == "e1" else Result("parked", "needs charter", reason="gate:charter open")})
    text = report.build_digest(tmp_path, NOW - 3600, NOW + 5, b)
    assert "## Finished" in text and "e1" in text
    assert "needs you" in text and "gate:charter open" in text
    assert "Drift from beads" in text and "e1 is open in beads but done" in text
    assert report.due({}, cfg(), NOW) and not report.due({"last_report": NOW}, cfg(), NOW + 60)


def test_dry_run_leaves_the_real_campaign_untouched(tmp_path):
    cdir, _ = drafted(tmp_path)
    store.approve(cdir, "me", "t")
    before = (store.load_state(cdir), (cdir / "decisions.jsonl").read_text())
    b = beads()
    seen = []
    st = run_campaign(cdir, tmp_path, cfg(), b, {"experiment": lambda e, c: seen.append((e, c.dry_run)) or Result("done", "plan")},
                      dry_run=True)
    assert st["status"] == "done" and seen and all(d for _, d in seen)
    assert (store.load_state(cdir), (cdir / "decisions.jsonl").read_text()) == before
    assert not any(c[0] == "comments" for c in b.calls)


# --- several initiatives --------------------------------------------------------------------
def two_initiatives():
    b = FakeBeads()
    b.epic("t1", "tooling, later phase", ["initiative:tooling", "kind:build", "rphase:3"])
    b.epic("t2", "tooling, low priority", ["initiative:tooling", "kind:build", "rphase:0"])
    b.epic("r1", "research", ["initiative:research", "kind:experiment", "rphase:1"])
    b.epic("both", "in both", ["initiative:tooling", "initiative:research", "kind:build"])
    b.epic("z", "not listed", ["initiative:elsewhere", "kind:build"])
    for eid, prio in {"t1": 0, "t2": 3, "r1": 1, "both": 2, "z": 0}.items():
        b.issues[eid]["priority"] = prio
    return b


def seeds_of(tmp_path, initiative, **size):
    size = {"max_items": 99, "target_hours": 999, **size}
    camp = pull(tmp_path, cfg(initiative=initiative, campaign=size), two_initiatives(), NOW)
    return [i["id"] for i in camp["items"]], camp


@pytest.mark.parametrize("initiative", ["tooling", ["tooling"]])
def test_one_initiative_ranks_by_phase_not_priority(tmp_path, initiative):
    assert seeds_of(tmp_path, initiative)[0] == ["t2", "t1", "both"]


def test_initiative_list_pulls_in_priority_order_across_them(tmp_path):
    assert seeds_of(tmp_path, ["tooling", "research"])[0] == ["t1", "r1", "both", "t2"]


def test_initiative_list_shares_one_hour_budget(tmp_path):
    hours = dict(config.DEFAULTS["campaign"]["default_hours"])
    ids, camp = seeds_of(tmp_path, ["research", "tooling"], target_hours=hours["build"] + hours["experiment"])
    assert ids == ["t1", "r1"] and camp["total_hours"] == camp["hours"]["target"]


def test_initiative_list_empty_is_refused(tmp_path):
    with pytest.raises(SystemExit):
        pull(tmp_path, cfg(initiative=[]), two_initiatives(), NOW)


def test_initiative_list_scopes_owner_lists_and_channel(tmp_path):
    (tmp_path / ".heliograph").mkdir()
    (tmp_path / ".heliograph" / "campaign.yaml").write_text("initiative: [tooling, research]\n")
    assert guide.scope_initiatives(tmp_path, config.load(tmp_path)) == ["tooling", "research"]
    assert resolve_initiatives({}, tmp_path) == ["tooling", "research"]


def test_initiative_list_labels_the_campaign_gate(tmp_path):
    b = two_initiatives()
    c = cfg(initiative=["tooling", "research"])
    cdir = tmp_path / pull(tmp_path, c, b, NOW)["id"]
    env = policies.Env(root=tmp_path, cdir=cdir, br=b, cfg=c, now=NOW, log=None)
    gate = policies._ensure_gate(env)
    assert {"initiative:tooling", "initiative:research"} <= set(gate["labels"])


def test_a_driver_that_dies_on_an_error_does_not_leave_the_state_running(tmp_path):
    cdir, _ = drafted(tmp_path)
    store.approve(cdir, "me", "t")

    def die(epic, ctx):
        raise KeyboardInterrupt      # not an Exception: nothing inside the loop catches it

    with pytest.raises(KeyboardInterrupt):
        run_stopping(cdir, tmp_path, beads(), {"experiment": die})
    st = store.load_state(cdir)
    assert st["status"] == "halted" and st["pid"] is None and "driver error" in st["halted"]["reason"]
