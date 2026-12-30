import itertools
from types import SimpleNamespace
import json
import sys
from pathlib import Path

import pytest
import yaml

from experiment import ablate_cli, ablation as ab, driver as xd, loop as xl

FAKE_RUN = '''
import argparse, json, pathlib, sys
ap = argparse.ArgumentParser()
for f in ("out", "a", "b", "c", "seed", "reuse"):
    ap.add_argument("--" + f)
a = ap.parse_args()
out = pathlib.Path(a.out); out.mkdir(parents=True, exist_ok=True)
(out / "args.json").write_text(json.dumps(vars(a)))
with open("calls.log", "a") as fh:
    fh.write(json.dumps({"out": str(out), "reuse": a.reuse, "seed": a.seed}) + "\\n")
'''

# P = 0.50 + 0.10*[a==1] + 0.01*[b is set] - 0.05*[c==7] + 0.002*seed ; R = 0.60 + 0.10*[a==1]
FAKE_SCORE = '''
import json, pathlib, sys
args = sys.argv[1:]
split = args[args.index("--split") + 1]
d = pathlib.Path(args[-1])
af = d / "args.json"  # fixture round dirs have none
a = json.loads(af.read_text()) if af.exists() else {"a": "1", "b": "9", "c": "7", "seed": "0"}
p = 0.50 + (0.10 if a["a"] == "1" else 0) + (0.01 if a["b"] else 0) - (0.05 if a["c"] == "7" else 0)
p += 0.002 * int(a["seed"] or 0)
r = 0.60 + (0.10 if a["a"] == "1" else 0)
m = {"precision": round(p, 4), "recall": round(r, 4), "noise_irrelevant": "x"}
if split == "tune":
    (d / "metrics.json").write_text(json.dumps(m))
else:
    with open("hold_calls.log", "a") as fh:
        fh.write("x\\n")
    print(json.dumps(m))
'''


def build(tmp, rounds, ablation=None, deltas=None, name="s1"):
    """rounds: list of (spec_extra dict, metrics dict). run_cmd for each is given in spec_extra['run_cmd']."""
    lab = Path(tmp)
    (lab / "tools").mkdir(parents=True, exist_ok=True)
    (lab / "tools" / "run.py").write_text(FAKE_RUN)
    (lab / "tools" / "score.py").write_text(FAKE_SCORE)
    sd = lab / "workflows/experiment/series" / name
    goals = {"thresholds": {"precision": {"min": 0.8}, "recall": {"min": 0.8}}, "tuning_model": "m",
             "scorer": {"tune_cmd": f"{sys.executable} tools/score.py --split tune {{round_dir}}",
                        "holdout_cmd": f"{sys.executable} tools/score.py --split holdout {{round_dir}}"}}
    if ablation is not None:
        goals["ablation"] = ablation
    sd.mkdir(parents=True)
    (sd / "goals.yaml").write_text(yaml.safe_dump(goals))
    for i, (spec, metrics) in enumerate(rounds):
        d = sd / "rounds" / f"{i:02d}"
        d.mkdir(parents=True)
        spec = {"name": f"r{i}", "hypothesis": "h", "timeout_s": 3600, **spec}
        (d / "spec.json").write_text(json.dumps(spec))
        (d / "metrics.json").write_text(json.dumps(metrics))
    if deltas is not None:
        (sd / "deltas.yaml").write_text(yaml.safe_dump(deltas))
    return lab, sd


def cmd(**flags):
    c = [sys.executable, "tools/run.py", "--out", "OUT"]
    for k, v in flags.items():
        if v is not None:
            c += [f"--{k}", str(v)]
    return c


