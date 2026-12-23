import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "heliograph" / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "campaign"))

from campaign import store  # noqa: E402
from channels import describe  # noqa: E402
from channels.base import FileChannel, Reply  # noqa: E402
from channels.bridge import Bridge  # noqa: E402
from fake_beads import FakeBeads  # noqa: E402

T0 = 1766246700.0   # 2025-12-20 16:05:00 UTC


def iso(ts):
    import time
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def beads():
    b = FakeBeads()
    b.epic("pl-amoeba-aaa", "pl-amoeba-aaa: Phase 0 build", ["initiative:amoeba-roadmap", "roadmap:E1"])
    b.epic("pl-amoeba-bbb", "Charter drafting", ["initiative:amoeba-roadmap", "roadmap:E2"])
    b.epic("pl-amoeba-ccc", "Round runner", ["initiative:amoeba-roadmap", "roadmap:E3"])
    b.epic("pl-amoeba-ddd", "Late experiment", ["initiative:amoeba-roadmap"])
    return b


def node(i, kind, stage=None, epic=None, **kw):
    epic = epic or i.split("#")[0]
    return {"id": i, "kind": kind, "epic": epic, **({"stage": stage} if stage else {}), "after": [], "title": f"{epic} - {stage or kind}", **kw}


def mk(root, cid, status, items, recs, started=T0, **st):
    cdir = root / cid
    store.save_campaign(cdir, {"id": cid, "created": iso(T0), "items": items})
    store.save_state(cdir, {"status": status, "items": recs, "started": iso(started),
                            "pid": os.getpid() if status in ("running", "waiting") else None, **st})
    return cdir


def bridge(tmp_path, br=None, now=T0 + 3 * 3600 + 20 * 60):
    out = tmp_path / "out.jsonl"
    b = Bridge(FileChannel(out), br or beads(), "tai", tmp_path / "state.json", tmp_path / "campaigns",
               meta=tmp_path, now=lambda: now, initiatives=["*"])

    def say(t="/status"):
        b.handle(Reply("text", t, "42"))
        return json.loads(out.read_text().splitlines()[-1])["text"]
    return b, say


def test_running_campaign_shows_only_itself_without_ids(tmp_path):
    root = tmp_path / "campaigns"
    items = [node("pl-amoeba-aaa", "build"), node("pl-amoeba-bbb#charter", "charter", "charter"),
             node("pl-amoeba-bbb#charter-gate", "gate", "charter", "pl-amoeba-bbb", of="pl-amoeba-bbb#charter"),
             node("pl-amoeba-ccc", "experiment", round=6, max_rounds=10), node("pl-amoeba-ddd", "experiment")]
    recs = {"pl-amoeba-aaa": {"status": "done"},
            "pl-amoeba-bbb#charter": {"status": "done", "awaiting": "g-1"},
            "pl-amoeba-bbb#charter-gate": {"status": "waiting", "awaiting": "g-1"},
            "pl-amoeba-ccc": {"status": "in_progress", "round": 6, "max_rounds": 10},
            "pl-amoeba-ddd": {"status": "blocked", "blocked_by": "pl-amoeba-aaa", "reason": "blocked-by pl-amoeba-aaa"}}
    mk(root, "c-20251220-1", "waiting", items, recs, awaited=[{"gate": "g-1", "node": "x"}, {"gate": "g-2", "node": "y"}])
    mk(root, "c-20251201-1", "done", [node("pl-amoeba-aaa", "build")], {"pl-amoeba-aaa": {"status": "done"}}, finished=iso(T0 - 86400))
    b, say = bridge(tmp_path)
    t = say()
    lines = t.splitlines()
    assert lines[0] == "Amoeba campaign, 20 Dec 16:05: running 3h20m, 1 of 4 done, 2 things need you"
    assert "E1: Phase 0 build: done" in t
    assert "E2: Charter drafting: charter waiting for your approval" in t
    assert "E3: Round runner: running round 6 of 10" in t
    assert "Waiting for earlier steps (1): Late experiment" in t
    assert lines[-1] == "(c-20251220-1)"
    import re
    assert not re.search(r"pl-amoeba|c-2025120[01]-1\b(?!\))", "\n".join(lines[:-1])), t   # no ids in the body
    assert "20251201" not in t                                                          # the finished one is not shown


