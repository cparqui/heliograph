"""`experiment` handler: runs an experiment series (plan -> implement -> run -> score) in the lab repo.

The series driver lives in ``lib/experiment`` (``python3 -m experiment``). This handler launches it as a
subprocess, mirrors the campaign's PAUSE/STOP onto the series PAUSE file, and maps the driver's halt to a Result:

  SUCCESS                         -> done
  plateau / max_rounds            -> ablation, review, next series (``experiment/loop.py``); after the last
                                     series, done (summary says the criterion was not met)
  failures, usage, PAUSE/STOP,
  protected changed, no charter   -> parked with the reason

A series whose state already shows a terminal halt is NOT restarted, and a finished experiment is not continued.

A series with no goals.yaml or no protected/ files first goes through the CHARTER stage: the `role:researcher`
task of the epic is dispatched, a `gate:charter` is filed for the human and the epic is parked (retry) with
"awaiting gate:charter <id>". Once that gate is closed `approved: ...` the series runs; `revise: <text>`
re-dispatches the researcher once. Charter commits stay local on branch charter/<series> in the lab repo.

Budget keys (ctx.budget): ``series`` (required), ``lab_root``, ``branch``, ``poll_interval_s``.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from .. import outcome
from ..epic import parse_block
from ..outcome import unmet_inputs
from ..types import Ctx, Result
from .build import _Build, _Exit, _issues, _one

LIB = Path(__file__).resolve().parents[2]  # heliograph/lib, the dir holding the `experiment` package
if str(LIB) not in sys.path:  # pragma: no cover - import convenience
    sys.path.insert(0, str(LIB))

from experiment import driver as xd  # noqa: E402
from experiment import loop as xl  # noqa: E402

from . import fix  # noqa: E402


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
        signalled = False
        with xd.proc.step(cmd, f"driver {series.name}", cwd=series.lab_root, stdout=log, stderr=subprocess.STDOUT, env=env,
                          log=lambda msg: ctx.log("experiment_cleanup", {"series": series.name, "what": msg})) as proc:
            while proc.poll() is None:
                if not signalled and any((Path(ctx.campaign_dir) / n).exists() for n in ("PAUSE", "STOP")):
                    series.pause.touch()  # the driver finishes the current step, then halts "paused"
                    signalled = True
                    ctx.log("experiment_pause", {"series": series.name})
                sleep(poll)
    tail = log_path.read_text()[-600:].strip()
    return proc.returncode, tail


CHARTER_GATE = "gate:charter"
RESEARCHER_LABEL = "role:researcher"


def charter_needed(series: "xd.Series") -> bool:
    if not series.goals_file.exists() and series.goals_on_branch() is not None:
        return False   # another series' branch is checked out; this one has its charter on its own
    return not series.goals_file.exists() or not series.protected_hashes()


def _git(lab: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(lab), *args], capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 else ""


class _Charter(_Build):
    """Charter stage; reuses the build handler's dispatch / wait / park machinery."""

    def __init__(self, epic_id: str, ctx: Ctx, series: "xd.Series", awaiting_ok: bool = False):
        super().__init__(epic_id, ctx)
        self.series = series
        self.awaiting_ok = awaiting_ok   # the campaign `charter` stage: a filed gate is awaited, not parked
        self.approved_gate: str | None = None

    def awaiting(self, gate_id: str) -> _Exit:
        if self.awaiting_ok:
            return _Exit(Result("done", f"awaiting {CHARTER_GATE} {gate_id}", None, [f"gate:{gate_id}"] + self.artifacts,
                                self.cost(), awaiting=gate_id))
        return self.park(f"awaiting {CHARTER_GATE} {gate_id}", artifacts=[f"gate:{gate_id}"], retry=True)

    def researcher_task(self) -> dict | None:
        ts = [t for t in self.tasks.values() if RESEARCHER_LABEL in (t.get("labels") or [])]
        return ts[0] if ts else None

    def charter_gates(self) -> list[dict]:
        return [t for t in self.tasks.values() if t.get("issue_type") == "gate"
                and CHARTER_GATE in (t.get("labels") or [])
                and "series change — " not in (t.get("title") or "")
                # a reopened epic has a new series: the old series' approval does not carry over
                and (not (series := getattr(self, "series", None)) or "charter — " not in (t.get("title") or "")
                     or t["title"].endswith(f"charter — {series.name}"))]

    def task_branch(self) -> str | None:
        t = self.researcher_task()
        return f"agent-{t['assignee']}/task-{t['id']}" if t and t.get("assignee") else None

    def sync_charter_branch(self) -> str:
        """Point local charter/<series> at the researcher's task-branch tip (create or move; never pushed).
        Returns a note: "" on success, else why the ref was left alone."""
        lab, br_name, src = self.series.lab_root, f"charter/{self.series.name}", self.task_branch()
        if not src:
            return "no researcher task branch known"
        tip = _git(lab, "rev-parse", "--verify", "--quiet", f"refs/heads/{src}^{{commit}}")
        if not tip:
            return f"researcher branch {src} not found in {lab}"
        for line in _git(lab, "worktree", "list", "--porcelain").splitlines():
            if line == f"branch refs/heads/{br_name}":   # never move a checked-out branch under its worktree
                return f"{br_name} is checked out; left where it is"
        if _git(lab, "rev-parse", "--verify", "--quiet", f"refs/heads/{br_name}") == tip:
            return ""
        p = subprocess.run(["git", "-C", str(lab), "update-ref", f"refs/heads/{br_name}", tip],
                           capture_output=True, text=True)
        if p.returncode != 0:
            return f"could not update {br_name}: {p.stderr.strip()}"
        self.log("charter_branch", branch=br_name, tip=tip[:12], source=src)
        return ""

    def diff_summary(self) -> str:
        lab, br_name = self.series.lab_root, f"charter/{self.series.name}"
        note = self.sync_charter_branch()
        src = self.task_branch()
        if not _git(lab, "rev-parse", "--verify", br_name):
            return (f"(no local branch {br_name} found in {lab}: {note or 'check the researcher comments'})"
                    + (f"\nResearcher branch: {src}" if src else ""))
        stat = _git(lab, "diff", "--stat", f"HEAD...{br_name}") or "(no diff against HEAD)"
        hashes = self.series.protected_hashes()
        return (f"branch {br_name} (local, not pushed)\n{stat}\nprotected/: {len(hashes)} file(s)"
                + (f"\nResearcher branch: {src}" if src else "") + (f"\n({note})" if note else ""))

    def file_gate(self) -> dict:
        slug = next((l.split(":", 1)[1] for l in self.epic.get("labels") or [] if l.startswith("initiative:")), "unknown")
        summary = self.diff_summary()   # also points charter/<series> at the researcher's tip
        sha = _git(self.series.lab_root, "rev-parse", "--verify", "--quiet", f"refs/heads/charter/{self.series.name}^{{commit}}")
        desc = (f"## What's being approved\n\nCharter of series {self.series.name} for {self.epic_id}: "
                f"goals.yaml, protected/ scorer and tests, baseline numbers (CHARTER.md).\n\n"
                f"{summary}\n" + (f"{note}\n" if (note := unmet_inputs(self.br, self.epic_id)) else "")
                + (f"Charter commit: {sha}\n" if sha else "") + f"\n## How to respond\n\nClose this task with --reason "
                f"\"approved: ...\" to let the series run, or \"revise: <what to change>\" for one revision.")
        args = ["create", f"Gate: charter — {self.series.name}", "--type", "gate", "--priority", "1",
                "--assignee", self.cfg["gate_assignee"], "--labels", f"{CHARTER_GATE},initiative:{slug}",
                "--parent", self.epic_id, "--description", desc]
        if self.pm:
            args += ["--actor", self.pm]
        g = _one(self.br(*args))
        self.log("gate_filed", gate=g.get("id"), kind="charter")
        return g

    def await_gate(self, task_id: str | None = None) -> _Exit:
        g = self.file_gate()
        return self.awaiting(g.get("id"))

    def approve_change(self, series: "xd.Series", key: str, detail: str) -> None:
        """Return once the owner approved this change of scorer, criteria or data; else file or await the gate."""
        title = f"Gate: series change — {series.name} {key[:12]}"
        self.load()
        found = [t for t in self.tasks.values() if t.get("title") == title]
        if not found:
            slug = next((l.split(":", 1)[1] for l in self.epic.get("labels") or [] if l.startswith("initiative:")), "unknown")
            args = ["create", title, "--type", "gate", "--priority", "1", "--assignee", self.cfg["gate_assignee"],
                    "--labels", f"{CHARTER_GATE},initiative:{slug}", "--parent", self.epic_id, "--description",
                    f"## What's being approved\n\n{detail}\n\nSeries directory: {series.dir}\nMake any edit there "
                    "before approving.\n\n## How to respond\n\nClose with --reason \"approved: ...\" to go on."]
            if self.pm:
                args += ["--actor", self.pm]
            gid = _one(self.br(*args)).get("id")
            raise xl.Park(f"awaiting {CHARTER_GATE} {gid}", retry=True, gate=gid)
        g = found[-1]
        if g["id"] in self.gates_open:
            raise xl.Park(f"awaiting {CHARTER_GATE} {g['id']}", retry=True, gate=g["id"])
        why = (g.get("close_reason") or g.get("reason") or "").strip()
        if not why.lower().startswith("approved"):
            raise xl.Park(f"change not approved in {g['id']}: {why[:200] or 'no reason'}")

    def approved_commit(self) -> str | None:
        """The commit the owner approved: recorded on the gate. Gates filed before that was recorded fall back to
        charter/<series>, unless it has commits newer than the approval."""
        if not self.approved_gate:
            return None
        g = _one(self.br("show", self.approved_gate))
        if m := re.search(r"^Charter commit: ([0-9a-f]{40,64})$", g.get("description") or "", re.M):
            return m.group(1)
        lab, ref = self.series.lab_root, f"refs/heads/charter/{self.series.name}"
        out = _git(lab, "log", "-1", "--format=%H %ct", ref, "--")
        if not out:
            return None
        sha, ct = out.split()
        closed = g.get("closed_at")
        if closed:
            when = datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", closed).replace("Z", "+00:00"))
            if int(ct) > when.timestamp():
                raise xd.Refused(f"charter/{self.series.name} changed after {self.approved_gate} was approved; "
                                 "file the charter for approval again")
        return sha

    def subject(self) -> str:
        return f"series {self.series.name}"

    def charter_ready(self) -> bool:
        """With no gate at all: may a charter that is already there be used as is?"""
        return not charter_needed(self.series)

    def revision_sent(self, t: dict, g: dict) -> bool:
        """True if `g`'s revision was already dispatched and should be picked up rather than counted again."""
        return False

    def draft(self, action: str | None) -> _Exit:
        t = self.researcher_task()
        if t is None:
            raise self.park(f"no {RESEARCHER_LABEL} task under {self.epic_id}: file one to draft the charter")
        if self.ctx.dry_run:
            raise _Exit(Result("done", f"dry run: would dispatch {t['id']} ({action or 'start'}) to draft the charter "
                               f"of {self.subject()}, then file {CHARTER_GATE}", None, [], self.cost()))
        if action == "revise" and t["status"] in ("ready_for_merge", "closed"):
            self.br("update", t["id"], "--status", "in_progress", *(["--actor", self.pm] if self.pm else []), json=False)
            t = self.reload_task(t["id"])
        if t["status"] not in ("ready_for_merge", "closed"):
            if not (t["status"] in ("in_progress", "blocked") and self.task_live(t["id"])):  # else our earlier worker still runs
                self.do_dispatch(t, action or ("start" if t["status"] == "open" else "resume"))
            self.wait_for(t["id"], {"ready_for_merge", "closed"})
        return self.await_gate(t["id"])

    def execute(self) -> Result | None:  # type: ignore[override]
        """None means the charter is in place and approved (or human-made): proceed to the series run."""
        try:
            self.check_control()
            self.load()
            gates = self.charter_gates()
            open_g = [g for g in gates if g["id"] in self.gates_open]
            if open_g:
                raise self.awaiting(open_g[-1]["id"])
            if gates:
                g = sorted(gates, key=lambda x: x["id"])[-1]
                why = (g.get("close_reason") or g.get("reason") or "").strip()
                if not why:
                    cs = self.comments(g)
                    why = (cs[-1].get("text") or "").strip() if cs else ""
                if why.lower().startswith("approved"):
                    self.log("charter_approved", gate=g["id"])
                    self.approved_gate = g["id"]
                    return None
                if why.lower().startswith("revise"):
                    t = self.researcher_task()
                    if t is not None and self.revision_sent(t, g):
                        return self.draft(None).result
                    if t is None or self.revise_count(t) >= 1:
                        raise self.park(f"charter revision limit reached after {g['id']}: {why[:200]}")
                    self.br("comments", "add", t["id"], "--actor", self.pm or "campaign", "--message",
                            f"gate {g['id']} closed: {why}", json=False)
                    self.log("charter_revise", gate=g["id"], text=why[:200])
                    return self.draft("revise").result
                raise self.park(f"{CHARTER_GATE} {g['id']} closed without approved:/revise: ({why[:100] or 'no reason'})")
            if self.charter_ready():
                return None
            return self.draft(None).result
        except _Exit as e:
            return e.result


