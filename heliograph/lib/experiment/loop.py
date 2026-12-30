"""The experiment loop: several series, with ablation and a new baseline between them. See README.md.

    run a series -> ablate it -> (stop?) -> the researcher picks proposals and writes ideas -> next series

The record lives in the lab's git dir (``heliograph-loops/<first series>.json``): it survives branch switches and
is never committed. Every stage is saved, so a parked or crashed experiment continues where it stopped.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable

from . import ablation as ab
from . import driver as xd

DEFAULT_SERIES, SERIES_CAP = 2, 5


class Park(Exception):
    """The experiment cannot go on now; `str` says why, `summary` may say more."""

    def __init__(self, reason: str, summary: str | None = None, retry: bool = False, gate: str | None = None):
        super().__init__(reason)
        self.gate = gate
        self.summary, self.retry = summary or reason, retry   # retry: waiting on the owner, a resumed run goes on


# --- Record ---------------------------------------------------------------------------------


def record_path(lab: Path, base: str) -> Path:
    p = xd.git(lab, "rev-parse", "--git-common-dir")
    root = (Path(lab) / p.stdout.strip()).resolve() if p.returncode == 0 else Path(lab)
    return root / "heliograph-loops" / f"{base}.json"


def load(lab: Path, base: str) -> dict | None:
    p = record_path(lab, base)
    return json.loads(p.read_text()) if p.exists() else None


def save(lab: Path, rec: dict) -> None:
    p = record_path(lab, rec["base"])
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rec, indent=2) + "\n")


# --- Charter, scores ------------------------------------------------------------------------


def fingerprint(s: xd.Series) -> str:
    """Hash of what the owner approved: scorer, pass criteria and data. Equal across an experiment's series."""
    g = xd.Driver(s).goals()
    fixed = {k: g.get(k) for k in ("thresholds", "scorer", "holdout_margin", "tuning_model", "primary_metric")}
    text = re.sub(rf"series/{re.escape(s.name)}(?![\w.-])", "series/<SERIES>", json.dumps(fixed, sort_keys=True))
    d = s.dir / "protected"
    files = [(p.relative_to(d).as_posix(), hashlib.sha256(p.read_bytes()).hexdigest())
             for p in sorted(d.rglob("*")) if p.is_file() and "__pycache__" not in p.parts]
    return hashlib.sha256(json.dumps([text, files]).encode()).hexdigest()


def series_count(goals: dict) -> int:
    """The charter's `series`: default and minimum 2, at most the cap."""
    try:
        n = int(goals.get("series") or DEFAULT_SERIES)
    except (TypeError, ValueError):
        n = DEFAULT_SERIES
    return min(SERIES_CAP, max(DEFAULT_SERIES, n))


def primary_metric(goals: dict) -> str:
    return goals.get("primary_metric") or next(iter(goals.get("thresholds") or {}), None)


def best(s: xd.Series, goals: dict) -> dict:
    """Best primary value (signed: higher is better), best passing count, and the best round."""
    name, rows = primary_metric(goals), []
    for f in (s.dir / "rounds").glob("[0-9]*/metrics.json"):
        m = json.loads(f.read_text())
        passing = 0
        for k, t in (goals.get("thresholds") or {}).items():
            try:
                passing += xd.threshold_gap(k, t, m) == 0
            except RuntimeError:
                pass
        v = m.get(name)
        score = xd.score(v, (goals.get("thresholds") or {}).get(name, {})) if xd._number(v) else None
        rows.append((passing, score, int(f.parent.name), m))
    if not rows:
        return {"primary": None, "passing": 0, "round": None, "metrics": {}}
    top = max(rows, key=lambda r: (r[0], r[1] is not None, r[1] or 0, r[2]))
    scores = [r[1] for r in rows if r[1] is not None]
    return {"primary": max(scores) if scores else None, "passing": top[0], "round": top[2], "metrics": top[3]}


