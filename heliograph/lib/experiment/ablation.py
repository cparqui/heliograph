"""Ablation stage: which rounds' changes does the final recipe actually need?

Self-contained (no dependency on the series driver). See ABLATION.md.

Entry points: ``run_ablation(lab_root, series)`` and ``experiment.ablate_cli.main``.
Never reads any file whose name contains "holdout"; the held-out split is only
touched by running ``scorer.holdout_cmd``, once.
"""

from __future__ import annotations

import copy
import json
import time
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .driver import COMMIT_PATHS, clean, proc

DEFAULTS = {"noise": 0.02, "seeds": [0, 1, 2], "seed_flag": "--seed", "reuse_flag": "--reuse",
            "max_model_hours": 4, "rounds": "all"}
TIME_KEYS = ("run_seconds", "run_time_s", "elapsed_s", "duration_s", "wall_s", "seconds")


class HoldoutAlreadyUsed(RuntimeError):
    pass


# ----------------------------------------------------------------- helpers

def set_flag(cmd: list, flag: str, value) -> list:
    """Return a copy of argv with ``flag`` set to ``value`` (removed when value is None).

    Handles ``--flag value`` and ``--flag=value``. Appends when absent.
    """
    cmd = list(cmd)
    idx = None
    for i, tok in enumerate(cmd):
        if tok == flag or tok.startswith(flag + "="):
            idx = i
            break
    if value is None:
        if idx is None:
            return cmd
        if cmd[idx] == flag:
            end = idx + 2 if idx + 1 < len(cmd) and not str(cmd[idx + 1]).startswith("--") else idx + 1
            del cmd[idx:end]
        else:
            del cmd[idx]
        return cmd
    value = str(value)
    if idx is None:
        return cmd + [flag, value]
    if cmd[idx] == flag:
        if idx + 1 < len(cmd) and not str(cmd[idx + 1]).startswith("--"):
            cmd[idx + 1] = value
        else:
            cmd.insert(idx + 1, value)
    else:
        cmd[idx] = f"{flag}={value}"
    return cmd


def get_flag(cmd: list, flag: str):
    for i, tok in enumerate(cmd):
        if tok == flag:
            if i + 1 < len(cmd) and not str(cmd[i + 1]).startswith("--"):
                return cmd[i + 1]
            return ""
        if tok.startswith(flag + "="):
            return tok.split("=", 1)[1]
    return None


def load_goals(series_dir: Path) -> dict:
    p = series_dir / "goals.yaml"
    return yaml.safe_load(p.read_text()) or {}


def _read_json(p: Path):
    assert "holdout" not in p.name.lower(), f"refusing to read {p}"
    return json.loads(p.read_text())


def find_series_dir(lab_root: Path, series: str) -> Path:
    for rel in ("workflows/experiment/series", "experiment/series", "series"):
        d = lab_root / rel / series
        if d.is_dir():
            return d
    raise FileNotFoundError(f"series {series!r} not found under {lab_root}")


# ----------------------------------------------------------------- model

@dataclass
class Round:
    n: int
    dir: Path
    spec: dict
    metrics: dict
    parent: int | None
    delta: dict
    rules_only: bool


def load_rounds(series_dir: Path, ablation_cfg: dict) -> list:
    """Rounds that have metrics, with deltas backfilled from deltas.yaml."""
    backfill = {}
    dp = series_dir / "deltas.yaml"
    if dp.exists():
        for k, v in (yaml.safe_load(dp.read_text()) or {}).items():
            backfill[int(k)] = v or {}
    wanted = ablation_cfg.get("rounds", "all")
    rounds = []
    for d in sorted((series_dir / "rounds").iterdir()):
        if not d.is_dir() or not d.name.isdigit():
            continue
        if not (d / "metrics.json").exists() or not (d / "spec.json").exists():
            continue
        n = int(d.name)
        spec = _read_json(d / "spec.json")
        bf = backfill.get(n, {})
        for key in ("delta", "rules_only", "parent"):
            if key not in spec and key in bf:
                spec[key] = bf[key]
        rounds.append(Round(n, d, spec, _read_json(d / "metrics.json"), spec.get("parent", "unset"),
                            spec.get("delta") or {}, bool(spec.get("rules_only", False))))
    prev = None
    for r in rounds:  # a missing parent means "the previous round"
        if r.parent == "unset":
            r.parent = prev
        prev = r.n
    if wanted != "all":
        keep = {int(x) for x in wanted}
        for r in rounds:
            if r.n not in keep and r.n != rounds[-1].n:
                r.delta = {}  # excluded from the study; stays in lineage
    return rounds


