# experiment — series driver

Runs a line of experiments ("series") in a **lab repo**: baseline/plan (Claude) -> implement (Claude) -> run
(local command) -> score, round after round, within a usage budget. Ported from amoeba-lab's
`workflows/experiment`; stdlib + PyYAML only. Used by `campaign/handlers/experiment.py`.

```
cd heliograph/lib     # or PYTHONPATH=heliograph/lib
python3 -m experiment run    --lab-root PATH --series NAME   # start or resume
python3 -m experiment status --lab-root PATH --series NAME [-v]
python3 -m experiment pause  --lab-root PATH --series NAME   # finish the current step, then halt (run resumes)
python3 -m experiment stop   --lab-root PATH --series NAME   # finish the current step, then halt for good
```

Lab root: `--lab-root`, else `$HELIOGRAPH_LAB_ROOT`, else the sibling directory `<project>-lab` of the current repo.

## Git safety

All commits happen in the **lab** repo, only on branch `exp/<series>` (or `--branch`), created if missing. The driver
refuses to run when the lab repo is on `main`/`master`, refuses to commit anywhere but the series branch, and never pushes.
It also refuses to start if `protected/` changed since the series began, if there is no `goals.yaml`, or if another
driver holds `driver.pid`. Refusals exit with code 2 (`refused: ...` on stderr).

## Lab layout

```
<lab-root>/
  workflows/experiment/series/<name>/
    goals.yaml        thresholds, stop rules, usage budget, models, scorer commands   (owner's; agents must not edit)
    prompts/          optional overrides of the generic prompts; baseline.md, if present, is the first step
    protected/        scorer and gold data (hash-checked)
    rounds/NN/        spec.json, run/score logs, metrics.json, ...
    state.json        where the series is (round, step, usage, calls, halted, ...) — format unchanged from amoeba-lab
    PAUSE / STOP      control files; `run` removes PAUSE
  docs/logbook/<name>.md   human-readable record
  runs/                    experiment outputs
```
Generic prompts (`plan.md`, `implement.md`) live in `lib/experiment/prompts/`.

## Thresholds

Each metric takes `{min: x}`, `{max: x}` or both; bounds are inclusive. Shortfall is the total distance outside the
bounds. `holdout_margin` widens each bound on the held-out split. A missing or empty `thresholds`, an empty spec,
another key, a non-number or `min > max` is refused before anything runs. A scorer that writes no number for a metric
with a `max` fails the step (for `min` only, a missing metric counts as 0).

## Halts

`SUCCESS` (tune thresholds met, then the held-out check once), `plateau`, `max_rounds`, consecutive step failures,
a usage ceiling (5-hour ceilings wait; weekly ones halt), PAUSE/STOP. The reason is in `state.json` -> `halted`.
`experiment.halt_kind(reason)` classifies it: success / plateau / max_rounds / failures / usage / pause / stop / other.

## Campaign handler

`ctx.budget["series"]` names the series (optional `lab_root`, `branch`). The handler runs the driver as a subprocess
(log: `<series>/driver.log`) and maps the halt: success -> done; plateau/max_rounds -> done ("criterion not met");
everything else -> parked with the reason. Campaign PAUSE/STOP create the series PAUSE. A series whose state already
shows a terminal halt is never restarted: the handler returns done ("series already complete: ...").

## spec.json contract

Written by the planner each round; shared with the ablation stage. Field names are fixed:

```json
{"name": str, "hypothesis": str, "run_cmd": ["argv", "..."], "timeout_s": int,
 "parent": 3,
 "delta": {"--flag": {"from": "old value or null if absent", "to": "new value or null to remove"}},
 "rules_only": false}
```

- `parent`: round this one builds on; `null` for the first.
- `delta`: every flag whose value differs from the parent's `run_cmd`.
- `rules_only`: true if the change only affects steps after the model answers, so saved answers can be reused.

The driver itself needs `run_cmd` and `timeout_s`; if `goals.yaml` has `tuning_model`, `--model` in `run_cmd` is overridden.
Specs written by older series without the new fields still run.

## Tests

`uv run --quiet --with pytest --with pyyaml python -m pytest tests` (fake `claude` and scorer scripts; no network).
