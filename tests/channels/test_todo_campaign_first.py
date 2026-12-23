"""/status and /todo against a state shaped like the real one: a running campaign whose umbrella node awaits child
epics (one running, two stopped), a plan gate waiting on the owner, and old campaigns full of parked items whose epics
are long closed. Stale items must never show; the sections come in a fixed order."""
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "heliograph" / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "campaign"))

from campaign import guide, store  # noqa: E402
from channels import describe  # noqa: E402
from channels.base import FileChannel, Reply  # noqa: E402
from channels.bridge import Bridge  # noqa: E402
from fake_beads import FakeBeads  # noqa: E402

T0 = 1766246700.0   # 2025-12-20 16:05:00 UTC
INI = "amoeba-roadmap"
LAB = [f"initiative:{INI}"]


def iso(ts):
    import time
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def node(i, kind, stage=None, epic=None, **kw):
    epic = epic or i.split("#")[0]
    return {"id": i, "kind": kind, "epic": epic, **({"stage": stage} if stage else {}), "after": [], "title": f"{epic} - {kind}", **kw}


def save(root, cid, status, items, recs, **st):
    cdir = root / cid
    store.save_campaign(cdir, {"id": cid, "created": iso(T0), "initiative": INI, "items": items})
    store.save_state(cdir, {"status": status, "items": recs, "started": iso(T0),
                            "pid": os.getpid() if status in ("running", "waiting") else None, **st})


def world(tmp_path):
    b = FakeBeads()
    b.epic("pl-p0", "Phase 0", LAB + ["roadmap:P0", "kind:build"])
    for k, t, rm in (("pl-k1", "Scoring harness", "A0-1"), ("pl-k2", "Judge drift", "A0-2"), ("pl-k3", "Cost model", "A0-3")):
        b.epic(k, t, LAB + [f"roadmap:{rm}", "kind:build"])
    b.epic("pl-q", "Round runner", LAB + ["roadmap:E3"])
    for z, t in (("pl-z1", "Closed long ago"), ("pl-z2", "Finished later"), ("pl-z3", "Still stuck one"), ("pl-z4", "Still stuck two")):
        b.epic(z, t, LAB, status="closed" if z == "pl-z1" else "open")
    b.issues["pl-z1"]["status"] = "closed"
    b.issues["g-plan"] = {"id": "g-plan", "title": "Gate: plan approval", "issue_type": "gate", "status": "open", "assignee": "tai",
                          "labels": ["gate:plan"] + LAB, "comments": [], "dependent_count": 1,
                          "description": "## What's being approved\n\nThe plan for the round runner and its 2 child epics."}
    b.issues["g-other"] = {"id": "g-other", "title": "Gate: build-to-deploy", "issue_type": "gate", "status": "open",
                           "assignee": "tai", "labels": ["gate:build-to-deploy", "initiative:other-project"], "comments": [], "dependent_count": 0}
    b.issues["g-old"] = {"id": "g-old", "title": "Gate: build-to-deploy", "issue_type": "gate", "status": "open", "assignee": "tai",
                         "labels": ["gate:build-to-deploy"] + LAB, "comments": [], "dependent_count": 0,
                         "description": "## What's being approved\n\nsomething from an earlier campaign"}
    root = tmp_path / "campaigns"
    kids = ["child:pl-k1", "child:pl-k2", "child:pl-k3"]
    save(root, "c-20251220-1", "waiting",
         [node("pl-p0#plan", "plan", "plan"), node("pl-p0#plan-gate", "gate", "plan"), node("pl-p0", "build"),
          node("pl-k1", "build"), node("pl-k2", "build"), node("pl-k3", "build"),
          node("pl-q#plan", "plan", "plan"), node("pl-q#plan-gate", "gate", "plan"), node("pl-q", "build")],
         {"pl-p0#plan": {"status": "done"}, "pl-p0#plan-gate": {"status": "done"},
          "pl-p0": {"status": "done", "artifacts": kids, "summary": "umbrella: waiting for 3 child epics"},
          "pl-k1": {"status": "in_progress"},
          "pl-k2": {"status": "parked", "kind": "question", "artifacts": ["task:pl-k2.1"],
                    "reason": "QUESTION: should the judge use the held-out set or the dev set?"},
          "pl-k3": {"status": "failed", "reason": "review loop exhausted after 2 revisions"},
          "pl-q#plan": {"status": "done", "awaiting": "g-plan"}, "pl-q#plan-gate": {"status": "waiting", "awaiting": "g-plan"}},
         awaited=[{"gate": "g-plan", "node": "pl-q#plan-gate", "epic": "pl-q", "unblocks": ["pl-q"]},
                  {"gate": None, "node": "pl-p0", "epic": "pl-p0", "unblocks": []},       # waits for children, not a human
                  {"gate": "g-closed", "node": "x", "epic": "pl-k1", "unblocks": []}])
    b.issues["g-closed"] = {"id": "g-closed", "title": "old", "issue_type": "gate", "status": "closed", "assignee": "tai", "labels": LAB}
    park = lambda r: {"status": "parked", "reason": r}  # noqa: E731
    save(root, "c-20251201-1", "halted",
         [node(z, "build") for z in ("pl-z1", "pl-z2", "pl-z3")],
         {"pl-z1": park("no PR url recorded"), "pl-z2": park("no PR url recorded"), "pl-z3": park("review loop exhausted after 2 revisions")},
         halted={"reason": "max failures"})
    save(root, "c-20251205-1", "done", [node("pl-z4", "build")], {"pl-z4": park("no PR url recorded")}, finished=iso(T0))
    save(root, "c-20251210-1", "done", [node("pl-z2", "build")], {"pl-z2": {"status": "done"}}, finished=iso(T0))   # z2 finished later
    return b, root


