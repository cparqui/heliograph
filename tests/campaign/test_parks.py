"""Park kinds, auto-retry of transient parks, and owner actions resuming a stopped item in the running campaign."""
from __future__ import annotations

from campaign import store
from campaign.decisions import DecisionLog
from campaign.types import Result
from fake_beads import FakeBeads
from test_subgraph import Clock, Recorder, cfg, drive, epic, mk, node


def seq(*results):
    """A handler script: successive calls return successive results (the last one repeats)."""
    it = iter(results)
    last: list = []

    def h(e, ctx):
        r = next(it, None)
        if r is None:
            r = last[0]
        last[:] = [r]
        if isinstance(r, Exception):
            raise r
        return r
    return h


def transient(why="dispatch refused: network"):
    return Result("failed", why, reason=why, kind="transient")


def decisions(cdir, kind):
    return [e for e in DecisionLog(cdir).entries() if e["type"] == "decision" and e["kind"] == kind]


def comments(b, eid):
    return [c["text"] for c in b.issues[eid]["comments"]]


def one(tmp_path, b=None, items=None):
    b = b or FakeBeads()
    epic(b, "A")
    return b, mk(tmp_path, items or [node("A", "build")])


# ---- auto-retry ------------------------------------------------------------------------------
def test_transient_retries_with_backoff_then_succeeds_quietly(tmp_path):
    b, cdir = one(tmp_path)
    rec = Recorder({"A": seq(transient(), transient(), Result("done", "ok"))})
    clock = Clock()
    st = drive(cdir, b, rec, clock)
    assert st["status"] == "done" and st["items"]["A"]["status"] == "done" and rec.ran == ["A"] * 3
    retries = decisions(cdir, "item_retry")
    assert len(retries) == 2 and "retry 1/3 in 1 min" in retries[0]["summary"] and "retry 2/3 in 5 min" in retries[1]["summary"]
    assert clock.t - 1_800_000_000.0 >= 6 * 60            # waited 1 + 5 minutes
    assert not any("failed" in t for t in comments(b, "A"))   # the owner heard nothing about the retried failures


def test_transient_exhausted_stops_item_notifies_and_waits_for_owner(tmp_path):
    b, cdir = one(tmp_path)
    note = tmp_path / "notes.txt"
    rec = Recorder({"A": seq(transient())})
    st = drive(cdir, b, rec, wait_gate_h=1, report={"notify_cmd": f"cat >> {note}"})
    assert rec.ran == ["A"] * 4                                   # first run + 3 retries
    assert st["items"]["A"]["status"] == "failed" and st["items"]["A"]["kind"] == "transient"
    assert st["status"] == "halted" and store.awaiting_human(st)      # never `done` with a stopped item
    assert [r["summary"].split(";")[1].strip()[:9] for r in decisions(cdir, "item_retry")] == ["retry 1/3", "retry 2/3", "retry 3/3"]
    assert "after 3 automatic retries" in note.read_text() and len(comments(b, "A")) == 1


def test_crash_retries_once_other_never(tmp_path):
    b, cdir = one(tmp_path)
    rec = Recorder({"A": seq(RuntimeError("boom"), Result("done", "ok"))})
    st = drive(cdir, b, rec)
    assert st["status"] == "done" and rec.ran == ["A", "A"]
    assert decisions(cdir, "item_retry")[0]["summary"].find("crash") > 0
    b2, cdir2 = one(tmp_path / "x", items=None)
    rec2 = Recorder({"A": seq(RuntimeError("boom"))})
    st2 = drive(cdir2, b2, rec2)
    assert rec2.ran == ["A", "A"] and st2["items"]["A"]["status"] == "failed" and st2["items"]["A"]["kind"] == "crash"
    b3, cdir3 = one(tmp_path / "y")
    rec3 = Recorder({"A": Result("parked", "needs a human", reason="r")})
    st3 = drive(cdir3, b3, rec3)
    assert rec3.ran == ["A"] and st3["items"]["A"]["kind"] == "other" and not decisions(cdir3, "item_retry")


def test_retry_policy_is_configurable(tmp_path):
    b, cdir = one(tmp_path)
    rec = Recorder({"A": seq(transient())})
    drive(cdir, b, rec, retry={"transient": {"backoff_min": [2], "max": 1}})
    assert rec.ran == ["A", "A"]


