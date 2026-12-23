"""/status and /todo from live state: running, queued, needs owner, stopped on a bug, no runner, run-epic."""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "heliograph" / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "campaign"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from campaign import store  # noqa: E402
from channels.base import FileChannel, Reply  # noqa: E402
from channels.bridge import Bridge  # noqa: E402
from test_status import T0, beads, iso, mk, node  # noqa: E402

SEEN = {"epic": 0, "task": 0, "sig": ""}


def stopped(kind="other", **kw):
    return {"status": "failed", "kind": kind, "reason": "KeyError: 'x'", "seen": SEEN, **kw}


def world(tmp_path, status="running", **st):
    br = beads()
    items = [node("pl-amoeba-aaa", "build"), node("pl-amoeba-bbb", "build"),
             node("pl-amoeba-ccc", "build"), node("pl-amoeba-ddd", "build")]
    recs = {"pl-amoeba-aaa": stopped(),
            "pl-amoeba-bbb": {"status": "in_progress", "started": iso(T0)},
            "pl-amoeba-ccc": stopped("crash")}
    mk(tmp_path / "campaigns", "c-20251220-1", status, items, recs, **st)
    return br


def ask(tmp_path, br, text):
    out = tmp_path / "out.jsonl"
    out.unlink(missing_ok=True)
    b = Bridge(FileChannel(out), br, "tai", tmp_path / "state.json", tmp_path / "campaigns",
               meta=tmp_path, now=lambda: T0 + 3600, initiatives=["*"])
    b.handle(Reply("text", text, "42"))
    msg = json.loads(out.read_text().splitlines()[-1])
    return msg["text"], json.dumps(msg)


def retry(br, epic):
    br("comments", "add", epic, "--actor", "tai", "--message", "retry", json=False)


def test_unprocessed_retry_is_queued_without_a_button(tmp_path):
    br = world(tmp_path)
    before, raw = ask(tmp_path, br, "/todo")
    assert "Stopped in this campaign" in before and "queued" not in before
    retry(br, "pl-amoeba-aaa")
    todo, raw = ask(tmp_path, br, "/todo")
    assert "E1: Phase 0 build: retry queued, waiting for E2: Charter drafting" in todo
    assert "Stopped in this campaign" not in todo and "Needs you now" not in todo
    assert "E1: Phase 0 build" not in raw.split('"text"')[0]          # no button for it
    status, _ = ask(tmp_path, br, "/status")
    assert "E1: Phase 0 build: retry queued, waiting for E2: Charter drafting" in status
    assert "E2: Charter drafting: being built since " in status
    assert "1 stopped" in status                                      # only the bug is still stopped


def test_running_queued_behind_and_bug_are_distinct(tmp_path):
    br = world(tmp_path)
    todo, _ = ask(tmp_path, br, "/todo")
    assert "Running now\n- E2: Charter drafting: being built since " in todo
    assert "Queued\n- Then: Late experiment" in todo
    assert "Stopped on a bug" in todo and "retrying will not help" in todo
    assert "pl-amoeba" not in todo


def test_no_live_runner(tmp_path):
    br = world(tmp_path, pid=None)
    retry(br, "pl-amoeba-aaa")
    for cmd in ("/todo", "/status"):
        text, _ = ask(tmp_path, br, cmd)
        assert "The campaign is not running." in text
        assert "retry recorded, but the campaign is not running" in text
        assert "queued, waiting" not in text and "being built since" not in text


def test_run_epic_in_progress_is_listed_under_running(tmp_path):
    br = world(tmp_path)
    cdir = tmp_path / "campaigns" / "epic-pl-amoeba-ddd"
    with store.lock(cdir / ".lock"):
        for cmd in ("/todo", "/status"):
            text, _ = ask(tmp_path, br, cmd)
            assert "Late experiment: fix run outside the campaign" in text
    text, _ = ask(tmp_path, br, "/todo")
    assert "fix run" not in text