def improvement(prev: dict, cur: dict, goals: dict) -> tuple[bool, str]:
    """(significant, note): the best primary metric or the passing count gained at least the charter's min_gain."""
    gain = goals.get("series_min_gain", goals["plateau"].get("min_gain", 0.0))
    noise = float({**ab.DEFAULTS, **(goals.get("ablation") or {})}["noise"])
    dp = cur["primary"] - prev["primary"] if None not in (cur["primary"], prev["primary"]) else 0.0
    dc = cur["passing"] - prev["passing"]
    by_primary = dp > 1e-9 and dp >= gain - 1e-9
    by_count = dc > 0 and dc >= gain
    note = (f"{primary_metric(goals)} {'better' if dp >= 0 else 'worse'} by {abs(dp):.4f}, passing checks {dc:+d} "
            f"over the previous series (min_gain {gain})")
    if by_primary and not by_count and dp <= noise:
        note += f"; within noise {noise}, so it may be seed noise"
    return by_primary or by_count, note


# --- Stages ---------------------------------------------------------------------------------


def ablate(s: xd.Series) -> None:
    """Ablate the series' final recipe. The held-out split is not used here."""
    if not (s.dir / "rounds").is_dir():
        return
    try:
        ab.run_ablation(s.lab_root, s.name, do_holdout=False)
    except SystemExit:
        pass  # no rounds with metrics: nothing to ablate


def review(s: xd.Series) -> None:
    """The researcher reads the series and its ablation and writes review.json."""
    d = xd.Driver(s)
    st = s.load_state()
    prompt = d.prompt_for("review", st)
    try:
        with xd.clean.guard([s.lab_root], f"review of {s.name}", lambda m: print(m, flush=True), own=xd.COMMIT_PATHS):
            d.claude(st, prompt, d.goals()["models"]["analyze"], "review")
    except xd.Halt as h:
        raise Park(str(h)) from h
    finally:
        s.save_state(st)


def read_review(s: xd.Series) -> dict:
    try:
        r = json.loads((s.dir / "review.json").read_text())
        return {"picks": [int(n) for n in r["picks"]], "ideas": str(r.get("ideas") or ""),
                "change_request": str(r.get("change_request") or "")}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise Park(f"no usable review.json in {s.dir}: {str(exc)[:120]}") from exc


def baseline_cmd(s: xd.Series, picks: list[int]) -> tuple[list, float | None]:
    """The final recipe with only the picked rounds' changes: (run_cmd, timeout_s).

    The time limit is the longest of the first round's and the picked rounds'."""
    rounds = ab.load_rounds(s.dir, {}) if (s.dir / "rounds").is_dir() else []
    if not rounds:
        raise Park(f"series {s.name} has no rounds with metrics to build a baseline from")
    final = rounds[-1]
    touched: dict[str, list] = {}
    chain = ab.lineage(rounds)
    for r in chain:
        for flag, change in r.delta.items():
            touched.setdefault(flag, []).append((r.n, change))
    cmd = list(final.spec["run_cmd"])
    for flag, changes in touched.items():
        kept = [c for n, c in changes if n in picks]
        cmd = ab.set_flag(cmd, flag, kept[-1].get("to") if kept else changes[0][1].get("from"))
    # the limit of the rounds the baseline is made of, not of the last round (which may not have trained at all)
    return ab.set_flag(cmd, "--reuse", None), ab.longest_timeout([chain[0], *(r for r in chain[1:] if r.n in picks)])


