import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "heliograph" / "lib"))

from usage import step_floor_usd  # noqa: E402


import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

from campaign.handlers import build
from fakes import World

needs_jq = pytest.mark.skipif(not shutil.which("jq"), reason="dispatch.sh and run_worker.sh need jq")


def test_step_floor_learns_from_spend_with_model_floor():
    calls = [{"step": "plan", "model": "opus", "usd_est": v} for v in (2.0, 3.0, 4.0)]
    assert step_floor_usd(calls, "plan", "opus") == 3.0
    assert step_floor_usd([], "plan", "opus") == 1.5
    assert step_floor_usd([], "plan", "haiku") == 0.0


def _result(tmp_path, monkeypatch, subtype="error_max_budget_usd"):
    path = tmp_path / "w.result.json"
    path.write_text(json.dumps({"is_error": True, "subtype": subtype, "result": ""}))
    monkeypatch.setattr(build._Build, "result_path", lambda self, tid, did: path)
    return path


def test_build_handler_resumes_budget_stopped_worker(tmp_path, monkeypatch):
    w = World(tmp_path)
    w.task("E1.1")
    w.plans["E1.1"] = [(20, lambda world, tid: None)] * 3
    _result(tmp_path, monkeypatch)
    waits = []

    class Stop(Exception):
        pass

    def hold(self, tid):
        waits.append(self.dispatches)
        if len(waits) == 3:
            raise Stop

    monkeypatch.setattr(build._Build, "hold_if_overspending", hold)
    try:
        r = build.run("E1", w.ctx())
    except Stop:
        r = None
    assert waits == [1, 2, 3], r  # resumed after each stop, never parked


def test_build_handler_holds_after_three_stops_until_owner_deletes_mark(tmp_path, monkeypatch):
    path = _result(tmp_path, monkeypatch)
    said, slept = [], []

    def sleep(s):
        slept.append(s)
        path.with_suffix(".waiting").unlink()

    fake = SimpleNamespace(result_path=lambda tid, did: path, br=lambda *a, **k: said.append(a),
                           log=lambda *a, **k: None, check_control=lambda: None, sleep=sleep)
    for _ in range(2):
        build._Build.hold_if_overspending(fake, "E1.1")
    assert not slept
    build._Build.hold_if_overspending(fake, "E1.1")
    assert slept and "OWNER ACTION" in said[0][-1]


@needs_jq
def test_manual_worker_waits_resumes_and_holds(tmp_path):
    (tmp_path / "claude").write_text('''#!/bin/sh
n=$(cat n 2>/dev/null || echo 0); n=$((n+1)); echo $n > n; echo "$@" >> args
if [ $n -le 3 ]; then
  echo '{"is_error":true,"subtype":"error_max_budget_usd","result":"","session_id":"s","total_cost_usd":1}'; exit 1
fi
echo '{"is_error":false,"result":"done","total_cost_usd":1}'
''')
    (tmp_path / "claude").chmod(0o755)
    script = Path(__file__).resolve().parents[2] / "heliograph" / "skills" / "dispatch" / "run_worker.sh"
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "HELIOGRAPH_BUDGET_WAIT_S": "0",
           "HELIOGRAPH_BUDGET_POLL_S": "0.05"}
    for k in ("HELIOGRAPH_TASK_ID", "HELIOGRAPH_BUDGET_WAIT", "HELIOGRAPH_REAP"):
        env.pop(k, None)
    p = subprocess.Popen(["bash", str(script), "r.result.json", "r.log"], cwd=tmp_path, env=env,
                         stdin=subprocess.DEVNULL)
    mark = tmp_path / "r.result.waiting"
    try:
        deadline = time.time() + 20
        while not (mark.exists() and "OWNER ACTION" in mark.read_text()):
            assert time.time() < deadline
            time.sleep(0.05)
        time.sleep(0.3)
        assert (tmp_path / "n").read_text().strip() == "3" and p.poll() is None  # held: no more spend
        mark.unlink()
        assert p.wait(20) == 0
    finally:
        p.kill()
    assert "--resume s" in (tmp_path / "args").read_text()
    assert json.loads((tmp_path / "r.result.json").read_text())["total_cost_usd"] == 4


def test_budget_resumes_do_not_count_against_dispatch_limits(tmp_path, monkeypatch):
    w = World(tmp_path)
    w.task("E1.1")
    w.plans["E1.1"] = [(20, lambda world, tid: None)] * 3
    _result(tmp_path, monkeypatch, subtype="usage limit")
    ctx = w.ctx()
    real = ctx.dispatch

    def dispatch(tid, action=None, dry_run=False):
        res = real(tid, action=action, dry_run=dry_run)
        if ctx.budget_resume:  # what dispatch.sh does with HELIOGRAPH_BUDGET_RESUME
            w.issues[tid]["comments"][-1]["text"] += " " + build.BUDGET_RESUME
        return res

    ctx.dispatch = dispatch
    counts = []

    class Stop(Exception):
        pass

    def hold(self, tid):
        t = self.reload_task(tid)
        self.br("comments", "add", tid, "--actor", "campaign", "--message", "OWNER ACTION: x", json=False)
        counts.append((self.dispatch_count(t), self.review_pending(self.reload_task(tid))))
        if len(counts) == 3:
            raise Stop

    monkeypatch.setattr(build._Build, "hold_if_overspending", hold)
    try:
        build.run("E1", ctx)
    except Stop:
        pass
    assert counts == [(1, False)] * 3  # only the first dispatch counts; our own notes are not a review
