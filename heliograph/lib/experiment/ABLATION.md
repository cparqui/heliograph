# Ablation stage

Given a finished experiment series, find out which rounds' changes the final recipe needs.

    python3 -m experiment ablate --lab-root PATH --series NAME [--only N ...] [--no-holdout]

`ablate_cli.main(argv)` is the entry point. This package's `__main__.py` belongs to the driver epic;
it should dispatch the `ablate` subcommand to `experiment.ablate_cli.main(argv)`. Until then, run
`python3 -m experiment.ablate_cli ...`. `ablation.py` does not import the driver (it carries its own
`set_flag` and goals loading). It commits nothing and never pushes.

## Inputs (series dir = `<lab>/workflows/experiment/series/<NAME>`)

- `rounds/NN/spec.json` (shared contract): `name, hypothesis, run_cmd, timeout_s, parent,
  delta {"--flag": {"from", "to"}}, rules_only`. `from: null` = flag absent before; `to: null` = flag removed.
- `rounds/NN/metrics.json`. Only rounds that have metrics count.
- `goals.yaml`: `thresholds`, `scorer.tune_cmd` / `scorer.holdout_cmd` (`{round_dir}` is substituted),
  `eval_timeout_s`, and the optional block
  `ablation: {noise: 0.02, seeds: [0,1,2], seed_flag: "--seed", reuse_flag: "--reuse", max_model_hours: 4, rounds: all|[...]}`
  (values shown are the defaults).
- `deltas.yaml` (optional): `{round: {delta: ..., rules_only: ..., parent: ...}}`. Fills in fields a spec lacks;
  never overrides a field the spec has. A missing `parent` means the previous round.

`run_cmd` must accept `--out DIR` (set per variant). Scoring is `tune_cmd` on that dir.

## Method

1. **Final recipe** = `run_cmd` of the last round with metrics. Only rounds on its parent chain are considered.
2. **Variants**: for each round with a non-empty delta, revert that delta in the final `run_cmd`
   (to `from`; flag removed when `from` is null). A flag changed by two or more rounds is a collision: every
   round touching it is marked `non-separable`, skipped, and the note gives the joint revert value (the value
   before the earliest change).
3. **Ordering and cost**: `rules_only` variants run first, once, with `reuse_flag <final round dir>` (no model calls).
   Model-calling variants run once per seed (`seed_flag`), with the recipe's own `reuse_flag` removed so the model
   is really re-asked. Before each model run the estimated hours (final round's run time from metrics
   keys `run_seconds|run_time_s|elapsed_s|duration_s|wall_s|seconds`, else spec, else `timeout_s`) are added
   to a counter; a variant that would push it over `max_model_hours` is recorded as `skipped` (and so are all later ones).
4. **Verdict** per delta, against the final round's own metrics, over `thresholds` metrics, with `noise`:
   `keep` if reverting worsens any by more than noise
   (lower is better for a `max` bound, nearer the middle for `min` + `max`); `harmful` if reverting improves every one by more than noise;
   otherwise `drop` (within noise, a simplification candidate). Mean and min-max range over seeds are reported.
5. **Pruned recipe**: all `drop` deltas reverted together (rules-only only if all of them are), run, compared with
   the final recipe. `within_noise` is true if no threshold metric worsens by more than noise (interactions show here).
   `harmful` deltas are reported but not reverted automatically.
6. **Held-out**: `holdout_cmd` runs exactly once, on the pruned recipe (or the final round dir if nothing was
   dropped). `holdout_used` in `ablation.json` is set before the run and a second call is refused
   (`holdout_note: refused`). The code never opens any file with `holdout` in its name; the scorer's stdout (JSON
   if it parses) is stored in `ablation.json`. `--no-holdout` skips this step.

## Dry run

`ablate --dry-run` prints the variant plan (name, rules-only vs model-calling, delta; rules-only first), plus the
rounds skipped: `non-separable` collisions and rounds with no delta (neither in the spec nor `deltas.yaml`).
It runs nothing and writes nothing under the lab (no `ablation/`, logbook, or variant specs). Use it first on a
series, e.g. an older one lacking delta fields, to see what needs a `deltas.yaml` backfill.

## Outputs

Under `<series>/ablation/`: `revert-rNN/` per variant (`spec.json`, `metrics.json` = seed means, `seed-S/` run dirs
for model variants), `pruned/`, `ablation.json` (full table), `decision-draft.md` (draft text for
`docs/decisions.md`; that file is never edited). A section is appended to `<lab>/docs/logbook/<series>.md`
on each run. Variants whose `metrics.json` exists are not re-run, so an interrupted study resumes.