def test_none_running_shows_last_three(tmp_path):
    root = tmp_path / "campaigns"
    a = [node("pl-amoeba-aaa", "build"), node("pl-amoeba-bbb", "experiment")]
    for n, (cid, days) in enumerate([("c-1", 5), ("c-2", 4), ("c-3", 3), ("c-4", 2)]):
        s = {"pl-amoeba-aaa": {"status": "done"}, "pl-amoeba-bbb": {"status": "parked", "reason": "no PR url recorded"}}
        c = mk(root, cid, "done", a, s, started=T0 - days * 86400, finished=iso(T0 - days * 86400 + 3600))
        camp = store.load_campaign(c)
        camp["created"] = iso(T0 - days * 86400)
        store.save_campaign(c, camp)
    b, say = bridge(tmp_path)
    t = say("/status")
    assert t.startswith("No campaign running.")
    paras = t.split("\n\n")[1:]
    assert len(paras) == 3 and "(c-1)" not in t and paras[0].endswith("(c-4)")
    assert "1 of 2 items finished, 1 stopped" in paras[0]
    assert "Needs you: look at E2: Charter drafting (stopped: no PR url recorded)" in paras[0]
    assert paras[0].startswith("Amoeba campaign, 18 Dec 16:05 finished 18 Dec 17:05")


def test_no_campaigns(tmp_path):
    b, say = bridge(tmp_path)
    assert say() == "No campaign running."


def test_describe_item_stages_and_statuses():
    bd = beads()
    look = lambda i: (bd("show", i) or [None])[0] if i in bd.issues else None  # noqa: E731
    d = lambda **k: describe.describe_item({"epic": "pl-amoeba-bbb", **k}, look)  # noqa: E731
    assert d(id="pl-amoeba-bbb#plan", kind="plan", stage="plan", status="in_progress", worker="onyx-falcon") == \
        "E2: Charter drafting: plan being drafted by onyx-falcon"
    assert d(id="pl-amoeba-bbb#plan-gate", kind="gate", stage="plan", status="waiting").endswith("waiting for your approval of the plan")
    assert d(id="pl-amoeba-bbb#charter", kind="charter", stage="charter", status="in_progress").endswith("drafting its charter")
    assert d(id="pl-amoeba-bbb#charter-gate", kind="gate", stage="charter", status="waiting").endswith("waiting for your approval of the charter")
    assert d(id="pl-amoeba-bbb", kind="build", status="done") == "E2: Charter drafting: done"
    assert d(id="pl-amoeba-bbb", kind="experiment", status="in_progress", round=2).endswith("running round 2")
    assert d(id="pl-amoeba-bbb", kind="build", status="pending").endswith("not started yet")
    assert d(id="pl-amoeba-bbb", kind="build", status="paused").endswith("paused")
    assert d(id="pl-amoeba-bbb", kind="build", status="blocked", reason="blocked-by pl-amoeba-aaa").endswith("blocked until E1: Phase 0 build is done")
    assert d(id="pl-amoeba-bbb", kind="build", status="failed", reason="x").endswith("stopped: x")
    assert describe.describe_item({"id": "e9", "epic": "e9", "title": "pl-e9x: Thing — plan", "status": "pending"}, None) == "Thing: not started yet"
    assert describe.describe_item({"id": "e9", "epic": "e9", "title": "T", "status": "pending"}, lambda i: 1 / 0) == "T: not started yet"


def test_traceback_never_reaches_a_message():
    tb = ("Traceback (most recent call last):\n  File \"/x/driver.py\", line 3, in run\n    boom()\n"
          "ValueError: charter has no goals\n")
    assert describe.failure_text(tb, "campaigns/c-1/run.log") == "ValueError: charter has no goals\ndetails: campaigns/c-1/run.log"
    line = describe.describe_item({"id": "e1", "epic": "e1", "title": "T", "status": "failed", "reason": tb}, None)
    assert line == "T: stopped: ValueError: charter has no goals" and "File" not in line


