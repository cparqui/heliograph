import json
import subprocess

import pytest

from campaign.handlers import experiment as h
from campaign.types import Ctx
from experiment import driver as xd
from experiment import loop as xl


def ctx_for(tmp_path, lab, **budget):
    cd = tmp_path / "camp"
    cd.mkdir(exist_ok=True)
    events = []
    c = Ctx(meta_repo=tmp_path, campaign_id="c1", campaign_dir=cd,
            budget={"series": "s1", "lab_root": str(lab), "poll_interval_s": 0, **budget},
            log=lambda e, d: events.append((e, d)), sleep=lambda s: None)
    c.events = events
    return c


def git(root, *a):
    subprocess.run(["git", *a], cwd=root, check=True, capture_output=True)


def write_state(lab, reason, rnd=3, metrics=None):
    s = xd.Series(lab, "s1")
    st = s.load_state()
    st["round"] = rnd
    st["halted"] = {"reason": reason, "at": "2026-12-19T00:00:00-07:00"}
    s.save_state(st)
    if metrics:
        d = s.dir / "rounds" / f"{rnd:02d}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "metrics.json").write_text(json.dumps(metrics))
    return s


def finished(lab, reason):
    """A finished experiment's loop record."""
    xl.save(lab, {"base": "s1", "approved": None, "series": [{"name": "s1", "branch": "exp/s1"}],
                  "done": {"met": reason.startswith("SUCCESS"), "reason": reason}})


def fake_review(series):
    (series.dir / "review.json").write_text(json.dumps({"picks": [], "ideas": "again"}))


def fake_launch(reason, rc=0, tail=""):
    """Replace the driver launch: the 'driver' records a halt in state.json like the real one."""
    def launch(series, ctx, poll):
        if xd.current_branch(series.lab_root) == "main":
            git(series.lab_root, "checkout", "-q", "-b", series.branch)
        if reason is not None:
            st = series.load_state()
            st["halted"] = {"reason": reason, "at": "now"}
            series.save_state(st)
        return rc, tail
    return launch


def test_missing_series_parks(tmp_path, lab):
    c = ctx_for(tmp_path, lab)
    c.budget.pop("series")
    r = h.run("e1", c)
    assert r.status == "parked" and "series" in r.reason


def test_missing_charter_parks(tmp_path, lab):
    r = h.run("e1", ctx_for(tmp_path, lab, series="nope"))
    assert r.status == "parked" and "charter" in r.reason


@pytest.mark.parametrize("reason", ["SUCCESS: all thresholds met", "plateau: no gain of 0.0 over the last 10 rounds",
                                    "reached max_rounds (10)"])
def test_terminal_state_not_restarted(tmp_path, lab, monkeypatch, vote_state, reason):
    # the lab is on main: a restart would be refused, and must not be attempted anyway
    finished(lab, reason)
    write_state(lab, reason, metrics={"precision": 0.69, "recall": 0.6857, "n_sentences": 196})
    monkeypatch.setattr(h, "_launch", lambda *a: pytest.fail("driver must not be launched"))
    r = h.run("e1", ctx_for(tmp_path, lab))
    assert r.status == "done"
    assert r.summary.startswith(f"series already complete: {reason}")
    assert "precision=0.69" in r.summary and "n_sentences" not in r.summary


def test_amoeba_vote_fixture_is_complete(tmp_path, lab, monkeypatch, vote_state):
    s = xd.Series(lab, "s1")
    s.save_state(vote_state)
    finished(lab, "reached max_rounds (10)")
    monkeypatch.setattr(h, "_launch", lambda *a: pytest.fail("driver must not be launched"))
    c = ctx_for(tmp_path, lab)
    r = h.run("e1", c)
    assert r.status == "done"
    assert "series already complete: reached max_rounds (10)" in r.summary
    assert "success criterion not met" in r.summary
    assert s.state.read_text().count('"round": 10') >= 1 and s.load_state() == vote_state  # untouched
    assert r.artifacts == ["lab-branch:exp/s1", f"logbook:{s.logbook}"]
    assert any(e == "series_complete" for e, _ in c.events)