def start_next(prev: xd.Series, nxt: xd.Series, rev: dict) -> None:
    """Create the next series on a branch cut from the previous one, with the new baseline as its round 0."""
    xd.ensure_branch(prev)
    cmd, timeout = baseline_cmd(prev, rev["picks"])
    lab = prev.lab_root
    exists = xd.git(lab, "show-ref", "--verify", "--quiet", f"refs/heads/{nxt.branch}").returncode == 0
    p = xd.git(lab, "checkout", "-q", *([nxt.branch] if exists else ["--no-track", "-b", nxt.branch]))
    if p.returncode:
        raise Park(f"cannot switch lab repo to {nxt.branch}: {p.stderr.strip()[:300]}")
    nxt.dir.mkdir(parents=True, exist_ok=True)
    if not nxt.goals_file.exists():
        for sub in ("protected", "prompts"):
            if (prev.dir / sub).is_dir():
                shutil.copytree(prev.dir / sub, nxt.dir / sub, dirs_exist_ok=True,
                                ignore=shutil.ignore_patterns("__pycache__"))
        goals = re.sub(rf"series/{re.escape(prev.name)}(?![\w.-])", f"series/{nxt.name}", prev.goals_file.read_text())
        nxt.goals_file.write_text(goals)
    rd = nxt.dir / "rounds" / "00"
    rd.mkdir(parents=True, exist_ok=True)
    if not (rd / "spec.json").exists():
        (rd / "spec.json").write_text(json.dumps({
            "name": "baseline", "hypothesis": f"new baseline: proposals {rev['picks']} of series {prev.name}",
            "run_cmd": ab.set_flag(cmd, "--out", str(rd)), "timeout_s": timeout or 7200, "parent": None,
            "delta": {}, "rules_only": False}, indent=2) + "\n")
    (nxt.dir / "ideas.md").write_text(f"Ideas from series {prev.name} (its logbook: {prev.logbook}):\n\n"
                                      f"{rev['ideas']}\n")
    if not nxt.state.exists():
        old, st = prev.load_state(), nxt.load_state()
        st.update(round=0, step="run", usage=old["usage"])
        nxt.save_state(st)
    xd.Driver(nxt).commit(f"start series {nxt.name} from the new baseline")


def final_holdout(s: xd.Series, rec: dict, goals: dict, rnd: int | None) -> None:
    """Score the final recipe on the held-out split, once per experiment."""
    cmd = goals["scorer"]["holdout_cmd"]
    if rec.get("holdout") is not None or not cmd or rnd is None:
        return
    rd = s.dir / "rounds" / f"{rnd:02d}"
    out = rd / "metrics_holdout.json"
    rec["holdout"] = {"series": s.name, "round": rnd}
    save(s.lab_root, rec)  # recorded before the run: a crash does not re-arm it
    if not out.exists():  # the driver may already have scored this round
        try:
            xd.proc.run(ab.score_cmd(cmd, rd), "holdout", capture=True, cwd=s.lab_root,
                           timeout=float(goals.get("eval_timeout_s", 1800)))
        except (subprocess.TimeoutExpired, OSError) as exc:
            rec["holdout"]["error"] = str(exc)[:200]
    if out.exists():
        rec["holdout"]["metrics"] = json.loads(out.read_text())


# --- The loop -------------------------------------------------------------------------------


