"""The series loop: series count, ablation and new baseline between series, stop rules, gates."""
import json
import sys

import pytest

from campaign.handlers import experiment as h
from experiment import ablation as ab
from experiment import driver as xd
from experiment import loop as xl
from test_handler import ctx_for, git


def goals(lab, **extra):
    f = xd.Series(lab, "s1").goals_file
    f.write_text(f.read_text() + "".join(f"{k}: {json.dumps(v)}\n" for k, v in extra.items()))
    git(lab, "commit", "-qam", "goals")


class Fake:
    """Stands in for the driver, the ablation and the researcher. `scores[i]` is series i's precision."""

    def __init__(self, scores, succeed_at=None):
        self.scores, self.succeed_at = scores, succeed_at
        self.ran, self.ablated, self.reviewed, self.gates = [], [], [], []

    def run_series(self, s):
        xd.ensure_branch(s)
        st = s.load_state()
        if st["round"]:  # a later series starts from the new baseline, written as round 0
            assert (st["round"], st["step"]) == (1, "plan") or (st["round"], st["step"]) == (0, "run")
        d = s.dir / "rounds" / "01"
        d.mkdir(parents=True, exist_ok=True)
        base = s.dir / "rounds" / "00" / "spec.json"
        cmd = json.loads(base.read_text())["run_cmd"] if base.exists() else ["run", "--a", "0"]
        cmd = ab.set_flag(ab.set_flag(cmd, "--a", str(len(self.ran) + 1)), "--b", "x")
        (d / "spec.json").write_text(json.dumps({"run_cmd": cmd, "parent": 0, "timeout_s": 60, "delta": {
            "--a": {"from": "0", "to": str(len(self.ran) + 1)}, "--b": {"from": None, "to": "x"}}}))
        (d / "metrics.json").write_text(json.dumps({"precision": self.scores[len(self.ran)]}))
        self.ran.append(s.name)
        ok = self.succeed_at == len(self.ran)
        st["halted"] = {"reason": "SUCCESS: all met" if ok else "reached max_rounds (3)", "at": "now"}
        s.save_state(st)

    def review(self, s):
        self.reviewed.append(s.name)
        (s.dir / "review.json").write_text(json.dumps({"picks": [1], "ideas": "try c"}))

    def run(self, lab, approve=None):
        def deny(s, key, detail):
            self.gates.append(detail)
            raise xl.Park("awaiting gate")
        if xd.current_branch(lab) == "main":
            git(lab, "checkout", "-q", "-b", "work")
        return xl.run_experiment(xd.Series(lab, "s1"), run_series=self.run_series, approve=approve or deny,
                                 ablate=lambda s: self.ablated.append(s.name), review=self.review)


def test_default_two_series_then_done_not_met(lab):
    f = Fake([0.2, 0.2])
    rec = f.run(lab)
    assert f.ran == ["s1", "s1-s2"] == f.ablated and f.reviewed == ["s1"]
    assert rec["done"]["met"] is False and rec["done"]["reason"].startswith("done for now, did not meet the goal")
    assert xd.current_branch(lab) == "exp/s1-s2"
    nxt = xd.Series(lab, "s1-s2")
    spec = json.loads((nxt.dir / "rounds/00/spec.json").read_text())
    assert ab.get_flag(spec["run_cmd"], "--a") == "1" and "try c" in (nxt.dir / "ideas.md").read_text()
    assert "series/s1-s2/" not in spec["run_cmd"][0]
    # held-out: once, on the final series only
    assert list(lab.rglob("metrics_holdout.json")) == [nxt.dir / "rounds/01/metrics_holdout.json"]
    assert f.run(lab)["done"] == rec["done"] and len(f.ran) == 2


def test_charter_count_honoured_and_minimum_is_two(lab):
    assert [xl.series_count({"series": n}) for n in (None, 1, 3, 9)] == [2, 2, 3, 5]
    goals(lab, series=3)
    f = Fake([0.2] * 3)
    f.run(lab)
    assert len(f.ran) == 3


def test_further_series_only_while_significant(lab):
    goals(lab, series_min_gain=0.05)
    f = Fake([0.1, 0.2, 0.3, 0.31])
    rec = f.run(lab)
    assert len(f.ran) == 4 and "no significant improvement" in rec["done"]["reason"]


def test_cap(lab):
    f = Fake([0.05 * i for i in range(1, 9)])
    rec = f.run(lab)
    assert len(f.ran) == 5 and "cap of 5" in rec["done"]["reason"]


def test_success_stops_early(lab):
    f = Fake([0.9], succeed_at=1)
    rec = f.run(lab)
    assert f.ran == ["s1"] == f.ablated and not f.reviewed and rec["done"]["met"] is True


def test_seed_noise_is_said(lab):
    g = {"thresholds": {"p": {"min": 1}}, "plateau": {"min_gain": 0.0}}
    sig, note = xl.improvement({"primary": 0.5, "passing": 0}, {"primary": 0.51, "passing": 0}, g)
    assert sig and "seed noise" in note
    sig, _ = xl.improvement({"primary": 0.5, "passing": 0}, {"primary": 0.5, "passing": 1}, g)
    assert sig


