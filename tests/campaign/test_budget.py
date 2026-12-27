"""Machine-wide usage budget: shared ledger, per-run leases, the flat-then-ramp ceiling, owner activity."""
import json

import pytest

import activity
from campaign.handlers import build
from fakes import World
from ledger import Ledger, result_cost
from usage import (DEFAULTS, UsageGate, UsageHalt, WINDOW_S, five_hour_ceiling, main as usage_main,
                   resume_at, status_lines, window_states)

T0 = 1_800_000_000.0
RESET = T0 + WINDOW_S  # the window opened at T0


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def win(five, week=0.1, reset=RESET):
    return {"five_hour": {"utilization": five, "resetsAt": reset},
            "seven_day": {"utilization": week, "resetsAt": T0 + 86400 * 3}}


def spent(tmp_path, t, usd):
    """Record `usd` of finished campaign runs at `t`."""
    with Ledger(tmp_path / "ledger.json").locked() as L:
        L["spend"].append([t, usd, "earlier", t])


def mk(tmp_path, clock, readings, local=None, log=None, ours=0.0, **cfg):
    """A gate on a shared ledger at tmp_path/ledger.json; `readings` is a mutable list the probe pops from.
    `ours` is the fraction of the 5-hour window campaigns have already used."""
    if ours:
        spent(tmp_path, clock.t, ours * cfg.get("usd_per_window", DEFAULTS["usd_per_window"]))
    def probe():
        return readings.pop(0) if len(readings) > 1 else readings[0]
    return UsageGate(None, cfg, probe=probe, now=clock.now, sleep=clock.sleep, ledger=Ledger(tmp_path / "ledger.json"),
                     local=local or (lambda now, idle: None), log=log or (lambda e, d: None))


# --- the ramp -----------------------------------------------------------------------------------

def test_default_ceiling_is_flat_for_the_first_half():
    for frac in (0.0, 0.25, 0.5):
        assert five_hour_ceiling(DEFAULTS, RESET, T0 + WINDOW_S * frac) == pytest.approx(0.50)


def test_default_ceiling_ramps_over_the_second_half():
    assert five_hour_ceiling(DEFAULTS, RESET, T0 + WINDOW_S * 0.75) == pytest.approx(0.75)
    assert five_hour_ceiling(DEFAULTS, RESET, RESET) == pytest.approx(1.0)


def test_ceiling_is_flat_when_the_reset_is_unknown():
    assert five_hour_ceiling(DEFAULTS, None, T0 + WINDOW_S) == 0.50


@pytest.mark.parametrize("level,passed", [(0.2, 0.0), (0.5, 0.5), (0.75, 0.75)])
def test_resume_at_matches_the_ceiling(level, passed):
    assert resume_at(DEFAULTS, level, RESET) == pytest.approx(T0 + WINDOW_S * passed + 60)


def test_resume_at_waits_for_the_reset_above_the_top():
    assert resume_at(DEFAULTS, 1.0, RESET) == RESET + 60


# --- grants -------------------------------------------------------------------------------------

def test_grant_is_a_share_of_headroom_in_dollars(tmp_path):
    c = Clock()
    g = mk(tmp_path, c, [win(0.30)], ours=0.30, usd_per_window=40)
    lease = g.acquire("E1/E1.1 start")
    # headroom 0.50 - 0.30 = 0.20; run_share 0.5 -> 0.10 of the window = $4 at $40/window
    assert lease.usd == pytest.approx(4.0) and lease.pct == pytest.approx(0.10)
    L = Ledger(tmp_path / "ledger.json").read()
    assert list(L["leases"].values())[0]["usd"] == 4.0


def test_grant_never_exceeds_call_guard(tmp_path):
    g = mk(tmp_path, Clock(), [win(0.0)], usd_per_window=1000, call_guard_usd=6)
    assert g.acquire("x").usd == 6


def test_two_runs_share_one_budget(tmp_path):
    """A second campaign (its own gate, same ledger) sees the first one's outstanding grant."""
    c = Clock()
    a = mk(tmp_path, c, [win(0.30)], ours=0.30, usd_per_window=40)
    b = mk(tmp_path, c, [win(0.30)], usd_per_window=40)
    la = a.acquire("a")
    lb = b.acquire("b")
    # b's headroom is 0.50 - 0.30 - 0.10 (a's grant) = 0.10 -> half of it ($2, above min_run_usd)
    assert la.usd == pytest.approx(4.0) and lb.usd == pytest.approx(2.0)


