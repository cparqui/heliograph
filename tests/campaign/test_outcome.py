"""Experiment outcomes are recorded in beads, can be reopened, and no refused approval is offered."""
import json
import time

import pytest

from campaign import guide, outcome, pull, store
from campaign.config import DEFAULTS
from campaign.decisions import DecisionLog
from campaign.driver import record_outcome
from campaign.handlers.experiment import backfill
from campaign.types import Result
from experiment import driver as xd
from ops import gates as opgates

from fake_beads import FakeBeads

DESC = "```campaign\nseries: s1\n```\n"


def setup():
    br = FakeBeads()
    br.epic("pl-exp-b0", "B0", ["kind:experiment", "initiative:x"], description=DESC)
    br.epic("pl-exp-b2", "B2", ["kind:experiment", "initiative:x"]).depends("pl-exp-b2", "pl-exp-b0")
    br.child("pl-exp-b0.1", "pl-exp-b0", "ready_for_merge")
    br.child("g-b2", "pl-exp-b2")
    br.issues["g-b2"].update(issue_type="gate", parent="pl-exp-b2")
    return br


def finish(br, tmp_path, res):
    record_outcome(br, "pl-exp-b0", res, "campaign", DecisionLog(tmp_path / "log"))


def plateau():
    return Result("done", "plateau; score 0.4", artifacts=["lab-branch:exp/s1"], outcome="not-met")


def test_plateau_closes_not_met_and_dependents_gate_can_be_approved(tmp_path):
    br = setup()
    gate = br("show", "g-b2")[0]
    assert outcome.open_blockers(br, gate)
    it = guide.gate_notes(guide.generic_gate(gate, "tai"), gate, br)
    assert not any(s.startswith("Approve:") for s in it.steps)

    finish(br, tmp_path, plateau())
    for iid in ("pl-exp-b0", "pl-exp-b0.1"):
        assert br.issues[iid]["status"] == "closed"
        assert outcome.NOT_MET in br.issues[iid]["labels"]
    assert "lab-branch:exp/s1" in br.issues["pl-exp-b0"]["close_reason"]
    it = guide.gate_notes(guide.generic_gate(gate, "tai"), gate, br)
    assert any(s.startswith("Approve:") for s in it.steps)
    assert any("did not meet its goal" in s for s in it.steps)
    br("close", "g-b2", "--reason", "approved: ok")
    assert br.issues["g-b2"]["status"] == "closed"


def test_parked_series_stays_open(tmp_path):
    br = setup()
    finish(br, tmp_path, Result("parked", "series halted: crash"))
    finish(br, tmp_path, Result("failed", "handler crashed"))
    assert br.issues["pl-exp-b0"]["status"] == "open"


def test_reopen_puts_it_back_in_a_pull(tmp_path):
    br = setup()
    root = tmp_path / "campaigns"
    cdir = root / "c1"
    store.save_campaign(cdir, {"id": "c1", "items": [{"id": "pl-exp-b0", "epic": "pl-exp-b0", "kind": "experiment"}]})
    store.save_state(cdir, {"status": "done", "items": {"pl-exp-b0": {"status": "done"}}})
    finish(br, tmp_path, plateau())
    assert [e["id"] for e in outcome.listing(br, "x")] == ["pl-exp-b0"]

    outcome.reopen(br, root, "pl-exp-b0", "try a wider spread", "s2", "campaign")
    b0 = br.issues["pl-exp-b0"]
    assert b0["status"] == "open" and outcome.NOT_MET not in b0["labels"]
    assert "series: s2" in b0["description"]
    assert br.issues["pl-exp-b0.1"]["status"] == "open"
    assert any("Earlier result" in c["text"] for c in b0["comments"])
    camp = pull.pull(root, {**DEFAULTS, "initiative": "x"}, br, time.time(), save=False)
    assert "pl-exp-b0" in [store.nid(i) for i in camp["items"]]


def test_backfill_closes_only_finished_series(tmp_path):
    br = setup()
    br.issues["pl-exp-b0"]["labels"].append("repo:lab")
    series = tmp_path / "lab" / xd.SERIES_REL / "s1"
    series.mkdir(parents=True)
    (series / "state.json").write_text(json.dumps({"halted": {"reason": "usage ceiling"}}))
    backfill(br, tmp_path, {}, ["pl-exp-b0"])
    assert br.issues["pl-exp-b0"]["status"] == "open"
    (series / "state.json").write_text(json.dumps({"halted": {"reason": "plateau: no gain"}}))
    backfill(br, tmp_path, {}, ["pl-exp-b0"])
    assert outcome.NOT_MET in br.issues["pl-exp-b0"]["labels"]


def test_cleanup_reports_are_drained_into_the_log_and_onto_the_epic(tmp_path):
    br = setup()
    log = DecisionLog(tmp_path / "log")
    (log.dir / "cleanups.jsonl").write_text(json.dumps({"what": "moved leftovers to rescue/x"}) + "\n")
    record_outcome(br, "pl-exp-b0", Result("parked", "r"), "campaign", log)
    assert [(e["kind"], e["summary"]) for e in log.entries()] == [("cleanup", "moved leftovers to rescue/x")]
    assert any(c[0] == "comments" and c[2] == "pl-exp-b0" for c in br.calls)
    assert not (log.dir / "cleanups.jsonl").exists()


def blocked_gate(label):
    br = setup()      # pl-exp-b2 waits on pl-exp-b0; g-b2 is its gate
    br.issues["g-b2"].update(title=f"Gate: {label}", labels=[label, "initiative:x"])
    return br


@pytest.mark.parametrize("label", ["gate:charter", "gate:plan"])
def test_charter_and_plan_gates_of_a_blocked_epic_can_be_approved(tmp_path, label):
    br = blocked_gate(label)
    gate = br("show", "g-b2")[0]
    it = guide.gate_notes(guide.generic_gate(gate, "tai"), gate, br)
    assert "blocked" not in it.extra
    assert any("br close g-b2 --force " in s for s in it.steps) and any("still waits for" in s and "pl-exp-b0" in s for s in it.steps)
    assert opgates.approve(br, "g-b2", opgates.gate_hash(gate), "dashboard", meta=tmp_path).ok
    assert br.issues["g-b2"]["status"] == "closed" and br.issues["pl-exp-b0"]["status"] == "open"


def test_other_gates_of_a_blocked_epic_keep_waiting():
    br = blocked_gate("gate:build-to-deploy")
    assert outcome.approval_blockers(br, br("show", "g-b2")[0])
    br = blocked_gate("gate:charter")
    br.depends("g-b2", "pl-exp-b0")       # the gate's own blocker still counts
    assert outcome.approval_blockers(br, br("show", "g-b2")[0])


def test_children_of_a_blocked_epic_wait_for_its_blockers():
    br = setup()
    br.epic("pl-kid", "kid", ["kind:build", "initiative:x"])
    br.deps.append(("pl-kid", "pl-exp-b2", "parent-child"))
    assert pull._Graph(br, dict(DEFAULTS), set()).blockers("pl-kid") == ["pl-exp-b0"]
