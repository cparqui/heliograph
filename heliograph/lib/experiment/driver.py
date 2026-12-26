#!/usr/bin/env python3
"""Experiment workflow: baseline/plan -> implement -> run -> score, one step at a time.

    python3 -m experiment run    --lab-root PATH --series NAME   # start or resume the series
    python3 -m experiment status --lab-root PATH --series NAME
    python3 -m experiment pause  --lab-root PATH --series NAME   # finish the current step, then stop cleanly
    python3 -m experiment stop   --lab-root PATH --series NAME   # finish the current step, then stop for good

A series (<lab-root>/workflows/experiment/series/<name>/) holds one line of experiments: its goals.yaml,
prompts that override the generic ones, protected/ scorer and gold data, rounds/ and state.
Logbook: <lab-root>/docs/logbook/<name>.md. Experiment outputs: <lab-root>/runs.

Claude is only called for steps that need judgment; experiments run locally. Every step is saved before
the next begins, so `run` after a pause, a crash or a reboot continues where it left off.

All git commits happen in the LAB repo, on branch `exp/<series>` (or --branch). The driver refuses to run
with the lab repo on main/master and never pushes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Callable

import yaml

LIB = Path(__file__).resolve().parents[1]
if str(LIB) not in sys.path:  # pragma: no cover - import convenience
    sys.path.insert(0, str(LIB))
import clean  # noqa: E402
import proc  # noqa: E402
from gitsync import default_branch  # noqa: E402
from ledger import default_ledger  # noqa: E402
from usage import DEFAULTS as USAGE_DEFAULTS  # noqa: E402
from usage import (WINDOW_S, BUDGET_WORDS, BudgetStop, step_floor_usd, UsageGate, UsageHalt, UsageInterrupted,  # noqa: E402,F401
                   five_hour_ceiling, resume_at)

HERE = Path(__file__).resolve().parent
PROMPTS = HERE / "prompts"
SERIES_REL = Path("workflows") / "experiment" / "series"  # relative to the lab root
LOGBOOK_REL = Path("docs") / "logbook"
RUNS_REL = Path("runs")
PROTECTED_BRANCHES = ("main", "master")
TOOLS = "Read,Grep,Glob,Edit,Write,Bash(python3 -I:*),Bash(uv run:*),Bash(git diff:*),Bash(git status:*),Bash(ls:*),Bash(cat:*),Bash(head:*),Bash(wc:*)"
CLAUDE_STEPS = {"baseline", "plan", "implement"}  # "run" uses local models only
NEXT = {"baseline": "plan", "plan": "implement", "implement": "run", "run": "plan"}
COMMIT_PATHS = ("docs", "workflows", "lab", "tests")
# What a charter may leave out of goals.yaml. `thresholds` has no default: an empty one would mean instant success.
GOAL_DEFAULTS = {
    "usage": USAGE_DEFAULTS,
    "models": {"analyze": "opus", "plan": "opus", "implement": "sonnet"},
    "scorer": {"tune_cmd": "", "holdout_cmd": ""},
    "plateau": {"rounds": sys.maxsize, "min_gain": 0.0},  # off
    "max_rounds": 10,
    "max_consecutive_failures": 2,
}


class Halt(Exception):
    """Stop the loop cleanly; `reason` is shown in status and the logbook footer."""


class Refused(Exception):
    """The driver will not start (wrong branch, protected/ changed, no charter, another driver running)."""


def halt_kind(reason: str | None) -> str:
    """Classify a halt reason (also works on `halted.reason` of state files written by the amoeba-lab driver)."""
    r = (reason or "").strip()
    low = r.lower()
    if r.startswith("SUCCESS"):
        return "success"
    if low.startswith("plateau"):
        return "plateau"
    if low.startswith("reached max_rounds"):
        return "max_rounds"
    if "failures in a row" in low:
        return "failures"
    if low.startswith("stop file"):
        return "stop"
    if low.startswith("paused"):
        return "pause"
    if "weekly limit" in low or ("usage" in low and ("ceiling" in low or "probe keeps failing" in low)):
        return "usage"
    return "other"


TERMINAL_KINDS = {"success", "plateau", "max_rounds"}


def error_line(log: Path, limit: int = 200) -> str:
    """The last line of a log that says what went wrong, else its last line."""
    try:
        lines = [l.strip() for l in log.read_text(errors="replace")[-20000:].splitlines() if l.strip()]
    except OSError:
        return ""
    hits = [l for l in lines if re.search(r"(?i)error\b|error:|exception|fatal|failed|refused|not found|no such|not supported", l)]
    return (hits or lines or [""])[-1][:limit]


# --- Thresholds -----------------------------------------------------------------------------


def _number(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def check_thresholds(thresholds: object) -> None:
    """Refused unless `thresholds` is {metric: {min: x, max: y}} with at least one bound per metric."""
    if not isinstance(thresholds, dict) or not thresholds:
        raise Refused("goals.yaml needs `thresholds`: at least one `metric: {min: x}` or `metric: {max: x}`")
    for name, spec in thresholds.items():
        if not (isinstance(spec, dict) and spec and set(spec) <= {"min", "max"}
                and all(_number(v) for v in spec.values()) and spec.get("min", -math.inf) <= spec.get("max", math.inf)):
            raise Refused(f"goals.yaml threshold {name!r} is {spec!r}: use min and/or max with numbers (min <= max)")


def threshold_gap(name: str, spec: dict, metrics: dict, margin: float = 0.0) -> float:
    """How far a metric is outside its bounds, each widened by `margin`; 0 if inside."""
    # A missing metric counts as 0 against a min. Against a max, 0 would pass, so it is an error.
    v = metrics.get(name, None if "max" in spec else 0.0)
    if not _number(v):
        raise RuntimeError(f"scorer gave no finite number for threshold metric {name!r}: {v!r}")
    return max(0.0, spec.get("min", -math.inf) - margin - v, v - spec.get("max", math.inf) - margin)


def score(value: float, spec: dict) -> float:
    """The metric turned so that higher is better: negated for a max, nearness to the middle for a range."""
    if "max" not in spec:
        return value
    return -value if "min" not in spec else -abs(value - (spec["min"] + spec["max"]) / 2)


# --- Lab / series layout --------------------------------------------------------------------


def resolve_lab_root(arg: str | os.PathLike | None, repo_dir: str | os.PathLike | None = None) -> Path:
    """--lab-root, else $HELIOGRAPH_LAB_ROOT, else the sibling directory `<project>-lab` of the repo."""
    if arg:
        return Path(arg).expanduser().resolve()
    env = os.environ.get("HELIOGRAPH_LAB_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    repo = Path(repo_dir or os.getcwd()).resolve()
    top = _main_repo_root(repo)
    return top.parent / f"{top.name}-lab"


def _main_repo_root(repo: Path) -> Path:
    """Root of the main working tree (worktree-resolving), or `repo` itself outside git."""
    try:
        out = subprocess.run(["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                             capture_output=True, text=True, timeout=10)
        if out.returncode == 0 and out.stdout.strip():
            common = Path(out.stdout.strip())
            if common.name == ".git":
                return common.parent
    except (OSError, subprocess.SubprocessError):
        pass
    return repo


@dataclass
class Series:
    lab_root: Path
    name: str
    branch: str | None = None  # None -> exp/<name>

    def __post_init__(self) -> None:
        self.lab_root = Path(self.lab_root).resolve()
        self.branch = self.branch or f"exp/{self.name}"

    @property
    def dir(self) -> Path:
        return self.lab_root / SERIES_REL / self.name

    @property
    def goals_file(self) -> Path:
        return self.dir / "goals.yaml"

    @property
    def state(self) -> Path:
        return self.dir / "state.json"

    @property
    def pause(self) -> Path:
        return self.dir / "PAUSE"

    @property
    def stop(self) -> Path:
        return self.dir / "STOP"

    @property
    def logbook(self) -> Path:
        return self.lab_root / LOGBOOK_REL / f"{self.name}.md"

    @property
    def runs(self) -> Path:
        return self.lab_root / RUNS_REL

    def goals_on_branch(self) -> str | None:
        """goals.yaml as committed on the series branch, for when another branch is checked out."""
        p = git(self.lab_root, "show", f"refs/heads/{self.branch}:{self.goals_file.relative_to(self.lab_root).as_posix()}")
        return p.stdout if p.returncode == 0 else None

    def require_charter(self) -> None:
        if not self.goals_file.exists() and self.goals_on_branch() is None:
            raise Refused(f"no such series: {self.dir} (needs a goals.yaml)")

    def first_step(self) -> str:
        return "baseline" if (self.dir / "prompts" / "baseline.md").exists() else "plan"

    def load_state(self) -> dict:
        if self.state.exists():
            return json.loads(self.state.read_text())
        return {"round": 0 if self.first_step() == "baseline" else 1, "step": self.first_step(), "failures": 0,
                "usage": {}, "baseline_weekly": None, "shortfalls": [], "calls": [], "halted": None, "protected": {}}

    def save_state(self, st: dict) -> None:
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text(json.dumps(st, indent=2) + "\n")

    def protected_hashes(self) -> dict[str, str]:
        d = self.dir / "protected"
        return {str(p.relative_to(self.lab_root)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(d.rglob("*")) if p.is_file() and "__pycache__" not in p.parts} if d.exists() else {}

    def last_metrics(self) -> tuple[int, dict] | None:
        """(round, metrics) of the newest round that has a metrics.json."""
        rounds = self.dir / "rounds"
        if not rounds.is_dir():
            return self._branch_metrics()
        for d in sorted((p for p in rounds.iterdir() if p.is_dir() and p.name.isdigit()),
                        key=lambda p: int(p.name), reverse=True):
            m = d / "metrics.json"
            if m.exists():
                try:
                    return int(d.name), json.loads(m.read_text())
                except ValueError:
                    continue
        return self._branch_metrics()

    def _branch_metrics(self) -> tuple[int, dict] | None:
        """The same, as committed on the series branch, for when another branch is checked out."""
        rel = (self.dir / "rounds").relative_to(self.lab_root).as_posix()
        p = git(self.lab_root, "ls-tree", "-r", "--name-only", f"refs/heads/{self.branch}", "--", rel)
        found = re.findall(rf"^{re.escape(rel)}/(\d+)/metrics\.json$", p.stdout if p.returncode == 0 else "", re.M)
        for num in sorted(found, key=int, reverse=True):
            q = git(self.lab_root, "show", f"refs/heads/{self.branch}:{rel}/{num}/metrics.json")
            try:
                return int(num), json.loads(q.stdout)
            except ValueError:
                continue
        return None


# --- Git (always in the lab repo) -----------------------------------------------------------


def git(root: Path, *args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=check)


def current_branch(root: Path) -> str | None:
    p = git(root, "symbolic-ref", "--short", "-q", "HEAD")
    return p.stdout.strip() or None if p.returncode == 0 else None


def base_ref(root: Path) -> str | None:
    """The ref new series branches start from: the lab's default branch, local if there is one."""
    name = default_branch(root)
    refs = [f"refs/heads/{name}", f"refs/remotes/origin/{name}"] if name else [f"refs/heads/{b}" for b in PROTECTED_BRANCHES]
    return next((r for r in refs if git(root, "rev-parse", "--verify", "--quiet", r).returncode == 0), None)


