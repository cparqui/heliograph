"""Hour estimates, the day-sized pull, the per-experiment time cap, carry-over and `campaign stop`."""
import os
import subprocess
import sys
from pathlib import Path

from campaign import estimate, store
from campaign.driver import run_campaign
from campaign.pull import pull
from campaign.types import Result
from experiment import loop as xl
from test_campaign import NOW, beads, cfg, drafted


def finished(root, cid, series, status, hours, n):
    cdir = root / cid
    store.save_campaign(cdir, {"id": cid, "items": [{"id": "old", "epic": "old", "kind": "experiment", "series": series}]})
    store.save_state(cdir, {"status": "done", "items": {"old": {"status": status, "hours": hours, "cost": {"series_run": n}}}})


def test_estimate_uses_the_same_series_then_the_same_kind_then_a_default(tmp_path):
    node = {"kind": "experiment", "series": "s1"}
    assert estimate.estimate(node, [], cfg()) == (8.0, "default")
    finished(tmp_path, "c-20260101-1", "s2", "done", 6.0, 2)
    assert estimate.estimate(node, estimate.records(tmp_path), cfg()) == (6.0, "same kind")
    finished(tmp_path, "c-20260102-1", "s1", "carried", 9.0, 2)
    past = estimate.records(tmp_path)
    assert estimate.estimate(node, past, cfg()) == (4.5, "same series")    # 4.5 h a series, one more series due
    assert estimate.estimate({"kind": "build"}, past, cfg()) == (2.0, "default")


def test_carried_item_blocks_dependents_and_is_pulled_again(tmp_path):
    cdir, _ = drafted(tmp_path)
    store.approve(cdir, "t", "now")

    def h(epic, ctx):
        assert ctx.cap_s == 36000
        if epic == "e1":
            return Result("done", "time cap", cost={"run_s": 39600, "series_run": 2}, carried=True)
        return Result("done", "ok", outcome="met")

    st = run_campaign(cdir, tmp_path, cfg(), beads(), {"experiment": h})
    assert st["status"] == "done" and st["items"]["e1"]["status"] == "carried" and st["items"]["e1"]["hours"] == 11
    assert store.carried_epics(tmp_path) == {"e1"} and "e1" not in store.excluded_epics(tmp_path)
    again = pull(tmp_path, cfg(initiative="amoeba"), beads(), NOW + 60)
    assert again["items"][0]["epic"] == "e1" and again["items"][0]["hours_from"] == "same series"


def test_the_loop_stops_at_a_series_boundary_at_the_cap_and_later_continues(tmp_path, monkeypatch):
    clock, ran = [0.0], []
    states: dict = {}

    class S:
        def __init__(self, lab, name, branch=None):
            self.lab_root, self.name, self.branch, self.dir = lab, name, branch or name, tmp_path / name
            self.logbook = tmp_path / "log" / name

        def load_state(self):
            return states.setdefault(self.name, {})

    class D:
        def __init__(self, s):
            pass

        def goals(self):
            return {"series": 3}

        def commit(self, msg):
            pass

    def run_series(s):
        ran.append(s.name)
        clock[0] += 3600 * 7 + 500
        s.load_state().update(waited_s=500, halted={"reason": "reached max_rounds (1)"})   # the wait does not count

    monkeypatch.setattr(xl.xd, "Series", S)
    monkeypatch.setattr(xl.xd, "Driver", D)
    monkeypatch.setattr(xl.xd, "ensure_branch", lambda s: None)
    monkeypatch.setattr(xl, "fingerprint", lambda s: "f")
    monkeypatch.setattr(xl, "best", lambda s, g: {"round": 1})
    monkeypatch.setattr(xl, "improvement", lambda a, b, g: (False, ""))
    monkeypatch.setattr(xl, "read_review", lambda s: {"picks": [], "ideas": "", "change_request": ""})
    monkeypatch.setattr(xl, "start_next", lambda *a: None)
    monkeypatch.setattr(xl, "final_holdout", lambda *a: None)

    def go(run_id):
        return xl.run_experiment(S(tmp_path, "x"), run_series=run_series, approve=None, ablate=lambda s: None,
                                 review=lambda s: None, run_id=run_id, cap_s=36000, clock=lambda: clock[0])

    rec = go("c1")
    assert ran == ["x", "x-s2"] and not rec["done"] and rec["spent"]["c1"]["s"] == 14 * 3600
    rec = go("c2")
    assert ran == ["x", "x-s2", "x-s3"] and rec["done"]["met"] is False


def test_cli_stop_without_a_runner_frees_the_items(tmp_path):
    root = tmp_path / "campaigns"
    cdir = root / pull(root, cfg(initiative="amoeba"), beads(), NOW)["id"]
    store.approve(cdir, "t", "now")
    lib = Path(__file__).resolve().parents[2] / "heliograph" / "lib"

    def cli(cmd):
        subprocess.run([sys.executable, "-m", "campaign", cmd, cdir.name], check=True,
                       env={**os.environ, "PYTHONPATH": str(lib), "HELIOGRAPH_META_REPO": str(tmp_path)})

    for status, pid in (("approved", None), ("waiting", os.getpid()), ("paused", None)):
        store.save_state(cdir, {"status": status, "pid": pid, "items": {}})
        assert store.active_item_ids(root)
        cli("stop")
        assert store.load_state(cdir)["status"] == "halted" and not store.active_item_ids(root)
        cli("resume")
        assert store.load_state(cdir)["status"] == "approved"


def test_a_stop_during_a_step_ends_the_campaign_halted_not_paused(tmp_path):
    cdir, _ = drafted(tmp_path)
    store.approve(cdir, "t", "now")

    def h(epic, ctx):
        store.stop(cdir, "now")
        return Result("parked", "stopping", reason="campaign STOP present", retry=True)

    st = run_campaign(cdir, tmp_path, cfg(), beads(), {"experiment": h})
    assert st["status"] == "halted" and not store.active_item_ids(tmp_path)


def test_hours_and_stop_through_the_real_br_wrapper(tmp_path):
    """Pull and `stop` with build.default_br against a fake `br` executable: only the outside world is faked."""
    from campaign.handlers import build
    from test_real_wrappers import FAKE_BR
    issue = {"id": "b1", "issue_type": "epic", "status": "open", "title": "t", "labels": ["initiative:amoeba", "kind:build"],
             "dependencies": [], "dependents": [], "description": ""}
    exe = tmp_path / "br"
    exe.write_text(FAKE_BR.format(python=sys.executable))
    exe.chmod(0o755)
    (tmp_path / "issues.json").write_text(__import__("json").dumps({"b1": issue}))
    old = os.environ["PATH"]
    os.environ["PATH"] = f"{tmp_path}{os.pathsep}{old}"
    try:
        camp = pull(tmp_path / "campaigns", cfg(initiative="amoeba"), build.default_br(tmp_path), NOW)
    finally:
        os.environ["PATH"] = old
    assert [(i["epic"], i["hours"]) for i in camp["items"]] == [("b1", 2.0)] and camp["total_hours"] == 2
