"""Ref resolution across campaigns, and the /todo menu (paging, limits, stale items)."""
from test_todo_buttons import Gh, msgs, open_all, press, setup  # noqa: F401  (sets sys.path)

from campaign import store
from channels.base import Action, Reply
from channels.telegram import _keyboard

REF = "e1#charter"


def camp(tmp_path, cid, status, rec):
    cdir = tmp_path / "campaigns" / cid
    store.save_campaign(cdir, {"id": cid, "items": [{"id": REF, "epic": "e1", "stage": "charter", "kind": "build"}]})
    store.save_state(cdir, {"status": status, "items": {REF: rec} if rec else {}, "halted": {"reason": "awaiting human"}})


def question_world(tmp_path):
    b, ch, out, runs, _ = setup(tmp_path)
    b.br.issues.clear()
    b.br.issues.update({k: {"id": k, "comments": []} for k in ("e1", "e1.1")})
    for n in (3, 6):    # old finished campaigns: same ref, no kind
        camp(tmp_path, f"c-20261220-{n}", "done", {"status": "parked", "reason": "old"})
    camp(tmp_path, "c-20261220-10", "waiting",
         {"status": "parked", "kind": "question", "reason": "QUESTION: which db?", "artifacts": ["task:e1.1"]})
    return b, out, runs


def test_accept_defaults_and_answer_use_the_current_campaign(tmp_path):
    b, out, runs = question_world(tmp_path)
    open_all(b, out)
    assert len(msgs(out)) == 1
    press(b, out, 0, "Accept defaults")
    press(b, out, 0, "Answer")
    b.handle(Reply("text", "use postgres", "42", msgs(out)[-1]["ref"]))
    assert b.br.issues["e1.1"]["comments"][-1] == "use postgres" and len(b.br.issues["e1.1"]["comments"]) == 2
    assert [r[-3:] for r in runs] == [["--action", "revise", "e1.1"]] * 2


def test_rejected_press_and_vanished_item_say_nothing_was_recorded(tmp_path):
    b, out, runs = question_world(tmp_path)
    b.todo()
    menu = msgs(out)[-1]
    open_all(b, out)
    camp(tmp_path, "c-20261220-10", "waiting", {"status": "done"})
    press(b, out, 0, "Accept defaults")
    assert msgs(out)[-1]["text"].startswith("Nothing was recorded")
    b.handle(Reply("action", menu["actions"][0]["id"], "42", menu["ref"]))
    assert msgs(out)[-1]["text"].startswith("Nothing was recorded")
    assert not b.br.issues["e1.1"]["comments"] and runs == []


def test_menu_pages_within_telegram_limits(tmp_path):
    b, ch, out, _, _ = setup(tmp_path)
    for n in range(2, 21):
        b.br.gate(f"g{n}", title="Gate: " + "long title " * 40)
    b.todo()
    first = msgs(out)[-1]
    assert len(msgs(out)) == 1 and "Page 1 of 3" in first["text"] and len(first["text"]) < 4096
    assert all(len(a["id"].encode()) <= 64 for a in first["actions"])
    press(b, out, 0, "Next \u203a")
    second = msgs(out)[-1]
    assert "Page 2 of 3" in second["text"] and "\u2039 Previous" in [a["label"] for a in second["actions"]]
    kb = _keyboard([Action("a", "x", wide=True), Action("b", "y"), Action("c", "z"), Action("d", "w", wide=True)])
    assert [len(r) for r in kb["inline_keyboard"]] == [1, 2, 1]
