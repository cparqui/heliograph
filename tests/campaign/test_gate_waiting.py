"""An item held by a gate waits alone: the rest runs, and the owner's answer resumes it."""
from __future__ import annotations

import json

from campaign import guide, store
from campaign.tick import _gate_answered, _item_answered
from campaign.types import Result
from channels import describe
from fake_beads import FakeBeads
from test_subgraph import Clock, Recorder, drive, epic, gate, mk, node


def held():
    return Result("parked", "awaiting gate:charter G", reason="awaiting gate:charter G", artifacts=["gate:G"], retry=True)


def campaign(tmp_path):
    b = FakeBeads()
    for e, after in (("A", []), ("B", ["A"]), ("C", [])):
        epic(b, e, "experiment", after=after)
    gate(b, "G", labels=["gate:charter"])
    cdir = mk(tmp_path, [node("A", "experiment"), node("B", "experiment", ["A"]), node("C", "experiment")])
    calls = iter([held(), Result("done", "ok")])
    return b, cdir, Recorder({"A": lambda e, ctx: next(calls)})


def test_others_run_while_one_waits_and_approval_resumes_it(tmp_path):
    b, cdir, rec = campaign(tmp_path)
    seen = {}

    def answer(c):
        if c.polls == 2:
            seen.update(store.load_state(cdir))
            b.close("G", "approved: ok")
    st = drive(cdir, b, rec, Clock(answer))
    assert rec.ran == ["A", "C", "A", "B"] and st["status"] == "done"
    assert seen["status"] == "waiting" and seen["items"]["A"]["status"] == "waiting"
    assert [(e["gate"], e["unblocks"]) for e in seen["awaited"]] == [("G", ["A", "B"])]
    assert describe.describe_words(seen["items"]["A"]) == "waiting for your approval"


def test_only_waiting_campaign_reports_and_restarts_on_approval(tmp_path):
    b, cdir, rec = campaign(tmp_path)
    note = tmp_path / "note.txt"
    st = drive(cdir, b, rec, wait_gate_h=1, report={"notify_cmd": f"cat >> {note}"})
    assert st["status"] == "halted" and store.awaiting_human(st) and [e["gate"] for e in st["awaited"]] == ["G"]
    text = note.read_text()
    assert "Approve the charter for epic A" in text and "br close" not in text
    assert not _gate_answered(st, b)
    b.close("G", "approved: ok")
    assert _gate_answered(st, b)
    st = drive(cdir, b, rec)
    assert st["status"] == "done" and rec.ran == ["A", "C", "A", "B"]


def test_answered_question_restarts_an_idle_campaign(tmp_path):
    b = FakeBeads()
    epic(b, "A", "experiment")
    b.child("A.1", "A")
    cdir = mk(tmp_path, [node("A", "experiment")])
    rec = Recorder({"A": Result("parked", "QUESTION: which?", reason="q", kind="question", artifacts=["task:A.1"])})
    st = drive(cdir, b, rec, wait_gate_h=1)
    camp = store.load_campaign(cdir)
    assert not _item_answered(st, camp, b, {})
    b.issues["A.1"]["comments"].append({"text": "postgres", "author": "tai"})
    assert _item_answered(st, camp, b, {})


def test_live_campaign_approves_a_merge_gate_once_its_pr_is_merged(tmp_path, monkeypatch):
    b, cdir, rec = campaign(tmp_path)
    b.issues["G"].update(labels=["gate:build-to-deploy"], description="Merge PR https://github.com/acme/app/pull/1")
    pr = {"state": "OPEN"}
    monkeypatch.setattr(guide, "default_gh", lambda args, cwd=None: json.dumps(pr))

    def merge(c):
        if c.polls == 2:
            assert b.issues["G"]["status"] == "open"
            pr["state"] = "MERGED"
    st = drive(cdir, b, rec, Clock(merge))
    assert st["status"] == "done" and rec.ran == ["A", "C", "A", "B"]
    assert b.issues["G"]["close_reason"] == "approved: merged PR https://github.com/acme/app/pull/1"
