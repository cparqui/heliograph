"""`experiment` handler: runs an experiment series (plan -> implement -> run -> score) in the lab repo.

The series driver lives in ``lib/experiment`` (``python3 -m experiment``). This handler launches it as a
subprocess, mirrors the campaign's PAUSE/STOP onto the series PAUSE file, and maps the driver's halt to a Result:

  SUCCESS                         -> done
  plateau / max_rounds            -> done (summary says the criterion was not met)
  failures, usage, PAUSE/STOP,
  protected changed, no charter   -> parked with the reason

A series whose state already shows a terminal halt (success, plateau, max_rounds) is NOT restarted.

Budget keys (ctx.budget): ``series`` (required), ``lab_root``, ``branch``, ``poll_interval_s``.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from ..types import Ctx, Result

LIB = Path(__file__).resolve().parents[2]  # heliograph/lib, the dir holding the `experiment` package
if str(LIB) not in sys.path:  # pragma: no cover - import convenience
    sys.path.insert(0, str(LIB))

from experiment import driver as xd  # noqa: E402


def _metrics_line(series: "xd.Series") -> str:
    got = series.last_metrics()
    if not got:
        return "no round metrics yet"
    rnd, m = got
    vals = ", ".join(f"{k}={v}" for k, v in m.items() if isinstance(v, (int, float)) and not isinstance(v, bool)
                     and not k.startswith("n_"))
    return f"round {rnd}: {vals}"


def _launch(series: "xd.Series", ctx: Ctx, poll: float) -> tuple[int, str]:
    """Run the driver to its halt; returns (returncode, output tail). Honours campaign PAUSE/STOP."""
    log_path = series.dir / "driver.log"
    cmd = [sys.executable, "-m", "experiment", "run", "--lab-root", str(series.lab_root),
           "--series", series.name, "--branch", series.branch or ""]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(LIB), os.environ.get("PYTHONPATH", "")]).rstrip(os.pathsep)}
    sleep = ctx.sleep or time.sleep
    with log_path.open("a") as log:
        proc = subprocess.Popen(cmd, cwd=series.lab_root, stdout=log, stderr=subprocess.STDOUT, env=env)
        signalled = False
        while proc.poll() is None:
            if not signalled and any((Path(ctx.campaign_dir) / n).exists() for n in ("PAUSE", "STOP")):
                series.pause.touch()  # the driver finishes the current step, then halts "paused"
                signalled = True
                ctx.log("experiment_pause", {"series": series.name})
            sleep(poll)
    tail = log_path.read_text()[-600:].strip()
    return proc.returncode, tail


def run(epic_id: str, ctx: Ctx) -> Result:
    cfg = ctx.budget or {}
    name = cfg.get("series")
    if not name:
        return Result("parked", "experiment epic has no series", reason="budget['series'] missing: name the series to run")
    log = lambda ev, **d: ctx.log(ev, {"epic": epic_id, "series": name, **d})  # noqa: E731

    lab = xd.resolve_lab_root(cfg.get("lab_root"), ctx.meta_repo)
    series = xd.Series(lab, name, cfg.get("branch"))
    artifacts = [f"lab-branch:{series.branch}", f"logbook:{series.logbook}"]

    def parked(reason: str) -> Result:
        log("park", reason=reason)
        return Result("parked", reason, reason, artifacts)

    if not lab.is_dir():
        return parked(f"lab root not found: {lab}")
    if not series.goals_file.exists():
        return parked(f"missing charter: {series.goals_file} (series needs a goals.yaml)")

    # 1. a series that already finished is not restarted
    st = series.load_state()
    halted = st.get("halted") or {}
    kind = xd.halt_kind(halted.get("reason"))
    if kind in xd.TERMINAL_KINDS:
        log("series_complete", kind=kind, reason=halted.get("reason"))
        summary = f"series already complete: {halted.get('reason')}, final metrics {_metrics_line(series)}"
        if kind != "success":
            summary += " (success criterion not met)"
        return Result("done", summary, None, artifacts, {"rounds": st.get("round")})

    # 2. campaign controls
    for ctl in ("STOP", "PAUSE"):
        if (Path(ctx.campaign_dir) / ctl).exists():
            return parked(f"campaign {ctl} present; series not started")
    if ctx.dry_run:
        return Result("done", f"dry run: would run series {name} in {lab} on {series.branch}", None, artifacts)

    # 3. run the driver
    log("series_start", lab_root=str(lab), branch=series.branch)
    t0 = (ctx.now or time.time)()
    rc, tail = _launch(series, ctx, float(cfg.get("poll_interval_s", 5)))
    cost = {"wall_s": int((ctx.now or time.time)() - t0)}
    if rc != 0:
        reason = tail.splitlines()[-1] if tail else f"driver exited {rc}"
        log("series_refused", rc=rc, reason=reason)
        return Result("parked", reason, reason, artifacts, cost)

    st = series.load_state()
    reason = (st.get("halted") or {}).get("reason") or "driver exited without a halt record"
    kind = xd.halt_kind(reason)
    metrics = _metrics_line(series)
    log("series_halt", kind=kind, reason=reason, metrics=metrics)
    if kind == "success":
        return Result("done", f"series {name} succeeded: {reason}; final metrics {metrics}", None, artifacts, cost)
    if kind in ("plateau", "max_rounds"):
        return Result("done", f"series {name} ended without meeting the success criterion: {reason}; "
                      f"final metrics {metrics}", None, artifacts, cost)
    return Result("parked", f"series {name} halted: {reason}; metrics {metrics}", reason, artifacts, cost)