def test_too_little_room_waits_for_the_ramp(tmp_path):
    c = Clock()
    waits = []
    a = mk(tmp_path, c, [win(0.47)], ours=0.47, usd_per_window=100, log=lambda e, d: waits.append(e))
    la = a.acquire("a")   # headroom 0.03 -> half is 0.015 < min_run_pct 0.02: wait for the ramp to start
    assert "usage_wait_grant" in waits and la.pct >= 0.02
    assert T0 + WINDOW_S / 2 < c.t < T0 + WINDOW_S / 2 + 900


def test_small_share_is_raised_to_min_run_usd_within_the_headroom(tmp_path):
    g = mk(tmp_path, Clock(), [win(0.45)], ours=0.45, usd_per_window=40)
    assert g.acquire("x").usd == 1.5       # headroom $2, half of it is below the minimum


def test_no_launch_when_the_headroom_is_below_min_run_usd(tmp_path):
    c = Clock()
    g = mk(tmp_path, c, [win(0.47)], ours=0.47, usd_per_window=40)
    lease = g.acquire("x")                 # headroom $1.20: wait until the ramp makes it $1.50
    assert c.t > T0 + WINDOW_S / 2 and lease.usd == 1.5
    assert lease.usd <= (five_hour_ceiling(DEFAULTS, RESET, c.t) - 0.47) * 40


def test_min_run_usd_above_what_an_empty_window_grants_still_launches(tmp_path):
    c = Clock()
    g = mk(tmp_path, c, [win(0.0)], usd_per_window=2)
    assert g.acquire("x").usd == 0.5 and c.t == T0   # empty window: 0.50 * 0.5 share * $2


def test_wait_for_room_counts_outstanding_grants(tmp_path):
    c = Clock()
    a = mk(tmp_path, c, [win(0.10)], usd_per_window=100, call_guard_usd=100)
    a.acquire("big")                       # 0.10 of the window granted, not yet visible in usage
    events = []
    b = mk(tmp_path, c, [win(0.20)], log=lambda e, d: events.append((e, d)), usd_per_window=100)
    c.t += 1                               # usage 0.20 (0.10 of it from "big"): outstanding = 0.10 - 0.10 = 0
    b.wait_for_room()
    assert not [e for e in events if e[0] == "usage_wait"]


def test_late_in_the_window_runs_may_use_almost_everything(tmp_path):
    c = Clock(T0 + WINDOW_S - 600)        # 10 min before reset: ceiling ~0.98
    g = mk(tmp_path, c, [win(0.90)], ours=0.90, usd_per_window=100)
    lease = g.acquire("late")
    assert lease.pct == pytest.approx((five_hour_ceiling(DEFAULTS, RESET, c.t) - 0.90) / 2, abs=0.01)


# --- lease end and calibration ------------------------------------------------------------------

def test_release_with_cost_learns_usd_per_window(tmp_path):
    c = Clock()
    readings = [win(0.05)]
    g = mk(tmp_path, c, readings, usd_per_window=100)
    lease = g.acquire("solo")
    c.t += 600
    g.record_usage(win(0.08))              # the run moved usage 3 points and cost $1.50 -> $50 per window
    lease.release(1.5)
    L = Ledger(tmp_path / "ledger.json").read()
    assert L["leases"] == {} and L["calib"]["usd_per_window"] == pytest.approx(50.0)
    assert L["calib"]["n"] == 1 and L["spend"][-1][1] == 1.5


def test_overlapping_runs_do_not_calibrate(tmp_path):
    c = Clock()
    g = mk(tmp_path, c, [win(0.05)], usd_per_window=100)
    l1 = g.acquire("one")
    g.acquire("two")
    g.record_usage(win(0.10))
    l1.release(2.0)
    assert Ledger(tmp_path / "ledger.json").read()["calib"] == {}


