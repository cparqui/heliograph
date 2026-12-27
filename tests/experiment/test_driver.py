from types import SimpleNamespace
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from experiment import driver as xd

LIB = Path(xd.__file__).resolve().parents[1]


def git(root, *a):
    return subprocess.run(["git", *a], cwd=root, capture_output=True, text=True, check=True).stdout.strip()


def series(lab, branch=None):
    return xd.Series(lab, "s1", branch)


# --- state compatibility ------------------------------------------------------------------

def test_amoeba_state_loads_and_saves_unchanged(lab, vote_state):
    s = series(lab)
    s.state.write_text(json.dumps(vote_state, indent=2) + "\n")
    st = s.load_state()
    assert st == vote_state
    assert st["round"] == 10 and st["step"] == "run" and len(st["calls"]) == 29
    before = s.state.read_text()
    s.save_state(st)
    assert s.state.read_text() == before  # byte-identical round trip
    assert xd.halt_kind(st["halted"]["reason"]) == "max_rounds"


def test_default_state_shape(lab):
    st = series(lab).load_state()
    assert st == {"round": 1, "step": "plan", "failures": 0, "usage": {}, "baseline_weekly": None,
                  "shortfalls": [], "calls": [], "halted": None, "protected": {}}
    (series(lab).dir / "prompts").mkdir()
    (series(lab).dir / "prompts" / "baseline.md").write_text("x")
    assert series(lab).load_state()["round"] == 0 and series(lab).load_state()["step"] == "baseline"


def test_protected_hash_keys_relative_to_lab_root(lab):
    h = series(lab).protected_hashes()
    assert list(h) == ["workflows/experiment/series/s1/protected/gold.yaml"]


def test_old_state_resumes_with_driver_status(lab, vote_state, capsys):
    s = series(lab)
    s.state.write_text(json.dumps(vote_state))
    xd.Driver(s).status()
    out = capsys.readouterr().out
    assert "round 10, next step: run" in out and "max_rounds" in out


# --- halt classification -------------------------------------------------------------------

@pytest.mark.parametrize("reason,kind", [
    ("SUCCESS: all thresholds met", "success"),
    ("plateau: no gain of 0.0 over the last 10 rounds", "plateau"),
    ("reached max_rounds (10)", "max_rounds"),
    ("2 failures in a row: boom", "failures"),
    ("weekly usage 70% reached the ceiling 70%", "usage"),
    ("workflow has used 30% of the weekly limit (share 30%)", "usage"),
    ("STOP file present", "stop"),
    ("paused (PAUSE file present; `run` removes it and resumes)", "pause"),
    ("Baseline analysed. Waiting for a human-approved scorer", "other"),
])
def test_halt_kind(reason, kind):
    assert xd.halt_kind(reason) == kind


# --- branch safety ---------------------------------------------------------------------------

def test_refuses_on_main(lab):
    assert git(lab, "branch", "--show-current") == "main"
    with pytest.raises(xd.Refused, match="on main"):
        xd.run_series(series(lab))
    assert not series(lab).state.exists()
    assert git(lab, "branch", "--show-current") == "main"


def test_refuses_on_master(lab):
    git(lab, "branch", "-m", "master")
    with pytest.raises(xd.Refused, match="on master"):
        xd.ensure_branch(series(lab))


def test_refuses_main_as_target_branch(lab):
    git(lab, "checkout", "-q", "-b", "other")
    with pytest.raises(xd.Refused):
        xd.ensure_branch(series(lab, "main"))


def test_creates_series_branch_when_missing(lab):
    git(lab, "checkout", "-q", "-b", "work")
    assert xd.ensure_branch(series(lab)) == "exp/s1"
    assert git(lab, "branch", "--show-current") == "exp/s1"
    git(lab, "checkout", "-q", "work")
    xd.ensure_branch(series(lab))  # now exists: switch to it
    assert git(lab, "branch", "--show-current") == "exp/s1"


def test_custom_branch(lab):
    git(lab, "checkout", "-q", "-b", "work")
    xd.ensure_branch(series(lab, "my/branch"))
    assert git(lab, "branch", "--show-current") == "my/branch"


def test_commit_refuses_wrong_branch(lab):
    git(lab, "checkout", "-q", "-b", "work")
    with pytest.raises(xd.Refused):
        xd.Driver(series(lab)).commit("x")