def test_status_button_uses_same_wording(tmp_path):
    root = tmp_path / "campaigns"
    mk(root, "c-1", "paused", [node("pl-amoeba-aaa", "build")], {"pl-amoeba-aaa": {"status": "paused"}})
    b, say = bridge(tmp_path)
    t = b._status("c-1")
    assert t.startswith("Amoeba campaign, 20 Dec 16:05: paused") and t.endswith("(c-1)")


def test_collapsed_status_one_line_per_epic_and_waiting_group(tmp_path):
    b = FakeBeads()
    b.epic("pl-p0", "P0 Phase 0 build", ["initiative:amoeba-roadmap", "roadmap:P0"])
    b.epic("pl-p1", "P1 Second build", ["initiative:amoeba-roadmap", "roadmap:P1"])
    b.epic("pl-a3", "A0.3 Scoring cost versus generation cost", ["initiative:amoeba-roadmap", "roadmap:A0-3"])
    b.epic("pl-a4", "A0.4 Judge drift", ["initiative:amoeba-roadmap", "roadmap:A0-4"])
    b.epic("pl-w1", "Later one", ["initiative:amoeba-roadmap", "roadmap:A0-1"])
    b.epic("pl-w2", "Later two", ["initiative:amoeba-roadmap", "roadmap:A0-2"])
    items = [node("pl-p0#plan", "plan", "plan", "pl-p0"), node("pl-p0#plan-gate", "gate", "plan", "pl-p0"), node("pl-p0", "build"),
             node("pl-p1#plan", "plan", "plan", "pl-p1"), node("pl-p1#plan-gate", "gate", "plan", "pl-p1"), node("pl-p1", "build"),
             node("pl-a3#charter", "charter", "charter", "pl-a3"), node("pl-a3#charter-gate", "gate", "charter", "pl-a3"),
             node("pl-a3", "experiment"),
             node("pl-a4#charter", "charter", "charter", "pl-a4"), node("pl-a4#charter-gate", "gate", "charter", "pl-a4"),
             node("pl-a4", "experiment", round=2, max_rounds=5),
             node("pl-w1", "experiment"), node("pl-w2#plan", "plan", "plan", "pl-w2"), node("pl-w2", "build")]
    recs = {"pl-p0#plan": {"status": "done", "awaiting": "g1"}, "pl-p0#plan-gate": {"status": "waiting", "awaiting": "g1"},
            "pl-p1#plan": {"status": "done"}, "pl-p1#plan-gate": {"status": "done"}, "pl-p1": {"status": "in_progress"},
            "pl-a3#charter": {"status": "in_progress"},
            "pl-a4#charter": {"status": "done"}, "pl-a4#charter-gate": {"status": "done"},
            "pl-a4": {"status": "in_progress", "round": 2, "max_rounds": 5}}
    mk(tmp_path / "campaigns", "c-1", "waiting", items, recs, awaited=[{"gate": "g1", "node": "x"}])
    _, say = bridge(tmp_path, br=b)
    t = say()
    lines = t.splitlines()
    assert lines[0].endswith(", 0 of 6 done, 1 thing needs you")           # epics, not nodes
    assert "- P0 Phase 0 build: plan waiting for your approval" in lines
    assert "- P1 Second build: plan approved, build running" in lines
    assert "- A0.3 Scoring cost versus generation cost: charter being drafted" in lines
    assert "- A0.4 Judge drift: charter approved, running round 2 of 5" in lines
    assert lines[-2] == "- Waiting for earlier steps (2): A0.1, A0.2"
    assert "A0-3" not in t and "A0.3: A0.3" not in t and "done" not in "\n".join(lines[1:-2])
    assert len(lines) == 1 + 4 + 1 + 1                                                 # head, 4 epics, waiting, id