def four_rounds(tmp, ablation=None, final_metrics=None):
    fm = final_metrics or {"precision": 0.66, "recall": 0.70}
    rounds = [
        ({"parent": None, "delta": {}, "rules_only": False, "run_cmd": cmd(a=0, c=5)}, {"precision": 0.5, "recall": 0.6}),
        # r1 changes a (model-calling)
        ({"parent": 0, "rules_only": False, "run_cmd": cmd(a=1, c=5),
          "delta": {"--a": {"from": "0", "to": "1"}}}, {"precision": 0.6, "recall": 0.7}),
        # r2 adds b (absent before): null from; rules-only
        ({"parent": 1, "rules_only": True, "run_cmd": cmd(a=1, b=9, c=5),
          "delta": {"--b": {"from": None, "to": "9"}}}, {"precision": 0.61, "recall": 0.7}),
        # r3 changes c 5 -> 7 (rules-only, harmful: 7 costs 0.05)
        ({"parent": 2, "rules_only": True, "run_cmd": cmd(a=1, b=9, c=7),
          "delta": {"--c": {"from": "5", "to": "7"}}}, {"precision": 0.56, "recall": 0.7}),
    ]
    return build(tmp, rounds, ablation or {"noise": 0.02, "seeds": [0, 1]})


def test_time_limit_comes_from_the_rounds_in_the_recipe(tmp_path):
    lim = [3000, 9000, 20000, 60]  # the last round did not train
    flags = "abc"  # round i adds flag i-1
    rounds = [({"parent": i - 1 if i else None, "run_cmd": cmd(**{f: 1 for f in flags[:i]}), "timeout_s": t,
                "delta": {f"--{flags[i - 1]}": {"from": None, "to": "1"}} if i else {}},
               {"precision": 0.5, "recall": 0.5}) for i, t in enumerate(lim)]
    lab, sd = build(tmp_path, rounds, {"noise": 0.02, "seeds": [0]})
    s = xd.Series(lab, "s1")
    assert xl.baseline_cmd(s, [1])[1] == 9000
    assert xl.baseline_cmd(s, [1, 2])[1] == 20000
    assert xl.baseline_cmd(s, [])[1] == 3000  # the first round's recipe
    ab.run_ablation(lab, "s1", do_holdout=False)
    specs = [json.loads(p.read_text()) for p in (sd / "ablation").glob("*/spec.json")]
    assert specs and {v["timeout_s"] for v in specs} == {20000}


# ---- helpers -------------------------------------------------------------

def test_set_flag_variants():
    c = ["x", "--a", "1", "--b=2", "--z"]
    assert ab.set_flag(c, "--a", "5") == ["x", "--a", "5", "--b=2", "--z"]
    assert ab.set_flag(c, "--a", None) == ["x", "--b=2", "--z"]
    assert ab.set_flag(c, "--b", None) == ["x", "--a", "1", "--z"]
    assert ab.set_flag(c, "--q", "9") == c + ["--q", "9"]
    assert ab.set_flag(c, "--q", None) == c
    assert c == ["x", "--a", "1", "--b=2", "--z"]  # input untouched


def test_revert_math_including_null_from(tmp_path):
    lab, sd = four_rounds(tmp_path)
    rounds = ab.load_rounds(sd, {})
    variants, skipped = ab.plan_variants(rounds)
    assert skipped == []
    by = {v["round"]: v for v in variants}
    assert set(by) == {1, 2, 3}
    assert ab.get_flag(by[1]["run_cmd"], "--a") == "0"
    assert ab.get_flag(by[2]["run_cmd"], "--b") is None  # null from: flag removed
    assert "--b" not in by[2]["run_cmd"]
    assert ab.get_flag(by[3]["run_cmd"], "--c") == "5"
    assert by[2]["delta"]["--b"] == {"from": "9", "to": None}
    # an added-then-removed flag: null `to` means a revert re-adds it
    c = ab.set_flag(["x"], "--k", "v")
    assert c == ["x", "--k", "v"]


def test_collision_detection(tmp_path):
    rounds = [
        ({"parent": None, "delta": {}, "run_cmd": cmd(a=0, c=5)}, {"precision": .5, "recall": .6}),
        ({"parent": 0, "run_cmd": cmd(a=1, c=5), "delta": {"--a": {"from": "0", "to": "1"}}}, {"precision": .6, "recall": .7}),
        ({"parent": 1, "run_cmd": cmd(a=2, c=5), "delta": {"--a": {"from": "1", "to": "2"}}}, {"precision": .6, "recall": .7}),
        ({"parent": 2, "run_cmd": cmd(a=2, c=7), "delta": {"--c": {"from": "5", "to": "7"}}}, {"precision": .6, "recall": .7}),
    ]
    lab, sd = build(tmp_path, rounds)
    variants, skipped = ab.plan_variants(ab.load_rounds(sd, {}))
    assert [v["round"] for v in variants] == [3]
    assert {s["round"] for s in skipped} == {1, 2}
    assert all(s["reason"] == "non-separable" for s in skipped)
    assert "'0'" in skipped[0]["note"]  # joint revert is to the value before the earliest change