def test_cli_refusal_exit_code(lab, capsys):
    rc = xd.main(["run", "--lab-root", str(lab), "--series", "s1"])
    assert rc == 2 and "refused" in capsys.readouterr().err


def test_missing_charter(lab, capsys):
    rc = xd.main(["status", "--lab-root", str(lab), "--series", "nope"])
    assert rc == 2 and "goals.yaml" in capsys.readouterr().err


def test_protected_change_refused(lab):
    git(lab, "checkout", "-q", "-b", "work")
    s = series(lab)
    st = s.load_state()
    st["protected"] = s.protected_hashes()
    s.save_state(st)
    (s.dir / "protected" / "gold.yaml").write_text("tampered: 1\n")
    with pytest.raises(xd.Refused, match="protected/ changed"):
        xd.run_series(s)


# --- lab root resolution -----------------------------------------------------------------------

def test_lab_root_resolution(tmp_path, monkeypatch):
    monkeypatch.delenv("HELIOGRAPH_LAB_ROOT", raising=False)
    assert xd.resolve_lab_root(tmp_path / "a") == (tmp_path / "a").resolve()
    monkeypatch.setenv("HELIOGRAPH_LAB_ROOT", str(tmp_path / "env"))
    assert xd.resolve_lab_root(None) == (tmp_path / "env").resolve()
    assert xd.resolve_lab_root(tmp_path / "a") == (tmp_path / "a").resolve()  # flag beats env
    monkeypatch.delenv("HELIOGRAPH_LAB_ROOT")
    repo = tmp_path / "proj"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    assert xd.resolve_lab_root(None, repo) == (tmp_path / "proj-lab").resolve()


# --- pause / stop ----------------------------------------------------------------------------------

def test_pause_honoured(lab, tools):
    git(lab, "checkout", "-q", "-b", "work")
    s = series(lab)
    d = xd.Driver(s)
    s.pause.touch()
    with pytest.raises(xd.Halt, match="paused"):
        d.check_pause_or_stop({})
    s.pause.unlink()
    s.stop.touch()
    with pytest.raises(xd.Halt, match="STOP"):
        d.check_pause_or_stop({})


def test_run_removes_pause_and_pause_cmd_creates_it(lab, tools, monkeypatch):
    git(lab, "checkout", "-q", "-b", "work")
    assert xd.main(["pause", "--lab-root", str(lab), "--series", "s1"]) == 0
    s = series(lab)
    assert s.pause.exists()
    monkeypatch.setenv("FAKE_PRECISION", "0.9")
    halted = xd.run_series(s)  # run clears PAUSE and goes on
    assert not s.pause.exists() and xd.halt_kind(halted["reason"]) == "success"


def test_pause_between_steps(lab, tools, monkeypatch):
    git(lab, "checkout", "-q", "-b", "work")
    s = series(lab)
    xd.ensure_branch(s)
    d = xd.Driver(s)
    orig = d.do_step

    def step_then_pause(st):
        orig(st)
        s.pause.touch()
    d.do_step = step_then_pause
    halted = d.run_loop()
    st = s.load_state()
    assert xd.halt_kind(halted["reason"]) == "pause"
    assert st["step"] == "implement" and st["round"] == 1  # plan finished, nothing lost


# --- end to end with fake claude and scorers ------------------------------------------------------------

def test_series_runs_to_success_and_commits_on_branch(lab, tools, monkeypatch):
    git(lab, "checkout", "-q", "-b", "work")
    monkeypatch.setenv("FAKE_PRECISION", "0.9")
    monkeypatch.setenv("FAKE_HOLD", "0.9")
    halted = xd.run_series(series(lab))
    assert xd.halt_kind(halted["reason"]) == "success"
    st = series(lab).load_state()
    assert [c["step"] for c in st["calls"] if c["step"] != "probe"] == ["plan", "implement"]
    assert st["halted"]["reason"].startswith("SUCCESS")
    assert git(lab, "branch", "--show-current") == "exp/s1"
    log = git(lab, "log", "--format=%s", "exp/s1")
    assert "workflow: round 1 plan" in log
    assert git(lab, "log", "--format=%s", "main") == "init"  # main untouched
    assert not (series(lab).dir / "driver.pid").exists()
    assert "usage after" in series(lab).logbook.read_text()


