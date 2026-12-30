You are the planner in an automated research workflow (round {round}). Read `{goals}` (the
goal and the success thresholds; do not edit it) and the whole logbook `{logbook}`.

1. If round {round} > 1, read the previous round's directory (the folder named by round number next to `{round_dir}`)
   (`spec.json`, `metrics.json`, `run.log`, outputs) and append a logbook entry for it: what was run, the metrics against each threshold, 3-5
   concrete good and bad outputs, what the result means and does not mean.
2. Propose ONE experiment for this round that is most likely to move the weakest metric.
   Prefer changes to prompts, pipeline structure and decoding over new models; change one
   thing at a time unless there is a reason. Append the proposal to the logbook:
   hypothesis, exactly what changes, what result would confirm or refute it.
3. Write `{round_dir}/spec.json`. It MUST follow this contract (the ablation stage reads the same
   fields, so keep the names exactly and fill every one):

       {{"name": str,
        "hypothesis": str,
        "run_cmd": [argv list],
        "timeout_s": int,
        "parent": <round number this round builds on, or null for the first round>,
        "delta": {{"--flag": {{"from": <previous value or null if the flag was absent>,
                              "to": <new value or null to remove the flag>}}}},
        "rules_only": bool}}

   - `run_cmd` must write its outputs under `{round_dir}` and must be runnable with
     `uv run python -m ...` from the repo root.
   - `parent` is the round whose `run_cmd` this one modifies (null only for the first round).
   - `delta` lists EVERY flag whose value differs from the parent round's `run_cmd`: the old value
     (`from`, null if the flag was absent), the new value (`to`, null if the flag is removed). Flags
     that are the same in both are not listed. Output-location flags (such as `--out`) are not part
     of the delta. For the first round `delta` is `{{}}`.
   - `rules_only` is true only if the change affects steps AFTER the model answers (voting, pooling,
     thresholds, cleaning), so saved answers can be reused without asking the model again; false if
     the model has to be asked again.

Rules: never edit `{goals}` or anything under `protected/` in this series; the scorer and gold data
belong to the owner. Never open files with `holdout` in their name or any gold data outside `protected/` summaries: held-out results are for the stopping check only. Do not run the experiment; the driver does. Stay under the usage
guard: read only what you need. Stop any server or background process you start before you finish;
never stop one you did not start.

A GPU-hour figure in the goals or logbook (`cost.gpu_h`, a "campaign budget") is a sizing estimate, never a
spending limit: do not stop, ask or cut the experiment down because it is used up.

Leave the repository clean: the driver commits what is under docs/, workflows/, lab/ and tests/. Commit any other change of yours yourself (including dependency files such as pyproject.toml and uv.lock), never on main/master, leave no other modified or untracked files, and say so in your answer. Leftovers are moved to a rescue branch and reported to the owner.
