"""The real implementations that other tests replace with fakes. Only the outside world is faked."""
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import usage
from campaign.handlers import build
from campaign.types import Ctx
from experiment import ablation as ab
from experiment import driver as xd
from fakes import World

LIB = Path(__file__).resolve().parents[2] / "heliograph" / "lib"

FAKE_BR = """#!{python}
import json, pathlib, sys
here = pathlib.Path(__file__).parent
args = sys.argv[1:]
with open(here / "br.calls", "a") as f:
    f.write(json.dumps(args) + "\\n")
issues = json.loads((here / "issues.json").read_text())
if args[0] == "boom":
    sys.exit("br: boom")
elif args[0] == "quiet":
    pass
elif "--json" not in args:
    print("plain text")
elif args[0] == "show":
    print(json.dumps([issues[args[1]]]))
elif args[0] == "list":
    kind = args[args.index("--type") + 1] if "--type" in args else None
    label = args[args.index("--label") + 1] if "--label" in args else None
    print(json.dumps({{"issues": [i for i in issues.values() if (not kind or i["issue_type"] == kind)
                                 and (not label or label in i["labels"])]}}))
else:
    sys.exit(f"fake br: unexpected call {{args}}")
"""


def fake_br(tmp_path, monkeypatch, issues):
    d = tmp_path / "bin"
    d.mkdir()
    (d / "br").write_text(FAKE_BR.format(python=sys.executable))
    (d / "br").chmod(0o755)
    (d / "issues.json").write_text(json.dumps(issues))
    monkeypatch.setenv("PATH", f"{d}{os.pathsep}{os.environ['PATH']}")
    return lambda: [json.loads(x) for x in (d / "br.calls").read_text().splitlines()]


def test_default_br_json_and_plain(tmp_path, monkeypatch):
    calls = fake_br(tmp_path, monkeypatch, {"E1": {"id": "E1"}})
    br = build.default_br(tmp_path)
    assert br("show", "E1") == [{"id": "E1"}]
    assert br("comments", "add", "E1", "--message", "hi", json=False) == "plain text\n"
    assert br("quiet") is None
    with pytest.raises(build.BrError, match="boom"):
        br("boom")
    assert calls()[:2] == [["show", "E1", "--json"], ["comments", "add", "E1", "--message", "hi"]]


def test_cli_run_epic_dry_run_end_to_end(tmp_path, monkeypatch):
    def issue(id, typ, status, **kw):
        return {"id": id, "title": id, "issue_type": typ, "status": status, "labels": [], **kw}

    def child(id):
        return {"id": id, "dependency_type": "parent-child"}

    meta = World(tmp_path).meta          # for its identities and role files
    calls = fake_br(tmp_path, monkeypatch, {
        "E1": issue("E1", "epic", "open", labels=["kind:build", "repo:heliograph"],
                    dependents=[child("E1.1"), child("E1.2")]),
        "E1.1": issue("E1.1", "task", "ready_for_merge", assignee="ann"),
        "E1.2": issue("E1.2", "task", "closed", assignee="ivy"),
    })
    env = {**os.environ, "PYTHONPATH": str(LIB), "HELIOGRAPH_META_REPO": str(meta)}
    p = subprocess.run([sys.executable, "-m", "campaign", "run-epic", "E1", "--dry-run"], cwd=meta, env=env,
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "E1: done. dry-run: order ['E1.1']" in p.stdout
    assert ["show", "E1.1", "--json"] in calls()


def test_default_dispatch_passes_budget_settings(tmp_path, monkeypatch):
    seen = {}

    def run(cmd, **kw):
        seen.update(cmd=cmd, env=kw["env"])
        return SimpleNamespace(returncode=0, stdout="d-1\n", stderr="")

    monkeypatch.setattr(build.subprocess, "run", run)
    ctx = Ctx(meta_repo=tmp_path, campaign_id="c", campaign_dir=tmp_path, budget={})
    ctx.budget_resume, ctx.worker_usd = True, 2.5
    res = build.default_dispatch(ctx, "pm")("E1.1", action="resume")
    assert res["ok"] and res["dispatch_id"] == "d-1"
    assert seen["cmd"][-5:] == ["--action", "resume", "--pm", "pm", "E1.1"]
    assert seen["env"]["HELIOGRAPH_BUDGET_WAIT"] == "0"
    assert seen["env"]["HELIOGRAPH_BUDGET_RESUME"] == "1"
    assert seen["env"]["HELIOGRAPH_WORKER_BUDGET_USD"] == "2.5"


def test_budget_stopped_reads_the_result_beside_the_dispatch_log(tmp_path):
    w = World(tmp_path)
    w.task("E1.1")
    b = build._Build("E1", w.ctx())
    assert not b.budget_stopped("E1.1")
    w.dispatch("E1.1")
    path = b.result_path("E1.1", None)
    path.write_text(json.dumps({"is_error": True, "subtype": "error_max_budget_usd", "result": ""}))
    assert b.budget_stopped("E1.1")
    path.write_text(json.dumps({"is_error": False, "result": "done"}))
    assert not b.budget_stopped("E1.1")


def test_estimate_run_hours_uses_median_of_past_runs(tmp_path):
    steps = [{"step": "run", "outcome": "ok", "seconds": s} for s in (3600, 7200, 36000)]
    (tmp_path / "state.json").write_text(json.dumps({"steps": steps}))
    final = SimpleNamespace(metrics={}, spec={"timeout_s": 360})
    assert ab.estimate_run_hours(final, tmp_path) == 2.0
    assert ab.estimate_run_hours(final) == 0.1


def test_driver_lease_grants_at_least_the_floor(tmp_path, monkeypatch):
    monkeypatch.setattr(usage, "claude_probe", lambda: None)
    s = xd.Series(tmp_path, "s1", None)
    d = xd.Driver(s, out=lambda m, **k: None)
    st = s.load_state()
    monkeypatch.setattr(d, "probe_windows", lambda st: {
        "five_hour": {"utilization": 0.0, "resetsAt": 1e12}, "seven_day": {"utilization": 0.0, "resetsAt": 1e12}})
    lease = d.lease(st, "plan", 1.5)
    assert lease.usd >= 1.5
    lease.release()
    assert "waiting" not in st