def test_holdout_miss_continues_then_max_rounds(lab, tools, monkeypatch):
    git(lab, "checkout", "-q", "-b", "work")
    monkeypatch.setenv("FAKE_PRECISION", "0.9")
    monkeypatch.setenv("FAKE_HOLD", "0.1")
    halted = xd.run_series(series(lab))
    assert xd.halt_kind(halted["reason"]) == "max_rounds"
    assert series(lab).load_state()["last_holdout_miss"] == {"precision": 0.1}


def test_failures_halt(lab, tools, monkeypatch):
    git(lab, "checkout", "-q", "-b", "work")
    monkeypatch.setenv("FAKE_CLAUDE_FAIL", "1")
    halted = xd.run_series(series(lab))
    assert xd.halt_kind(halted["reason"]) == "failures"


def test_never_pushes(lab, tools, monkeypatch):
    git(lab, "checkout", "-q", "-b", "work")
    assert "push" not in Path(xd.__file__).read_text().replace("never pushes", "").replace("Never pushes", "")


def test_cli_subprocess_entrypoint(lab, tools, monkeypatch):
    git(lab, "checkout", "-q", "-b", "work")
    monkeypatch.setenv("FAKE_PRECISION", "0.9")
    monkeypatch.setenv("PYTHONPATH", str(LIB))
    p = subprocess.run([sys.executable, "-m", "experiment", "run", "--lab-root", str(lab), "--series", "s1"],
                       capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    assert "halted: SUCCESS" in p.stdout


# --- budget wait logic ---------------------------------------------------------------------------------------

U = {"five_hour_ceiling": 0.6, "five_hour_ceiling_at_reset": 0.9, "five_hour_ramp_start": 0.0}


def test_ceiling_rises_linearly():
    reset = 100_000.0
    assert xd.five_hour_ceiling(U, reset, reset - xd.WINDOW_S) == pytest.approx(0.6)
    assert xd.five_hour_ceiling(U, reset, reset - xd.WINDOW_S / 2) == pytest.approx(0.75)
    assert xd.five_hour_ceiling(U, reset, reset) == pytest.approx(0.9)
    assert xd.five_hour_ceiling(U, None, 5) == 0.6
    assert xd.five_hour_ceiling({"five_hour_ceiling": 0.5}, reset, reset - 10) == 0.5


def test_resume_at():
    reset = 100_000.0
    # usage 0.75 is reached by the ceiling halfway through the window (+60s)
    assert xd.resume_at(U, 0.75, reset) == pytest.approx(reset - xd.WINDOW_S / 2 + 60)
    assert xd.resume_at(U, 0.95, reset) == reset + 60  # above the final ceiling: wait for the reset


def fake_win(five, week, five_reset=None, week_reset=None):
    """The shared fake probe reading: a rate_limit_event `unifiedWindows` dict (as in tests/campaign/test_usage)."""
    return {"five_hour": {"utilization": five, "resetsAt": five_reset},
            "seven_day": {"utilization": week, "resetsAt": week_reset}}


class Clock:
    def __init__(self, t):
        self.t, self.sleeps = t, []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


def test_budget_waits_until_ceiling_rises(lab, monkeypatch):
    s = series(lab)
    clk = Clock(1_000_000.0)
    reset = clk.t + xd.WINDOW_S / 2  # halfway: ceiling 0.75
    st = s.load_state()
    st["usage"] = {"five_hour": 0.80, "seven_day": 0.05, "resets": {"five_hour": reset, "seven_day": reset + 10**6},
                   "read_at": clk.t}
    st["baseline_weekly"] = 0.05
    d = xd.Driver(s, sleep=clk.sleep, clock=clk, out=lambda *a, **k: None)
    probes = []

    def probe():  # after the sleep, usage is re-read: the window is the same, usage unchanged
        probes.append(clk.t)
        return fake_win(0.80, 0.05, reset, reset + 10**6)
    d._probe = probe
    d.check_budget(st)
    assert probes  # it slept, then re-probed
    expected = xd.resume_at(U, 0.80, reset)
    assert clk.t >= expected  # waited at least until the ceiling passed usage
    assert sum(clk.sleeps) < xd.WINDOW_S  # and not for the whole window


def test_budget_returns_immediately_under_ceiling(lab):
    s = series(lab)
    clk = Clock(1_000_000.0)
    st = s.load_state()
    st["usage"] = {"five_hour": 0.2, "seven_day": 0.05, "resets": {"five_hour": clk.t + 1000}, "read_at": clk.t}
    st["baseline_weekly"] = 0.05
    d = xd.Driver(s, sleep=clk.sleep, clock=clk, out=lambda *a, **k: None)
    d.check_budget(st)
    assert clk.sleeps == []


def test_budget_run_step_ignores_five_hour(lab):
    s = series(lab)
    clk = Clock(1_000_000.0)
    st = s.load_state()
    st["step"] = "run"
    st["usage"] = {"five_hour": 0.99, "seven_day": 0.05, "resets": {"five_hour": clk.t + 1000}, "read_at": clk.t}
    st["baseline_weekly"] = 0.05
    xd.Driver(s, sleep=clk.sleep, clock=clk, out=lambda *a, **k: None).check_budget(st)
    assert clk.sleeps == []


def test_weekly_ceiling_halts(lab):
    s = series(lab)
    clk = Clock(1_000_000.0)
    st = s.load_state()
    st["usage"] = {"five_hour": 0.1, "seven_day": 0.75, "resets": {}, "read_at": clk.t}
    with pytest.raises(xd.Halt, match="weekly usage"):
        xd.Driver(s, sleep=clk.sleep, clock=clk, out=lambda *a, **k: None).check_budget(st)


def test_weekly_share_waits_for_reset_else_halts(lab):
    s = series(lab)
    clk = Clock(1_000_000.0)
    st = s.load_state()
    st["baseline_weekly"] = 0.05
    wk = clk.t + 500
    st["usage"] = {"five_hour": 0.1, "seven_day": 0.40, "resets": {"seven_day": wk}, "read_at": clk.t}
    d = xd.Driver(s, sleep=clk.sleep, clock=clk, out=lambda *a, **k: None)

    def probe():  # new week: low usage and a later reset
        return fake_win(0.1, 0.02, None, wk + 7 * 86400)
    d._probe = probe
    d.check_budget(st)
    assert clk.t > wk  # waited for the weekly reset
    assert st["baseline_weekly"] == 0.02  # the share renewed
    # no known reset to wait for -> halt
    st["usage"] = {"five_hour": 0.1, "seven_day": 0.50, "resets": {}, "read_at": clk.t}
    st["baseline_weekly"] = 0.05
    st.pop("week_reset", None)
    with pytest.raises(xd.Halt, match="weekly limit"):
        d.check_budget(st)


def test_budget_wait_interrupted_by_pause(lab):
    s = series(lab)
    clk = Clock(1_000_000.0)
    reset = clk.t + xd.WINDOW_S / 2
    st = s.load_state()
    st["baseline_weekly"] = 0.05
    st["usage"] = {"five_hour": 0.88, "seven_day": 0.05, "resets": {"five_hour": reset}, "read_at": clk.t}
    d = xd.Driver(s, sleep=lambda x: (clk.sleep(x), s.pause.touch()), clock=clk, out=lambda *a, **k: None)
    with pytest.raises(xd.Halt, match="paused"):
        d.check_budget(st)


def test_old_state_json_usage_fields_load_and_migrate(lab):
    """A state.json from before the shared gate (no week_reset) still loads and gates correctly."""
    s = series(lab)
    clk = Clock(1_000_000.0)
    st = s.load_state()
    st.pop("week_reset", None)
    st["usage"] = {"five_hour": 0.2, "seven_day": 0.1, "resets": {"seven_day": clk.t + 5000}, "read_at": clk.t}
    st["baseline_weekly"] = 0.05
    s.save_state(st)
    st = s.load_state()
    d = xd.Driver(s, sleep=clk.sleep, clock=clk, out=lambda *a, **k: None)
    d.check_budget(st)
    assert st["week_reset"] == clk.t + 5000 and st["baseline_weekly"] == 0.05 and clk.sleeps == []
    assert s.load_state()["week_reset"] == clk.t + 5000  # persisted into state.json


def test_goals_usage_keys_are_reread_while_waiting(lab):
    """goals.yaml `usage:` edits (here weekly_share) apply on the next pass of a weekly-share wait."""
    s = series(lab)
    clk = Clock(1_000_000.0)
    st = s.load_state()
    st["baseline_weekly"] = 0.05
    wk = clk.t + 5000
    st["usage"] = {"five_hour": 0.1, "seven_day": 0.40, "resets": {"seven_day": wk}, "read_at": clk.t}
    d = xd.Driver(s, sleep=lambda x: (clk.sleep(x), s.goals_file.write_text(
        s.goals_file.read_text().replace("weekly_share:", "weekly_share: 0.9 #"))), clock=clk,
        out=lambda *a, **k: None)
    d.check_budget(st)  # raises the share, so the wait ends long before the weekly reset
    assert clk.t < wk


def test_series_calls_are_leased_from_the_shared_ledger(lab, tools, monkeypatch, tmp_path):
    """With the machine-wide ledger on, every Claude call but the probe gets a lease (its --max-budget-usd) and
    returns it with the call's cost; nothing stays outstanding afterwards."""
    from ledger import Ledger
    monkeypatch.setenv("HELIOGRAPH_USAGE_DIR", str(tmp_path / "usage"))
    git(lab, "checkout", "-q", "-b", "work")
    monkeypatch.setenv("FAKE_PRECISION", "0.9")
    monkeypatch.setenv("FAKE_HOLD", "0.9")
    halted = xd.run_series(series(lab))
    assert xd.halt_kind(halted["reason"]) == "success"
    L = Ledger(tmp_path / "usage" / "ledger.json").read()
    assert L["leases"] == {}
    assert [s[2] for s in L["spend"]] == ["s1/plan", "s1/implement"]
    assert L["reading"]["five_hour"] == 0.1


def test_goals_without_optional_keys_runs(lab, tools, monkeypatch):
    sd = lab / "workflows" / "experiment" / "series" / "s1"
    (sd / "goals.yaml").write_text("goal: bare\nthresholds:\n  precision: {min: 0.5}\n"
                                   f"scorer:\n  tune_cmd: 'python3 {tools['tune']} {{round_dir}}'\n")
    subprocess.run(["git", "commit", "-qam", "bare goals"], cwd=lab, check=True)
    subprocess.run(["git", "checkout", "-q", "-b", "work"], cwd=lab, check=True)
    subprocess.run(["git", "branch", "-qf", "main", "work"], cwd=lab, check=True)
    monkeypatch.setenv("FAKE_PRECISION", "0.9")
    s = xd.Series(lab, "s1")
    assert xd.run_series(s)["reason"] == "reached max_rounds (10)"   # no holdout_cmd: never SUCCESS
    xd.Driver(s, out=lambda *a, **k: None).status()


@pytest.mark.parametrize("committed_on", ["main", "work"])
def test_second_series_does_not_stack_on_the_first(lab, committed_on):
    def g(*a):
        return subprocess.run(["git", *a], cwd=lab, check=True, capture_output=True, text=True).stdout

    g("checkout", "-q", "-b", "work")
    s2 = lab / "workflows" / "experiment" / "series" / "s2"
    s2.mkdir(parents=True)
    (s2 / "goals.yaml").write_text("goal: two\n")
    g("add", "-A")
    g("commit", "-qm", "s2 goals")
    if committed_on == "main":
        g("branch", "-qf", "main", "work")
    xd.ensure_branch(xd.Series(lab, "s1"))
    (lab / "first.txt").write_text("x\n")
    g("add", "first.txt")
    g("commit", "-qm", "first series result")
    if committed_on == "work":
        g("checkout", "-q", "work")   # s2 is only there; main does not have it
    second = xd.Series(lab, "s2")
    xd.ensure_branch(second)
    assert "first series result" not in g("log", "--format=%s")
    assert second.goals_file.exists()
    assert xd.Series(lab, "s1").goals_on_branch() is not None


def _set_thresholds(lab, spec, margin=0.0):
    f = lab / "workflows" / "experiment" / "series" / "s1" / "goals.yaml"
    g = yaml.safe_load(f.read_text())
    g.update(thresholds=spec, holdout_margin=margin, max_rounds=1)
    f.write_text(yaml.safe_dump(g))
    subprocess.run(["git", "commit", "-qam", "thresholds"], cwd=lab, check=True)
    subprocess.run(["git", "checkout", "-q", "-b", "work"], cwd=lab, check=True)


@pytest.mark.parametrize("spec,tune,hold,margin,shortfall,kind", [
    ({"max": 0.5}, 0.75, 0.0, 0.0, 0.25, "max_rounds"),
    ({"max": 0.5}, 0.5, 0.5, 0.0, 0.0, "success"),
    ({"max": 0.5}, 0.25, 0.625, 0.25, 0.0, "success"),
    ({"max": 0.5}, 0.25, 0.875, 0.25, 0.0, "max_rounds"),
    ({"min": 0.5}, 0.25, 0.9, 0.0, 0.25, "max_rounds"),
    ({"min": 0.5}, 0.75, 0.375, 0.25, 0.0, "success"),
    ({"min": 0.5}, 0.75, 0.125, 0.25, 0.0, "max_rounds"),
    ({"min": 0.25, "max": 0.5}, 0.125, 0.3, 0.0, 0.125, "max_rounds"),
    ({"min": 0.25, "max": 0.5}, 0.75, 0.3, 0.0, 0.25, "max_rounds"),
    ({"min": 0.25, "max": 0.5}, 0.375, 0.375, 0.0, 0.0, "success"),
    ({"min": 0.25, "max": 0.5}, 0.375, 0.75, 0.0, 0.0, "max_rounds"),
])
def test_min_max_thresholds(lab, monkeypatch, spec, tune, hold, margin, shortfall, kind):
    _set_thresholds(lab, {"precision": spec}, margin)
    monkeypatch.setenv("FAKE_PRECISION", str(tune))
    monkeypatch.setenv("FAKE_HOLD", str(hold))
    s = xd.Series(lab, "s1")
    assert xd.halt_kind(xd.run_series(s)["reason"]) == kind
    assert s.load_state()["shortfalls"] == [shortfall]


@pytest.mark.parametrize("thresholds", [
    None, {}, [], {"precision": None}, {"precision": {}}, {"precision": 0.5}, {"precision": {"mx": 0.5}},
    {"precision": {"min": 0.1, "target": 1}}, {"precision": {"max": "low"}}, {"precision": {"max": None}},
    {"precision": {"max": float("nan")}}, {"precision": {"min": 1, "max": 0}},
])
def test_bad_threshold_spec_is_refused_before_anything_runs(lab, thresholds):
    _set_thresholds(lab, thresholds)
    s = xd.Series(lab, "s1")
    with pytest.raises(xd.Refused, match="threshold"):
        xd.run_series(s)
    assert not s.state.exists() and not (s.dir / "rounds").exists()


def test_max_metric_missing_from_scorer_is_not_a_pass():
    with pytest.raises(RuntimeError, match="bias"):
        xd.threshold_gap("bias", {"max": 0.01}, {})


def test_budget_stops_wait_retry_and_hold_without_failing(lab, monkeypatch):
    s = series(lab)
    clk, lines, prompts = Clock(1_000_000.0), [], []
    goals_text = s.goals_file.read_text()

    def sleep(sec):
        clk.sleep(sec)
        if "OWNER ACTION" in st.get("waiting", ""):  # the owner raises the cap
            s.goals_file.write_text(goals_text + "\nusage: {call_guard_usd: 50}\n")

    d = xd.Driver(s, sleep=sleep, clock=clk, out=lambda m, **k: lines.append(m))
    st = s.load_state()
    guard = d.goals()["usage"]["call_guard_usd"]
    monkeypatch.setattr(d, "lease", lambda *a: SimpleNamespace(usd=guard))

    def granted(st_, lease, g, prompt, model, label):
        prompts.append(prompt)
        if len(prompts) <= 3:
            raise xd.BudgetStop("plan: error_max_budget_usd after $1.00")
        assert g and d.goals()["usage"]["call_guard_usd"] == 50  # 4th call only once the cap was raised
        return "ok"

    monkeypatch.setattr(d, "_granted", granted)
    assert d.claude(st, "go", "opus", "plan") == "ok"
    assert len(prompts) == 4 and "do not redo" in prompts[1]
    assert any("OWNER ACTION" in line for line in lines)
    assert not st["failures"] and not st["budget_stops"] and "waiting" not in st


@pytest.mark.parametrize("second", ["failed", "no_result"])
def test_spend_is_released_once_per_call(lab, monkeypatch, second):
    s = series(lab)
    d = xd.Driver(s, out=lambda m, **k: None)
    st = s.load_state()
    released = []
    lease = SimpleNamespace(usd=6, release=released.append)

    def proc_run(cmd, label, **kw):
        ev = {"type": "result", "result": "boom", "is_error": True, "total_cost_usd": 1.25}
        return SimpleNamespace(stdout=json.dumps(ev) if label == "plan" else "", stderr="died")

    monkeypatch.setattr(xd.proc, "run", proc_run)
    st["calls"].append({"step": "plan", "usd_est": 3.0, "budget_stop": True})
    with pytest.raises(RuntimeError):
        d._granted(st, lease, d.goals(), "go", "opus", "plan" if second == "failed" else "review")
    assert released == [1.25 if second == "failed" else None]


@pytest.mark.parametrize("end", ["room", "pause"])
def test_status_shows_budget_wait_until_it_ends(lab, monkeypatch, end):
    s = series(lab)
    clk, lines, seen = Clock(1_000_000.0), [], []

    def sleep(sec):
        before = len(lines)
        xd.Driver(s, clock=clk, out=lambda m, **k: lines.append(m)).status()
        seen.append(lines[before])
        clk.sleep(sec)
        if end == "pause":
            s.pause.write_text("")

    d = xd.Driver(s, sleep=sleep, clock=clk, out=lambda m, **k: None)
    st = s.load_state()
    monkeypatch.setattr(d, "lease", lambda *a: SimpleNamespace(usd=1))
    calls = []

    def granted(*a):
        calls.append(1)
        if len(calls) == 1:
            raise xd.BudgetStop("plan: usage limit")
        return "ok"

    monkeypatch.setattr(d, "_granted", granted)
    if end == "pause":
        with pytest.raises(xd.Halt):
            d.claude(st, "go", "opus", "plan")
    else:
        assert d.claude(st, "go", "opus", "plan") == "ok"
    assert seen[0] == f"step plan waiting for budget until {xd.fmt_when(1_000_300.0)}"
    assert "waiting" not in s.load_state()


@pytest.mark.parametrize("event", ["usage_wait_grant", "usage_wait_5h", "usage_wait_weekly"])
def test_status_shows_usage_gate_waits(lab, event):
    s = series(lab)
    lines = []
    d = xd.Driver(s, out=lambda m, **k: lines.append(m))
    st = s.load_state()
    with d.clears_waiting(st):
        d.gate(st).log(event, {"until": 4_102_444_800, "used": 0.3, "five_hour": 0.9, "ceiling": 0.6,
                               "window_resets": None})
        lines.clear()
        d.status()
        assert lines[0].startswith("waiting for ") and xd.fmt_when(4_102_444_800) in lines[0]
    assert "waiting" not in s.load_state()


def test_failed_series_leaves_no_uncommitted_logbook(lab, tools, monkeypatch):
    s = series(lab)
    monkeypatch.setenv("FAKE_CLAUDE_FAIL", "1")
    git(lab, "checkout", "-q", "-B", "work")
    s.logbook.parent.mkdir(parents=True, exist_ok=True)
    s.logbook.write_text("half an entry\n")
    halted = xd.run_series(s)
    assert "failures in a row" in halted["reason"]
    assert not git(lab, "status", "--porcelain", "--", "docs")


def test_series_run_rescues_files_the_commit_does_not_cover(lab, capsys):
    git(lab, "checkout", "-q", "-b", "work")
    s = series(lab)

    def step(driver, st):
        (lab / "uv.lock").write_text("torch\n")
        raise xd.Halt("stop here")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(xd.Driver, "do_step", step)
        mp.setattr(xd.Driver, "check_budget", lambda self, st: None)
        xd.run_series(s)
    assert git(lab, "status", "--porcelain") == ""
    refs = git(lab, "for-each-ref", "--format=%(refname)", "refs/heads/rescue").split()
    assert git(lab, "show", f"{refs[0]}:uv.lock") == "torch"
    assert "uv.lock" in capsys.readouterr().out