def test_lineage_skips_branch_rounds(tmp_path):
    rounds = [
        ({"parent": None, "delta": {}, "run_cmd": cmd(a=0)}, {"precision": .5, "recall": .6}),
        ({"parent": 0, "run_cmd": cmd(a=1), "delta": {"--a": {"from": "0", "to": "1"}}}, {"precision": .6, "recall": .7}),
        ({"parent": 0, "run_cmd": cmd(a=0, c=7), "delta": {"--c": {"from": "5", "to": "7"}}}, {"precision": .6, "recall": .7}),
    ]
    lab, sd = build(tmp_path, rounds)
    variants, _ = ab.plan_variants(ab.load_rounds(sd, {}))
    assert [v["round"] for v in variants] == [2]  # round 1 is not an ancestor of the final round


def test_deltas_yaml_backfill(tmp_path):
    rounds = [
        ({"run_cmd": cmd(a=0, c=5)}, {"precision": .5, "recall": .6}),
        ({"run_cmd": cmd(a=1, c=5)}, {"precision": .6, "recall": .7}),
    ]
    lab, sd = build(tmp_path, rounds, deltas={1: {"delta": {"--a": {"from": "0", "to": "1"}}, "rules_only": True}})
    rs = ab.load_rounds(sd, {})
    assert rs[1].delta == {"--a": {"from": "0", "to": "1"}} and rs[1].rules_only is True
    assert rs[1].parent == 0 and rs[0].parent is None  # missing parent = previous round
    variants, _ = ab.plan_variants(rs)
    assert [v["round"] for v in variants] == [1]


def test_backfill_does_not_override_spec(tmp_path):
    rounds = [({"parent": None, "delta": {}, "run_cmd": cmd(a=0)}, {"precision": .5}),
              ({"parent": 0, "rules_only": False, "run_cmd": cmd(a=1),
                "delta": {"--a": {"from": "0", "to": "1"}}}, {"precision": .6})]
    lab, sd = build(tmp_path, rounds, deltas={1: {"delta": {"--zzz": {"from": None, "to": "1"}}, "rules_only": True}})
    r = ab.load_rounds(sd, {})[1]
    assert "--a" in r.delta and "--zzz" not in r.delta and r.rules_only is False


def test_verdict_thresholds():
    f = {"precision": 0.70, "recall": 0.70}
    m = ["precision", "recall"]
    assert ab.verdict(f, {"precision": 0.60, "recall": 0.70}, m, 0.02) == "keep"
    assert ab.verdict(f, {"precision": 0.69, "recall": 0.71}, m, 0.02) == "drop"
    assert ab.verdict(f, {"precision": 0.73, "recall": 0.75}, m, 0.02) == "harmful"
    assert ab.verdict(f, {"precision": 0.73, "recall": 0.71}, m, 0.02) == "drop"  # only one improves
    assert ab.verdict(f, {"precision": 0.73, "recall": 0.67}, m, 0.02) == "keep"  # any drop wins
    assert ab.verdict(f, {"precision": 0.68, "recall": 0.70}, m, 0.02) == "drop"  # exactly noise is within noise


def test_final_estimate_hours(tmp_path):
    lab, sd = four_rounds(tmp_path)
    r = ab.load_rounds(sd, {})[-1]
    assert ab.estimate_run_hours(r) == 1.0  # spec timeout 3600s
    r.metrics["run_seconds"] = 1800
    assert ab.estimate_run_hours(r) == 0.5


# ---- end to end ------------------------------------------------------------

def all_calls(sd):
    f = sd.parents[3] / "calls.log"  # run.py appends to <lab>/calls.log (cwd = lab root)
    return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


