import json

import pytest

from campaign import config, store
from campaign.driver import run_campaign
from campaign.types import Result
from ledger import Ledger
from usage import (UsageGate, UsageHalt, UsageInterrupted, WINDOW_S, claude_probe, five_hour_ceiling,
                   resume_at)
import usage as usage_mod

T0 = 1_800_000_000.0
U = {"five_hour_ceiling": 0.6, "five_hour_ceiling_at_reset": 0.9, "five_hour_ramp_start": 0.0}


class Clock:
    def __init__(self):
        self.t = T0
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


def win(five=0.1, week=0.1, five_reset=T0 + WINDOW_S, week_reset=T0 + 86400 * 3):
    return {"five_hour": {"utilization": five, "resetsAt": five_reset},
            "seven_day": {"utilization": week, "resetsAt": week_reset}}


def gate(tmp_path, readings, clock=None, ours=0.0, **cfg):
    clock = clock or Clock()
    seq = list(readings)
    probes = []

    def probe():
        probes.append(clock.t)
        r = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(r, Exception):
            raise r
        return r
    ledger = Ledger(tmp_path / "ledger.json")
    if ours:  # fraction of the 5-hour window (at $100) that campaigns have already used
        with ledger.locked() as L:
            L["spend"].append([clock.t, ours * 100, "earlier", clock.t])
    return UsageGate(tmp_path / "usage.json", cfg, probe=probe, now=clock.now, sleep=clock.sleep, ledger=ledger,
                     local=lambda now, idle: None), clock, probes


def test_ceiling_rises_linearly():
    reset = T0 + WINDOW_S
    assert five_hour_ceiling(U, reset, T0) == pytest.approx(0.6)
    assert five_hour_ceiling(U, reset, T0 + WINDOW_S / 2) == pytest.approx(0.75)
    assert five_hour_ceiling(U, reset, reset) == pytest.approx(0.9)
    assert five_hour_ceiling(U, None, T0) == 0.6


def test_resume_at():
    reset = T0 + WINDOW_S
    # usage 0.75 is passed by the ceiling halfway through the window (+60s)
    assert resume_at(U, 0.75, reset) == pytest.approx(T0 + WINDOW_S / 2 + 60)
    assert resume_at(U, 0.95, reset) == reset + 60


def test_room_returns_and_persists_state(tmp_path):
    g, c, probes = gate(tmp_path, [win(five=0.2, week=0.1)])
    g.wait_for_room()
    st = json.loads((tmp_path / "usage.json").read_text())
    assert st["usage"]["five_hour"] == 0.2 and len(probes) == 1
    # a fresh gate reads the persisted reading: no new probe while it is young
    g2, _, probes2 = gate(tmp_path, [win()], clock=c)
    g2.wait_for_room()
    assert probes2 == []


def test_reprobe_when_reading_older_than_max_age(tmp_path):
    g, c, probes = gate(tmp_path, [win()], probe_max_age_s=600)
    g.wait_for_room()
    c.t += 601
    g.wait_for_room()
    assert len(probes) == 2


def test_five_hour_wait_until_ceiling_passes_usage(tmp_path):
    g, c, probes = gate(tmp_path, [win(five=0.75), win(five=0.75)], ours=0.75, **U)
    g.wait_for_room()
    # ceiling reaches 0.75 halfway through the window; slept to there (+60s), then re-probed
    assert c.t >= T0 + WINDOW_S / 2 + 60 and c.t < T0 + WINDOW_S / 2 + 200
    assert len(probes) == 2


def test_five_hour_wait_for_reset_when_above_top_ceiling(tmp_path):
    new = win(five=0.1, five_reset=T0 + 2 * WINDOW_S, week_reset=T0 + 86400 * 3)
    g, c, probes = gate(tmp_path, [win(five=0.95), new], ours=0.95, **U)
    g.wait_for_room()
    assert c.t >= T0 + WINDOW_S + 60


def test_probe_failure_retries_then_succeeds(tmp_path):
    g, c, probes = gate(tmp_path, [RuntimeError("limit used up"), win()])
    g.wait_for_room()
    assert len(probes) == 2 and 600 in c.sleeps or sum(c.sleeps) >= 600


def test_probe_keeps_failing_halts(tmp_path):
    g, _, _ = gate(tmp_path, [RuntimeError("x")])
    with pytest.raises(UsageHalt, match="keeps failing"):
        g.wait_for_room()


def test_pause_honoured_while_sleeping(tmp_path):
    g, c, _ = gate(tmp_path, [win(five=0.95)], ours=0.95)
    state = {"n": 0}

    def control():
        state["n"] += 1
        return "paused" if state["n"] > 3 else None
    with pytest.raises(UsageInterrupted) as e:
        g.wait_for_room(control)
    assert e.value.reason == "paused" and c.t < T0 + 3600


def test_claude_probe_parses_rate_limit_event(monkeypatch):
    out = "\n".join([json.dumps({"type": "system"}),
                     json.dumps({"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": win()}}),
                     "not json", json.dumps({"type": "result", "result": "OK"})])
    seen = {}

    def fake(cmd, **kw):
        seen["cmd"] = cmd
        import types
        return types.SimpleNamespace(stdout=out, stderr="", returncode=0)
    monkeypatch.setattr(usage_mod.subprocess, "run", fake)
    assert claude_probe()["five_hour"]["utilization"] == 0.1
    assert "--max-budget-usd" in seen["cmd"] and "haiku" in seen["cmd"]


def test_defaults_in_config():
    u = config.DEFAULTS["usage"]
    assert u == {"five_hour_ceiling": 0.50, "five_hour_ramp_start": 0.50, "five_hour_ceiling_at_reset": 1.00,
                 "call_guard_usd": 6, "probe_max_age_s": 600}


# ---- driver wiring ---------------------------------------------------------------------------
from test_campaign import beads, cfg, drafted  # noqa: E402


def test_driver_waits_out_a_used_up_window_before_each_handler(tmp_path):
    cdir, _ = drafted(tmp_path)
    store.approve(cdir, "me", "t")
    seen = []
    clock = Clock()
    week_reset = T0 + 3600

    def h(epic, ctx):
        seen.append((epic, clock.t, ctx.budget["call_guard_usd"]))
        return Result("done", "ok")

    probe = lambda: win(week=1.0, week_reset=week_reset) if clock.t < week_reset else win(  # noqa: E731
        week=0.1, week_reset=week_reset + 7 * 86400)
    st = run_campaign(cdir, tmp_path, cfg(), beads(), {"experiment": h}, now=clock.now, sleep=clock.sleep,
                      probe=probe)
    assert [s[0] for s in seen] == ["e1", "e2", "e3"] and all(s[1] >= week_reset and s[2] == 6 for s in seen)
    assert st["status"] == "done"


def test_driver_paused_item_is_retried_on_resume(tmp_path):
    cdir, _ = drafted(tmp_path)
    store.approve(cdir, "me", "t")
    calls = []

    def h(epic, ctx):
        calls.append(epic)
        if epic == "e2" and calls.count("e2") == 1:
            return Result("parked", "paused", reason="paused", retry=True)
        return Result("done", "ok")

    st = run_campaign(cdir, tmp_path, cfg(), beads(), {"experiment": h})
    assert st["status"] == "paused" and st["items"]["e2"]["status"] == "paused"
    assert "paused" not in store.TERMINAL_ITEM and calls == ["e1", "e2"]
    st = run_campaign(cdir, tmp_path, cfg(), beads(), {"experiment": h})
    assert calls == ["e1", "e2", "e2", "e3"]
    assert st["status"] == "done"
