# Usage gate

`lib/usage.py` keeps every automated run inside the Claude subscription limits. It is a port of the
budget logic of the original series driver (`amoeba-lab/workflows/experiment/driver.py`:
`check_budget`, `five_hour_ceiling`, `resume_at`, `record_usage`), extended with a machine-wide
ledger (`lib/ledger.py`) and an owner-activity check (`lib/activity.py`).

## One budget for all runs (the ledger)

Every campaign, `run-epic` and experiment series on the machine shares
`~/.heliograph/usage/ledger.json` (`HELIOGRAPH_USAGE_DIR` moves it; `HELIOGRAPH_USAGE_DIR=off` turns it off and
each gate works alone, as before). Under an flock it holds the latest reading (one probe serves every run),
what finished runs cost (**spend**), the live **leases**, the learned
**$ per window** and the owner's busy flag.

## What it decides

1. **Whether the next step may start** (`wait_for_room`): the driver calls it before every handler call and
   while waiting on gates.
2. **How much budget a run gets, before it launches** (`acquire` -> a `Lease`): the build handler takes a
   lease before every worker dispatch and the experiment driver before every Claude call. The lease is the
   run's `--max-budget-usd`, so a running worker can no longer spend past what the window has room for.

A grant is `run_share` (0.5) of the smallest headroom in dollars over all windows (see Rules). A window's headroom
is the smaller of `allowance - our usage` and `1 - total utilization - outstanding`, where *outstanding* is what
live leases were granted minus how far 5-hour usage has risen since the oldest of them started. The grant is clamped to `[min_run_usd, call_guard_usd]`; a grant never exceeds the
headroom itself. Below `min_run_pct` (2% of the window), or with less than `min_run_usd` of headroom, the run
waits instead of launching (if even an empty window could not grant `min_run_usd`, that largest grant is enough). Two campaigns started together therefore split one
budget instead of each spending up to the allowance.

A lease ends when its run ends: the experiment driver releases it with the call's cost; a dispatched worker
writes `<log>.result.json` (`skills/dispatch/run_worker.sh` runs it with `--output-format json`; the log stays
plain text, ending `[worker exit N, cost $X]`), and the next pass of any gate reads the cost from it. A lease
whose run never reports back expires after `lease_ttl_s`; one tied to a pid ends when the pid is gone.

**Calibration.** When a run that had the window to itself ends, `cost / usage rise` is one sample of
"$ per window"; the ledger keeps an average (`calib.usd_per_window`, seeded by `usd_per_window`). Overlapping
runs and runs during detected owner activity give no sample (see the error notes below).

## How usage is read

One tiny call, `claude -p "Reply OK" --model haiku --output-format stream-json --verbose
--max-budget-usd 0.05`, whose `rate_limit_event` carries `unifiedWindows` (`five_hour`,
`seven_day`: `utilization` and `resetsAt`). Every experiment call refreshes the reading too. The reading is
shared through the ledger (and cached in `<campaign_dir>/usage.json`); it is renewed when older than
`probe_max_age_s`, or `grant_max_age_s` before a grant. The probe is injectable (`UsageGate(probe=...)`,
`run_campaign(probe=...)`). A failing probe with no reading is retried every 10 minutes, and halts after 36
failures.

## Rules

One rule for **every limit window** the probe reports (`five_hour`, `seven_day`, `seven_day_opus`, ...), each
with its own length (read from its name) and reset:

- **Allowance:** campaigns may themselves use up to `five_hour_ceiling` (50%) of the window until
  `five_hour_ramp_start` (half) of it has passed, then the allowance rises linearly to
  `five_hour_ceiling_at_reset` (100%) at the reset. The keys say `five_hour_` for compatibility; they apply to
  all windows. Unknown reset or window length: the flat 50%.