def ensure_branch(s: Series, *, carry: bool = True) -> str:
    """Make the lab repo's HEAD the series branch. Refuse on main/master.

    A missing branch is created from the base branch, so it holds no other series' commits. With `carry`, a series
    directory committed on the current branch but absent from the base is committed onto the new branch."""
    if git(s.lab_root, "rev-parse", "--git-dir").returncode != 0:
        raise Refused(f"lab root {s.lab_root} is not a git repository")
    cur = current_branch(s.lab_root)
    if s.branch in PROTECTED_BRANCHES:
        raise Refused(f"refusing to commit on protected branch {s.branch!r}")
    if cur in PROTECTED_BRANCHES:
        raise Refused(f"lab repo {s.lab_root} is on {cur}; check out {s.branch} (or another non-main branch) first")
    if cur == s.branch:
        return s.branch
    exists = git(s.lab_root, "show-ref", "--verify", "--quiet", f"refs/heads/{s.branch}").returncode == 0
    base = None if exists else base_ref(s.lab_root)
    rel = s.dir.relative_to(s.lab_root).as_posix()
    prev = git(s.lab_root, "rev-parse", "--verify", "--quiet", "HEAD").stdout.strip()
    bring = bool(carry and base and prev and git(s.lab_root, "ls-tree", prev, "--", rel).stdout
                 and not git(s.lab_root, "ls-tree", base, "--", rel).stdout)
    args = [s.branch] if exists else ["--no-track", "-b", s.branch, *([base] if base else [])]
    p = git(s.lab_root, "checkout", "-q", *args)
    if p.returncode != 0:
        raise Refused(f"cannot switch lab repo to {s.branch}: {p.stderr.strip()[:300]}")
    if bring:
        for step in (["checkout", "-q", prev, "--", rel],
                     ["commit", "-q", "-m", f"workflow: bring series {s.name} into {s.branch}", "--", rel]):
            p = git(s.lab_root, *step)
            if p.returncode != 0:
                raise Refused(f"could not bring series {s.name} into {s.branch}: {p.stderr.strip()[:300]}")
    return s.branch