def bridge(tmp_path, br):
    out = tmp_path / "out.jsonl"
    b = Bridge(FileChannel(out), br, "tai", tmp_path / "state.json", tmp_path / "campaigns", meta=tmp_path, gh=lambda a: None,
               now=lambda: T0 + 3 * 3600 + 20 * 60, initiatives=[INI])

    def say(t):
        n = len(out.read_text().splitlines()) if out.exists() else 0
        b.handle(Reply("text", t, "42"))
        return [json.loads(l) for l in out.read_text().splitlines()[n:]]
    return b, say


def test_status_headline_counts_only_human_waits_and_explains_umbrella(tmp_path):
    br, _ = world(tmp_path)
    _, say = bridge(tmp_path, br)
    t = say("/status")[0]["text"]
    lines = t.splitlines()
    assert lines[0] == "Amoeba campaign, 20 Dec 16:05: running 3h20m, 0 of 5 done, 1 stopped, 2 things need you"
    p0 = next(l for l in lines if l.startswith("- P0: Phase 0"))
    assert "plan approved, build in progress" in p0 and "done" not in p0.replace("0 of", "")
    assert "waiting for the 3 build epics of P0: Phase 0 to finish (1 of 3 running, 2 stopped)" in p0
    assert "plan approved, build in progress, waiting for the 3 build epics" in p0 and "approval" not in p0


def test_umbrella_words_without_a_plan_stage():
    kids = [{"id": f"k{i}", "kind": "build", "state": s} for i, s in enumerate(["running", "stopped", "stopped"])]
    assert describe.waiting_for_children({"id": "u", "epic": "u", "title": "Phase 0"}, kids) == \
        "waiting for the 3 build epics of Phase 0 to finish (1 of 3 running, 2 stopped)"
    assert describe.describe_words({"id": "u", "epic": "u", "kind": "build", "status": "done"}, None, kids).startswith("waiting for the 3 build")
    assert describe.describe_words({"id": "u", "epic": "u", "kind": "build", "status": "done"}, None, [{"id": "k", "kind": "build", "state": "done"}]) == "done"


