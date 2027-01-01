# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/), and this project adheres to
[Semantic Versioning](https://semver.org/) (`0.x` while the workflow surface is
still moving).

## [Unreleased]

- campaign: a `kind:feature` epic is closed too, once its merge gate is approved and all its PRs are merged, so its
  dependents start. Its finished round epics and charter task are closed before the merge gate is filed.
- campaign: a `kind:build` epic and its integrate task are closed once its merge gate is approved and all its PRs are
  merged, so the next build starts; a campaign waiting on a finished but open epic says so in `todo`, the bot and the
  dashboard.
- campaign: approving a `gate:plan` in a running campaign assigns the child epics' engineer and integrator tasks.
- tests: `HELIOGRAPH_CAMPAIGN_CONFIG` in the shell no longer changes the test results.
- experiment, campaign: the guidance and series prompts say that `cost.gpu_h` is a sizing estimate, never a
  spending limit; charters must not state it as a budget or cap.
- experiment: a new series' baseline takes its time limit from the rounds it is made of (the longest of the first
  and the picked ones), not from the last round; ablation variants get the longest limit of the recipe's rounds.
- campaign: the feature QA loop's `stop.max_rounds` defaults to 10, as for experiments, and may be left out.
- campaign: merging a build or feature gate's PR now approves the gate (`approved: merged PR <url>`), once all of its
  PRs are merged. The driver, `run-epic`, `tick`, `todo` and the Telegram bot check it.
- campaign: `initiative:` also takes a list; `pull` then ranks the epics of all of them in one queue, beads
  priority first, with one size cap in hours. A single slug works as before.
- dashboard: approve, revise, comment, check merged, campaign controls, stopped items and waiting workers from the
  web page, through `lib/ops/`, with stale-press refusal, CSRF, a Host allow-list, token login and an audit log.
- dashboard: a local read-only web view of campaigns, epics, issues and what is waiting on the owner
  (`python3 -m dashboard --project . serve [--dry-run]`, see `heliograph/lib/dashboard/README.md`).
- ops: the Telegram bot's owner actions moved to `lib/ops/`, shared with the dashboard, with a dry-run switch.
- campaign: the feature QA loop checks the result against the design. A new charter needs a `coverage` table (each
  design item: its cases, or `not in this build`), shown at both gates; once the cases pass, a reviewer marks each item
  met, partial or missing, and gaps go to the fix rounds. QA also judges usability on the profile named `real`, and a
  metric can be `measured_on: real`.
- campaign: the feature QA loop fixes minor findings too, in at most `stop.minor_rounds` (default 2) rounds of their
  own; the engineer may defer a minor finding of 1 h or more, listed at the merge gate. A bug found again is no longer
  recorded again.
- sandbox: default-deny network allow list: `network.docker`, `network.hosts` and `network.build_hosts`. `allow: ['*']` still works and is now reported as unrestricted.
- sandbox: a profile can opt in to NVIDIA GPUs with `gpus: all` or a count; off by default.
- usage: one rule for every limit window (5-hour, weekly, any other the probe reports): campaigns may themselves use
  half of it until its midpoint, then the allowance rises to all of it at reset. The owner's usage no longer counts
  against it (total utilization only bounds at 100%); our usage is estimated from the ledger's spend and learned
  $ per window. `weekly_share`, `weekly_ceiling` and `owner_active.reserve` are removed (ignored and reported when
  set), a limit is always waited out, `five_hour_ramp_start` defaults to 0.5, `min_run_usd` is 1.5, and a grant
  never exceeds the headroom.
- campaign: fix rounds now give the engineer the check path and output tail of failing visible acceptance cases; cases
  under `protected/hidden/` still give only the behaviour.
- sandbox: `/results` is writable when the results directory is on NFS with root squash (that directory alone gets
  group write and setgid). A service that never becomes ready now reports what `up` printed and the end of each
  `*.log` in the results directory.
