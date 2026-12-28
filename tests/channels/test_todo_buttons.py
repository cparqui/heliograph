import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "heliograph" / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "campaign"))

from campaign import store  # noqa: E402
from channels.base import FileChannel, Reply  # noqa: E402
from channels.bridge import Bridge  # noqa: E402
from channels.telegram import Telegram, _keyboard  # noqa: E402
from channels.base import Action  # noqa: E402
from test_channels import FakeBr, FakeTransport  # noqa: E402

PR = "https://github.com/acme/heliograph/pull/6"


class Gh:
    def __init__(self, state="OPEN", mergeable="MERGEABLE", fail=False):
        self.state, self.mergeable, self.fail = state, mergeable, fail

    def __call__(self, args):
        return None if self.fail else json.dumps({"state": self.state, "mergeable": self.mergeable, "url": PR})


def setup(tmp_path, gh=None, **kw):
    out = tmp_path / "out.jsonl"
    ch = FileChannel(out)
    runs, launched = [], []
    b = Bridge(ch, FakeBr(), "tai", tmp_path / "state.json", tmp_path / "campaigns",
               run=lambda argv: runs.append(argv) or "", gh=gh or Gh(), meta=tmp_path, launch=launched.append,
               retry_parked=kw.get("retry", lambda: True), initiatives=["*"])
    b.br.gate("g1", desc=f"Merge PR {PR} for E1")
    b.br.issues["g1"]["labels"] = ["gate:build-to-deploy", "repo:heliograph"]
    return b, ch, out, runs, launched


def msgs(out):
    return [json.loads(l) for l in out.read_text().splitlines()]


def open_all(b, out):
    """/todo, then tap every item: leaves only the item messages in `out`."""
    b.todo()
    menu = msgs(out)[-1]
    out.write_text("")
    for a in menu["actions"]:
        if a["id"].startswith("t:i:"):
            b.handle(Reply("action", a["id"], "42", menu["ref"]))


def press(b, out, idx, label, ref=None):
    m = msgs(out)[idx]
    a = next(a for a in m["actions"] if a["label"] == label)
    b.handle(Reply("action", a["id"], "42", ref or m["ref"]))


def test_gate_message_carries_guide_and_open_pr_has_no_approve(tmp_path):
    b, ch, out, *_ = setup(tmp_path)
    b.push_gates()
    m = msgs(out)[0]
    assert "Merge it yourself on GitHub" in m["text"] and "br close" not in m["text"]
    assert [a["label"] for a in m["actions"]] == ["Open PR #6", "Check merged", "Revise", "View"]
    assert m["actions"][0]["url"] == PR and len(m["text"]) <= 3500


def test_check_merged_open_refuses_then_merged_approves(tmp_path):
    gh = Gh()
    b, ch, out, *_ = setup(tmp_path, gh)
    b.push_gates()
    press(b, out, 0, "Check merged")
    assert ("g:g1:c" in ch.acks[-1][0]) and ch.acks[-1][1] == "merge PR #6 first"
    assert "still OPEN" in msgs(out)[-2]["text"] or "still OPEN" in msgs(out)[-1]["text"]
    gh.state = "MERGED"
    press(b, out, 0, "Check merged")
    assert b.br.issues["g1"]["status"] == "closed" and b.br.issues["g1"]["reason"] == f"approved: merged PR {PR}"
    last = msgs(out)[-1]
    assert last["edit_of"] == "f1" and last["text"].startswith("Approved: Approve X. Next: git -C heliograph pull --ff-only")


def test_approve_refused_while_open_even_with_old_button(tmp_path):
    gh = Gh(fail=True)                      # an Approve button sent while the PR could not be checked
    b, ch, out, *_ = setup(tmp_path, gh)
    b.push_gates()
    gh.fail = False                         # re-checked on press
    press(b, out, 0, "Approve")
    assert b.br.issues["g1"]["status"] == "open"
    assert "merge PR #6 first" in ch.acks[-1][1]
    gh.mergeable = "CONFLICTING"
    press(b, out, 0, "Approve")
    assert b.br.issues["g1"]["status"] == "open" and "re-dispatched" in "\n".join(m["text"] for m in msgs(out))


def test_gh_unavailable_warns_but_allows(tmp_path):
    b, ch, out, *_ = setup(tmp_path, Gh(fail=True))
    b.push_gates()
    m = msgs(out)[0]
    assert "could not check the PR state" in m["text"]
    press(b, out, 0, "Approve")
    assert b.br.issues["g1"]["status"] == "closed"
    assert "Warning" in msgs(out)[-1]["text"]


def mk(tmp_path, cid="c-1", status="draft", items=None, rec=None):
    cdir = tmp_path / "campaigns" / cid
    store.save_campaign(cdir, {"id": cid, "items": [{"epic": "e1", "kind": "build"}]})
    store.save_state(cdir, {"status": status, "items": rec or {}})
    return cdir


