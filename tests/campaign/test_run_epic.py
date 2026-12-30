from __future__ import annotations

import json
from pathlib import Path

import pytest

from campaign import config, store
from campaign.driver import build_ctx, run_epic
from campaign.types import Result
from fake_beads import FakeBeads
from usage import UsageHalt


def cfg(**over):
    return config.load(Path("/nonexistent"), over)


def beads(labels=("initiative:amoeba", "kind:experiment")):
    return FakeBeads().epic("e1", "A0", list(labels))


def go(tmp_path, b, handler, **kw):
    return run_epic("e1", tmp_path, tmp_path, kw.pop("cfg", cfg()), b, {"experiment": handler}, **kw)


def entries(tmp_path):
    return [json.loads(x) for x in (tmp_path / "epic-e1" / "decisions.jsonl").read_text().splitlines()]


@pytest.mark.parametrize("res,code", [(Result("done", "ok"), 0), (Result("parked", "needs human", reason="r"), 2),
                                      (Result("failed", "bad", reason="r"), 1)])
def test_exit_codes_logs_and_comment(tmp_path, res, code):
    b = beads()
    got, r = go(tmp_path, b, lambda e, c: res)
    assert got == code and r.status == res.status
    d = tmp_path / "epic-e1"
    assert (d / "log.md").exists() and any(e.get("kind") == f"item_{res.status}" for e in entries(tmp_path))
    assert any(c[0] == "comments" and c[2] == "e1" for c in b.calls)
    assert not any(c[0] in ("push", "merge") for c in b.calls)


def test_handler_crash_is_failed(tmp_path):
    def boom(e, c):
        raise RuntimeError("x")
    assert go(tmp_path, beads(), boom)[0] == 1


def test_handler_gets_shared_ctx_without_awaiting(tmp_path):
    seen = {}
    go(tmp_path, beads(), lambda e, c: seen.update(ctx=c) or Result("done", "ok"))
    c = seen["ctx"]
    assert c.awaiting_ok is False and c.campaign_dir == tmp_path / "epic-e1" and c.usage_gate is not None
    assert build_ctx(tmp_path, "x", tmp_path, cfg(), None, "s", log=lambda *a: None).budget["series"] == "s"


def test_needs_label_parks_without_running(tmp_path):
    called = []
    code, r = go(tmp_path, beads(("initiative:amoeba", "kind:experiment", "needs:charter")), lambda e, c: called.append(1))
    assert code == 2 and r.status == "parked" and "needs:charter" in r.reason and not called


@pytest.mark.parametrize("labels", [("initiative:amoeba",), ("kind:nonsense",)])
def test_refuses_kindless_or_unknown(tmp_path, labels):
    called = []
    with pytest.raises(SystemExit):
        go(tmp_path, beads(labels), lambda e, c: called.append(1))
    assert not called


@pytest.mark.parametrize("flag", ["PAUSE", "STOP"])
def test_control_files_park_retryably(tmp_path, flag):
    (tmp_path / "epic-e1").mkdir()
    (tmp_path / "epic-e1" / flag).write_text("x")
    called = []
    code, r = go(tmp_path, beads(), lambda e, c: called.append(1))
    assert code == 2 and r.retry and not called


def test_usage_halt_parks(tmp_path):
    def halt(e, c):
        raise UsageHalt("ceiling")
    code, r = go(tmp_path, beads(), halt)
    assert code == 2 and r.retry


def test_dry_run_comments_nothing(tmp_path):
    b = beads()
    assert go(tmp_path, b, lambda e, c: Result("done", "ok"), dry_run=True)[0] == 0
    assert not any(c[0] == "comments" for c in b.calls)


def test_an_approved_charter_does_not_start_a_blocked_epic(tmp_path):
    b = beads().epic("dep", "build first", ["initiative:amoeba", "kind:build"]).depends("e1", "dep")
    b.child("g1", "e1")
    b.issues["g1"].update(issue_type="gate", labels=["gate:charter"], status="closed", close_reason="approved: ok")
    called = []
    code, r = go(tmp_path, b, lambda e, c: called.append(1) or Result("done", "ok"))
    assert code == 2 and r.retry and "(dep)" in r.reason and not called
    b.issues["dep"]["status"] = "closed"
    go(tmp_path, b, lambda e, c: called.append(1) or Result("done", "ok"))
    assert called