- campaign: feature epics now build, test and fix in rounds, with stop rules, final integration and one
  `gate:build-to-deploy`; `python3 -m sandbox up|down <feature-id>` starts and removes the result.
- qa: new `qa` role and one QA round, `python3 -m campaign.qa round <feature-id>`, against an approved charter.
- sandbox: profiles can publish ports on 127.0.0.1, bring in host data (copy or read-only) and use a
  `heliograph/browser` image (Playwright, Chromium). A charter can name several profiles per repo.
- sandbox: `data` and `env_files` work from mode 600 files on NFS with root squash (read on the host and streamed in).
  The `heliograph/browser` image adds PyYAML, FastAPI, uvicorn, Jinja2, httpx and pytest. `data` may name `.claude/agents`,
  `.claude/roles` and `.claude/dispatch-logs`; the rest of `.claude` stays refused.
- campaign: a series that halts on run/implement failures (or a failed preflight) gets a fix filed, dispatched,
  applied and retried automatically, at most twice per experiment; other items keep running meanwhile. Changes to
  what is measured wait for your gate; product-repo fixes go through a PR and your merge gate.
- campaign, experiment, dispatch: no agent or run leaves a checkout dirty. Leftovers are committed to a local
  `rescue/...` branch (never pushed), the checkout is restored, and the campaign log and the owner are told, naming
  what was already uncommitted before the step. Ignored files are left alone.
- campaign: drafts are sized in hours (`campaign.target_hours`, default 20) instead of `max_work`; an experiment
  stops at a series boundary after `experiment_cap_h` (10) and carries over; `campaign stop` frees the items at once.
- channels: `View` works for every kind of approval (and draft campaigns), with instructions that fit the type; bot
  text no longer shows task ids or `br` commands for gates.
- campaign: an item waiting on a gate no longer halts the campaign; other work runs and the item resumes on the answer.
- campaign: `run`, `run-epic` and other commands no longer crash with `'bool' object has no attribute 'loads'` when
  reading `br` output.
- experiment/campaign: every experiment step (researcher and other Claude calls, round run and scoring, preflight,
  ablation, holdout, the series driver) and every dispatched researcher now runs in its own process group. When it
  finishes, fails, times out or is stopped, whatever it started, including servers, is stopped and logged.
- dispatch: revise and resume no longer exit silently (SIGPIPE, status 141) in a repo with many worktrees. An
  unexpected failure now reports its exit status, line and command.
- experiment: an experiment now runs several series (default and minimum 2, at most 5) with ablation and a researcher
  review between them; further series only while they improve significantly. `campaign reopen --resume` continues a
  finished single series. A change to scorer, criteria or data needs a gate.
- experiment: ablation verdicts were inverted for `max` thresholds; plateau no longer fires while the primary metric
  is still improving.
- experiment: thresholds accept `max` as well as `min` (or both). A bad threshold spec is now refused when the series
  starts, instead of failing after the round's run.
- channels: `/status` and `/todo` read live state. A stopped item with an unprocessed retry/drop/answer shows as queued with no
  Retry button; they say what is running (and since when), what is queued, what is stopped on a bug, when no campaign runner
  is alive, and any `run-epic` run in progress.
- experiment: keys omitted from a series' `goals.yaml` (such as `usage`) now get defaults (`thresholds` is still required), and new
  `exp/<series>` branches start from the lab's default branch instead of whatever is checked out.
- campaign: `kind:feature` epics are pulled and routed to a new handler. So far it covers the charter step: the
  researcher drafts `features/<epic>/charter.yaml` and `protected/`, `gate:charter` approves their hashes and each
  repo's sandbox config, and `feature/<epic>` is created. Build and QA rounds are not implemented yet.
- campaign/dispatch: an epic's `campaign` block can name a `base:` branch its epic branch is cut from (default main),
  and `mode: feature`: the integrator merges into that branch with no PR and no gate, and the build handler counts the
  epic done once the merge is verified.