def test_draft_approve_then_start(tmp_path):
    b, ch, out, runs, launched = setup(tmp_path)
    b.br.issues.clear()
    mk(tmp_path)
    open_all(b, out)
    assert [a["label"] for a in msgs(out)[0]["actions"]] == ["Approve campaign", "View"]
    cdir = tmp_path / "campaigns" / "c-1"

    def fake_run(argv):
        runs.append(argv)
        if argv[1] == "approve":
            store.approve(cdir, "tai", "t")
        return ""
    b.run = fake_run
    press(b, out, 0, "Approve campaign")
    assert runs == [["campaign", "approve", "c-1", "--by", "tai"]]
    edit = msgs(out)[-1]
    assert edit["edit_of"] == msgs(out)[0]["ref"] and "Next: start it" in edit["text"] and [a["label"] for a in edit["actions"]] == ["Start campaign"]
    b.handle(Reply("action", edit["actions"][0]["id"], "42", "f1"))
    assert launched == ["c-1"]
    after = msgs(out)[-1]
    assert "run.log" in after["text"] and [a["label"] for a in after["actions"]] == ["Status", "Pause"]
    # the old Approve button is now stale
    old = msgs(out)[0]["actions"][0]["id"]
    b.handle(Reply("action", old, "42", "f1"))
    assert len(runs) == 1 and "changed" in msgs(out)[-1]["text"]


def test_pause_resume_status_buttons(tmp_path):
    b, ch, out, runs, _ = setup(tmp_path)
    b.br.issues.clear()
    cdir = mk(tmp_path, status="running")
    st = store.load_state(cdir)
    st["pid"] = __import__("os").getpid()
    store.save_state(cdir, st)
    b.todo()
    assert [a["label"] for a in msgs(out)[0]["actions"]] == ["Status", "Pause"]
    press(b, out, 0, "Pause")
    assert (cdir / "PAUSE").exists()
    edit = msgs(out)[-1]
    assert [a["label"] for a in edit["actions"]] == ["Resume"]
    b.handle(Reply("action", edit["actions"][0]["id"], "42", "f1"))
    assert runs[-1] == ["campaign", "resume", "c-1"]


def test_telegram_url_button_and_edit_and_allowlist(tmp_path):
    tr = FakeTransport()
    t = Telegram(tr, ["42"], tmp_path / "off")
    assert _keyboard([Action("", "Open", url="https://x"), Action("g:a:a:00000000", "Go")]) == {
        "inline_keyboard": [[{"text": "Open", "url": "https://x"}, {"text": "Go", "callback_data": "g:a:a:00000000"}]]}
    t.edit("42:7", "done")
    assert tr.calls[-1][0] == "editMessageText" and tr.calls[-1][1]["message_id"] == 7
    tr.updates = [{"update_id": 1, "callback_query": {"id": "c", "data": "g:c-1:A:12345678",
                                                      "message": {"message_id": 5, "chat": {"id": 999}}}}]
    assert t.poll() == [] and t.ignored == 1       # non-allowlisted chat never reaches the bridge


def test_todo_command_and_foreign_ids_rejected(tmp_path):
    b, ch, out, runs, _ = setup(tmp_path)
    b.handle(Reply("text", "/todo", "42"))
    b.handle(Reply("action", msgs(out)[0]["actions"][0]["id"], "42", "f1"))
    assert "Merge it yourself" in msgs(out)[1]["text"]
    b.handle(Reply("action", "g:../x:A:12345678", "42", "f1"))
    assert runs == []


def stopped(b, tmp_path, kind, arts=()):
    b.br.issues.clear()
    b.br.issues["e1"] = {"id": "e1", "comments": []}
    b.br.issues["e1.1"] = {"id": "e1.1", "comments": []}
    cdir = mk(tmp_path, status="halted", rec={"e1": {"status": "failed", "reason": "r", "kind": kind, "artifacts": list(arts)}})
    st = store.load_state(cdir)
    st["halted"] = {"reason": "awaiting human"}      # #19: a campaign with stopped items waits for the owner, so it is current
    store.save_state(cdir, st)
    open_all(b, tmp_path / "out.jsonl")


def test_stopped_item_has_retry_and_drop_that_comment_on_the_epic(tmp_path):
    b, ch, out, runs, _ = setup(tmp_path)
    stopped(b, tmp_path, "transient")
    assert [a["label"] for a in msgs(out)[0]["actions"]] == ["Retry", "Drop"]
    press(b, out, 0, "Retry")
    assert b.br.issues["e1"]["comments"] == ["retry"] and "retry recorded" in msgs(out)[-1]["text"]
    press(b, out, 0, "Drop")
    assert b.br.issues["e1"]["comments"] == ["retry", "drop"]