- **The owner's usage does not count** against the allowance.
- **Hard bound:** total utilization plus outstanding grants never goes past 100%.
- A limit is always **waited out**, never a failure: the gate sleeps until the allowance passes our usage, a
  lease ends or the window resets (at most 5 minutes while leases are live or the owner is active), then
  re-probes. `UsageHalt` is raised only when the probe keeps failing outside a limit wait.
- While sleeping the gate polls a `control()` callable (PAUSE/STOP files); it raises
  `UsageInterrupted("paused"|"stopped")`.

## How campaign usage is estimated

The probe reports only total utilization, so our part is estimated per window:

    ours = min(total, spend in the window / $ per window) + live grants

- **Spend** is the cost of finished leased runs, kept in the ledger for 32 days. A run that spans the window's
  start counts pro rata by time. With an unknown reset, the last window-length of spend counts.
- **$ per window** is learned from runs that ran alone while the owner did not look active. The 5-hour value
  takes one sample per such run that moved usage at least 1 point; longer windows pool runs until they moved 2
  points. Until learned: `usd_per_window` for 5 hours, 10 times the 5-hour value for longer windows.

**Error.** This is an estimate, not a measurement. Utilization is reported in coarse steps (about 1 point), so
a single calibration sample can be off by tens of percent; samples are smoothed (0.3 new, 0.7 old). Owner usage
that goes unnoticed (another machine, claude.ai) during a solo run makes $ per window too small, so ours too
big; runs that move usage by less than 1 point give no 5-hour sample, which leans the same way. The 10x seed
for longer windows is a guess; a low guess holds back earlier, a high one later. Runs that end without a
reported cost (killed, expired lease) count as nothing, and so do calls made without a lease. Without the
ledger (`HELIOGRAPH_USAGE_DIR=off`) nothing is attributed and only the 100% bound holds. `python3 -m usage
status` shows the estimate and the $ per window for each window.

A `UsageHalt` becomes a parked result with reason `usage ceiling: ...` and `retry=True`: the item
is stored as `paused`, the campaign halts as paused, and a later `run` retries it.

## Owner activity

Campaigns keep running while you work, with no reserve held back. Running workers are never stopped. While you
count as active, grants use `owner_active.run_share` (same as `run_share` by default: lower it to slow down) and
runs are not used for calibration. Active
means any of:

- **Busy flag:** `python3 -m usage busy 2h` (from `heliograph/lib`); `python3 -m usage idle` ends it.
- **Local session:** an interactive `claude` process (on a terminal, not `-p`) whose project transcript in
  `~/.claude/projects/` changed in the last `local_idle_s` (10 min). If its transcript cannot be found it counts
  as active.
- **Usage nobody here explains:** the 5-hour usage rose by `foreign_min_rise` (1 point) between two readings
  while no lease was live: claude.ai, the phone, another machine. It counts for `hold_s` (20 min).

`python3 -m usage status` prints each window's total and campaign usage and allowance, outstanding grants, live leases, the learned
$ per window and whether (and why) the owner counts as active.

## Config (`usage:` in `.heliograph/campaign.yaml`; `usage:` in a series' goals.yaml)

| key | default | meaning |
|---|---|---|
| `five_hour_ceiling` | 0.50 | campaigns' allowance in the first part of every window |
| `five_hour_ramp_start` | 0.5 | fraction of the window after which the allowance starts to rise |
| `five_hour_ceiling_at_reset` | 1.00 | allowance when the window resets |
| `call_guard_usd` | 6 | upper bound on one run's `--max-budget-usd` |
| `probe_max_age_s` | 600 | re-probe when the reading is older |
| `grant_max_age_s` | 120 | re-probe before a grant when the reading is older |
| `run_share` | 0.5 | share of the current headroom one run may be granted |
| `min_run_pct` | 0.02 | wait rather than launch a run with less than this fraction of the window |
| `min_run_usd` | 1.5 | smallest `--max-budget-usd` granted (less only if an empty window could not grant it) |
| `usd_per_window` | 100 | seed for "$ that fill the 5-hour window" until runs have calibrated it (x10 for longer windows) |
| `lease_ttl_s` | 7200 | a lease whose run never reports back is dropped after this |
| `owner_active.run_share` | 0.5 | `run_share` while the owner is active |
| `owner_active.hold_s` | 1200 | unexplained usage counts as activity for this long |
| `owner_active.local_idle_s` | 600 | a local session counts if its transcript changed this recently |
| `owner_active.foreign_min_rise` | 0.01 | smallest unexplained rise that counts |
| `owner_active.detect_local` | true | look for local interactive sessions |