- channels: `/todo` now sends one message with a titled button per item (paged, 8 per page); the full item and its
  actions are sent only when tapped.
- channels: fixed answers and Retry/Drop being dropped when an older campaign held the same ref (the current campaign,
  running else newest, now wins) and buttons on `<epic>#<stage>` items being rejected. A rejected press now says that
  nothing was recorded.
- experiment: an approved charter is committed from the approved commit (recorded on the gate) onto the series branch,
  local only; a dirty lab tree or a conflict parks with the reason. Retrying an item parked on a missing charter works.
- usage: one budget for every run on the machine. A shared ledger (`~/.heliograph/usage/ledger.json`) holds the
  latest reading, the weekly baseline and a **lease** per live run; before a worker dispatch or an experiment
  Claude call the gate grants the run a share of the remaining 5-hour room as its `--max-budget-usd`, so
  concurrent campaigns and series split one budget. The 5-hour ceiling now ramps from 30% to 100% by the
  reset. Workers report their cost (`run_worker.sh`, `<log>.result.json`), which calibrates $ per window.
  While the owner is active (busy flag, a local interactive Claude session, or usage rising with no run live)
  the ceiling drops 20 points and grants shrink. `python3 -m usage status | busy 2h | idle`.
- sandbox: new `lib/sandbox` with profiles from `.heliograph/sandbox.yaml` on `main`, a Docker `container` backend
  reached over SSH, and `python3 -m sandbox up|down`. Per-host network lists are refused and disk limits are not
  enforced on all storage drivers (see its README). No `vm` backend yet.
- channels: `/status` counts only human waits and describes umbrella nodes as waiting for their child epics; `/todo` is
  campaign-first (Needs you now / Stopped in this campaign / one line on earlier ones) with Retry, Drop and Answer
  buttons; resolved items (epic closed, finished in another campaign, dropped) are never listed; new `/parked`.
  `campaign todo` uses the same initiative-scoped filters; new `campaign parked`.
- campaign: parks carry a `kind` (transient | question | review | crash | other). Transient parks retry in the same
  campaign with backoff (`retry.transient`, default 1/5/15 min, max 3), a handler crash retries once; the owner is
  notified only when retries run out. A stopped item is no longer terminal: the running campaign resumes it on a
  `retry` comment, an answer on the blocked task (question kind), or an assignee/label change; `drop` ends it and
  blocks its dependents; a closed epic marks it `resolved`. A campaign ends `done` only when every item is done or
  dropped, else `halted: awaiting human`. Channels: Retry / Drop / Answer buttons on stopped items.

## [0.1.1] — 2026-06-03

Fixes the v0.1.0 bootstrap blocker found by B5 smoke (S1/S2): a clean
`/heliograph` run could not complete because the project-local template payload
and the starter-epic generators were absent, and the bootstrap procedure still
carried the pre-plugin v1 steps. Populates the payload and aligns the bootstrap
with the gate-approved designs (D1 §1/§5/§8, D2 A.2/B.3, D3 §2/§4).

### Added
- `templates/settings.json` — `.claude/settings.local.json` scaffold with the
  `HELIOGRAPH_AGENT_NAME`/`HINDSIGHT_AGENT_NAME` env block (D3 §2 identity
  contract; `__PM_IDENTITY__` placeholders filled by the birth ceremony).
- `templates/gitignore-block` — the genericized `.gitignore` heliograph block
  (merged between `BEGIN/END heliograph` markers, not rendered whole-file).
- `skills/file-initiative/starters/{smoke-test,dev-workflow}.py` — the
  starter-epic generators (`file_starter.sh` had none to call). Emit
  br-importable JSONL (epic + parent-child tasks).

### Changed
- **`/heliograph` bootstrap procedure rewritten to the plugin model (D2 A.2):**
  scaffolds project-local state only — `.beads/`, `CLAUDE.md`/`AGENTS.md`
  (rendered), `.gitignore` block (merged), `.claude/roles/` (verbatim copy that
  `dispatch.sh` reads at dispatch time), `.claude/settings.local.json` (env
  contract), `.claude/overrides/` skeleton, birth+onboard, starter epic. Drops
  the stale v1 steps that rendered roles/skills/**hooks**/**bin** into the
  project (heliograph ships zero hooks and no `bin/br` wrapper — D3 §4).