def test_todo_sections_in_order_and_stale_items_absent(tmp_path):
    br, _ = world(tmp_path)
    b, say = bridge(tmp_path, br)
    ms = say("/todo")
    assert len(ms) == 1                                            # one message; nothing else until asked
    menu = ms[0]["text"]
    assert [a["label"] for a in ms[0]["actions"]] == [
        "1. Approve the plan for E3: Round runner", "2. A0.2: Judge drift", "3. A0.3: Cost model"]
    assert menu.index("Needs you now") < menu.index("Stopped in this campaign") < menu.index("stopped in earlier campaigns")
    assert "2 epics stopped in earlier campaigns. /parked to review them" in menu
    assert "1 other open gate not tied to this campaign" in menu   # g-old; g-other is another project
    seen = [ms[0]]
    for a, labels in zip(ms[0]["actions"], (["Approve", "Revise", "View"], ["Answer", "Accept defaults", "Drop"], ["Retry", "Drop"])):
        n = len((tmp_path / "out.jsonl").read_text().splitlines())
        b.handle(Reply("action", a["id"], "42", ms[0]["ref"]))
        got = [json.loads(l) for l in (tmp_path / "out.jsonl").read_text().splitlines()[n:]]
        assert len(got) == 1 and [x["label"] for x in got[0]["actions"]] == labels
        seen.append(got[0])
    assert "It delivers: The plan for the round runner" in seen[1]["text"] and "br close g-plan" in seen[1]["text"]
    assert "should the judge use the held-out set or the dev set?" in seen[2]["text"]
    assert "review loop exhausted after 2 revisions" in seen[3]["text"]
    blob = "\n".join(m["text"] for m in seen)
    assert "g-other" not in blob and "pl-z1" not in blob and "Closed long ago" not in blob and "Finished later" not in blob
    # ids only inside copy-paste commands
    assert not re.search(r"pl-\w+", re.sub(r"`[^`]*`", "", blob))


def test_parked_lists_only_open_epics_grouped_by_reason(tmp_path):
    br, _ = world(tmp_path)
    _, say = bridge(tmp_path, br)
    t = say("/parked")[0]["text"]
    assert "Still stuck one" in t and "Still stuck two" in t
    assert "Closed long ago" not in t and "Finished later" not in t and "pl-" not in t
    assert t.count("(1)") == 2                                    # two reasons, one epic each
    assert "ran out of attempts" in t and "no PR URL was recorded" in t


def test_nothing_needs_you_says_what_the_campaign_is_doing(tmp_path):
    br, root = world(tmp_path)
    br.issues["g-plan"]["status"] = "closed"
    st = store.load_state(tmp_path / "campaigns" / "c-20251220-1")
    for k in ("pl-k2", "pl-k3"):
        st["items"][k] = {"status": "done"}
    st["awaited"] = []
    store.save_state(tmp_path / "campaigns" / "c-20251220-1", st)
    _, say = bridge(tmp_path, br)
    ms = say("/todo")
    assert ms[0]["text"].startswith("Nothing needs you. The campaign is ") and ms[0]["text"].split("\n\n")[0].endswith(".")
    assert len(ms) == 1
    assert "Stopped in this campaign" not in "".join(m["text"] for m in ms)


def test_answer_button_comments_on_the_task_and_redispatches(tmp_path):
    br, _ = world(tmp_path)
    br.issues["pl-k2.1"] = {"id": "pl-k2.1", "comments": []}
    b, say = bridge(tmp_path, br)
    b.run = lambda cmd: runs.append(cmd)
    runs = []
    menu = say("/todo")[0]
    b.handle(Reply("action", menu["actions"][1]["id"], "42", menu["ref"]))
    ms = [None, json.loads((tmp_path / "out.jsonl").read_text().splitlines()[-1])]
    ans = next(a for a in ms[1]["actions"] if a["label"] == "Answer")
    b.handle(Reply("action", ans["id"], "42", ms[1]["ref"]))
    prompt = json.loads(Path(tmp_path / "out.jsonl").read_text().splitlines()[-1])
    assert prompt["text"] == "What is your answer?"
    b.handle(Reply("text", "use the dev set", "42", prompt["ref"]))
    assert "use the dev set" in str(br.issues["pl-k2.1"]["comments"])
    assert runs[-1][-3:] == ["--action", "revise", "pl-k2.1"]


def test_cli_filters_match_the_bridge(tmp_path):
    br, root = world(tmp_path)
    t = guide.build_todo(root, tmp_path, br, lambda a: None, "tai", [INI])
    assert [i.title for i in t.needs] == ["Approve the plan for E3: Round runner", "A0.2: Judge drift: waiting for your answer"]
    assert [i.extra["label"] for i in t.stopped] == ["A0.3: Cost model"]
    assert sorted(i.extra["label"] for i in t.old) == ["Still stuck one", "Still stuck two"]
    assert t.other_gates == 1
    text = guide.render_todo(t)
    assert text.index("Needs you now") < text.index("Stopped in this campaign") < text.index("stopped in earlier campaigns")
    assert "g-other" not in text
    everything = guide.build_todo(root, tmp_path, br, lambda a: None, "tai", ["*"])      # unscoped still sees the foreign gate
    assert everything.other_gates == 2