def run_charter(epic_id: str, ctx: Ctx) -> Result:
    """Campaign `charter` stage node: draft the charter (researcher task) and file gate:charter, which the driver
    awaits (Result.awaiting). Done with no gate when the charter is already in place or approved."""
    cfg = ctx.budget or {}
    name = cfg.get("series")
    if not name:
        return Result("parked", "charter stage has no series", reason="budget['series'] missing: name the series")
    lab = xd.resolve_lab_root(cfg.get("lab_root"), ctx.meta_repo)
    series = xd.Series(lab, name, cfg.get("branch"))
    if not lab.is_dir():
        return Result("parked", f"lab root not found: {lab}", reason=f"lab root not found: {lab}", kind="transient")
    res = _Charter(epic_id, ctx, series, awaiting_ok=True).execute()
    if res is not None:
        return res
    return Result("done", f"charter of series {name} is in place", None, [f"lab-branch:{series.branch}"])


def backfill(br, meta_repo, cfg: dict, epic_ids: list[str] | None = None, lab_root: str | None = None,
             actor: str | None = None, dry_run: bool = False) -> list[str]:
    """Apply the outcome to experiments that finished before outcomes were recorded, from their series state.
    Series that crashed, halted for another reason or never ran are left open."""
    ids = list(epic_ids or [])
    if not ids:
        # every initiative: the experiments need not belong to the one being pulled now
        ids = [i["id"] for i in _issues(br("list", "--type", "epic", "--status", "open", "--limit", "0", "--label",
                                           "kind:experiment"))]
    out = []
    given = lab_root or (cfg.get("budget") or {}).get("lab_root")
    for eid in ids:
        epic = _one(br("show", eid))
        name = parse_block(epic.get("description")).get("series")
        if not name:
            out.append(f"{eid}: left open (no series named on the epic)")
            continue
        repo = next((lb[5:] for lb in epic.get("labels") or [] if lb.startswith("repo:")), None)
        own = Path(meta_repo) / repo if repo else None      # else the epic's own repo, else the usual default
        lab = xd.resolve_lab_root(given or (own if own and own.is_dir() else None), meta_repo)
        series = xd.Series(lab, name, (cfg.get("budget") or {}).get("branch"))
        halted = series.load_state().get("halted") or {}
        kind = xd.halt_kind(halted.get("reason"))
        if loop := xl.load(lab, name):     # a series loop decides for itself when the experiment has finished
            halted = loop.get("done") or {}
            kind = ("success" if halted.get("met") else "max_rounds") if halted else "other"
        if epic.get("status") == "closed" or kind not in xd.TERMINAL_KINDS:
            out.append(f"{eid}: skipped ({'already closed' if epic.get('status') == 'closed' else 'series has not finished'})")
            continue
        label = outcome.MET if kind == "success" else outcome.NOT_MET
        reason = f"{halted.get('reason')}; final metrics {_metrics_line(series)}; lab-branch:{series.branch}"
        if dry_run:
            out.append(f"{eid}: would close as {label} ({reason})")
            continue
        try:
            outcome.record(br, eid, kind == "success", reason, actor)
            out.append(f"{eid}: closed as {label}")
        except outcome.Refused as e:
            out.append(f"{eid}: not closed, {e}")
    return out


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
    if not ctx.dry_run and not series.goals_file.exists() and series.goals_on_branch() is not None:
        try:
            xd.ensure_branch(series)
        except xd.Refused as e:
            return parked(str(e))
    # the stage needs br (gates, researcher task); without br (no injected br, no .beads) fall back to the file check
    has_br = ctx.br is not None or (Path(ctx.meta_repo) / ".beads").is_dir()
    charter = _Charter(epic_id, ctx, series) if has_br else None
    res = charter.execute() if charter else None
    if res is not None:
        res.artifacts = artifacts + res.artifacts
        return res
    if charter and not ctx.dry_run and xd.halt_kind((series.load_state().get("halted") or {}).get("reason")) not in xd.TERMINAL_KINDS:
        try:
            if sha := charter.approved_commit():
                if xd.apply_charter(series, sha):
                    log("charter_applied", commit=sha[:12], branch=series.branch)
        except xd.Refused as e:
            return parked(str(e))
    if not series.goals_file.exists() and not (ctx.dry_run and series.goals_on_branch() is not None):
        return parked(f"missing charter: {series.goals_file} (series needs a goals.yaml)")

    def result(rec: dict, cost: dict, again: bool = False) -> Result:
        done, last = rec["done"], rec["series"][-1]
        final = xd.Series(lab, last["name"], last["branch"])
        head = ("series already complete" if again else f"experiment {name} succeeded" if done["met"]
                else f"experiment {name} ended without meeting the success criterion")
        summary = f"{head}: {done['reason']}, final metrics {_metrics_line(final)}"
        if not done["met"]:
            summary += " (success criterion not met)"
        names = [f"lab-branch:{e['branch']}" for e in rec["series"][1:]]
        return Result("done", summary, None, artifacts + names, {**cost, "series": len(rec["series"])},
                      outcome="met" if done["met"] else "not-met")

    # 1. a finished experiment is not restarted
    rec = xl.load(lab, name)
    if rec and rec["done"]:
        log("series_complete", reason=rec["done"]["reason"])
        return result(rec, {}, again=True)

    # 2. campaign controls
    def control() -> None:
        for ctl in ("STOP", "PAUSE"):
            if (Path(ctx.campaign_dir) / ctl).exists():
                raise xl.Park(f"campaign {ctl} present; experiment not continued")

    fixer = fix.Fixer(charter, series) if charter and not ctx.dry_run else None
    if fixer and fixer.max <= 0:
        fixer = None

    def run_series(s: "xd.Series") -> None:
        log("series_start", lab_root=str(lab), branch=s.branch, running=s.name)
        with xd.clean.guard([s.lab_root], f"run of series {s.name}", lambda m: print(m, flush=True),  # also logged via record_outcome
                            own=xd.COMMIT_PATHS, switch_back=False):
            rc, tail = _launch(s, ctx, float(cfg.get("poll_interval_s", 5)))
        if rc != 0:
            reason = tail.splitlines()[-1] if tail else f"driver exited {rc}"
            log("series_refused", rc=rc, reason=reason)
            if fixer and fix.fixable(reason):
                fixer.on_failure(s, reason)
            raise xl.Park(reason)
        halted = (s.load_state().get("halted") or {}).get("reason") or "driver exited without a halt record"
        log("series_halt", kind=xd.halt_kind(halted), reason=halted, metrics=_metrics_line(s))
        if xd.halt_kind(halted) not in xd.TERMINAL_KINDS:
            if fixer and fix.fixable(halted):
                fixer.on_failure(s, halted)
            raise xl.Park(halted, f"series {s.name} halted: {halted}; metrics {_metrics_line(s)}")

    def approve(s: "xd.Series", key: str, detail: str) -> None:
        if charter is None:
            raise xl.Park(f"{detail}; this needs approval and there is no br to file a gate")
        charter.approve_change(s, key, detail)

    def spent() -> dict:
        mine = ((xl.load(lab, name) or {}).get("spent") or {}).get(ctx.campaign_id)
        return {"run_s": int(mine["s"]), "series_run": max(1, len(mine["series"]))} if mine else {}

    try:
        control()
        if ctx.dry_run:
            return Result("done", f"dry run: would run series {name} in {lab} on {series.branch}", None, artifacts)

        # 3. run the series, ablation and review until the experiment ends
        t0 = (ctx.now or time.time)()
        while True:
            try:
                if fixer:
                    fixer.advance()
                rec = xl.run_experiment(series, run_series=run_series, approve=approve, control=control,
                                        run_id=ctx.campaign_id, cap_s=ctx.cap_s, clock=ctx.now or time.time,
                                        log=lambda ev, **d: log(ev, **d))
                break
            except fix.Pending as e:
                log("fix_pending", what=str(e))
                if ctx.awaiting_ok:   # the campaign goes on with other items and comes back
                    return Result("parked", str(e), str(e), artifacts, spent(), retry=True, wait_s=fix.POLL_S)
                (ctx.sleep or time.sleep)(fix.POLL_S)
                control()
    except _Exit as e:   # from the dispatch / wait machinery
        r = e.result
        r.artifacts = artifacts + r.artifacts
        return r
    except xl.Park as e:
        log("park", reason=str(e))
        return Result("parked", e.summary, str(e), artifacts + ([f"gate:{e.gate}"] if e.gate else []), spent(),
                      retry=e.retry)
    except xd.Refused as e:
        return parked(str(e))
    except (RuntimeError, OSError, ValueError) as e:
        return parked(f"experiment stopped: {str(e)[:300]}")
    cost = {"wall_s": int((ctx.now or time.time)() - t0), **spent()}
    if rec["done"]:
        return result(rec, cost)
    n = len(rec["series"]) - 1   # the last one is prepared but not run
    why = (f"experiment {name} reached the time cap of {ctx.cap_s / 3600:g} h after {n} series; "
           f"carried over to the next campaign")
    log("carried", reason=why)
    return Result("done", why, None, artifacts + [f"lab-branch:{e['branch']}" for e in rec["series"][1:]],
                  {**cost, "series": n}, carried=True)