def test_end_to_end_ordering_pruning_holdout(tmp_path):
    lab, sd = four_rounds(tmp_path, final_metrics=None)
    res = ab.run_ablation(lab, "s1")
    # final metrics are round 3's
    assert res["final_round"] == 3
    v = res["variants"]
    # r1 (a: model) reverting drops P by .10 and R by .10 -> keep
    assert v["revert-r01"]["verdict"] == "keep" and v["revert-r01"]["rules_only"] is False
    # r2 (b): +0.01 only -> within noise -> drop. r3 (c): reverting c improves P by .05 but R flat -> drop
    assert v["revert-r02"]["verdict"] == "drop"
    assert v["revert-r03"]["verdict"] == "drop"
    # ordering: the two rules-only variants ran before the model one
    cs = all_calls(sd)
    outs = [c["out"] for c in cs]
    first_model = min(i for i, o in enumerate(outs) if "revert-r01" in o)
    assert all("revert-r02" in o or "revert-r03" in o for o in outs[:first_model]) and first_model == 2
    # rules-only reused final round dir, model variants did not reuse and ran once per seed
    ro = [c for c in cs if "revert-r02" in c["out"] or "revert-r03" in c["out"]]
    assert all(c["reuse"] == str(sd / "rounds/03") for c in ro)
    model = [c for c in cs if "revert-r01" in c["out"]]
    assert len(model) == 2 and {c["seed"] for c in model} == {"0", "1"} and all(c["reuse"] is None for c in model)
    # mean and range reported for model variant
    assert v["revert-r01"]["range"]["precision"][0] < v["revert-r01"]["range"]["precision"][1]
    # per-variant outputs
    for n in v:
        assert (sd / "ablation" / n / "metrics.json").exists() and (sd / "ablation" / n / "spec.json").exists()
    sp = json.loads((sd / "ablation/revert-r02/spec.json").read_text())
    assert sp["parent"] == 3 and sp["rules_only"] is True and sp["delta"]["--b"]["to"] is None
    # pruned: reverts r2 and r3 together (both rules-only)
    pr = res["pruned"]
    assert pr["reverts_rounds"] == [2, 3] and pr["rules_only"] is True
    assert "--b" not in json.loads((sd / "ablation/pruned/spec.json").read_text())["run_cmd"]
    assert pr["within_noise"] is True and pr["status"] == "ok"
    # held-out run once, on the pruned recipe
    assert (lab / "hold_calls.log").read_text().count("x") == 1
    assert res["holdout_used"] is True and res["holdout"]["recipe"] == "pruned"
    assert res["holdout"]["metrics"]["precision"] > 0
    # outputs
    assert "revert-r01" in (sd / "ablation/decision-draft.md").read_text()
    assert "Ablation of s1" in (lab / "docs/logbook/s1.md").read_text()
    assert not (lab / "docs/decisions.md").exists()
    assert json.loads((sd / "ablation/ablation.json").read_text())["holdout_used"] is True


def test_holdout_enforced_once(tmp_path):
    lab, sd = four_rounds(tmp_path)
    ab.run_ablation(lab, "s1")
    res2 = ab.run_ablation(lab, "s1")
    assert (lab / "hold_calls.log").read_text().count("x") == 1
    assert "refused" in res2["holdout_note"]
    # direct API refuses too
    ctx_results = {"holdout_used": True}
    with pytest.raises(ab.HoldoutAlreadyUsed):
        ab.run_holdout(None, Path("."), ctx_results)


def test_holdout_on_final_when_nothing_dropped(tmp_path):
    # only the model round exists as delta -> keep -> nothing dropped
    rounds = [
        ({"parent": None, "delta": {}, "run_cmd": cmd(a=0)}, {"precision": .5, "recall": .6}),
        ({"parent": 0, "rules_only": False, "run_cmd": cmd(a=1), "delta": {"--a": {"from": "0", "to": "1"}}},
         {"precision": .6, "recall": .7}),
    ]
    lab, sd = build(tmp_path, rounds, ablation={"seeds": [0]})
    res = ab.run_ablation(lab, "s1")
    assert res["pruned"] is None
    assert res["holdout"]["recipe"] == "final" and res["holdout"]["round_dir"].endswith("rounds/01")
    assert (lab / "hold_calls.log").read_text().count("x") == 1


def test_no_holdout_flag(tmp_path):
    lab, sd = four_rounds(tmp_path)
    ab.run_ablation(lab, "s1", do_holdout=False)
    assert not (lab / "hold_calls.log").exists()
    assert json.loads((sd / "ablation/ablation.json").read_text())["holdout_used"] is False


