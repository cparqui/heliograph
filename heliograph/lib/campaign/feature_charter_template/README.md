# Feature charter

Copy `charter.yaml` and `protected/` to `features/<epic-id>/` in the meta repo and fill them in. Background:
`designs/qa-loop/qa-loop.md`, "Charter".

- Required: `goal`, `repos`, `acceptance`, `stop`. Unknown keys are errors.
- Each repo must be a git repo with `.heliograph/sandbox.yaml` on its local `main`, containing the chosen profile.
- Each `check` is a file under `protected/`. No symlinks in the charter folder.

The campaign handler validates the charter and files `gate:charter`. The gate records hashes of `charter.yaml`,
`protected/` and each repo's sandbox config; after `approved:` any change to them stops the handler.

To charter again on purpose, remove the label from the old gate (`br update <gate> --remove-label gate:charter`)
and resume: a new gate is filed for the files as they are then.