def test_changed_criteria_open_a_gate(lab):
    f = Fake([0.2, 0.05])
    real = f.review

    def review(s):
        real(s)
        s.goals_file.write_text(s.goals_file.read_text().replace("min: 0.5", "min: 0.1"))
    f.review = review
    with pytest.raises(xl.Park):
        f.run(lab)
    assert len(f.ran) == 1 and "differ from what was approved" in f.gates[0]
    f.run(lab, approve=lambda *a: None)
    assert len(f.ran) == 2


def test_review_change_request_opens_a_gate(lab):
    f = Fake([0.2, 0.2])
    f.review = lambda s: (s.dir / "review.json").write_text(
        json.dumps({"picks": [], "ideas": "", "change_request": "new gold data"}))
    with pytest.raises(xl.Park):
        f.run(lab)
    assert f.gates == ["new gold data"]


def test_handler_resumes_finished_single_series_into_the_loop(tmp_path, lab, monkeypatch):
    git(lab, "checkout", "-q", "-b", "exp/s1")
    f = Fake([0.2, 0.2])
    f.run_series(xd.Series(lab, "s1"))  # an old single series, already halted
    monkeypatch.setattr(h, "_launch", lambda s, ctx, poll: (f.run_series(s), (0, ""))[1])
    monkeypatch.setattr(xl.run_experiment, "__kwdefaults__",
                        {**xl.run_experiment.__kwdefaults__, "review": f.review})
    monkeypatch.setattr(xl.run_experiment, "__kwdefaults__",
                        {**xl.run_experiment.__kwdefaults__, "review": f.review, "ablate": lambda s: None})
    r = h.run("e1", ctx_for(tmp_path, lab))
    assert r.status == "done" and r.outcome == "not-met" and f.ran == ["s1", "s1-s2"]
    assert "lab-branch:exp/s1-s2" in r.artifacts


def test_max_threshold_verdicts():
    t = {"cost": {"max": 1.0}}
    assert ab.verdict({"cost": 1.0}, {"cost": 1.5}, ["cost"], 0.02, t) == "keep"
    assert ab.verdict({"cost": 1.0}, {"cost": 0.5}, ["cost"], 0.02, t) == "harmful"
    r = {"x": {"min": 0.4, "max": 0.6}}
    assert ab.verdict({"x": 0.5}, {"x": 0.9}, ["x"], 0.02, r) == "keep"


def test_reopen_resume_keeps_the_series(tmp_path):
    from campaign import outcome
    calls = []

    def br(*a, **k):
        calls.append(a)
        if a[0] == "show":
            return [{"id": "e1", "labels": [outcome.NOT_MET], "description": "```campaign\nseries: b0\n```\n"}]
        return []
    outcome.reopen(br, tmp_path, "e1", "more", resume=True)
    assert any(c[0] == "update" and "series: b0" in c[-1 if c[-1] != "--actor" else 0] or "series: b0" in str(c)
               for c in calls)
    with pytest.raises(outcome.Refused):
        outcome.reopen(br, tmp_path, "e1", "more")


def test_real_driver_and_ablation_end_to_end(tmp_path, lab, tools, monkeypatch):
    git(lab, "checkout", "-q", "-b", "work")
    r = h.run("e1", ctx_for(tmp_path, lab))
    assert r.status == "done" and r.outcome == "not-met", r
    nxt = xd.Series(lab, "s1-s2")
    assert (nxt.dir / "rounds/00/metrics.json").exists()  # the new baseline was run and scored
    assert nxt.load_state()["halted"]["reason"].startswith("reached max_rounds")
    assert (xd.Series(lab, "s1").dir / "ablation/ablation.json").exists() and (nxt.dir / "ablation/ablation.json").exists()
    assert len(list(lab.rglob("metrics_holdout.json"))) == 1
    assert h.run("e1", ctx_for(tmp_path, lab)).summary.startswith("series already complete")


@pytest.mark.parametrize("values,halt", [([0.1, 0.2, 0.3], "max_rounds"), ([0.1, 0.1, 0.05], "plateau")])
def test_plateau_waits_while_the_primary_metric_improves(tmp_path, lab, values, halt):
    s = xd.Series(lab, "s1")
    text = s.goals_file.read_text().replace("precision: {min: 0.5}", "ok: {min: 1}").replace(
        "rounds: 10, min_gain: 0.0", "rounds: 1, min_gain: 0.01")
    s.goals_file.write_text(text + "primary_metric: precision\n")
    st, d, it = s.load_state(), xd.Driver(s), iter(values)
    g = d.goals()
    d.logged = lambda name, cmd, log, timeout: name == "score" and (log.parent / "metrics.json").write_text(
        json.dumps({"precision": next(it), "ok": 0}))
    d.evaluate_other_models = lambda *a: None
    reason = ""
    for n in range(1, 4):
        rd = s.dir / "rounds" / f"{n:02d}"
        rd.mkdir(parents=True)
        (rd / "spec.json").write_text(json.dumps({"run_cmd": ["x"]}))
        st["round"] = n
        try:
            d.run_and_score(st, g, rd)
        except xd.Halt as e:
            reason = str(e)
            break
    assert xd.halt_kind(reason) == halt