@pytest.mark.parametrize("reason,status,note", [
    ("SUCCESS: all thresholds met", "done", "succeeded"),
    ("plateau: no gain of 0.0 over the last 2 rounds", "done", "without meeting"),
    ("reached max_rounds (3)", "done", "without meeting"),
    ("2 failures in a row: boom", "parked", None),
    ("weekly usage 71% reached the ceiling 70%", "parked", None),
    ("workflow has used 30% of the weekly limit (share 30%)", "parked", None),
    ("paused (PAUSE file present; `run` removes it and resumes)", "parked", None),
    ("STOP file present", "parked", None),
])
def test_halt_mapping(tmp_path, lab, monkeypatch, reason, status, note):
    launch = fake_launch(reason)

    def run_and_keep(series, ctx, poll):   # every series leaves a scored round, like the real driver
        rd = series.dir / "rounds" / "02"
        rd.mkdir(parents=True, exist_ok=True)
        (rd / "spec.json").write_text(json.dumps({"run_cmd": ["run"], "delta": {}}))
        (rd / "metrics.json").write_text(json.dumps({"precision": 0.61, "recall": 0.5}))
        return launch(series, ctx, poll)
    monkeypatch.setattr(h, "_launch", run_and_keep)
    monkeypatch.setattr(xl.run_experiment, "__kwdefaults__",
                        {**xl.run_experiment.__kwdefaults__, "review": fake_review, "ablate": lambda s: None})
    s = xd.Series(lab, "s1")
    (s.dir / "rounds" / "02").mkdir(parents=True)
    (s.dir / "rounds" / "02" / "metrics.json").write_text(json.dumps({"precision": 0.61, "recall": 0.5}))
    c = ctx_for(tmp_path, lab)
    r = h.run("e1", c)
    assert r.status == status
    assert "precision=0.61" in r.summary and "round 2" in r.summary
    if status == "parked":
        assert r.reason == reason
    else:
        assert note in r.summary and r.reason is None
    assert any(e == "series_halt" for e, _ in c.events)
    assert r.artifacts[0] == "lab-branch:exp/s1"


def test_driver_refusal_parks_with_reason(tmp_path, lab, monkeypatch):
    monkeypatch.setattr(h, "_launch", fake_launch(None, rc=2, tail="x\nrefused: lab repo is on main"))
    r = h.run("e1", ctx_for(tmp_path, lab))
    assert r.status == "parked" and r.reason == "refused: lab repo is on main"


def test_campaign_pause_before_start(tmp_path, lab, monkeypatch):
    monkeypatch.setattr(h, "_launch", lambda *a: pytest.fail("must not launch"))
    c = ctx_for(tmp_path, lab)
    (c.campaign_dir / "PAUSE").touch()
    r = h.run("e1", c)
    assert r.status == "parked" and "PAUSE" in r.reason


def test_campaign_pause_creates_series_pause(tmp_path, lab, monkeypatch):
    s = xd.Series(lab, "s1")
    c = ctx_for(tmp_path, lab)
    polls = []

    class FakeProc:
        returncode = 0
        n = 0

        def __init__(self, *a, **k):
            pass

        def poll(self):
            self.n += 1
            return None if self.n < 4 else 0

    def sleeper(sec):
        polls.append(sec)
        if len(polls) == 2:
            (c.campaign_dir / "PAUSE").touch()
    c.sleep = sleeper
    monkeypatch.setattr(h.subprocess, "Popen", FakeProc)
    assert not s.pause.exists()
    h._launch(s, c, 0)
    assert s.pause.exists()
    assert any(e == "experiment_pause" for e, _ in c.events)


def test_real_driver_success_end_to_end(tmp_path, lab, tools, monkeypatch):
    git(lab, "checkout", "-q", "-b", "work")
    monkeypatch.setenv("FAKE_PRECISION", "0.9")
    monkeypatch.setenv("FAKE_HOLD", "0.9")
    r = h.run("e1", ctx_for(tmp_path, lab))
    assert r.status == "done", r
    assert "succeeded" in r.summary and "precision=0.9" in r.summary
    assert xd.Series(lab, "s1").load_state()["halted"]["reason"].startswith("SUCCESS")
    # the lab repo is untouched on main; commits went to exp/s1
    assert subprocess.run(["git", "log", "--format=%s", "main"], cwd=lab, capture_output=True, text=True).stdout.strip() == "init"


def test_real_driver_on_main_is_parked(tmp_path, lab, tools):
    r = h.run("e1", ctx_for(tmp_path, lab))
    assert r.status == "parked" and "refused" in r.reason and "main" in r.reason


def test_dry_run(tmp_path, lab, monkeypatch):
    monkeypatch.setattr(h, "_launch", lambda *a: pytest.fail("must not launch"))
    c = ctx_for(tmp_path, lab)
    c.dry_run = True
    assert h.run("e1", c).status == "done"


def test_time_cap_carries_over_without_an_outcome(tmp_path, lab, monkeypatch):
    def capped(first, *, run_id, cap_s, **kw):
        rec = {"base": "s1", "approved": None, "done": None, "spent": {run_id: {"s": cap_s + 60, "series": ["s1"]}},
               "series": [{"name": "s1", "branch": "exp/s1"}, {"name": "s1-s2", "branch": "exp/s1-s2"}]}
        xl.save(lab, rec)
        return rec

    monkeypatch.setattr(h.xl, "run_experiment", capped)
    c = ctx_for(tmp_path, lab)
    c.cap_s = 36000
    write_state(lab, "reached max_rounds (10)")
    r = h.run("e1", c)
    assert r.status == "done" and r.carried and r.outcome is None and "carried over" in r.summary
    assert r.cost["run_s"] == 36060 and r.cost["series_run"] == 1
