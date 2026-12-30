# Feature charter

Copy `charter.yaml` and `protected/` to `features/<epic-id>/` in the meta repo and fill them in. Background:
`designs/qa-loop/qa-loop.md`, "Charter".

- Required: `goal`, `repos`, `acceptance`, `coverage`, `stop`. Unknown keys are errors. `stop.max_rounds` is 10 when left out, as for experiments.
- Each repo must be a git repo with `.heliograph/sandbox.yaml` on its local `main`, containing the chosen profile.
- `coverage` lists every in-scope item of the design, each with acceptance id(s) or `not in this build`. Go through
  the design item by item; do not derive the list from the cases. After the cases pass, a reviewer marks each item
  met, partial or missing.
- `real` on a repo names its profile with real data. Usability is judged there, and a metric with `measured_on: real` has its
  limit checked only there (an acceptance case in that profile must print it).
- Each `check` is a file under `protected/`. No symlinks in the charter folder.

The campaign handler validates the charter and files `gate:charter`. The gate records hashes of `charter.yaml`,
`protected/` and each repo's sandbox config; after `approved:` any change to them stops the handler.

To charter again on purpose, remove the label from the old gate (`br update <gate> --remove-label gate:charter`)
and resume: a new gate is filed for the files as they are then.