def test_worker_lease_ends_when_its_result_file_appears(tmp_path):
    c = Clock()
    g = mk(tmp_path, c, [win(0.05)], usd_per_window=100)
    lease = g.acquire("worker")
    res = tmp_path / "d-w-T1.result.json"
    lease.attach(result=res)
    assert len(Ledger(tmp_path / "ledger.json").read()["leases"]) == 1
    c.t += 900
    g.record_usage(win(0.07))
    res.write_text(json.dumps({"type": "result", "result": "ok", "total_cost_usd": 1.0}))
    g.wait_for_room()                      # any pass prunes finished leases
    L = Ledger(tmp_path / "ledger.json").read()
    assert L["leases"] == {} and L["calib"]["usd_per_window"] == pytest.approx(50.0)


def test_lease_expires_after_ttl(tmp_path):
    c = Clock()
    g = mk(tmp_path, c, [win(0.05)], lease_ttl_s=100)
    g.acquire("lost")
    c.t += 101
    g.wait_for_room()
    assert Ledger(tmp_path / "ledger.json").read()["leases"] == {}


def test_result_cost_reads_json_and_event_list(tmp_path):
    p = tmp_path / "r.json"
    p.write_text(json.dumps({"total_cost_usd": 0.42}))
    assert result_cost(str(p)) == 0.42
    p.write_text(json.dumps([{"type": "system"}, {"type": "result", "total_cost_usd": 0.5}]))
    assert result_cost(str(p)) == 0.5
    p.write_text("not json")
    assert result_cost(str(p)) is None


# --- owner activity -----------------------------------------------------------------------------

def test_busy_owner_does_not_hold_campaigns_back(tmp_path):
    c = Clock()
    with Ledger(tmp_path / "ledger.json").locked() as L:
        L["busy_until"] = c.t + 3600
    g = mk(tmp_path, c, [win(0.30)], ours=0.30, usd_per_window=40)
    assert g.acquire("x").usd == pytest.approx(4.0) and c.t == T0


def test_owner_run_share_still_slows_grants(tmp_path):
    c = Clock()
    with Ledger(tmp_path / "ledger.json").locked() as L:
        L["busy_until"] = c.t + 3600
    g = mk(tmp_path, c, [win(0.0)], usd_per_window=100, call_guard_usd=100, owner_active={"run_share": 0.25})
    assert g.acquire("x").pct == pytest.approx(0.125)


def test_usage_rising_while_no_run_is_live_marks_owner_active(tmp_path):
    c = Clock()
    g = mk(tmp_path, c, [win(0.05)])
    g.wait_for_room()
    c.t += 700                             # no leases live; usage rose 4 points: someone else is using Claude
    g.record_usage(win(0.09))
    g.wait_for_room()
    assert g.active == "usage rose while no campaign run was live"
    c.t += 1300                            # hold_s (1200) later, and no new rise: idle again
    g.record_usage(win(0.09))
    g.wait_for_room()
    assert g.active is None


def test_rise_during_a_live_run_is_not_foreign(tmp_path):
    c = Clock()
    g = mk(tmp_path, c, [win(0.05)])
    g.acquire("run")
    c.t += 700
    g.record_usage(win(0.09))
    g.wait_for_room()
    assert g.active is None


def test_local_session_detection(tmp_path):
    ps = "\n".join([
        " 101 pts/3    node /usr/lib/node_modules/@anthropic-ai/claude-code/cli.js",
        " 102 pts/4    claude --resume",
        " 103 ?        claude -p --settings x",
        " 104 pts/5    claude -p hi",
        " 105 pts/6    vim notes.md",
    ])
    # only the interactive one on a terminal named `claude` (102); 101's argv[0] is node + cli.js
    cwds = activity.interactive_claude_cwds(lambda: ps)
    assert len(cwds) == 1


def test_local_active_uses_transcript_mtime(tmp_path, monkeypatch):
    home = tmp_path / "home"
    proj = activity.project_dir("/work/repo", home)
    proj.mkdir(parents=True)
    tr = proj / "s.jsonl"
    tr.write_text("{}")
    monkeypatch.setattr(activity, "interactive_claude_cwds", lambda ps=None: ["/work/repo"])
    mtime = tr.stat().st_mtime
    assert activity.local_active(mtime + 60, 600, home=home)
    assert activity.local_active(mtime + 6000, 600, home=home) is None


# --- CLI ----------------------------------------------------------------------------------------