def apply_charter(s: Series, sha: str) -> bool:
    """Commit the series directory of the approved charter commit `sha` onto the series branch (local only).
    True if something was committed. Refused on a dirty tree or a conflict; nothing is changed then."""
    lab, mark = s.lab_root, f"Charter-Commit: {sha}"
    rel = s.dir.relative_to(lab).as_posix()

    def tree(rev: str) -> dict[str, str]:
        p = git(lab, "ls-tree", "-r", "-z", rev, "--", rel + "/")
        if p.returncode != 0:
            raise Refused(f"cannot read commit {rev[:12]} in {lab}")
        return {path: meta for meta, _, path in (e.partition("\t") for e in p.stdout.split("\0") if e)}

    def done() -> bool:   # brought over before (later edits on the series branch are the owner's), or already merged
        return (git(lab, "merge-base", "--is-ancestor", sha, s.branch).returncode == 0
                or bool(git(lab, "log", "-1", "--format=%H", "-F", f"--grep={mark}", s.branch, "--").stdout.strip()))

    if done():
        ensure_branch(s, carry=False)
        return False
    if git(lab, "status", "--porcelain", "--untracked-files=no").stdout.strip():
        raise Refused(f"lab repo {lab} has uncommitted changes, so the approved charter was not brought in; commit them and retry")
    ensure_branch(s, carry=False)
    theirs, ours = tree(sha), tree("HEAD")
    if not theirs:
        raise Refused(f"approved commit {sha[:12]} has no files under {rel}/")
    mb = git(lab, "merge-base", "HEAD", sha).stdout.strip()
    base = tree(mb) if mb else {}
    write, delete, conflicts = [], [], []
    for path, blob in theirs.items():
        if ours.get(path) == blob:
            continue
        if ours.get(path) != base.get(path):
            conflicts.append(path)
            continue
        f = lab / path
        if path not in ours and f.exists() and git(lab, "hash-object", "--", path).stdout.strip() != blob.split()[-1]:
            conflicts.append(path)   # an untracked file is in the way
            continue
        write.append(path)
    for path, blob in ours.items():
        if path in theirs:
            continue
        if base.get(path) == blob:
            delete.append(path)
        elif path.startswith(rel + "/protected/"):
            conflicts.append(path)
    extra = git(lab, "ls-files", "-z", "--others", "--", rel + "/protected/").stdout.split("\0")
    conflicts += [p for p in extra if p and p not in theirs and "__pycache__" not in p]
    if conflicts:
        raise Refused(f"approved charter conflicts with {s.branch} on {', '.join(sorted(conflicts)[:5])}; "
                      "resolve it in the lab repo and retry")
    if not write and not delete:
        return False
    steps = ([["checkout", "-q", sha, "--", *write]] if write else []) + ([["rm", "-q", "--", *delete]] if delete else []) + [
        ["commit", "-q", "-m", f"charter: bring approved {s.name} charter into {s.branch}\n\n{mark}", "--", *write, *delete]]
    for args in steps:
        p = git(lab, *args)
        if p.returncode != 0:
            git(lab, "restore", "--source=HEAD", "--staged", "--worktree", "--", *write, *delete)
            raise Refused(f"could not commit the approved charter on {s.branch}: {p.stderr.strip()[:200]}")
    return True


# --- Formatting helpers ---------------------------------------------------------------------