- **`--starter` default `build-heliograph` → `smoke-test`**, accepted set
  `{smoke-test|dev-workflow|none}` (the doc default was not in `file_starter.sh`'s
  accepted set).
- **Renamed the `plan` skill to `file-initiative`** (D2 B.3): drafting moves to
  built-in plan mode (`/plan`, un-shadowed); `/file-initiative` materializes the
  approved plan file into epics + gate tasks. CLAUDE.md template + `/supervise`
  cross-links updated.

### Fixed
- `file_starter.sh` resolved generators at `$SKILL_DIR/templates/starters/`
  (one dir too high, with a non-existent `templates/` segment). Now resolves
  self-relative at `$SCRIPT_DIR/starters/` (D1 OQ5 / D3 §3.2).

## [0.1.0] — 2026-06-03

First tagged release: public-source install from `cparqui/heliograph`
(`claude plugin marketplace add cparqui/heliograph` +
`claude plugin install heliograph@heliograph`). Surfaces all eight skills
(`/heliograph`, `/birth`, `/dispatch`, `/supervise`, `/close`, `/onboard`,
`/switch-identity`, `/plan`).

### Added
- Initial extraction of heliograph from in-tree `parhelion/.claude/skills/heliograph/`
  into a standalone Claude Code plugin marketplace repo.
- Single-plugin marketplace layout (`./heliograph` subdir) per design D1 §1.
- Co-located skill scripts (`skills/<name>/`) + shared `lib/` helpers; all
  plugin self-references use `${CLAUDE_PLUGIN_ROOT}`.
- `dev/install-local.sh` file:// dev-loop helper.
- Manifest-validation CI.
- **Genericization pass (design D4) applied.** The plugin is now project-agnostic:
  - Shared `lib/project.{sh,py}` helpers — `project_slug` (mirrors Hindsight's
    worktree-resolving `_resolve_project_name` exactly, so banks never orphan),
    `project_root` (worktree-safe; replaces `git rev-parse --show-toplevel`), and
    a single `hindsight_api_url` resolver (env → `~/.hindsight/claude-code.json`
    → `http://localhost:17006`). One slug authority for the whole plugin (D3 §1/§2.1/§3.3).
  - `dispatch.sh` no longer climbs `$SCRIPT_DIR/../../../..` for the meta-repo
    (broke under the plugin cache) — it derives it via `project_root` from cwd,
    keeping the `HELIOGRAPH_META_REPO` escape hatch. The bank slug is computed
    from the launch cwd (`META_REPO`), per D3 OQ4.
  - All hardcoded `::parhelion` / `"parhelion"` defaults replaced with the
    runtime slug; `localhost:17006` lives in exactly one resolver (sh+py twin).
  - **`HELIOGRAPH_AGENT_NAME` is the canonical identity var** (D3 §2). Scripts
    read it (with a one-release `HINDSIGHT_AGENT_NAME` fallback); `/dispatch`,
    `/switch-identity`, and bootstrap write **both** keys (canonical + derived
    `HINDSIGHT_AGENT_NAME`, same value) so Hindsight bank scoping is unchanged.
  - Skill prose (`birth`, `plan`, `switch-identity`, `dispatch`, `heliograph`)
    is project-agnostic; identity-tracking note convention is now
    `heliograph-identities` (was project-named).
- **`templates/CLAUDE.md` + `templates/AGENTS.md` authored** (design D4 §A) —
  reverse-genericized into `{{project_name}}` / `{{prefix}}` form, develop-in-place
  meta dropped, host-absolute memory-index path replaced with a generic pointer
  (§E). `settings.json` / `.gitignore` templates remain pending.