# ---- owner actions resume in place -------------------------------------------------------------
def park_then(act, kind="other", seen_task=False, **over):
    """A campaign whose item A stops (kind) and a hook that does `act(b, clock)` on the owner's behalf at poll 2."""
    def run(tmp_path):
        b = FakeBeads()
        epic(b, "A", "experiment")
        b.child("A.1", "A")
        epic(b, "B", "experiment", after=["A"])
        cdir = mk(tmp_path, [node("A", "experiment"), node("B", "experiment", ["A"])])
        arts = ["task:A.1"] if kind == "question" else []
        rec = Recorder({"A": seq(Result("parked", "blocked: QUESTION which db?", reason="q", kind=kind, artifacts=arts),
                                 Result("done", "ok")), })
        clock = Clock(lambda c: act(b, c) if c.polls == 2 else None)
        st = drive(cdir, b, rec, clock, **over)
        return b, cdir, rec, st
    return run


def test_retry_comment_resumes_the_item_and_its_dependents(tmp_path):
    b, cdir, rec, st = park_then(lambda b, c: b("comments", "add", "A", "--message", "retry"))(tmp_path)
    assert rec.ran == ["A", "A", "B"] and st["status"] == "done"
    assert st["items"]["A"]["resumes"] == 1
    r = decisions(cdir, "item_resumed")
    assert len(r) == 1 and "retry" in r[0]["summary"]


def test_answer_on_a_question_task_resumes_only_question_items(tmp_path):
    answer = lambda b, c: b.issues["A.1"]["comments"].append({"text": "use postgres", "author": "tai"})  # noqa: E731
    b, cdir, rec, st = park_then(answer, kind="question")(tmp_path)
    assert rec.ran == ["A", "A", "B"] and st["status"] == "done"
    assert "answer" in decisions(cdir, "item_resumed")[0]["summary"]
    # the same comment on a non-question stop does not resume it: the campaign ends awaiting the owner
    b, cdir, rec, st = park_then(answer, kind="other", wait_gate_h=1)(tmp_path / "o")
    assert rec.ran == ["A"] and st["status"] == "halted" and store.awaiting_human(st)


def test_assignee_or_label_change_resumes(tmp_path):
    def act(b, c):
        b.issues["A.1"]["assignee"] = "quiet-seal"
    b, cdir, rec, st = park_then(act)(tmp_path)
    assert rec.ran == ["A", "A", "B"] and "changed" in decisions(cdir, "item_resumed")[0]["summary"]


def test_drop_is_terminal_and_blocks_dependents_clearly(tmp_path):
    b, cdir, rec, st = park_then(lambda b, c: b("comments", "add", "A", "--message", "Drop"))(tmp_path)
    assert rec.ran == ["A"] and st["items"]["A"]["status"] == "dropped"
    assert st["items"]["B"]["status"] == "blocked" and "dropped by the owner" in st["items"]["B"]["reason"]
    assert st["status"] == "done"      # everything done or dropped (B is blocked by the drop)


def test_epic_closed_meanwhile_resolves_the_stopped_item(tmp_path):
    def act(b, c):
        b.issues["A"]["status"] = "closed"
    b, cdir, rec, st = park_then(act)(tmp_path)
    assert st["items"]["A"]["status"] == "resolved" and rec.ran == ["A", "B"] and st["status"] == "done"
    assert decisions(cdir, "item_resolved")


def test_campaign_comments_are_not_owner_actions(tmp_path):
    b, cdir, rec, st = park_then(lambda b, c: b("comments", "add", "A", "--message", "campaign c-1: retry soon"),
                                 wait_gate_h=1)(tmp_path)
    assert rec.ran == ["A"] and store.awaiting_human(st)


def test_old_stopped_state_loads_as_kind_other_and_can_be_retried(tmp_path):
    b = FakeBeads()
    epic(b, "A")
    cdir = mk(tmp_path, [node("A", "build")])
    store.save_state(cdir, {"status": "halted", "items": {"A": {"status": "parked", "summary": "s", "reason": "r"}}})
    rec = Recorder()
    clock = Clock(lambda c: b("comments", "add", "A", "--message", "retry") if c.polls == 2 else None)
    st = drive(cdir, b, rec, clock)
    assert rec.ran == ["A"] and st["items"]["A"]["status"] == "done" and st["status"] == "done"


def test_stopped_item_is_not_pulled_while_campaign_waits_but_dropped_stays_excluded(tmp_path):
    b, cdir = one(tmp_path)
    drive(cdir, b, Recorder({"A": seq(Result("parked", "x", reason="r"))}), wait_gate_h=1)
    assert "A" in store.excluded_epics(tmp_path)
    st = store.load_state(cdir)
    st["status"], st["items"]["A"]["status"] = "done", "dropped"
    store.save_state(cdir, st)
    assert "A" in store.excluded_epics(tmp_path, retry_parked=True)