def test_answer_flow_posts_comment_and_redispatches_with_revise(tmp_path):
    b, ch, out, runs, _ = setup(tmp_path)
    stopped(b, tmp_path, "question", ["task:e1.1"])
    assert [a["label"] for a in msgs(out)[0]["actions"]] == ["Answer", "Accept defaults", "Drop"]
    press(b, out, 0, "Answer")
    ask = msgs(out)[-1]
    assert ask["text"] == "What is your answer?" and ask["force_reply"]
    b.handle(Reply("text", "use postgres", "42", ask["ref"]))
    assert b.br.issues["e1.1"]["comments"] == ["use postgres"]
    assert runs[-1][-3:] == ["--action", "revise", "e1.1"] and runs[-1][0] == "bash"


def test_no_answer_button_for_other_kinds(tmp_path):
    b, ch, out, *_ = setup(tmp_path)
    stopped(b, tmp_path, "other", ["task:e1.1"])
    assert "Answer" not in [a["label"] for a in msgs(out)[0]["actions"]]


def set_question(b, tmp_path, text):
    cdir = tmp_path / "campaigns" / "c-1"
    st = store.load_state(cdir)
    st["items"]["e1"]["reason"] = text
    store.save_state(cdir, st)


def test_question_is_needs_you_in_full_with_no_contradictory_headline(tmp_path):
    b, ch, out, runs, _ = setup(tmp_path)
    stopped(b, tmp_path, "question", ["task:e1.1"])
    set_question(b, tmp_path, "QUESTION (blocking): pick one\n1. DB? default: postgres\n2. Cache? default: none")
    out.write_text("")
    open_all(b, out)
    ms = msgs(out)
    assert ms[0]["text"].startswith("1. ") and "waiting for your answer" in ms[0]["text"]
    assert ms[0]["text"].endswith("pick one\n1. DB? default: postgres\n2. Cache? default: none")
    assert "QUESTION" not in ms[0]["text"] and "…" not in ms[0]["text"]
    assert not any("Nothing needs you" in m["text"] for m in ms)
    assert b._status().count("1 thing needs you") == 1 and "Nothing needs you" not in b._status()
    assert "stopped" not in b._status().splitlines()[0]


def test_long_question_splits_on_lines_without_losing_text_buttons_on_last(tmp_path):
    b, ch, out, runs, _ = setup(tmp_path)
    stopped(b, tmp_path, "question", ["task:e1.1"])
    q = "\n".join(f"{i}. option {i} " + "x" * 80 + " default: yes" for i in range(1, 70))
    assert len(q) > 5000
    set_question(b, tmp_path, "QUESTION: " + q)
    out.write_text("")
    open_all(b, out)
    ms = [m for m in msgs(out) if "actions" in m or m.get("text")]
    qs = [m for m in ms if "option" in m["text"]]
    assert len(qs) >= 2 and all(len(m["text"]) <= 4096 for m in qs)
    assert all(not m.get("actions") for m in qs[:-1])
    assert [a["label"] for a in qs[-1]["actions"]] == ["Answer", "Accept defaults", "Drop"]
    body = "".join(m["text"] for m in qs)
    assert body.endswith(q) and body.count("option ") == 69


def test_accept_defaults_posts_comment_and_redispatches_revise(tmp_path):
    b, ch, out, runs, _ = setup(tmp_path)
    stopped(b, tmp_path, "question", ["task:e1.1"])
    press(b, out, 0, "Accept defaults")
    assert b.br.issues["e1.1"]["comments"] == ["OWNER ANSWER: accept the proposed defaults as listed"]
    assert runs[-1][-3:] == ["--action", "revise", "e1.1"]


def test_transient_park_does_not_need_the_owner_in_status(tmp_path):
    b, ch, out, runs, _ = setup(tmp_path)
    stopped(b, tmp_path, "transient")
    s = b._status()
    assert "need you" not in s and "1 stopped" in s


def test_and_n_more_names_the_kinds(tmp_path):
    from campaign import guide
    its = [guide.Item("gate", "g1", "t", []), guide.Item("gate", "g2", "t", []),
           guide.Item("parked", "p", "t", [], extra={"question": "q"})]
    assert guide.kind_counts(its) == "2 gates, 1 question"
    assert "(+3 more, 2 gates, 1 question:" in guide.top([guide.Item("draft", "d", "t", ["s"])] + its, 1)


@pytest.mark.parametrize("refresh", ["push_gates", "todo"])
def test_merged_pr_approves_the_gate_on_refresh(tmp_path, refresh):
    b, ch, out, *_ = setup(tmp_path, gh=Gh("MERGED"))
    getattr(b, refresh)()
    assert b.br.issues["g1"]["status"] == "closed" and b.br.issues["g1"]["reason"] == f"approved: merged PR {PR}"
    assert msgs(out)[0]["text"].startswith("Approved: ") and f"Merged PR {PR}" in msgs(out)[0]["text"]