def test_cli_busy_idle_status(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HELIOGRAPH_USAGE_DIR", str(tmp_path))
    assert usage_main(["busy", "90m"]) == 0
    assert Ledger(tmp_path / "ledger.json").read()["busy_until"] > 0
    lines = status_lines(Ledger(tmp_path / "ledger.json"), local=lambda n, i: None)
    assert any("ACTIVE: owner marked busy" in ln for ln in lines)
    assert usage_main(["idle"]) == 0
    assert Ledger(tmp_path / "ledger.json").read()["busy_until"] is None


# --- build handler: the lease sets the worker's --max-budget-usd ---------------------------------

def test_build_dispatch_uses_lease_budget_and_attaches_result(tmp_path):
    w = World(tmp_path)
    w.task("E1.1")
    w.plans["E1.1"] = [w.ready()]

    class FakeLease:
        def __init__(self):
            self.usd, self.attached, self.released = 2.5, None, False

        def attach(self, result=None, pid=None):
            self.attached = result

        def release(self, cost_usd=None):
            self.released = True

    leases, seen_usd = [], []
    ctx = w.ctx(usage_lease=lambda label: leases.append(FakeLease()) or leases[-1])
    inner = ctx.dispatch

    def dispatch(task_id, action=None, dry_run=False):
        seen_usd.append(ctx.worker_usd)
        return inner(task_id, action=action, dry_run=dry_run)
    ctx.dispatch = dispatch
    build.run("E1", ctx)
    assert seen_usd and seen_usd[0] == 2.5 and ctx.worker_usd is None
    assert str(leases[0].attached).endswith("-E1.1.result.json")


def test_default_dispatch_passes_lease_budget_in_env(tmp_path, monkeypatch):
    w = World(tmp_path)
    ctx = w.ctx(budget={"call_guard_usd": 6})
    ctx.worker_usd = 2.5
    got = {}

    class P:
        returncode, stdout, stderr = 0, "id\n", ""

    def run(cmd, **kw):
        got.update(kw["env"])
        return P()
    monkeypatch.setattr(build.subprocess, "run", run)
    build.default_dispatch(ctx, None)("E1.1")
    assert got["HELIOGRAPH_WORKER_BUDGET_USD"] == "2.5"
    ctx.worker_usd = None
    build.default_dispatch(ctx, None)("E1.1")
    assert got["HELIOGRAPH_WORKER_BUDGET_USD"] == "6"


# --- one rule for every window ------------------------------------------------------------------

WEEK = 7 * 86400


def reading(name, total, reset):
    return {name: {"utilization": total, "resetsAt": reset}}


@pytest.mark.parametrize("name,length", [("five_hour", WINDOW_S), ("seven_day", WEEK), ("seven_day_opus", WEEK)])
@pytest.mark.parametrize("passed,allowed", [(0.1, 0.50), (0.5, 0.50), (0.75, 0.75), (0.999, 0.999)])
def test_every_window_is_flat_then_ramps(tmp_path, name, length, passed, allowed):
    now = T0 + length * passed
    (w,) = window_states(DEFAULTS, {name: allowed / 2, "resets": {name: T0 + length}}, None, now)
    assert w["length"] == length and w["allowance"] == pytest.approx(allowed)


@pytest.mark.parametrize("name,length", [("five_hour", WINDOW_S), ("seven_day", WEEK)])
@pytest.mark.parametrize("passed", [0.25, 0.75])
def test_owner_usage_does_not_count_against_the_allowance(tmp_path, name, length, passed):
    c = Clock(T0 + length * passed)
    g = mk(tmp_path, c, [reading(name, 0.95, T0 + length)], usd_per_window=100)
    g.wait_for_room()
    assert c.t == T0 + length * passed     # the owner used 95%; campaigns none of their half: go


@pytest.mark.parametrize("name,length,per", [("five_hour", WINDOW_S, 100), ("seven_day", WEEK, 1000)])
def test_own_usage_above_half_waits_for_the_ramp(tmp_path, name, length, per):
    c = Clock()
    spent(tmp_path, T0, 0.6 * per)
    g = mk(tmp_path, c, [reading(name, 0.6, T0 + length)], usd_per_window=100)
    g.wait_for_room()
    assert T0 + length * 0.6 <= c.t <= T0 + length * 0.6 + 3700


@pytest.mark.parametrize("name,length", [("five_hour", WINDOW_S), ("seven_day", WEEK)])
def test_used_up_window_waits_for_its_reset(tmp_path, name, length):
    c = Clock()
    g = mk(tmp_path, c, [None])
    g.probe = lambda: (reading(name, 1.0, T0 + length) if c.t < T0 + length
                       else reading(name, 0.0, T0 + 2 * length))
    g.wait_for_room()
    assert T0 + length <= c.t <= T0 + length + 120


def test_unknown_reset_allows_the_flat_half(tmp_path):
    (w,) = window_states(DEFAULTS, {"seven_day": 0.9, "resets": {}}, None, T0)
    assert w["allowance"] == 0.50 and w["head"] == pytest.approx(0.1)   # the hard bound still holds
    c = Clock()
    spent(tmp_path, T0, 60)
    mk(tmp_path, c, [reading("five_hour", 0.6, None)], usd_per_window=100).wait_for_room()
    assert c.t >= T0 + WINDOW_S            # waits (never raises) until that spend is a window old


def test_probe_failures_during_a_limit_wait_do_not_halt(tmp_path):
    c = Clock()
    end = T0 + 2 * 86400

    def probe():
        if c.t == T0:
            return reading("seven_day", 1.0, end)
        if c.t < end:
            raise RuntimeError("limit reached")
        return reading("seven_day", 0.0, end + WEEK)
    g = UsageGate(None, {}, probe=probe, now=c.now, sleep=c.sleep, ledger=Ledger(tmp_path / "ledger.json"),
                  local=lambda n, i: None)
    g.wait_for_room()
    assert c.t >= end


def test_spend_stays_attributed_for_the_whole_week(tmp_path):
    spent(tmp_path, T0, 100)
    c = Clock(T0 + 6 * 86400)
    g = mk(tmp_path, c, [reading("seven_day", 0.5, T0 + WEEK)], usd_per_window=100)
    g.acquire("x")                         # ledger writes must not drop the old entry
    L = Ledger(tmp_path / "ledger.json").read()
    (w,) = window_states(DEFAULTS, {"seven_day": 0.5, "resets": {"seven_day": T0 + WEEK}}, {**L, "leases": {}}, c.t)
    assert w["spent"] == pytest.approx(0.10)


def test_spend_spanning_a_window_start_counts_pro_rata():
    assert Ledger.spent_usd({"spend": [[200.0, 10.0, "x", 0.0]]}, 150.0) == pytest.approx(2.5)


def test_longer_window_calibration_pools_small_rises(tmp_path):
    c = Clock()
    readings = [win(0.05, week=0.10)]
    g = mk(tmp_path, c, readings, usd_per_window=100)
    for week in (0.11, 0.12):
        lease = g.acquire("solo")
        c.t += 600
        g.record_usage(win(0.08, week=week))
        lease.release(3.0)
        readings[0] = win(0.08, week=week)
    calib = Ledger(tmp_path / "ledger.json").read()["calib"]["windows"]["seven_day"]
    assert calib["usd_per_window"] == pytest.approx(300.0)   # $6 moved the week 2 points


def test_release_without_cost_reads_the_result_file(tmp_path):
    g = mk(tmp_path, Clock(), [win(0.05)])
    lease = g.acquire("x")
    res = tmp_path / "r.json"
    res.write_text(json.dumps({"type": "result", "total_cost_usd": 1.25}))
    lease.attach(result=res)
    lease.release()
    assert Ledger(tmp_path / "ledger.json").read()["spend"][-1][1] == 1.25


def test_removed_settings_are_ignored_and_reported(tmp_path):
    events = []
    old = {"weekly_share": 0.01, "weekly_ceiling": 0.01, "owner_active": {"reserve": 0.9}}
    g = mk(tmp_path, Clock(), [win(0.30, week=0.80)], log=lambda e, d: events.append((e, d)), **old)
    g.wait_for_room()
    g.wait_for_room()
    assert events == [("usage_config_ignored",
                       {"keys": ["weekly_share", "weekly_ceiling", "owner_active.reserve"]})]
    assert any(ln.startswith("ignored settings") for ln in status_lines(Ledger(tmp_path / "ledger.json"), old))