def fmt_clock(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%H:%M")


def fmt_when(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%a %d %b %H:%M")


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def set_flag(cmd: list[str], flag: str, value: str) -> list[str]:
    """Return cmd with `flag value` set (replaced if present, appended otherwise)."""
    cmd = list(cmd)
    if flag in cmd:
        cmd[cmd.index(flag) + 1] = value
        return cmd
    return cmd + [flag, value]


def guard(cmd: list[str], seconds: int) -> list[str]:
    """Run cmd under GNU `timeout`, which kills the whole process group (model servers included) on expiry."""
    return ["timeout", "--kill-after=30", str(seconds), *cmd] if shutil.which("timeout") else cmd


# --- The driver ------------------------------------------------------------------------------


class Driver:
    def __init__(self, series: Series, *, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.time, out: Callable[..., None] = print,
                 probe: Callable[[], dict] | None = None):
        """`probe` (optional) returns a rate-limit `unifiedWindows` dict; default is a tiny haiku call."""
        self.s = series
        self._probe = probe
        self.sleep = sleep
        self.clock = clock
        self.out = out

    # -- config ----------------------------------------------------------------------------
    def goals(self) -> dict:
        f = self.s.goals_file
        g = yaml.safe_load(f.read_text() if f.exists() else self.s.goals_on_branch() or "") or {}
        for key, default in GOAL_DEFAULTS.items():
            if isinstance(default, dict):
                g[key] = {**default, **(g.get(key) or {})}
            elif g.get(key) is None:
                g[key] = default
        return g

    def check_goals(self) -> None:
        try:
            g = self.goals()
        except (yaml.YAMLError, AttributeError, TypeError, ValueError) as exc:
            raise Refused(f"cannot read goals.yaml: {str(exc)[:200]}") from exc
        check_thresholds(g.get("thresholds"))

    # -- Claude calls and usage --------------------------------------------------------------
    def claude(self, st: dict, prompt: str, model: str, label: str) -> str:
        g = self.goals()
        # every call but the usage probe is granted its budget by the shared ledger first (see USAGE.md)
        floor, stops = step_floor_usd(st["calls"], label, model), 0
        while True:
            self.hold_if_overspending(st, label)
            lease = None if label == "probe" else self.lease(st, label, floor)
            try:
                text = self._granted(st, lease, g, prompt, model, label)
                st.get("budget_stops", {}).pop(label, None)
                return text
            except BudgetStop as exc:
                if label == "probe":
                    raise
                stops += 1
                guard_usd = self.goals()["usage"]["call_guard_usd"]
                # "full cap": the guard, or a grant that could not grow past the one that just ran out
                if "error_max_budget_usd" in str(exc) and (lease.usd >= guard_usd or lease.usd < floor):
                    rec = st.setdefault("budget_stops", {}).setdefault(label, {"n": 0})
                    rec.update(n=rec["n"] + 1, guard=guard_usd)
                    self.s.save_state(st)
                floor = max(floor, lease.usd * 1.5)  # that grant was too small
                end = self.clock() + min(300 * stops, 3600)
                self.out(f"{exc}; waiting for budget until {fmt_when(end)}", flush=True)
                with self.clears_waiting(st):
                    self.set_waiting(st, f"step {label} waiting for budget until {fmt_when(end)}")
                    while self.clock() < end:
                        self.check_pause_or_stop(st)
                        self.sleep(30)
                if stops == 1:
                    prompt = ("A previous attempt at this step ran out of budget. Check for output it already "
                              "wrote and finish it; do not redo finished work.\n\n" + prompt)

    def hold_if_overspending(self, st: dict, label: str) -> None:
        """After 3 budget stops at the full cap, spend no more: wait until the owner raises call_guard_usd."""
        rec = st.get("budget_stops", {}).get(label)
        if not rec or rec["n"] < 3 or self.goals()["usage"]["call_guard_usd"] > rec["guard"]:
            return
        with self.clears_waiting(st):
            self.set_waiting(st, f"OWNER ACTION: step {label} stopped on budget {rec['n']} times at the full cap; "
                                 f"waiting until usage.call_guard_usd in goals.yaml is raised above {rec['guard']:g}")
            self.out(st["waiting"], flush=True)
            while self.goals()["usage"]["call_guard_usd"] <= rec["guard"]:
                self.check_pause_or_stop(st)
                self.sleep(30)
        st["budget_stops"].pop(label)

    def set_waiting(self, st: dict, why: str) -> None:
        st["waiting"] = why
        self.s.save_state(st)

    @contextmanager
    def clears_waiting(self, st: dict):
        """Drop the `waiting` status when the wait ends, however it ends (room, pause, stop)."""
        t0 = self.clock()
        try:
            yield
        finally:
            if st.pop("waiting", None):
                st["waited_s"] = st.get("waited_s", 0.0) + max(0.0, self.clock() - t0)  # not run time
                self.s.save_state(st)

    def _granted(self, st: dict, lease, g: dict, prompt: str, model: str, label: str) -> str:
        usd = lease.usd if lease else g["usage"]["call_guard_usd"]
        cmd = ["claude", "-p", prompt, "--model", model, "--output-format", "stream-json", "--verbose",
               "--max-budget-usd", f"{usd:g}", "--permission-mode", "acceptEdits",
               "--allowedTools", TOOLS, "--add-dir", str(self.s.runs)]
        t0, n = time.time(), len(st["calls"])
        try:
            return self._call(st, cmd, model, label, t0)
        finally:
            if lease:  # the cost of this call only, and only if it got as far as a result
                lease.release(st["calls"][-1]["usd_est"] if len(st["calls"]) > n else None)

    def _call(self, st: dict, cmd: list[str], model: str, label: str, t0: float) -> str:
        p = proc.run(cmd, label, capture=True, cwd=self.s.lab_root)
        text, cost, win, usage, turns, failed = "", None, None, {}, None, False
        subtype = None
        for line in p.stdout.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("type") == "rate_limit_event":
                win = (ev.get("rate_limit_info") or {}).get("unifiedWindows")
            if ev.get("type") == "result":
                text, cost = ev.get("result") or "", ev.get("total_cost_usd")
                usage, turns = ev.get("usage") or {}, ev.get("num_turns")
                failed = bool(ev.get("is_error"))
                subtype = ev.get("subtype")
        if win:
            self.gate(st).record_usage(win)
            self._last_win = win
        if cost is None:
            why = f"{label}: no result from claude: {subtype} {text[:300]} {p.stderr[-300:]}"
            raise (BudgetStop if any(w in why.lower() for w in BUDGET_WORDS) else RuntimeError)(why)
        st["calls"].append({"at": now(), "round": st["round"], "step": label, "model": model, "usd_est": cost,
                            "seconds": round(time.time() - t0, 1), "turns": turns,
                            "in_tokens": usage.get("input_tokens"), "out_tokens": usage.get("output_tokens"),
                            "cache_read": usage.get("cache_read_input_tokens"),
                            "cache_write": usage.get("cache_creation_input_tokens"),
                            "five_hour": st["usage"].get("five_hour"), "weekly": st["usage"].get("seven_day")})
        if failed:  # recorded above: failed calls cost money too
            why = f"{label}: {subtype or 'error'} after ${cost:.2f}: {text[:300]}"
            if any(w in f"{subtype} {text}".lower() for w in BUDGET_WORDS):
                st["calls"][-1]["budget_stop"] = True
                raise BudgetStop(why)
            raise RuntimeError(why)
        return text

    def gate(self, st: dict) -> UsageGate:
        """The shared usage gate, working directly on this run's state dict (state.json `usage` etc.),
        on the machine-wide ledger so campaigns and other series see this series' usage and leases."""
        return UsageGate(None, lambda: self.goals()["usage"], probe=lambda: self.probe_windows(st),
                         now=self.clock, sleep=self.sleep, log=lambda event, d: self._gate_log(event, d, st), state=st,
                         persist=lambda: self.s.save_state(st), ledger=default_ledger())

    def lease(self, st: dict, label: str, min_usd: float = 0.0):
        """Wait for room, then the budget (a usage.Lease) for one Claude call; Halt if there never will be."""
        def control() -> None:
            self.check_pause_or_stop(st)  # raises Halt
        try:
            with self.clears_waiting(st):
                return self.gate(st).acquire(f"{self.s.name}/{label}", kind="experiment", control=control,
                                             pid=os.getpid(), min_usd=min_usd)
        except UsageHalt as exc:
            raise Halt(str(exc)) from exc

    def probe_windows(self, st: dict) -> dict:
        """One tiny call to learn current utilization; returns its rate-limit windows."""
        if self._probe:
            return self._probe()
        self._last_win = None
        self.claude(st, "Reply OK", "haiku", "probe")
        return self._last_win or {}

    def _gate_log(self, event: str, d: dict, st: dict | None = None) -> None:
        if st is not None and "until" in d:  # every usage wait event carries its end time
            what = {"usage_wait_weekly": "the weekly reset", "usage_wait_5h": "5-hour usage to drop",
                    "usage_wait_grant": "a budget grant"}.get(event, "a usage probe")
            self.set_waiting(st, f"waiting for {what} until {fmt_when(d['until'])}")
        if event == "usage_probe_failed":
            self.out(f"usage probe failed, retrying in 10 min: {d['error']}", flush=True)
        elif event == "usage_wait_weekly":
            u = self.goals()["usage"]
            self.out(f"workflow has used {d['used']:.0%} of the weekly limit (share {u['weekly_share']:.0%}); "
                     f"waiting for the weekly reset {fmt_when(d['until'])} (raise weekly_share in goals.yaml to go on sooner)",
                     flush=True)
        elif event == "usage_wait_5h":
            reset = d["window_resets"]
            self.out(f"5-hour usage {d['five_hour']:.0%} >= {d['ceiling']:.0%}; sleeping until {fmt_clock(d['until'])}"
                     + (f" (window resets {fmt_clock(reset)})" if reset else ""), flush=True)

    def check_pause_or_stop(self, st: dict) -> None:
        if self.s.stop.exists():
            raise Halt("STOP file present")
        if self.s.pause.exists():
            raise Halt("paused (PAUSE file present; `run` removes it and resumes)")

    def check_budget(self, st: dict) -> None:
        """Block until there is room under the ceilings, or halt if there never will be."""
        def control() -> None:
            self.check_pause_or_stop(st)  # raises Halt
        try:
            with self.clears_waiting(st):
                self.gate(st).wait_for_room(control, claude_step=st["step"] in CLAUDE_STEPS)
        except UsageHalt as exc:
            raise Halt(str(exc)) from exc

    # -- Steps ---------------------------------------------------------------------------------
    def prompt_for(self, name: str, st: dict) -> str:
        own = self.s.dir / "prompts" / f"{name}.md"
        text = (own if own.exists() else PROMPTS / f"{name}.md").read_text()
        return text.format(round=st["round"], runs_dir=self.s.runs, round_dir=self.s.dir / "rounds" / f"{st['round']:02d}",
                           logbook=self.s.logbook, goals=self.s.goals_file) + self.ideas(name)

    def ideas(self, name: str) -> str:
        f = self.s.dir / "ideas.md"
        return f"\n\n{f.read_text()}" if name == "plan" and f.exists() else ""

    def footer(self, st: dict, label: str) -> None:
        c = st["calls"][-1]
        self.s.logbook.parent.mkdir(parents=True, exist_ok=True)
        with self.s.logbook.open("a") as fh:
            fh.write(f"\n<sub>workflow: {label} by {c['model']} at {c['at']}; usage after: 5h "
                     f"{(c['five_hour'] or 0):.0%}, week {(c['weekly'] or 0):.0%}</sub>\n")

    def commit(self, msg: str) -> None:
        """Commit locally in the lab repo, only on the series branch. Never pushes."""
        cur = current_branch(self.s.lab_root)
        if cur != self.s.branch:
            raise Refused(f"lab repo is on {cur!r}, not {self.s.branch!r}; refusing to commit")
        paths = [p for p in COMMIT_PATHS if (self.s.lab_root / p).exists()]
        if paths:
            git(self.s.lab_root, "add", "--", *paths, ":(exclude,glob)**/driver.pid")
        git(self.s.lab_root, "commit", "-q", "-m", f"workflow: {msg}")

    def do_step(self, st: dict) -> None:
        g, step, rd = self.goals(), st["step"], self.s.dir / "rounds" / f"{st['round']:02d}"
        rd.mkdir(parents=True, exist_ok=True)
        if step == "baseline":
            self.claude(st, self.prompt_for("baseline", st), g["models"]["analyze"], step)
            self.footer(st, "baseline analysis")
            st["round"], st["step"], st["failures"] = 1, "plan", 0
            self.commit("first logbook entry (baseline analysis)")
            self.s.save_state(st)
            if not g["scorer"]["tune_cmd"]:
                raise Halt("Baseline analysed. Waiting for a human-approved scorer and gold data "
                           "(set scorer.tune_cmd in goals.yaml), then run again.")
            return
        elif step == "plan":
            if not g["scorer"]["tune_cmd"]:
                raise Halt("no scorer configured (scorer.tune_cmd in goals.yaml)")
            self.claude(st, self.prompt_for("plan", st), g["models"]["plan"], step)
            self.footer(st, f"analysis and proposal for round {st['round']}")
        elif step == "implement":
            self.claude(st, self.prompt_for("implement", st), g["models"]["implement"], step)
        elif step == "run":
            self.run_and_score(st, g, rd)
        st["step"], st["failures"] = NEXT[step], 0
        if step == "run":
            st["round"] += 1
        self.commit(f"round {st['round']} {step}")

    def keep_log(self, log: Path) -> Path:
        """Copy a failed step's log into the git dir: no branch switch or `git add` of the series folder can move it."""
        common = git(self.s.lab_root, "rev-parse", "--git-common-dir", check=True).stdout.strip()
        kept = (self.s.lab_root / common).resolve() / "heliograph-logs" / self.s.name
        kept.mkdir(parents=True, exist_ok=True)
        dest = kept / f"round-{log.parent.name}-{time.strftime('%Y%m%dT%H%M%S')}-{log.name}"
        shutil.copyfile(log, dest)
        return dest

    def logged(self, name: str, cmd: list[str], log: Path, timeout: int) -> None:
        """Run a round command into `log`; on failure raise with the error line first, then the kept log's path."""
        why = None
        with log.open("w") as out:
            try:
                rc = proc.run(cmd, name, cwd=self.s.lab_root, stdout=out, stderr=subprocess.STDOUT, timeout=timeout).returncode
                why = f"exit code {rc}" if rc else None
            except (subprocess.TimeoutExpired, OSError) as exc:
                why = str(exc)
                out.write(f"\nerror: {why}\n")
        if why:
            out_line = error_line(log) or why
            raise RuntimeError(f"{name} failed: {out_line} (log: {self.keep_log(log)})")

    def preflight(self) -> None:
        """Run the charter's optional `preflight` command (imports, server support) before a round is spent."""
        cmd = self.goals().get("preflight")
        if not cmd:
            return
        try:
            p = proc.run(cmd, "preflight", capture=True, shell=True, cwd=self.s.lab_root, timeout=120)
        except subprocess.TimeoutExpired as exc:
            raise Refused("preflight failed: no answer within 120s") from exc
        if p.returncode:
            log = self.s.dir / "preflight.log"
            log.write_text(p.stdout + p.stderr)
            line = error_line(log) or f"exit code {p.returncode}"
            log.unlink()
            raise Refused(f"preflight failed: {line}")

    def evaluate_other_models(self, g: dict, cmd: list[str], rd: Path, timeout: int, scorer: str, out_name: str) -> None:
        """Report-only: run the round's command for each `also_evaluate` model and score it with the same scorer.

        Failures and timeouts are recorded, never raised: the round is judged on the tuning model alone.
        """
        results: dict[str, dict] = {}
        timeout = g.get("eval_timeout_s", timeout)  # a slow report-only model must not stall the round
        for model in g.get("also_evaluate", []):
            out = rd / "models" / model
            out.mkdir(parents=True, exist_ok=True)
            try:
                for name, c in (("run", guard(set_flag(set_flag(cmd, "--model", model), "--out", str(out)), timeout)),
                                ("score", scorer.format(round_dir=out).split())):
                    with (out / f"{name}.log").open("w") as log:
                        if proc.run(c, f"{name} {model}", cwd=self.s.lab_root, stdout=log, stderr=subprocess.STDOUT,
                                    timeout=timeout + 120).returncode:
                            raise RuntimeError(f"{name} failed; see {out / (name + '.log')}")
                results[model] = json.loads((out / ("metrics_holdout.json" if "holdout" in out_name else "metrics.json")).read_text())
            except (RuntimeError, subprocess.TimeoutExpired, OSError, ValueError) as exc:
                results[model] = {"error": str(exc)[:160]}
        if results:
            (rd / out_name).write_text(json.dumps(results, indent=2))

    def run_and_score(self, st: dict, g: dict, rd: Path) -> None:
        spec = json.loads((rd / "spec.json").read_text())
        if g.get("tuning_model"):  # the model being tuned is fixed by the owner, whatever the planner wrote
            spec["run_cmd"] = set_flag(spec["run_cmd"], "--model", g["tuning_model"])
        timeout = spec.get("timeout_s", 7200)
        for name, cmd in (("run", spec["run_cmd"]), ("score", g["scorer"]["tune_cmd"].format(round_dir=rd).split())):
            self.logged(name, cmd, rd / f"{name}.log", timeout)
        metrics = json.loads((rd / "metrics.json").read_text())
        self.evaluate_other_models(g, spec["run_cmd"], rd, timeout, g["scorer"]["tune_cmd"], "metrics_by_model.json")
        short = sum(threshold_gap(k, t, metrics) for k, t in g["thresholds"].items())
        st["shortfalls"].append(round(short, 4))
        if short == 0:
            hold = g["scorer"]["holdout_cmd"]
            if hold:
                self.logged("holdout", hold.format(round_dir=rd).split(), rd / "holdout.log", timeout)
                hm = json.loads((rd / "metrics_holdout.json").read_text())
                self.evaluate_other_models(g, spec["run_cmd"], rd, timeout, hold, "metrics_holdout_by_model.json")
                margin = g.get("holdout_margin", 0.0)
                missed = {k: hm.get(k, 0.0) for k, t in g["thresholds"].items() if threshold_gap(k, t, hm, margin) > 0}
                if not missed:
                    self.s.save_state(st)
                    raise Halt("SUCCESS: all thresholds met on the tuning split and the held-out split "
                               f"(held-out: {hm})")
                st["last_holdout_miss"] = missed  # tuning passed but held-out did not: keep going, more data needed
        name = g.get("primary_metric") or next(iter(g["thresholds"]))
        value = metrics.get(name)
        primary = st.setdefault("primary", [])
        primary.append(score(value, g["thresholds"].get(name, {})) if _number(value) else None)
        p, s = g["plateau"], st["shortfalls"]
        n = p["rounds"]
        # binary checks can leave the shortfall flat while the primary metric still improves: that is no plateau
        recent, earlier = [v for v in primary[-n:] if v is not None], [v for v in primary[:-n] if v is not None]
        rising = len(s) > n and bool(recent and earlier) and max(recent) > max(earlier) and max(recent) >= max(earlier) + p["min_gain"]
        if len(s) > n and not rising and min(s[-n:]) > min(s[:-n]) - p["min_gain"]:
            raise Halt(f"plateau: no gain of {p['min_gain']} over the last {p['rounds']} rounds")
        if st["round"] >= g["max_rounds"]:
            raise Halt(f"reached max_rounds ({g['max_rounds']})")

    def run_loop(self) -> dict:
        """Run until a halt; returns the `halted` record ({"reason", "at"}). Raises Refused if it will not start."""
        self.check_goals()  # before any state change, usage probe or Claude call
        self.preflight()
        st = self.s.load_state()
        st["halted"] = None
        st.pop("waiting", None)  # left over if the last run was killed mid-wait
        saved = {k: v for k, v in st["protected"].items() if "__pycache__" not in k}  # older state files hashed .pyc
        if saved and saved != self.s.protected_hashes():
            raise Refused("protected/ changed since the workflow started; refusing to continue")
        st["protected"] = self.s.protected_hashes()
        self.s.save_state(st)  # so `status` stops showing the previous halt as soon as we are running again
        try:
            while True:
                self.check_goals()  # goals.yaml is re-read every step, so an edit can break it mid-run
                self.check_budget(st)
                self.out(f"[{now()}] round {st['round']} step {st['step']}", flush=True)
                entry = {"at": now(), "round": st["round"], "step": st["step"]}
                t0 = time.time()
                before = clean.snapshot(self.s.lab_root)
                try:
                    self.do_step(st)
                    entry["outcome"] = "ok"
                except (Halt, Refused):
                    entry["outcome"] = "halted"
                    raise
                except Exception as exc:  # noqa: BLE001
                    entry["outcome"] = f"failed: {str(exc)[:120]}"
                    if (st["usage"].get("five_hour") or 0) < 0.99:  # out of quota is not a broken step
                        st["failures"] += 1
                    self.out(f"step failed ({st['failures']}): {exc}", flush=True)
                    if st["failures"] >= self.goals()["max_consecutive_failures"]:
                        raise Halt(f"{st['failures']} failures in a row: {exc}") from exc
                finally:
                    entry["seconds"] = round(time.time() - t0, 1)
                    st.setdefault("steps", []).append(entry)
                    self.s.save_state(st)
                    self.tidy(before, st)
                self.s.save_state(st)
        except Halt as h:
            st["halted"] = {"reason": str(h), "at": now()}
            self.s.save_state(st)
            self.out(f"halted: {h}", flush=True)
            return st["halted"]
        except Refused:
            self.s.save_state(st)
            raise
        finally:  # leave no uncommitted files behind: they block the next series' branch switch
            try:
                self.commit("save work on exit")
            except Refused:
                pass  # not on the series branch: never commit elsewhere

    def tidy(self, before: dict | None, st: dict) -> None:
        """Commit the workflow's files, then rescue anything else the step left behind."""
        if before is None:
            return
        try:
            self.commit("save work after step")
        except Refused:
            pass  # not on the series branch: the rescue below takes everything
        msg = clean.restore(before, f"series {self.s.name} round {st['round']}")
        if msg:
            st.setdefault("cleanups", []).append({"at": now(), "what": msg})
            self.out(msg, flush=True)
            self.s.save_state(st)
            self.commit_quietly("record cleanup")

    def commit_quietly(self, msg: str) -> None:
        try:
            self.commit(msg)
        except Refused:
            pass

    # -- status ----------------------------------------------------------------------------------
    def status(self, verbose: bool = False) -> None:
        st = self.s.load_state()
        if st.get("waiting"):
            self.out(st["waiting"])
        u = st["usage"]
        steps, calls = st.get("steps", []), [c for c in st["calls"] if c["step"] != "probe"]
        self.out(f"round {st['round']}, next step: {st['step']}, failures: {st['failures']}")
        self.out(f"usage: 5h {(u.get('five_hour') or 0):.0%}, week {(u.get('seven_day') or 0):.0%} "
                 f"(week at start {(st['baseline_weekly'] or 0):.0%})")
        reset = (u.get("resets") or {}).get("five_hour")
        if reset and reset > self.clock():
            g, five = self.goals()["usage"], u.get("five_hour") or 0
            ceiling = five_hour_ceiling(g, reset, self.clock())
            line = f"5h window resets {fmt_clock(reset)}; ceiling now {ceiling:.0%}"
            if st["step"] in CLAUDE_STEPS and five >= ceiling:
                line += f"; Claude steps resume about {fmt_clock(resume_at(g, five, reset))}"
            self.out(line)
        elif reset:
            self.out(f"5h window reset at {fmt_clock(reset)} (usage above is from before that)")
        wk_reset = (u.get("resets") or {}).get("seven_day")
        if wk_reset:
            share = self.goals()["usage"]["weekly_share"]
            self.out(f"week resets {fmt_when(wk_reset)}; workflow has used {max(0.0, (u.get('seven_day') or 0) - (st['baseline_weekly'] or 0)):.0%}"
                     f" of its {share:.0%} weekly share")
        self.out(f"shortfall by round: {st['shortfalls']}")
        self.out(f"PAUSE: {self.s.pause.exists()}  STOP: {self.s.stop.exists()}  halted: {st['halted']}")
        n_ok = sum(x["outcome"] == "ok" for x in steps)
        self.out(f"steps run: {len(steps)} ({n_ok} ok), wall time {_dur(sum(x['seconds'] for x in steps))}; "
                 f"Claude calls: {len(calls)}, est. ${sum(c['usd_est'] or 0 for c in calls):.2f}, "
                 f"out {_k(sum(c.get('out_tokens') or 0 for c in calls))} tokens")
        if verbose:
            self.out("\nsteps (round step: time, outcome)")
            for x in steps:
                self.out(f"  {x['at'][:19]}  r{x['round']} {x['step']:<10} {_dur(x['seconds']):>7}  {x['outcome']}")
            self.out("\nClaude calls (model, time, turns, tokens in/out/cache-read, est $, usage after)")
            for c in st["calls"]:
                self.out(f"  {c['at'][:19]}  r{c['round']} {c['step']:<10} {c['model']:<7} {_dur(c.get('seconds')):>7} "
                         f"{c.get('turns') or '-':>3} turns  {_k(c.get('in_tokens'))}/{_k(c.get('out_tokens'))}/"
                         f"{_k(c.get('cache_read'))}  ${(c['usd_est'] or 0):.2f}  "
                         f"5h {(c['five_hour'] or 0):.0%} wk {(c['weekly'] or 0):.0%}")


def _dur(s: float | None) -> str:
    s = int(s or 0)
    return f"{s // 3600}h{s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m{s % 60:02d}s"


def _k(n: int | None) -> str:
    return "-" if n is None else f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def acquire_lock(s: Series) -> Path:
    """Refuse to start if another driver is running this series. Two drivers share one state file and
    each run the same Claude steps, which multiplies the usage and corrupts the round records."""
    lock = s.dir / "driver.pid"
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            pid = 0
            try:
                pid = int(lock.read_text().strip() or 0)
                alive = pid > 0 and "experiment" in Path(f"/proc/{pid}/cmdline").read_text()
            except (OSError, ValueError):
                alive = False
            if alive and pid != os.getpid():
                raise Refused(f"another driver is already running this series (pid {pid}); "
                              f"`pause` it and wait for it to stop, or kill it, before starting a new one")
            lock.unlink(missing_ok=True)  # stale file from a driver that crashed
            continue
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return lock


def run_series(s: Series) -> dict:
    """Start or resume the series; blocks until it halts. Returns the halted record."""
    s.require_charter()
    # also covers a failed switch and the preflight; the lab stays on the series branch afterwards
    with clean.guard([s.lab_root], f"series {s.name}", lambda m: print(m, flush=True), switch_back=False):
        ensure_branch(s)
        s.require_charter()  # the branch just checked out must hold it
        lock = acquire_lock(s)
        try:
            s.pause.unlink(missing_ok=True)
            return Driver(s).run_loop()
        finally:
            lock.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="experiment")
    ap.add_argument("cmd", choices=["run", "status", "pause", "stop", "resume"])
    ap.add_argument("--lab-root", help="lab repo (default: $HELIOGRAPH_LAB_ROOT, else sibling <project>-lab)")
    ap.add_argument("--series", required=True, help="series directory under workflows/experiment/series/")
    ap.add_argument("--branch", help="lab branch to commit on (default: exp/<series>)")
    ap.add_argument("-v", "--verbose", action="store_true", help="status: list every step and Claude call")
    args = ap.parse_args(argv)
    s = Series(resolve_lab_root(args.lab_root), args.series, args.branch)
    try:
        s.require_charter()
        if args.cmd == "pause":
            s.pause.touch()
        elif args.cmd == "stop":
            s.stop.touch()
        elif args.cmd == "status":
            Driver(s).status(args.verbose)
        else:
            run_series(s)
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