def lineage(rounds: list) -> list:
    """Rounds on the parent chain of the last round, oldest first."""
    by_n = {r.n: r for r in rounds}
    chain, cur, seen = [], rounds[-1], set()
    while cur is not None and cur.n not in seen:
        seen.add(cur.n)
        chain.append(cur)
        cur = by_n.get(cur.parent) if cur.parent is not None else None
    return chain[::-1]


def longest_timeout(rounds: list) -> float | None:
    """The longest time limit of these rounds: a recipe mixed from them must not be cut off by a short one's."""
    return max((r.spec["timeout_s"] for r in rounds if r.spec.get("timeout_s")), default=None)


def plan_variants(rounds: list) -> tuple:
    """-> (variants, skipped). A variant = revert one round's delta in the final run_cmd."""
    final = rounds[-1]
    chain = lineage(rounds)
    touched = {}
    for r in chain:
        for flag in r.delta:
            touched.setdefault(flag, []).append(r.n)
    collide = {f: ns for f, ns in touched.items() if len(ns) > 1}
    by_n = {r.n: r for r in chain}
    variants, skipped = [], []
    for r in chain:
        if not r.delta:
            continue
        bad = {f: collide[f] for f in r.delta if f in collide}
        if bad:
            notes = []
            for f, ns in bad.items():
                earliest = by_n[ns[0]].delta[f]
                notes.append(f"{f} changed by rounds {ns}; joint revert would be to {earliest.get('from')!r}")
            skipped.append({"round": r.n, "reason": "non-separable", "note": "; ".join(notes)})
            continue
        cmd = list(final.spec["run_cmd"])
        for flag, ch in r.delta.items():
            cmd = set_flag(cmd, flag, ch.get("from"))
        variants.append({"name": f"revert-r{r.n:02d}", "round": r.n, "run_cmd": cmd, "rules_only": r.rules_only,
                         "delta": {f: {"from": get_flag(final.spec["run_cmd"], f), "to": ch.get("from")}
                                   for f, ch in r.delta.items()},
                         "label": r.spec.get("name", "")})
    return variants, skipped


def threshold_metrics(goals: dict, *dicts) -> list:
    return [m for m in (goals.get("thresholds") or {}) if all(isinstance(d.get(m), (int, float)) for d in dicts)]


def gain(metric: str, before: float, after: float, thresholds: dict | None) -> float:
    """How much better `after` is than `before`, given the metric's bounds (higher is better without any)."""
    spec = (thresholds or {}).get(metric) or {}
    if "max" not in spec:
        return after - before
    if "min" not in spec:
        return before - after
    mid = (spec["min"] + spec["max"]) / 2
    return abs(before - mid) - abs(after - mid)


def verdict(final: dict, variant: dict, metrics: list, noise: float, thresholds: dict | None = None) -> str:
    """keep: reverting worsens a threshold metric > noise. harmful: reverting improves all > noise. else drop."""
    if not metrics:
        return "drop"
    diffs = [gain(m, final[m], variant[m], thresholds) for m in metrics]
    if any(d < -noise for d in diffs):
        return "keep"
    if all(d > noise for d in diffs):
        return "harmful"
    return "drop"


def aggregate(runs: list) -> dict:
    """mean/min/max per numeric metric over run metric dicts."""
    out = {}
    for k in runs[0]:
        vals = [r[k] for r in runs if isinstance(r.get(k), (int, float)) and not isinstance(r.get(k), bool)]
        if len(vals) == len(runs) and vals:
            out[k] = {"mean": sum(vals) / len(vals), "min": min(vals), "max": max(vals)}
    return out


