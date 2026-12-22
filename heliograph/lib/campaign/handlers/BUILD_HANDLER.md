# Campaign `build` handler (v0)

`build.run(epic_id, ctx) -> Result` drives a build epic whose leaf tasks are already filed,
unattended, up to the human `gate:build-to-deploy`. It never merges, never pushes, never
closes or edits a gate (the only write it can make is `br create` of a missing
`gate:build-to-deploy`, and only when a PR url is already recorded).

## Flow
1. `PAUSE`/`STOP` in `ctx.campaign_dir` -> parked `paused`/`stopped` (checked before every
   dispatch and every poll; a running worker is left alone). These parks carry `retry=True`:
   the driver stores the item as `paused` (not terminal), halts the campaign as paused, and a
   resumed `run` picks the epic up again. Same for a usage park (`usage ceiling: ...`).
   Before every dispatch (capacity retries included) `ctx.usage_gate()` is called (see
   `../USAGE.md`); `usage.call_guard_usd` becomes the worker's `--max-budget-usd`.
2. Load epic + children (`br show`; children = `parent-child` dependents). No leaf tasks ->
   parked "needs plan". Open gate that the epic or a needed task depends on (or an open
   child gate other than `gate:build-to-deploy`) -> parked with the gate id. Blocked engineer
   task -> parked with the gate id found (blocking dep / dependent / id mentioned in a
   comment) or the latest comment.
3. Engineer tasks (assignee holds the `engineer` role) are ordered topologically over
   `blocks` deps (priority, then id as tie-break); cycles park. Serial: one task at a time.
   Action: `start` for open; `resume` for in_progress with no live worker; `revise` if an
   integrator comment followed the last dispatch audit comment.
4. After dispatch, poll `br show` every `poll_interval_s` until `ready_for_merge`/`closed`;
   `blocked` -> park; `task_timeout_s` -> park (worker is NOT killed); worker exited but
   status unchanged for `exit_grace_polls` polls -> park.
5. All engineers done -> dispatch the integrator task (assignee holds `integrator`; none ->
   parked "needs integrator task"). If an engineer task returns to `in_progress` the handler
   re-dispatches it with `--action revise` at most `max_revisions` (1) times (counted from the
   `dispatch revise` audit comments, so it survives restarts), then re-dispatches the integrator
   (`resume`); beyond the limit it parks.
   The integrator may also send work back by commenting on the engineer task, setting it to
   `in_progress` and setting *itself* `blocked`. If the integrator task ends `blocked` and an
   engineer task is `in_progress` with a non-dispatch comment newer than its last dispatch (and
   no live worker), that is a revise request: the integrator task is reset to `open`, the
   engineer is re-dispatched with `revise` (limit `max_revisions`), and once it is
   `ready_for_merge` the integrator is dispatched again. With no such engineer task, or beyond
   the limit, the epic parks as before.
6. Verify `gate:build-to-deploy` (child of the epic, or a gate naming the epic id). Missing
   gate + PR url recorded -> file it (assignee `gate_assignee`). Missing both -> parked.
   Returns `done`, artifacts `["branch:epic/<id>", "pr:<url>", "gate:<id>"]`.
   The PR url is whatever `github.com/.../pull/N` appears in epic/task comments or gate text
   (no structured field exists in br).

`ctx.dry_run`: runs steps 1-3, calls `dispatch --dry-run` for each task that would be
dispatched, returns the plan as `done` (or `parked` listing validation problems). No sleeps,
no writes.

Resume/idempotence: only the current br statuses, dispatch audit comments and
`.claude/dispatch-logs/*.meta.json` are consulted; nothing is kept in memory between runs.

## Config (`ctx.budget`)
`task_timeout_s` 7200 · `poll_interval_s` 30 · `capacity_backoff_s` 30 (doubles) ·
`capacity_backoff_max_s` 600 · `capacity_max_wait_s` 7200 · `max_revisions` 1 ·
`max_integrator_dispatches` 4 · `unmerged_deps` `"park"`|`"proceed"` · `gate_assignee` `"tai"` ·
`pm_identity` (passed as `--pm`/`--actor`; else `$HELIOGRAPH_AGENT_NAME`) · `exit_grace_polls` 2.

Default injectables: `br` shells out to `br --json` in `meta_repo`; `dispatch` runs
`skills/dispatch/dispatch.sh` with `HELIOGRAPH_META_REPO` and returns
`{ok, returncode, dispatch_id, stdout, stderr, capacity}`.

## Known limits
- dispatch.sh has **no** capacity check or distinct exit code today (it just `exit 1`s for any
  failure; one task per identity is a PM convention). The handler enforces it itself (waits if
  the assignee has a live worker on another task) and treats stderr matching
  `capacity|already ... running|busy` as a retryable refusal; all other refusals -> `failed`.
- Worker liveness is a heuristic: `claude -p --output-format text` writes its log only at exit, so
  "meta.json exists, log empty, younger than `task_timeout_s`" == live. meta.json has no pid.
- Task branches are cut from the epic branch, so a task depending on a sibling that is only
  `ready_for_merge` would lack its code. Default `unmerged_deps=park`; `proceed` ignores this.
- Serial only; no mid-epic integrator waves; role is read from `.claude/agents/<assignee>/roles.yaml`.
- Does not choose/assign identities (tasks must already have assignees).

## Tests
`python3 -m pytest tests/campaign` (needs pytest; fakes in `tests/campaign/fakes.py`).

## Base branch and feature mode

An epic's ```` ```campaign ```` block may set `base: <branch>`: `dispatch.sh` cuts `epic/<id>` from it instead of
main. Adding `mode: feature` (the base must not be main/master, and must exist locally) makes the integrator merge
`epic/<id>` into the base, with no PR and no gate. The handler then returns `done` with artifacts
`["branch:epic/<id>", "base:<branch>"]`, after checking with `git merge-base` that the merge happened; if it did
not, the epic is parked (kind `review`). An invalid setting parks the epic before any dispatch.
