# Dashboard

Status: D0 and D1 (shared actions, read-only views) are implemented; D2 to D4 are not all built. The
[control plane](#control-plane-v2) section is proposed for heliograph v2.

## Summary

A local web dashboard, `heliograph/lib/dashboard/`, gives the owner one browsable view of agents, campaigns, beads
epics and everything waiting on them. Each view is a different window on the same objects: a beads issue, an identity,
a campaign or a dispatch has exactly one page, and every mention of it anywhere links there.

It ships in the plugin but stays off until the owner runs it (`python3 -m dashboard serve`, or a systemd user service
like channels). It is built on FastAPI, reads the same files and `br` output, and shares one actions layer
with the Telegram bot, so a gate approved on the phone and one approved in the browser go through identical code.

Goals:

- **Agents:** who is alive, what each is doing now, what it did before, a link to its Hindsight bank.
- **Campaigns:** monitor and control runs, see the node graph, decisions and usage.
- **Epics:** every epic, in a campaign or not, with its tasks, gates and dependencies.
- **Todo:** everything waiting on the owner, with the context to decide and buttons to clear it.
- **Labels:** human title and description first, beads id beside it as a copyable chip.

Non-goals for v1: dispatching workers, drafting campaigns, merging, pushing, deleting. Those stay in Claude Code and
the `campaign` CLI. Heliograph v2 lifts the first two (see [Control plane](#control-plane-v2)); merging, pushing and
deleting stay out.

## Data sources already in heliograph

Everything the dashboard shows is already on disk or behind `br`. Only one fact is missing: the worker's pid (see
"Changes outside the dashboard").

| Object | Source today | Read by |
|---|---|---|
| Identities | `.claude/agents/<name>/identity.md`, `roles.yaml` | birth, dispatch |
| Memory banks | Hindsight bank `<name>::<project>` via `project.hindsight_api_url()` | `hindsight_admin.py` |
| Dispatches (agent runs) | `.claude/dispatch-logs/<id>-<worker>-<task>.{meta.json,result.json,log,stderr,waiting}`; `dispatch <action> → <worker>:<role>` audit comments | `supervise.sh`, build handler, ledger |
| Epics, tasks, gates | `br list/show --json`; labels `initiative:`, `kind:`, `roadmap:`, `gate:*`, `plan:`, `needs:*`, `repo:` | everything |
| Campaigns | `campaigns/<id>/campaign.yaml`, `state.json`, `decisions.jsonl`, `run.log`, `usage.json`, `PAUSE`/`STOP` | `campaign` CLI, `describe.py` |
| Features | `features/<epic>/charter.yaml`, `state.json`, `rounds/NN/` | `handlers/feature.py`, `charter.py` |
| Usage | machine-wide ledger `~/.heliograph/usage/ledger.json`: `reading`, `leases` (with pid), `spend`, `busy_until` | `ledger.py`, `usage.py` |
| Waiting on the owner | `guide.build_todo()` → `Item(kind, ref, title, steps, unblocks)`, sections Needs you now / Stopped / earlier | `campaign todo`, Telegram `/todo` |
| Deliverables | plan docs `designs/<initiative>/<epic>-plan.md`, charter branches, feature charters, PR URLs | `channels/view.py` |
| Plain-language status | `describe.describe_item()`, `failure_text()` | Telegram `/status` |

What a dispatch leaves, by stage (from `dispatch.sh` and `run_worker.sh`):

| File | Present | Meaning |
|---|---|---|
| `.meta.json` | from launch | id, worker, role, task, epic, action, log, bank, worktree, branch |
| `.result.json.part` | while running | partial `claude -p` output |
| `.waiting` | out of budget 3 times | worker paused until the owner deletes the file: an owner action |
| `.result.json` | after exit | `claude -p --output-format json` result, incl. `total_cost_usd`, `is_error`, `subtype` |
| `.log` | after exit | result text and a `[worker exit N, cost $X]` footer; **empty while the worker runs** |
| `.stderr` | from launch | the worker's stderr |

`supervise.sh` is already a text dashboard (open gates, recent closes, active epics, recent dispatches). The web
dashboard is its successor; `/supervise` stays as the terminal view.

## Design principles

1. **One object, one page, many views.** Four kinds of object: a beads issue (epic, task or gate), an identity, a
   campaign, and a dispatch. Each has one canonical URL. Views (Todo, Agents, Campaigns, Epics) are lists and graphs
   of these objects, never copies with their own state.
2. **Stable URLs.** `/i/<beads-id>` for any issue, `/agents/<name>`, `/campaigns/<cid>`,
   `/campaigns/<cid>/n/<node-id>`, `/dispatches/<dispatch-id>`. Any beads id, identity name, campaign id or dispatch
   id found in rendered text (descriptions, comments, decisions, log lines) is auto-linked by one resolver.
3. **Labeling.** Every issue renders as: title (bold) · one-line description · id chip in monospace
   (`pl-heliograph-jqz9`, click to copy) · kind/state badge. Roadmap ids are shown once, as `A0.3`. The Telegram rule
   (no ids in the body) is relaxed only by adding the chip; titles and descriptions still lead.
4. **Beads is the source of truth.** The dashboard keeps no state of its own beyond a read cache and an action log.
   Every action is a `br` call or a campaign control-file write, exactly as Telegram does today, so the two front ends
   never disagree.
5. **Same scope as channels.** The `initiatives:` set from `channels.yaml` (or derived from campaign configs) filters
   by default, with a toggle to show all, so the Epics view can still list epics outside any campaign.
6. **Plain language first, detail on demand.** Reuse `describe.py` for status lines; raw JSON, decision log and log
   tails sit behind a Details disclosure.
7. **Usable on a phone.** The owner often arrives from Telegram links, so pages are responsive and every Telegram gate
   message gains an "Open in dashboard" link.

## Architecture

Three layers with explicit boundaries: a read model that builds a snapshot, an ops layer that performs actions
(shared with Telegram), and a thin web layer that renders and routes.

```
heliograph/lib/
├── ops/                  # NEW, extracted from channels/bridge.py
│   ├── gates.py          # approve / revise / comment / check-merged, hash-checked
│   ├── campaigns.py      # approve / start / pause / resume / stop
│   └── parks.py          # retry / drop / answer
├── dashboard/            # NEW, optional
│   ├── model/            # pure readers -> dataclasses, no HTTP
│   │   ├── issues.py     # br list --json once per refresh; parent/child + dep index
│   │   ├── agents.py     # identities + dispatch files + liveness
│   │   ├── campaigns.py  # store.load_* + decisions.jsonl + feature state
│   │   ├── usage.py      # ledger reading, leases, spend
│   │   ├── todo.py       # wraps guide.build_todo, adds .waiting dispatches
│   │   └── snapshot.py   # joins all of the above + reverse indexes
│   ├── web/              # FastAPI routes, Jinja2 templates, SSE, static/htmx.min.js
│   ├── README.md
│   └── __main__.py       # serve | snapshot --json
└── channels/bridge.py    # becomes a Telegram adapter over ops/
```

Boundaries:

- `dashboard/model/` imports `campaign.store`, `campaign.guide`, `channels.describe`, `ledger` and calls `br`/`gh`
  through injectable callables (the `default_br` / `default_gh` pattern), so tests use the existing fakes.
- `dashboard/web/` imports only `dashboard.model` and `ops`. It never calls `br` directly.
- `ops/` imports nothing from `channels/` or `dashboard/`.

**Read model.** A background thread builds a `Snapshot` every `refresh_s` (default 10 s) and right after an action.
Cost per refresh: one `br list --all --json`, a glob of dispatch files, a ledger read, and the files of each unfinished
campaign and feature. Anything heavier (PR state via `gh`, Hindsight bank stats) is fetched lazily per page and cached
for 60 s. The snapshot carries reverse indexes so cross-links are cheap: epic → campaigns and nodes, task → dispatches,
identity → tasks and dispatches, gate → nodes it unblocks.

**Ops layer.** Today the action logic lives in `Bridge._gate_action`, `_item_action` and `_park_action`
(`lib/channels/bridge.py`), mixed with Telegram messaging. It moves to `lib/ops/` as functions that take the object
id, the verb, the content hash and an actor (`via: telegram|dashboard|cli`) and return
`Outcome(ok, message, next_verbs)`. The bridge and the dashboard both render that outcome. Close reasons stay
`approved: via <channel>` / `revise: <text>`. The hash functions (`bridge.gate_hash`, `guide.camp_sig`,
`guide.park_sig`) move with it or are re-exported from it.

**Web layer.** FastAPI served by uvicorn, server-rendered HTML from Jinja2 templates, and one vendored `htmx.min.js`
(about 14 KB) for in-place updates. A `/events` Server-Sent Events stream sends `changed: <object ids>` whenever a new
snapshot differs, and htmx swaps only the affected fragments. There is no front-end build step. The dashboard is the
one part of the plugin with Python dependencies (FastAPI, uvicorn, Jinja2, PyYAML): the owner runs it through `uv run`
with them, and the sandbox image has them built in. `model/` and `ops/` stay free of them, so the Telegram bot does not
gain dependencies.

**JSON twin.** Every page has a JSON form (`/i/<id>.json`, `/api/todo`, `/api/snapshot`), so the same data can feed
`supervise --json`, a future skill, or a phone widget.

## Views

A top bar holds five tabs (Todo, Agents, Campaigns, Epics, Search), a global search box (title, description or id),
the initiative filter, a usage strip (5-hour and weekly utilization from the ledger, live leases, `busy_until`) and a
badge with the count of items waiting on the owner. Todo is the landing page.

### Todo: what is waiting on the owner

The same list as `campaign todo` and Telegram `/todo` (`guide.build_todo`), in the same sections: **Needs you now**,
**Stopped in this campaign**, **Earlier campaigns** (collapsed), sorted by how much each item unblocks. One addition:
a dispatch with a `.waiting` file (out of budget three times) is listed under Needs you now with a Resume button that
deletes the file.

Each card shows:

- Title, one-line description, id chip, kind badge (`gate:plan`, `gate:charter`, `gate:build-to-deploy`, feature
  charter, draft campaign, parked item, paused campaign, waiting worker), "unblocks N".
- **Context panel**, expanded inline: the deliverable rendered in the page (what `channels/view.py` sends today: plan
  markdown and child epics; charter diff stat, `goals.yaml` or feature `charter.yaml`, scorer; PR title, state and
  mergeability), the epic and campaign it belongs to, the agent and dispatch that produced it, recent comments, and
  for a parked item the reason in plain words plus `failure_text()`.
- **Actions**, exactly the Telegram verbs: Approve, Revise (text box), Comment, Check merged, Open PR; Approve /
  Start campaign; Pause / Resume; Retry, Drop, Answer (text box for a `QUESTION:` park). The numbered guide steps stay
  under a "Do it by hand" disclosure.

After an action the card shows the outcome and next step, then moves to a "Cleared today" strip at the bottom. There is
no undo: a closed gate stays closed.

### Agents

One row per identity: name, roles, **state**, current task (title + id chip, linked), epic, running for, dispatches in
the last 7 days, spend in the last 7 days (sum of `total_cost_usd`).

| State | Rule |
|---|---|
| Working | latest dispatch has no `.result.json` and its pid is alive |
| Waiting | latest dispatch has a `.waiting` file |
| Finished | `.result.json` exists and `is_error` is false |
| Failed | `.result.json` exists with `is_error` true, or footer `[worker exit N]` with N ≠ 0 |
| Lost | no `.result.json` and the pid is dead (or no pid recorded and the task is no longer `in_progress`) |
| Idle | no dispatch in progress |

There is no live log while a worker runs, so the row shows the dispatch action and start time instead of a last log
line; the dispatch page shows `.stderr` and `.result.json.part` size as signs of life.

Campaign runners and experiment series appear in the same list as pseudo-agents (pid from `state.json` or the ledger
lease), so "what is alive" has one answer.

The agent page has: `identity.md` rendered, roles with links to the role yaml, a timeline of dispatches (action, task,
epic, start, duration, outcome, cost, links to log and result), tasks done and in review, and a **Memory bank** box
with the bank id and, when `hindsight.ui_url` is configured, a link straight to that bank in the Hindsight UI
(`<ui>/banks/{bank}`, with the bank id URL-encoded). The dashboard does not query banks itself.

### Campaigns

List: name (initiative + start time, as `describe.py` names it), status, epics done of total, hours used of target,
waiting-on-owner count, started, last activity.

Campaign page:

- Headline from `describe.py` ("running 3h20m, 2 of 4 done, waiting on you for 2 approvals").
- **Node graph**: plan → plan gate → epic, charter → charter gate → experiment, feature charter → rounds, laid out by
  `after`, coloured by status, each linked to its node page; extensions shown as appended groups with the authorising
  gate. Rendered as inline SVG by a small layered-layout function (no JS graph library).
- Controls: Approve, Start, Pause, Resume, Stop, with the hash check.
- Tabs: Decisions (`decisions.jsonl` as a readable timeline: left_out, skipped, repo_sync, campaign_extended, rescue
  reports), Log (`run.log` tail), Config (frozen `campaign.yaml` and whether the approval hash chain verifies).

The node page shows the node's state record (status, reason, round of max, worker), its issue, the dispatches that ran
for it, and for a feature node its rounds (findings, metrics).

### Epics

All epics from beads, grouped by initiative, with filters: in a campaign / not, status, `kind:`, track, `roadmap:`,
has open gate, assignee. Each row shows progress (tasks closed of total), open gates, the campaign it is in (if any)
and blocked-by.

The epic page is the issue page below, plus a task table (title, id, assignee, status, latest dispatch), its gates, the
plan doc, and the campaigns that included it.

### Issue page (any beads id)

`/i/<id>` works for every epic, task and gate: title, description, labels as chips, status, assignee (linked to the
agent), parent and children, blocks and blocked-by, comments (dispatch audit comments rendered as links to the
dispatch), PR links, campaigns and nodes that reference it, and the actions that apply to its kind.

## Actions and safety

The dashboard can do exactly what the Telegram bot can do, plus resuming a `.waiting` worker, and nothing more. It
never merges, pushes, deletes branches, dispatches a worker or drafts a campaign.

- **Stale-action protection.** Every button carries the same 8-character content hash the bot uses. If the gate,
  campaign or park changed since the page loaded, the action is refused with "this changed, here is the new version"
  and the card re-renders.
- **Merge check.** Approve on `gate:build-to-deploy` is offered only when `gh pr view --json state` says MERGED,
  re-checked on press, as in the bot.
- **Network.** Binds to `127.0.0.1` by default; the owner reaches it from a phone over Tailscale or an SSH tunnel.
  Binding any other address requires `auth.token_file`; the token is exchanged once at `/login?t=<token>` for an
  HttpOnly cookie, and every POST carries a CSRF token. Startup refuses a non-loopback bind without a token.
- **Audit.** Close reasons and comments say `via dashboard`; each action is appended to
  `.heliograph/dashboard-actions.jsonl` (time, verb, object, hash, outcome).
- **Front ends stay in sync.** When a gate is closed elsewhere, the bot edits its old message to "closed via
  dashboard: approved", using the message→task map in `channels-state.json`.

### Dry-run mode

`serve --dry-run` shows real data without being able to change it. Every action goes through `ops/`, so the switch
lives there: the stale-hash and merge checks still run, then instead of calling `br`, writing a control file or
starting a process, the action returns the commands and file writes it would have made, and the page shows them marked
"dry run, nothing changed". Every page carries a visible dry-run banner. Tests run each verb in dry-run and assert that
no `br` write is called and no project file changes.

D0 puts the switch in `ops/`; D3's buttons display the result.

### Sandbox contract

`.heliograph/sandbox.yaml` runs the dashboard for QA and depends on these, so changing one means changing both:

| What | Value |
|---|---|
| Start | `python3 -m dashboard --project <dir> serve [--dry-run]`, on `127.0.0.1:7340` |
| Ready check | `GET /api/snapshot` answers 200 |
| Fake project | `python3 tests/dashboard/seed_project.py <dir>` creates it: beads, campaigns, identities, dispatch files |

| Profile | Data | Actions |
|---|---|---|
| `fake` | invented | run for real |
| `real` | a copy of the owner's project | dry run |

## Control plane (v2)

Proposed. It keeps every view and action above and adds the following. The design of record is in the meta repo,
`designs/heliograph-v2/`.

| Addition | What the owner can do |
|---|---|
| Messages | Send a note, an interrupt or a standing directive to an agent, a team or the whole factory; read replies |
| Priorities | Reorder the queue; set which lanes run and their budgets |
| Planning | Draft goals, tasks and campaigns, and accept or drop proposals from idle agents |
| Delegated gates | See the approver's verdict and evidence, reopen a decision, read the daily digest, hand over a gate type |
| Factory controls | Pause or stop one agent, one lane or everything |

The dashboard stays a front end: in v2 it reads and writes through the coordination service, not `br` or control files,
and only its authenticated owner can decide owner-tier gates.

## Changes outside the dashboard

| # | Change | Where | Why |
|---|---|---|---|
| 1 | Record the worker pid: `dispatch.sh` writes `$!` of the `setsid bash run_worker.sh` into `.meta.json` as `pid` (and `started_at`) | `skills/dispatch/dispatch.sh` | Working vs Lost needs it; today the meta has no pid |
| 2 | Extract `lib/ops/` from `channels/bridge.py`; the bridge becomes an adapter | `lib/channels/bridge.py` | One action path for both front ends; `tests/channels/` must pass unchanged |
| 3 | The bot edits a gate's message when the gate was closed elsewhere | `bridge.push_gates` | No stale Approve buttons on the phone |
| 4 | "Open in dashboard" URL button on Telegram messages when `dashboard.public_url` is set in `channels.yaml` | `bridge`, `telegram.py` | Phone → full context in one tap |
| 5 | `/heliograph` bootstrap offers to set up the dashboard (writes `dashboard.yaml` and the systemd unit) | `skills/heliograph/SKILL.md` | Opt-in install |

Cost per dispatch and exit status need no change: `.result.json` (`total_cost_usd`) and the `[worker exit N, cost $X]`
footer already exist.

## Install and operations

Part of the plugin, off by default; running it is the opt-in.

```yaml
# <project>/.heliograph/dashboard.yaml
owner: tai                    # br assignee for Todo (default: channels.yaml owner)
bind: 127.0.0.1:7340
refresh_s: 10
initiatives: inherit          # inherit from channels.yaml | ["*"] | explicit list
public_url: null              # e.g. http://homelab.tailnet:7340, used for Telegram links
hindsight:
  ui_url: null                # e.g. http://localhost:<port>/banks/{bank}  ({bank} is URL-encoded)
auth:
  token_file: null            # required if bind is not loopback
```

```
PYTHONPATH=heliograph/lib python3 -m dashboard --project . serve
PYTHONPATH=heliograph/lib python3 -m dashboard --project . snapshot --json
```

- systemd user unit in `lib/dashboard/examples/heliograph-dashboard.service`, mirroring channels.
- One instance per meta repo (see open questions).
- Tests follow the channels pattern: fake `br`, fake `gh`, fixture campaign, feature and dispatch-log directories, and
  assertions on rendered HTML fragments and JSON twins. No browser needed. New tests under `tests/dashboard/` and
  `tests/ops/`.

## Build plan

Five epics, each with its own gate, so the dashboard can be built by a campaign. D1 alone replaces most of what the
owner checks in Telegram.

| Epic | Scope | Done when |
|---|---|---|
| D0 ops extraction | change 2; `lib/ops/` with gates, campaigns, parks; bridge as adapter | all of `tests/channels/` pass unchanged; new `tests/ops/` cover every verb incl. stale hash |
| D1 read-only dashboard | snapshot, issue pages, Todo (no buttons), Epics, Campaigns list and page (no graph), usage strip, link resolver, id chips, search, JSON twins | every beads id, identity, campaign and dispatch id on any page resolves to its page; `/api/todo` matches `campaign todo --json` item for item on fixtures |
| D2 agents and liveness | change 1; Agents view and page, pseudo-agents, Hindsight box | each state in the Agents table is reached by a fixture; a killed worker shows Lost within one refresh |
| D3 actions | Todo and campaign buttons through `ops/`, `.waiting` resume, hash checks, CSRF, token auth, audit log, change 3 | approving the same gate from both front ends closes it once and the second sees "this changed"; non-loopback bind without token refuses to start |
| D4 live and polish | SSE, campaign node graph, phone layout, changes 4 and 5 | owner review on a phone and a laptop |

D0 must land first; D1 and D2 can run in parallel after it; D3 needs D0 and D1.

## Decisions

Made by the owner on 2026-12-26.

| Topic | Decision |
|---|---|
| Web framework | FastAPI |
| Where it runs | the machine that runs campaigns, loopback by default; the auth rule above applies to any other bind |
| Todo scope | the same list as the Telegram bot by default, with a toggle for all the owner's gates |
| Dispatch or draft from the dashboard | future work |
| One project or many | one dashboard per project, not per repo; installed at the owner's top-level project only for now |
| Hindsight | a direct link to the relevant memory bank in the Hindsight UI; no in-page queries |