`weekly_share`, `weekly_ceiling` and `owner_active.reserve` were removed. Configs and goals.yaml files that still
set them load; the gate logs them as ignored (`usage status` lists them too).

## What is waiting on me? (`campaign todo`)

`campaign todo [--campaign ID] [--json]` lists everything that needs the owner, most-unblocking first, each as
numbered, copy-pasteable steps: `gate:build-to-deploy` (review, merge the PR yourself, `git pull --ff-only`,
`br close`), `gate:charter`, draft campaigns (`campaign show`, `campaign approve`, run), parked epics (what the
reason means and the fix) and PAUSE/STOP files. A CONFLICTING PR is never presented as "merge it". `campaign show ID`
prints a campaign. The digest (and so `notify_cmd`) starts with the top 3 items. The build handler also turns a bare
"PR #N" in an integrator comment into the PR URL via `gh pr view N --json url`.

**Merging approves.** Merging a `gate:build-to-deploy` gate's PR closes the gate as `approved: merged PR <url>`, so
there is no second step. The campaign driver, `run-epic`, `campaign tick`, `campaign todo` and the Telegram bot's
refresh check this, so it also works when no run is live. The gate's PRs are the URLs in its description or design
and in comment lines starting `PR` (`PR <url>`); all of them must be merged. The gate stays open, for you to answer,
if a PR is open, closed unmerged or unreadable by `gh`, if no URL is recorded, if the title names a PR (`PR #N`, `PRs #N and #M`) with no
URL, or if there are fewer PRs than the gate's `repo:` labels. The check never writes `revise:` and never merges.