def estimate_run_hours(final: Round, series_dir: Path | None = None) -> float:
    for k in TIME_KEYS:
        v = final.metrics.get(k)
        if isinstance(v, (int, float)) and v > 0:
            return v / 3600
    for k in TIME_KEYS:
        v = final.spec.get(k)
        if isinstance(v, (int, float)) and v > 0:
            return v / 3600
    state = series_dir / "state.json" if series_dir else None
    if state and state.exists():
        secs = sorted(e["seconds"] for e in json.loads(state.read_text()).get("steps", [])
                      if e.get("step") == "run" and e.get("outcome") == "ok" and e.get("seconds"))
        if secs:
            return secs[len(secs) // 2] / 3600
    return float(final.spec.get("timeout_s", 3600)) / 3600


# ----------------------------------------------------------------- running

@dataclass
class Ctx:
    lab_root: Path
    series: str
    series_dir: Path
    goals: dict
    cfg: dict
    out: Path
    final: Round
    timeout_s: float = 3600  # per variant run
    log: list = field(default_factory=list)

    def say(self, msg: str):
        print(msg, file=sys.stderr, flush=True)


def _run(cmd: list, cwd: Path, log: Path, timeout: float) -> int:
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("w") as fh:
        try:
            return proc.run(cmd, log.stem, stdout=fh, stderr=subprocess.STDOUT, cwd=cwd, timeout=timeout).returncode
        except subprocess.TimeoutExpired:
            fh.write("\n[ablation] timeout\n")
            return 124


def score_cmd(template: str, round_dir: Path) -> list:
    return [t.replace("{round_dir}", str(round_dir)) for t in shlex.split(template)]


def run_one(ctx: Ctx, cmd: list, d: Path) -> dict:
    """Run recipe ``cmd`` into dir ``d`` and score it on tune. Skips when d/metrics.json exists."""
    if (d / "metrics.json").exists():
        return {"metrics": _read_json(d / "metrics.json"), "cached": True}
    d.mkdir(parents=True, exist_ok=True)
    cmd = set_flag(cmd, "--out", str(d))
    spec = ctx.final.spec
    rc = _run(cmd, ctx.lab_root, d / "run.log", float(spec.get("timeout_s", 3600)))
    if rc != 0:
        return {"error": f"run exited {rc}"}
    tune = ctx.goals["scorer"]["tune_cmd"]
    rc = _run(score_cmd(tune, d), ctx.lab_root, d / "score.log", float(ctx.goals.get("eval_timeout_s", 1800)))
    if rc != 0 or not (d / "metrics.json").exists():
        return {"error": f"scoring exited {rc}"}
    return {"metrics": _read_json(d / "metrics.json")}


def run_recipe(ctx: Ctx, name: str, cmd: list, rules_only: bool, state: dict) -> dict:
    """Run a variant/pruned recipe (once if rules-only, else over seeds). Returns a result record."""
    cfg, final = ctx.cfg, ctx.final
    d = ctx.out / name
    reuse_flag, seed_flag = cfg["reuse_flag"], cfg["seed_flag"]
    res = {"name": name, "rules_only": rules_only}
    if rules_only:
        cmd = set_flag(cmd, reuse_flag, str(final.dir))
        r = run_one(ctx, cmd, d)
        log = d / "run.log"
        rejected = "error" in r and log.exists() and re.search(
            rf"(unrecognized arguments|no such option|unknown option).*{re.escape(reuse_flag)}",
            log.read_text(errors="replace"), re.I)
        if not rejected:
            if "error" in r:
                return {**res, "status": "failed", "error": r["error"]}
            return {**res, "status": "ok", "runs": 1, "metrics": r["metrics"]}
        ctx.say(f"[ablate] {name}: run_cmd rejects {reuse_flag}; running in full")
        res["rules_only"] = False
    if get_flag(cmd, reuse_flag) is not None:
        cmd = set_flag(cmd, reuse_flag, None)  # model-calling variants must re-ask the model
    est = estimate_run_hours(final, ctx.series_dir)
    est = state.get("run_hours", est)  # measured in this ablation
    runs = []
    for seed in cfg["seeds"]:
        sd = d / f"seed-{seed}"
        if not (sd / "metrics.json").exists():
            if state["model_hours"] + est > cfg["max_model_hours"]:
                if runs:
                    break
                return {**res, "status": "skipped",
                        "reason": f"max_model_hours {cfg['max_model_hours']} would be exceeded "
                                  f"(used {state['model_hours']:.2f}h, run ~{est:.2f}h)"}
        t0 = time.time()
        r = run_one(ctx, set_flag(cmd, seed_flag, seed), sd)
        if not r.get("cached"):
            state["run_hours"] = est = (time.time() - t0) / 3600
            state["model_hours"] += est
        if "error" in r:
            return {**res, "status": "failed", "error": r["error"], "seed": seed}
        runs.append(r["metrics"])
    agg = aggregate(runs)
    mean = {k: v["mean"] for k, v in agg.items()}
    d.mkdir(parents=True, exist_ok=True)
    (d / "metrics.json").write_text(json.dumps(mean, indent=1))
    return {**res, "status": "ok", "runs": len(runs), "metrics": mean, "range": {k: [v["min"], v["max"]] for k, v in agg.items()}}


def write_variant_spec(ctx: Ctx, name: str, cmd: list, rules_only: bool, delta: dict, extra: dict):
    d = ctx.out / name
    d.mkdir(parents=True, exist_ok=True)
    spec = {"name": name, "hypothesis": extra.get("hypothesis", ""), "run_cmd": cmd,
            "timeout_s": ctx.timeout_s, "parent": ctx.final.n, "delta": delta,
            "rules_only": rules_only, **{k: v for k, v in extra.items() if k != "hypothesis"}}
    (d / "spec.json").write_text(json.dumps(spec, indent=1))


def run_holdout(ctx: Ctx, round_dir: Path, results: dict) -> dict:
    """Run scorer.holdout_cmd exactly once. Raises HoldoutAlreadyUsed on a second try."""
    if results.get("holdout_used"):
        raise HoldoutAlreadyUsed("holdout_used is set in ablation.json; the held-out split is spent")
    results["holdout_used"] = True
    save(ctx, results)  # persisted before the run: a crash does not re-arm it
    cmd = score_cmd(ctx.goals["scorer"]["holdout_cmd"], round_dir)
    p = proc.run(cmd, "holdout", capture=True, cwd=ctx.lab_root,
                 timeout=float(ctx.goals.get("eval_timeout_s", 1800)))
    out = p.stdout.strip()
    try:
        parsed = json.loads(out)
    except ValueError:
        parsed = None
    return {"round_dir": str(round_dir), "returncode": p.returncode, "metrics": parsed,
            "stdout": None if parsed is not None else out[-2000:], "stderr_tail": p.stderr[-500:]}


def save(ctx: Ctx, results: dict):
    ctx.out.mkdir(parents=True, exist_ok=True)
    (ctx.out / "ablation.json").write_text(json.dumps(results, indent=1))


# ----------------------------------------------------------------- pipeline

def plan_only(rounds: list, only: list | None = None) -> dict:
    """--dry-run: the variant plan and the rounds skipped; touches nothing on disk."""
    variants, skipped = plan_variants(rounds)
    if only:
        variants = [v for v in variants if v["round"] in {int(x) for x in only}]
    on_chain = {r.n for r in lineage(rounds)}
    no_delta = [{"round": r.n, "reason": "no delta" if r.n in on_chain else "no delta (off final lineage)"}
                for r in rounds if not r.delta]
    ordered = [v for v in variants if v["rules_only"]] + [v for v in variants if not v["rules_only"]]
    return {"dry_run": True, "final_round": rounds[-1].n, "variants": ordered,
            "non_separable": skipped, "no_delta": no_delta}


def render_plan(plan: dict) -> str:
    lines = [f"[dry-run] final recipe = round {plan['final_round']}; nothing will be run or written"]
    for v in plan["variants"]:
        lines.append(f"  {v['name']}: {'rules-only' if v['rules_only'] else 'model'}  "
                     f"delta={json.dumps(v['delta'])}")
    for s in plan["non_separable"]:
        lines.append(f"  skipped round {s['round']}: {s['reason']} ({s['note']})")
    for s in plan["no_delta"]:
        lines.append(f"  skipped round {s['round']}: {s['reason']}")
    return "\n".join(lines)


def run_ablation(lab_root: Path, series: str, do_holdout: bool = True, only: list | None = None,
                 dry_run: bool = False) -> dict:
    if dry_run:
        return _run_ablation(lab_root, series, do_holdout, only, dry_run)
    with clean.guard([lab_root], f"ablation of {series}", lambda m: print(m, flush=True), own=COMMIT_PATHS):
        return _run_ablation(lab_root, series, do_holdout, only, dry_run)


def _run_ablation(lab_root: Path, series: str, do_holdout: bool, only: list | None, dry_run: bool) -> dict:
    lab_root = Path(lab_root).resolve()
    series_dir = find_series_dir(lab_root, series)
    goals = load_goals(series_dir)
    cfg = {**DEFAULTS, **(goals.get("ablation") or {})}
    rounds = load_rounds(series_dir, cfg)
    if not rounds:
        raise SystemExit("no rounds with metrics")
    final = rounds[-1]
    out = series_dir / "ablation"
    if dry_run:
        return plan_only(rounds, only)
    ctx = Ctx(lab_root, series, series_dir, goals, cfg, out, final, longest_timeout(lineage(rounds)) or 3600)
    prev = out / "ablation.json"
    results = json.loads(prev.read_text()) if prev.exists() else {}
    noise = float(cfg["noise"])
    tmetrics = threshold_metrics(goals, final.metrics)
    variants, skipped = plan_variants(rounds)
    if only:
        variants = [v for v in variants if v["round"] in {int(x) for x in only}]
    results.update({"series": series, "final_round": final.n, "noise": noise, "threshold_metrics": tmetrics,
                    "final_metrics": final.metrics, "config": cfg, "holdout_used": results.get("holdout_used", False),
                    "non_separable": skipped})
    state = {"model_hours": 0.0}
    rows = {}
    ordered = [v for v in variants if v["rules_only"]] + [v for v in variants if not v["rules_only"]]
    for v in ordered:
        write_variant_spec(ctx, v["name"], v["run_cmd"], v["rules_only"], v["delta"],
                           {"reverts_round": v["round"], "hypothesis": f"revert round {v['round']} ({v['label']})"})
        ctx.say(f"[ablate] {v['name']} ({'rules-only' if v['rules_only'] else 'model'})")
        rec = run_recipe(ctx, v["name"], v["run_cmd"], v["rules_only"], state)
        rec.update({"round": v["round"], "label": v["label"], "delta": v["delta"]})
        if rec["status"] == "ok":
            rec["diff"] = {m: rec["metrics"][m] - final.metrics[m] for m in tmetrics if m in rec["metrics"]}
            rec["verdict"] = verdict(final.metrics, rec["metrics"], tmetrics, noise, goals.get("thresholds"))
        else:
            rec["verdict"] = "unknown"
        rows[v["name"]] = rec
        results["variants"] = rows
        results["estimated_model_hours"] = state["model_hours"]
        save(ctx, results)

    drops = [v for v in ordered if rows[v["name"]].get("verdict") == "drop"]
    pruned_dir = None
    results["pruned"] = None
    if drops:
        cmd = list(final.spec["run_cmd"])
        delta = {}
        for v in drops:
            for flag, ch in v["delta"].items():
                cmd = set_flag(cmd, flag, ch["to"])
                delta[flag] = {"from": ch["from"], "to": ch["to"]}
        ro = all(v["rules_only"] for v in drops)
        write_variant_spec(ctx, "pruned", cmd, ro, delta, {"reverts_rounds": [v["round"] for v in drops],
                                                           "hypothesis": "revert all drop deltas together"})
        ctx.say(f"[ablate] pruned (reverting rounds {[v['round'] for v in drops]})")
        rec = run_recipe(ctx, "pruned", cmd, ro, state)
        rec.update({"reverts_rounds": [v["round"] for v in drops], "delta": delta})
        if rec["status"] == "ok":
            rec["diff"] = {m: rec["metrics"][m] - final.metrics[m] for m in tmetrics if m in rec["metrics"]}
            rec["within_noise"] = all(gain(m, final.metrics[m], rec["metrics"][m], goals.get("thresholds")) >= -noise
                                      for m in rec["diff"])
            pruned_dir = ctx.out / "pruned" / ("" if ro else f"seed-{cfg['seeds'][0]}")
        results["pruned"] = rec
        results["estimated_model_hours"] = state["model_hours"]
        save(ctx, results)

    # held-out: once, on the pruned recipe (or the final recipe if nothing is dropped)
    results["holdout"] = results.get("holdout")
    if do_holdout:
        if drops and not (results["pruned"] or {}).get("status") == "ok":
            results["holdout_note"] = "pruned recipe did not run; held-out not used"
        else:
            target = pruned_dir if drops else final.dir
            try:
                results["holdout"] = run_holdout(ctx, target, results)
                results["holdout"]["recipe"] = "pruned" if drops else "final"
            except HoldoutAlreadyUsed as e:
                results["holdout_note"] = f"refused: {e}"
    save(ctx, results)
    write_reports(ctx, results)
    return results


# ----------------------------------------------------------------- reports

def _fmt(x):
    return f"{x:.3f}" if isinstance(x, (int, float)) else str(x)


def render_table(results: dict) -> str:
    tm = results["threshold_metrics"]
    lines = ["| variant | round | mode | " + " | ".join(tm) + " | verdict |",
             "|---|---|---|" + "---|" * len(tm) + "---|"]
    fm = results["final_metrics"]
    lines.append("| final (baseline) | %d | - | " % results["final_round"] + " | ".join(_fmt(fm.get(m)) for m in tm) + " | - |")
    for name, r in (results.get("variants") or {}).items():
        mode = "rules-only" if r["rules_only"] else "model"
        if r["status"] != "ok":
            lines.append(f"| {name} | {r['round']} | {mode} | " + " | ".join("-" for _ in tm)
                         + f" | {r['status']}: {r.get('reason') or r.get('error')} |")
            continue
        cells = []
        for m in tm:
            c = _fmt(r["metrics"].get(m))
            if r.get("range") and m in r["range"]:
                lo, hi = r["range"][m]
                c += f" [{lo:.3f}-{hi:.3f}]"
            cells.append(c)
        lines.append(f"| {name} | {r['round']} | {mode} | " + " | ".join(cells) + f" | {r['verdict']} |")
    return "\n".join(lines)


def write_reports(ctx: Ctx, results: dict):
    table = render_table(results)
    vs = results.get("variants") or {}
    by = {}
    for n, r in vs.items():
        by.setdefault(r.get("verdict"), []).append(n)
    pr = results.get("pruned")
    ns = results.get("non_separable") or []
    body = [f"## Ablation of {ctx.series} final recipe (round {results['final_round']})", "",
            f"Noise {results['noise']}; seeds {results['config']['seeds']} for model-calling variants "
            f"(rules-only run once). Verdict `keep` = reverting worsens a threshold metric by more than noise (lower is better for a max); "
            f"`harmful` = reverting improves all of them by more than noise; else `drop` (simplification candidate).", "",
            table, ""]
    if ns:
        body += ["Non-separable (skipped): " + "; ".join(f"round {s['round']} ({s['note']})" for s in ns), ""]
    for n, r in vs.items():
        if r["status"] == "skipped":
            body.append(f"- skipped {n}: {r['reason']}")
    body.append("")
    if pr:
        if pr.get("status") == "ok":
            body.append(f"Pruned recipe (reverting rounds {pr['reverts_rounds']}): "
                        + ", ".join(f"{m} {_fmt(pr['metrics'].get(m))} ({d:+.3f})" for m, d in pr["diff"].items())
                        + f"; joint result {'stays within' if pr['within_noise'] else 'FALLS OUTSIDE'} noise.")
        else:
            body.append(f"Pruned recipe did not run: {pr.get('reason') or pr.get('error')}")
    else:
        body.append("Nothing to prune: no `drop` deltas.")
    h = results.get("holdout")
    if h:
        body.append(f"Held-out (run once, {h['recipe']} recipe): " + (json.dumps(h["metrics"]) if h.get("metrics") else str(h.get("stdout"))))
    elif results.get("holdout_note"):
        body.append(f"Held-out: {results['holdout_note']}")
    body.append(f"Model-call budget used (estimate): {results.get('estimated_model_hours', 0):.2f}h "
                f"of {results['config']['max_model_hours']}h.")
    text = "\n".join(body) + "\n"
    log = ctx.lab_root / "docs" / "logbook" / f"{ctx.series}.md"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as fh:
        fh.write("\n" + text)
    keep, drop, harm = by.get("keep", []), by.get("drop", []), by.get("harmful", [])
    draft = [f"## DRAFT {ctx.series}: ablation of the final recipe (round {results['final_round']})", "",
             "**Decision (proposed):** " + (
                 f"simplify the recipe by removing the changes of rounds {pr['reverts_rounds']}"
                 if pr and pr.get("status") == "ok" and pr.get("within_noise")
                 else "keep the final recipe as is" if not drop else "keep the final recipe; the pruned recipe needs review"),
             "", f"- Needed (reverting hurts beyond noise {results['noise']}): {', '.join(keep) or 'none'}",
             f"- Within noise (simplification candidates): {', '.join(drop) or 'none'}",
             f"- Harmful (reverting helps): {', '.join(harm) or 'none'}",
             f"- Not separable: {', '.join(str(s['round']) for s in ns) or 'none'}", "", table, "",
             "Full table: ablation/ablation.json. This is a draft: edit docs/decisions.md by hand.", ""]
    (ctx.out / "decision-draft.md").write_text("\n".join(draft))