def run_experiment(first: xd.Series, *, run_series: Callable[[xd.Series], None],
                   approve: Callable[[xd.Series, str, str], None], control: Callable[[], None] = lambda: None,
                   ablate: Callable[[xd.Series], None] = ablate, review: Callable[[xd.Series], None] = review,
                   log: Callable[..., None] = lambda ev, **d: None, run_id: str = "", cap_s: float | None = None,
                   clock: Callable[[], float] = time.time) -> dict:
    """Run the experiment to its end and return the record (`done`: {met, reason}). Raises Park.

    `run_series` runs one series to its halt, `approve` returns once the owner approved a changed charter,
    `control` checks for campaign PAUSE/STOP; all three raise Park instead of returning when they cannot.

    Run time (without budget and approval waits) is added up per `run_id` in rec["spent"]. Once it reaches `cap_s`
    the loop returns at the next series boundary with `done` still empty; a later run continues it."""
    lab = first.lab_root
    rec = load(lab, first.name) or {"base": first.name, "approved": None, "done": None,
                                    "series": [{"name": first.name, "branch": first.branch}]}

    def timed(s: xd.Series, fn: Callable[[xd.Series], None]) -> None:
        def waited() -> float:
            return float(s.load_state().get("waited_s") or 0.0)
        t0, w0 = clock(), waited()
        try:
            fn(s)
        finally:
            mine = rec.setdefault("spent", {}).setdefault(run_id, {"s": 0.0, "series": []})
            mine["s"] += max(0.0, clock() - t0 - (waited() - w0))
            if s.name not in mine["series"]:
                mine["series"].append(s.name)
            save(lab, rec)

    while not rec["done"]:
        cur, n = rec["series"][-1], len(rec["series"])
        s = xd.Series(lab, cur["name"], cur["branch"])
        control()
        if xd.halt_kind(cur.get("halt")) not in xd.TERMINAL_KINDS:
            if n > 1:
                xd.ensure_branch(s)
            fp = fingerprint(s)
            if rec["approved"] and fp != rec["approved"]:
                approve(s, fp, f"scorer, pass criteria or data of series {s.name} differ from what was approved")
            rec["approved"] = fp
            save(lab, rec)
            halted = s.load_state().get("halted") or {}
            if xd.halt_kind(halted.get("reason")) not in xd.TERMINAL_KINDS:
                timed(s, run_series)
                halted = s.load_state().get("halted") or {}
            if xd.halt_kind(halted.get("reason")) not in xd.TERMINAL_KINDS:
                raise Park(f"series {s.name} halted: {halted.get('reason') or 'no halt record'}")
            cur["halt"] = halted["reason"]
            save(lab, rec)
        xd.ensure_branch(s)
        goals = xd.Driver(s).goals()
        if not cur.get("ablated"):
            control()
            log("ablation_start", ablated=s.name)
            timed(s, ablate)
            xd.Driver(s).commit(f"ablation of series {s.name}")
            cur["ablated"] = True
        cur["best"] = best(s, goals)
        save(lab, rec)

        success = xd.halt_kind(cur["halt"]) == "success"
        significant, note = improvement(rec["series"][-2]["best"], cur["best"], goals) if n > 1 else (False, "")
        cur["note"] = note
        count = series_count(goals)
        if success or n >= SERIES_CAP or (n >= count and not significant):
            if success:
                reason = cur["halt"]
            else:
                final_holdout(s, rec, goals, cur["best"]["round"])
                why = (f"cap of {SERIES_CAP} series reached" if n >= SERIES_CAP
                       else "the last series brought no significant improvement")
                reason = f"done for now, did not meet the goal: {n} series, {why}"
                if note:
                    reason += f" ({note})"
                if m := (rec.get("holdout") or {}).get("metrics"):
                    reason += f"; held-out of the final recipe: {m}"
            rec["done"] = {"met": success, "reason": reason}
            s.logbook.parent.mkdir(parents=True, exist_ok=True)
            with s.logbook.open("a") as fh:
                fh.write(f"\n## Experiment {rec['base']}: {reason}\n")
            xd.Driver(s).commit(f"experiment {rec['base']} finished")
            save(lab, rec)
            break

        if not cur.get("review"):
            control()
            log("review_start", reviewed=s.name)
            if not (s.dir / "review.json").exists():
                timed(s, review)
            cur["review"] = read_review(s)
            xd.Driver(s).commit(f"review of series {s.name}")
            save(lab, rec)
        rev = cur["review"]
        if rev["change_request"]:
            approve(s, f"request-{s.name}", rev["change_request"])
            rec["approved"] = None  # the owner's edit is what the next series is approved with
        name = f"{rec['base']}-s{n + 1}"
        nxt = xd.Series(lab, name)
        start_next(s, nxt, rev)
        rec["series"].append({"name": name, "branch": nxt.branch})
        save(lab, rec)
        log("next_series", started=name, picks=rev["picks"], note=note)
        if cap_s and ((rec.get("spent") or {}).get(run_id) or {}).get("s", 0.0) >= cap_s:
            break
    return rec