**A merged build or feature closes its epic.** The same check then closes each open `kind:build` or `kind:feature`
epic, and its integrate task (`role:integrator`; a feature's final integration), whose merge gate is closed `approved: ...` (however it was approved) and has all its PRs merged,
so the builds that depend on it start. The epic stays open while it has another open merge gate or other open work
under it, or while `br` refuses to close it (an open blocker; tried again next time). It is closed once per gate, with
a comment on the epic, so an epic you reopen stays open. A campaign waiting on an epic that is finished but still open
lists it under "needs you" in `campaign todo`, the bot and the dashboard; when that is all it waits on, it also fires
`report.notify_cmd` once.

## Campaign subgraph (closure pull, stage nodes, awaited gates)

A campaign is a subgraph of nodes, listed topologically in `campaign.yaml`; each has `id`, `kind`, `epic`,
`stage` (optional), `after: [node ids]` (ties broken by rank). `after` is part of the approval hash.

| node | id | kind |
|---|---|---|
| epic | the epic id | its `kind:` label (build / experiment / design / feature) |
| stage | `<epic>#plan`, `<epic>#charter` | `plan`, `charter` (epics labelled `needs:plan` / `needs:charter`) |
| gate | `<epic>#plan-gate`, `<epic>#charter-gate`, or an open gate task's own id | `gate` |

**Pull.** Seeds are ranked as before (phase, track balance, unblocks, cost) but need not be unblocked. A seed is
pulled with its *closure*: itself, its transitive open blockers (parent-child edges ignored) and the stage nodes of
every member (a child epic also waits on its parents' blockers). The epic comes `after` its stage gate and its blockers; the first stage has no `after`, so plan and
charter gates reach you early. A closure is added atomically: `max_items` (8) counts epic and stage nodes (not gates),
and the estimated hours must stay within `target_hours` (see "Campaign size in hours"). Only nodes not already chosen
count, so a shared blocker is paid once. After each pick the remaining seeds are ranked again, counting what the draft
already holds, so tracks mix. A
closure that does not fit is skipped and a later, smaller one may fit. Nothing is excluded for needing a plan or a
charter. Excluded: epics with an `exclude_labels` label (default `hold`), no `kind:` label, or a `kind:` not in
`kinds`; a seed with an excluded or already-campaigned blocker is skipped. Each reason is in `decisions.jsonl`
(`left_out`, `skipped`; `seeds` lists what each seed pulled in).

**Run.** A node runs when every `after` node is satisfied; other ready nodes keep running while some wait.
Satisfied = the epic is closed in beads, or an `experiment` epic (config `satisfied_by_done_kinds`) whose handler
returned done, or a gate closed `approved: ...`. A build epic at `gate:build-to-deploy` is *not* satisfied until the
epic is closed (its code is not on main yet; see "A merged build or feature closes its epic"). A parked/failed node makes its dependents `blocked` ("blocked-by <id>"):
not dispatched, not counted in `max_consecutive_failures`, re-evaluated on resume.

**Gates are awaited, not parked.** A handler that filed a gate returns `Result("done", ..., awaiting=<gate id>)`.
When only gates are outstanding the campaign status is `waiting`: it polls beads every `gate_poll_s` (60), honours
PAUSE/STOP and the usage gate, and fires `report.notify_cmd` once per newly awaited gate. After `wait_gate_h` (24) it
ends `halted: awaiting human` (not parked; its epics stay reserved) and `campaign run <id>` resumes it; `campaign tick`
restarts it by itself once an awaited gate has been closed or a stopped item (e.g. a question) was answered. The same
holds for a handler that parks on an open gate (series change, blocked task): only that item and its dependents wait, the
rest keeps running, and it is run again when the gate is closed. A `revise: <text>` comment (or a gate closed `revise:`)
re-runs the stage once; a second revise is not honoured.

`charter` reuses the experiment handler's charter stage.

**Plan stage** (`handlers/plan.py`, nodes `<epic>#plan` / `<epic>#plan-gate`). For a `needs:plan` epic the handler
creates, once, a task under the epic labelled `role:architect,phase:plan`, assigned to config `plan_identity`
(default: the first identity whose roles.yaml has architect), and dispatches it like a build task. The architect
writes `designs/<initiative>/<epic>-plan.md` and files child epics (`kind:build`/`kind:experiment`, `repo:`,
`plan:<epic>`, one engineer + one integrator task each with `--design`, ordered with `br dep add`); load-bearing
questions are `QUESTION:` comments (blocked flow). On ready_for_merge the handler files `gate:plan` for the owner:
plan path, each child epic with its estimated cost, total work, and the node waits on it (`Result.awaiting`).

* `approved: ...` — every unassigned `role:engineer` / `role:integrator` task of the child epics gets an identity
  holding that role (also in children the extension refuses), `needs:plan` is removed from the epic and
  `plan:approved` added, and the driver **extends the
  running campaign**: the child epics (with their blocker closures and stage nodes) are appended as new nodes, as
  long as the campaign's total work stays within `extend_max_work` (default 2 x `campaign.max_work`, abstract work units; the hour target does not bound extensions); a child that
  does not fit, or cannot be pulled, is refused with a reason (`extend_refused` in `decisions.jsonl`, comment on
  the epic) and the next pull can take it.
* `revise: <text>` — the architect is re-dispatched once with the text (a second revise is not honoured).
* Outside a campaign nothing is extended; the next pull picks the children up.

Extension is append-only. `campaign.yaml` keeps `approved.hash` (the items as approved) and gets an
`extensions:` list: `{gate, at, prefix_hash, added, hash}` per extension, chained so `store.is_approved` verifies the
approved prefix is unchanged and every later append is accounted for. Each extension is a `campaign_extended`
decision with `authority: <gate id>`.

**Umbrella epics.** A `kind:build` epic with child epics and no engineer task of its own is done when all its
children are closed: its node runs (`done`, `child:<id>` artifacts), stays unsatisfied for dependents until the
children close, and the driver then closes the umbrella epic itself.

**What is waiting on me.** `campaign show <id>`, `campaign todo` and the digest list every awaited gate with the
exact action (`br close <gate> --reason "approved: ..."`, a `revise:` comment, or "merge the PR, then close the
gate") and the nodes it unblocks.

A `gate:charter` or `gate:plan` gate can be approved while its epic is still blocked by another epic: the card says
what the work still waits for, and closing it by hand then takes `br close --force`. The campaign (and `run-epic`)
starts the work only once the blockers allow it. Merge gates, and a gate with a blocker of its own, keep waiting.

**Feature epics** (`kind:feature`, `designs/qa-loop/qa-loop.md`). The charter step comes first; then the build loop (below). The epic's
`role:researcher` task drafts `features/<epic>/` (see `feature_charter_template/README.md`); the handler validates it,
files `gate:charter` and pauses the item. Resume the campaign after closing the gate. After `approved:` it creates
`feature/<epic>` in each repo and starts the rounds. A change to any approved file parks it. A new charter needs a
`coverage` table mapping the design to cases; a design review checks it once the cases pass, and both gates show it.

After approval the handler files one `kind:round` build epic per repo per round (one engineer and one integrator
task, feature mode, no `gate:plan`), runs it with the build handler, then runs a QA round. Open findings, minor ones
included, and failed metric limits, become the next engineer task. Minor findings alone get at most
`stop.minor_rounds` (default 2) rounds. The engineer may defer a minor finding that takes 1 h or more
(`DEFER <id> <hours>h: <reason>`); the merge gate lists it. Acceptance check scripts are never put in that
task. Progress is in `features/<id>/state.json` (`loop`), so a resume continues where it stopped.

- Parked with no PR (the reason gives the report and `git diff main...feature/<id>`): `max_rounds`, plateau, budget
  (the charter's `usage`) or an unanswered question. Raising a limit means approving the charter again.
- A QA round that cannot run is retried and does not count.
- On success the handler merges `main` into the feature branch (re-testing if that changed anything), has the
  integrator open one PR per repo, and files one `gate:build-to-deploy`. `revise: <text>` starts another round.
- Before that gate the handler closes the charter task (`ready_for_merge`) and each round epic whose tasks are all
  finished, so that merging can close the feature epic. Anything else still open under the epic keeps it open. A
  handler run that finds the epic closed returns done and changes nothing.
- `python3 -m sandbox up <id> --meta DIR` starts the tested commits; `python3 -m sandbox down <id> --meta DIR`.


## Several initiatives

`initiative:` in `.heliograph/campaign.yaml` takes one slug or a list:

```yaml
initiative: [tooling, research]
```

With a list, `pull` ranks the epics of all of them in one queue: beads priority first (P0 before P1), then the usual
order (phase, track balance, unblocks, work). The order of the list does not matter. `target_hours` and `max_items`
cap the whole campaign, not each initiative. A single slug ranks as before, without looking at priority.


## Campaign size in hours

**GPU hours are estimates, not limits.** `cost.gpu_h` in an epic's `campaign` block only sizes campaigns. The GPU is
local and a series may use as much as it needs: charters must not state it as a budget or cap, and agents do not stop
or ask when it is used up. `experiment_cap_h` below is not a spending limit either: the experiment carries over.

A campaign is sized to finish in about a day. In `.heliograph/campaign.yaml`:

```yaml
campaign:
  target_hours: 20        # the pull fills a draft up to this
  experiment_cap_h: 10    # per experiment and campaign
  default_hours: {experiment: 8, build: 2, design: 1, feature: 3, plan: 0.5, charter: 0.5}
```

- **Estimates** come from the recorded run times of the same series, else of the same kind, else `default_hours`.
  An experiment is hours-per-series times the series still due (2, at least 1), at most the cap. `campaign pull`
  prints `hours` per item and `total_hours`; `campaign todo` shows them on the draft.
- **The pull** never exceeds `target_hours`, except that the first pick may be bigger: it is then taken alone (a seed
  comes with its blockers, so this can be more than one node).
- **The cap.** Once an experiment has run `experiment_cap_h` in this campaign it finishes the current series (with its
  ablation and review), prepares the next and stops. The item is `carried`: not failed, not `not-met`, the epic stays
  open and its dependents do not run. The next pull takes it first and the same series loop goes on. Waiting for
  approval or budget does not count. `run-epic` has no cap. Both settings are frozen into the draft.

## Stopping a campaign

`campaign stop <id>` writes `STOP`. With no live runner, or a runner that is only waiting, the campaign is marked
`halted: stopped` at once and its unfinished items can be pulled again. A runner inside a step marks it when the step
ends. `campaign resume <id>` undoes it; do not resume a campaign whose items a newer one has taken.

## Keeping project repos current (`gitsync`)

The campaign and `dispatch.sh` keep project checkouts up to date so the owner never has to pull after merging.
`lib/gitsync.py: sync_repo(path)` runs `git fetch origin --prune` (no network = status `offline`, never an error) and then
`git merge --ff-only origin/<default>` **only** when the checkout is on the default branch, its tracked files are clean and
origin is a fast-forward of HEAD. In every other case it changes nothing and reports why: `dirty`, `diverged`,
`branch` (e.g. `on branch exp/e0`), `detached`. It never forces, resets, stashes, switches branches or touches untracked files.
Other statuses: `updated`, `current`, `no-remote`, `error`. CLI: `python3 -m gitsync <repo>`; `--start-ref <repo>` prints
`origin/<default>` when a new branch should be cut from the remote tip.

- **dispatch.sh** syncs the task's repo before creating an epic branch and cuts it from `origin/<default>` when that is ahead
  of (or diverged from) local main, else from local main; it logs the commit the branch started from. `HELIOGRAPH_SYNC=0` skips it.
- **Campaign**: at start (every repo in `repos:` plus the repos of the campaign's epics) and again before each stage
  (plan, charter, build, ...) the driver syncs and logs `repo_sync <repo> <status>` in the decision log. If a repo the stage
  needs (the epic's `repo:` label) is `dirty` or `diverged`, the item is parked as a **transient** park with the reason
  "amoeba-agent has local changes, so it was not updated; commit or stash them" and retries by the usual transient backoff
  once the owner fixes it. `offline` is only logged. Repos in `repos:` that the stage does not need never park it.
- After a `gate:build-to-deploy` gate is approved/closed, that repo is synced.

```yaml
repos: [heliograph, mirmir]   # slug under the meta repo (or a path); default [] = just the epics' own repos
sync: {enabled: true}         # false switches all of the above off
```

## Experiment outcomes

An experiment is several series with ablation between them (`../experiment/README.md`). One that runs to the end is closed in beads with its tasks: `outcome:met` on success, `outcome:not-met` on
its last series without success, with the final metrics and series branch in the close reason. Dependents proceed; their gates and
`/todo` say an input did not meet its goal. Crashed or halted series stay open.

* `campaign not-met` lists the experiments that did not meet their goal.
* `campaign reopen <epic> --series <new-name> --idea "<what to try>"` reopens one for the next pull. A new series name
  is required; comments and earlier campaigns are kept.
* `campaign reopen <epic> --idea "..." --resume` keeps the series instead: a finished single series (b0, A0.1, A0.2)
  continues into the series loop (ablation, new baseline, next series).
* Experiments finished before this existed (for example B0, A0.1, A0.2): run `campaign outcome --dry-run`, check the
  list, then `campaign outcome` (or name the epics; `--lab-root <path>` if the lab repo is not found).

## Running out of budget

A Claude call or dispatched build worker that stops on a budget or usage limit is not a failure: it waits and retries.

- Series and review calls: the wait is 5 minutes per consecutive stop (up to 1 hour) and the output shows the
  time it ends. The retry is told to finish any output already written. The stopped call is recorded in spend.
- Grants are not launched below the step's median recorded spend (opus at least $1.50, sonnet $0.75).
- Build workers: the campaign waits 30 minutes, then dispatches with `resume`. These resumes are marked
  `(budget resume)` and do not count against `max_integrator_dispatches`.
- While a series waits for budget or usage, `status` shows what it waits for and until when.
- Other errors report the result subtype and cost, and still count toward `max_consecutive_failures`.
- Ablation charges measured run time. A rules-only variant whose `run_cmd` rejects `--reuse` runs in full.

**Spending limit on budget stops.** After 3 budget stops at the full cap nothing more is spent; the item keeps
waiting (never fails) until the owner acts:

- series step: raise `usage.call_guard_usd` in goals.yaml (`status` shows the wait);
- build-handler or manually dispatched worker: delete the `.waiting` file next to its result (a task comment names it).

Manual workers wait 30 minutes after a budget stop and resume their session (`run_worker.sh`). The series driver
commits its own files on every exit.

## Clean checkouts

After every agent step, series run, ablation and dispatched worker (success, failure or timeout), `lib/clean.py`
checks the repos it could write to. Modified or untracked files are committed to a local `rescue/<what>-<time>` branch
(never pushed), the checkout is restored, and the report (which files the step left, which were already uncommitted
before it) goes to the campaign log and an epic comment (a task comment for a worker). Ignored files are left alone,
and the meta-repo itself is not checked. To get files back: `git checkout rescue/<name> -- <path>`.

## Automatic fixes of failed runs

When a series halts with "N failures in a row" or its preflight fails, the experiment files a `kind:fix` epic under
itself, dispatches it, and runs the series again once fixed. The item shows as "a fix is under way" while other items
go on.

- **Lab scripts:** a `researcher` task on a branch cut from the series tip (identity: the experiment's researcher,
  else the first holding the role). The result is read from git and fast-forwarded into the series branch, and the
  failure count is reset. No PR.
- **Product repos** (the traceback's innermost repo frame is outside the lab, or the researcher comments
  `FIX-IN-REPO: <repo>`): `engineer` + `integrator` tasks through the build handler, ending in a PR and your merge gate.
- **Your gate first** for any change to `protected/`, `goals.yaml`, data or settings files (a `spec.json` change of
  `timeout_s` only is applied), tests, removed checks, changed conditions, comparisons or tolerances, new exception
  handlers, or lines setting output limits, sampling, seeds or holdout. **Any** fix is gated when the failure was a
  failed check (assertion, mismatch, exactness, validation). The gate is bound to the exact commit.
- **Series branch:** commits the fix agent put there itself are held to the same rules, and any that did not come
  through its task branch are gated. The series does not run while the branch holds a change that is not approved.
- **What the diff rules cannot detect:** they match text, not meaning. For example, a changed constant that a check
  reads from another line (`LIMIT = 5` to `LIMIT = 500`), changed input filtering or row selection, a different
  computation of the measured value, a changed model or endpoint name, or a prompt change would be applied. Review
  `git log` of the series branch if in doubt. Product-repo fixes rely on your PR merge gate.
- **Bounds:** 2 fixes per experiment (`budget: {max_fixes: 2}` in `campaign.yaml`; 0 switches it off), and never a
  second fix for the same error. After that the experiment parks with the reason.
- A blocked task (missing prerequisite, open question) parks the experiment with the agent's question. A series with
  no name or charter is handled as before. Waiting for a fix does not count against the experiment's time cap.
- The record is `heliograph-fixes/<series>.json` in the lab's git dir; delete it to allow fresh attempts.
