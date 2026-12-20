# Usage gate

`lib/usage.py` keeps a campaign inside the Claude subscription limits. It is a port of the
budget logic of the original series driver (`amoeba-lab/workflows/experiment/driver.py`:
`check_budget`, `five_hour_ceiling`, `resume_at`, `record_usage`).

## What it decides

The gate decides whether the **next step may start**. The driver calls it before every handler
call and the build handler calls it before every dispatch (capacity retries included). A worker
that is already running is not stopped by it; a running worker is only bounded by the per-call
cap `--max-budget-usd` (`call_guard_usd`, passed through `HELIOGRAPH_WORKER_BUDGET_USD` to
`dispatch.sh`).

## How usage is read

One tiny call, `claude -p "Reply OK" --model haiku --output-format stream-json --verbose
--max-budget-usd 0.05`, whose `rate_limit_event` carries `unifiedWindows` (`five_hour`,
`seven_day`: `utilization` and `resetsAt`). The reading is cached in
`<campaign_dir>/usage.json` (with the weekly baseline and the week's reset time) and renewed
when older than `probe_max_age_s`. The probe is injectable (`UsageGate(probe=...)`,
`run_campaign(probe=...)`). A failing probe with no reading is retried every 10 minutes, and
halts after 36 failures.

## Rules

- **5-hour window:** the ceiling rises linearly from `five_hour_ceiling` (window opens) to
  `five_hour_ceiling_at_reset` (window resets). At or above it the gate sleeps until the ceiling
  passes the current usage, or the window resets, then re-probes.
- **Weekly ceiling:** utilization >= `weekly_ceiling` raises `UsageHalt`.
- **Weekly share:** once the workflow has used `weekly_share` of the weekly limit (utilization
  minus the baseline from the first reading; renewed when a new week begins) the gate waits for
  the weekly reset (halts if the reset is unknown or passed).
- While sleeping the gate polls a `control()` callable (PAUSE/STOP files); it raises
  `UsageInterrupted("paused"|"stopped")`.

A `UsageHalt` becomes a parked result with reason `usage ceiling: ...` and `retry=True`: the item
is stored as `paused`, the campaign halts as paused, and a later `run` retries it.

## Config (`usage:` in `.heliograph/campaign.yaml`)

| key | default | meaning |
|---|---|---|
| `five_hour_ceiling` | 0.60 | ceiling when the 5-hour window opens |
| `five_hour_ceiling_at_reset` | 0.90 | ceiling when it resets |
| `weekly_ceiling` | 0.70 | halt at this weekly utilization |
| `weekly_share` | 0.30 | share of the weekly limit the workflow may use before waiting for the reset |
| `call_guard_usd` | 6 | `--max-budget-usd` for each worker call |
| `probe_max_age_s` | 600 | re-probe when the reading is older |

## What is waiting on me? (`campaign todo`)

`campaign todo [--campaign ID] [--json]` lists everything that needs the owner, most-unblocking first, each as
numbered, copy-pasteable steps: `gate:build-to-deploy` (review, merge the PR yourself, `git pull --ff-only`,
`br close`), `gate:charter`, draft campaigns (`campaign show`, `campaign approve`, run), parked epics (what the
reason means and the fix) and PAUSE/STOP files. A CONFLICTING PR is never presented as "merge it". `campaign show ID`
prints a campaign. The digest (and so `notify_cmd`) starts with the top 3 items. The build handler also turns a bare
"PR #N" in an integrator comment into the PR URL via `gh pr view N --json url`.
