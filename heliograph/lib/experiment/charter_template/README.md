# Charter template

Copy this folder's files into the lab's series folder (`<lab>/workflows/experiment/series/<series>/`):
`goals.yaml` -> `goals.yaml`, `protected/` -> `protected/`. The researcher role fills in the checklist
below; the human closes `gate:charter` with `approved: ...` or `revise: <text>`.

The lab repo holds experiments only. The specs, roadmap, architecture notes, code and environments live in the sibling product repo under the same meta-repo root (for amoeba: `amoeba-agent`), which you may read but never write. Read its `docs/` and the roadmap entry before asking a QUESTION, and name what you read in any QUESTION.

## Checklist (record every item in `CHARTER.md` in the series folder)

- [ ] `goals.yaml`: every FROM-SOURCE value copied from the roadmap entry / epic description (thresholds, stop rules, models). Nothing invented; ambiguity asked via br comment + blocked.
- [ ] No GPU-hour budget or cap anywhere in the charter: the epic's `cost.gpu_h` is a sizing estimate, never a spending limit.
- [ ] `protected/score.py` implements the metrics named in `thresholds`, matches the driver interface (see its docstring), and is total (empty input scores 0).
- [ ] `protected/test_score.py`: perfect answer, empty answer, gamed/degenerate answer.
- [ ] Held-out data opened only through the scorer, once, to show it scores.
- [ ] A trivial baseline run through the scorer; its numbers are recorded in `CHARTER.md`.
- [ ] sha256 of every file in `protected/` and of the gold data recorded in `CHARTER.md`.
- [ ] Committed locally on branch `charter/<series>` in the lab repo. Not pushed.
- [ ] The experiment and the driver were NOT run.