def test_max_model_hours_cutoff(tmp_path, monkeypatch):
    clock = itertools.count(0, 3600)  # every model run measures one hour
    monkeypatch.setattr(ab, "time", SimpleNamespace(time=lambda: next(clock)))
    # two model-calling deltas, timeout 1h/run, seeds 2 -> 2h per variant; cap 3h: second variant cut after 1 run? no: skip
    rounds = [
        ({"parent": None, "delta": {}, "run_cmd": cmd(a=0, b=0)}, {"precision": .5, "recall": .6}),
        ({"parent": 0, "rules_only": False, "run_cmd": cmd(a=1, b=0), "delta": {"--a": {"from": "0", "to": "1"}}},
         {"precision": .6, "recall": .7}),
        ({"parent": 1, "rules_only": False, "run_cmd": cmd(a=1, b=1), "delta": {"--b": {"from": "0", "to": "1"}}},
         {"precision": .61, "recall": .7}),
        ({"parent": 2, "rules_only": True, "run_cmd": cmd(a=1, b=1, c=7), "delta": {"--c": {"from": None, "to": "7"}}},
         {"precision": .61, "recall": .7}),
    ]
    lab, sd = build(tmp_path, rounds, ablation={"seeds": [0, 1], "max_model_hours": 2})
    res = ab.run_ablation(lab, "s1", do_holdout=False)
    v = res["variants"]
    assert v["revert-r03"]["status"] == "ok"  # rules-only: free
    assert v["revert-r01"]["status"] == "ok" and v["revert-r01"]["runs"] == 2
    assert v["revert-r02"]["status"] == "skipped" and "max_model_hours" in v["revert-r02"]["reason"]
    assert res["estimated_model_hours"] == 2.0
    # skipped variant launched nothing
    assert not any("revert-r02" in c["out"] for c in all_calls(sd))
    assert "skipped revert-r02" in (lab / "docs/logbook/s1.md").read_text()


def test_cli_main(tmp_path, capsys):
    lab, sd = four_rounds(tmp_path)
    rc = ablate_cli.main(["--lab-root", str(lab), "--series", "s1", "--no-holdout"])
    assert rc == 0
    assert "revert-r01" in capsys.readouterr().out


def _snapshot(root):
    return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*"))


def test_dry_run_writes_nothing(tmp_path, capsys):
    lab, sd = four_rounds(tmp_path)
    # a round with no delta field and no deltas.yaml entry -> listed as skipped
    (sd / "rounds/00/spec.json").write_text(json.dumps({"name": "r0", "run_cmd": cmd(a=0, c=5), "timeout_s": 1}))
    before = _snapshot(lab)
    rc = ablate_cli.main(["--lab-root", str(lab), "--series", "s1", "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0
    assert _snapshot(lab) == before
    assert not (sd / "ablation").exists()
    assert not (lab / "docs").exists()
    assert "revert-r01" in out and "revert-r03" in out
    assert "skipped round 0: no delta" in out
    # rules-only variants listed before model-calling ones
    assert out.index("revert-r02") < out.index("revert-r01")


def test_reuse_rejected_falls_back_to_full_runs(tmp_path, monkeypatch):
    cmds = []

    def run_one(ctx, cmd, d):
        cmds.append(cmd)
        d.mkdir(parents=True, exist_ok=True)
        if "--reuse" in cmd:
            (d / "run.log").write_text("error: unrecognized arguments: --reuse x\n")
            return {"error": "exit 2"}
        return {"metrics": {"precision": 0.5}}

    monkeypatch.setattr(ab, "run_one", run_one)
    monkeypatch.setattr(ab, "estimate_run_hours", lambda *a: 0.1)
    ctx = SimpleNamespace(cfg={**ab.DEFAULTS, "seeds": [0, 1]}, out=tmp_path, say=lambda m: None,
                          final=SimpleNamespace(dir=tmp_path / "final"), series_dir=tmp_path)
    res = ab.run_recipe(ctx, "v", ["run.py"], True, {"model_hours": 0.0})
    assert res["status"] == "ok" and res["runs"] == 2 and not res["rules_only"]
    assert len(cmds) == 3 and not any("--reuse" in c for c in cmds[1:])
