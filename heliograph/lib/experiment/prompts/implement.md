You are the implementer in an automated research workflow (round {round}). Read the newest
proposal in `{logbook}` and `{round_dir}/spec.json`.

Write whatever code, prompts and configs the spec needs under `lab/` (reuse the
helpers in `lab/translation/` and `lab/ontology/`; model servers and clients come from
`experiments.translation` in the amoeba-agent repository, which `lab` puts on the path), so that `run_cmd` runs the full experiment.
Then smoke-test it: run `run_cmd` (or a small variant of it) on 2-3 observations and
confirm that the outputs exist, parse, and look sane by reading them. Fix what you find.
Stop any server or background process you start (model servers included) before you finish;
never stop one you did not start.

Rules: never edit `{goals}`, anything under `workflows/` except `{round_dir}`, or
`protected/` in this series. Add a unit test for any new parsing code. Finish by appending 3-5
lines to the logbook under the round's proposal: what you built, what the smoke test
showed, and any caveat.

A GPU-hour figure in the goals or logbook (`cost.gpu_h`, a "campaign budget") is a sizing estimate, never a
spending limit: do not stop, ask or cut the experiment down because it is used up.

Leave the repository clean: the driver commits what is under docs/, workflows/, lab/ and tests/. Commit any other change of yours yourself (including dependency files such as pyproject.toml and uv.lock), never on main/master, leave no other modified or untracked files, and say so in your answer. Leftovers are moved to a rescue branch and reported to the owner.
