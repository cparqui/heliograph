---
name: supervise
description: 'Read-only PM dashboard. Surfaces the user''s gate inbox (open gates assigned to user), recently-closed gates, in-flight task counts per active epic, and the last N dispatch log headers. Pure observation — never mutates br state, never launches workers. Trigger phrases: "/supervise", "show me the status", "what''s in flight", "any open gates for me", "session start".'
---

# Supervise — read-only PM dashboard

This skill produces a coherent status snapshot in the PM's terminal. It is the PM's session-start orientation tool and the user's "what's waiting on me" view, combined. It runs entirely off br queries + the dispatch-log sidecars; it never writes anything anywhere.

The PM typically invokes /supervise at session start (before deciding what to dispatch or plan), or on demand when the user asks "where are we?" / "what's pending?". The user may invoke it directly via `/supervise` to see their gate inbox.

## Arguments

| Flag | Required | Default | Description |
|---|---|---|---|
| `--user <name>` | no | `$USER` | User identity whose gate inbox to surface (open gates assigned to them). Defaults to the OS user; override if your br gate-assignee name differs. |
| `--days <N>` | no | `7` | Window for the recently-closed gates section. |
| `--dispatches <N>` | no | `5` | How many recent dispatches to surface from `.claude/dispatch-logs/`. |
| `--initiative <slug>` | no | — | Restrict gate + epic queries to a single initiative. Default surfaces all initiatives. |
| `--json` | no | off | Emit the snapshot as a single JSON document instead of human-readable text (for tooling). |

## Invocation

```bash
${CLAUDE_PLUGIN_ROOT}/skills/supervise/supervise.sh
${CLAUDE_PLUGIN_ROOT}/skills/supervise/supervise.sh --user <you> --days 14
${CLAUDE_PLUGIN_ROOT}/skills/supervise/supervise.sh --initiative <slug>
${CLAUDE_PLUGIN_ROOT}/skills/supervise/supervise.sh --json
```

Run from the meta-repo root (the PM's cwd). The script reads br state + the dispatch-logs directory and writes a multi-section report to stdout. Exit 0 on success, non-zero on a missing dependency (`br`, `jq`, `python3`).

## Sections produced

### 1. Open gates — user inbox

```
br ready --type gate --assignee <user> --sort priority --json
```

For each open gate, print: `<id>  <title>  [P<priority>]  age=<duration>  labels=<gate:slug,initiative:slug>`.

If empty, print `(no open gates)`. The first line of the section is a header `## Open gates assigned to <user>` so it stands out.

This is the user's actionable list. If the user is the PM (single-operator setup), they ARE the audience.

### 2. Recently-closed gates — context

```
br list --type gate --status closed --all --limit 0 --json
```

Then filter client-side by `closed_at >= now - <days>`. br does not natively support `--since` as of v1, so the script does the time math.

For each row, print: `<id>  <title>  closed_at=<ISO date>  reason=<close_reason>`.

Truncate to 10 entries even within the window; the most recent N is the practical interest.

### 3. Active epics — in-flight task summary

```
br list --type epic --status open --json
# then per epic:
br dep tree <epic-id> --direction up --json
```

For each open epic (optionally filtered to `--initiative`), enumerate depth-1 children (the tasks). Group by status. Print:

```
<epic-id>  <title>
  in_progress: <N>   ready_for_merge: <N>   blocked: <N>   open: <N>   closed: <N>
  live work:
    <task-id>  <title>  [status]  assignee=<name>
    ...
```

The "live work" subsection lists every task in `in_progress`, `ready_for_merge`, or `blocked`. Open + closed counts only — listing every open task would flood the dashboard.

If an open epic has zero non-closed children, mark it `← all children closed; consider /close <epic-id>`.

### 4. Recent dispatches — last N log headers

Read `.claude/dispatch-logs/*.meta.json`, sort by filename (DISPATCH_ID is timestamp-prefixed: `YYYY-MM-DDTHHMMSSZ-<hex>`), take the last `--dispatches` entries. Print:

```
<DISPATCH_ID>  <worker>:<role>  action=<start|resume|revise|verify>  task=<task-id>
  log: <path-relative-to-meta-repo>
```

This gives the PM an instant "what worker subprocesses have been launched lately" view. If no logs exist, print `(no dispatch logs)`.

## What this skill does NOT do

- **No mutations.** No `br update`, no `br comments add`, no `br close`. Pure reads.
- **No worker launches.** Never invokes `dispatch.sh`. The dashboard surfaces what's already happened.
- **No worktree garbage collection.** That's handled by `/close` (or a future `--gc` mode).
- **No PR / git state inspection.** Branch + PR state lives in the integrator's workflow; `/supervise` reports br + dispatch state only.
- **No log tailing.** Surfaces the headers, not the contents. If the PM wants live worker output, they `tail -f` the log path themselves.
- **No remote / external system queries.** Hindsight memory state is not queried (Hindsight has its own recall hook); GitHub / external systems are not touched.

## When to invoke

- **Session start (PM)** — orient before any other action. Particularly important if the PM was offline while workers ran.
- **"What's pending?" (any time)** — quick status read mid-conversation.
- **After a worker is dispatched** — confirm the dispatch landed and the worker subprocess is running.
- **Before closing an epic** — see whether any children are still live.
- **Before a phase transition gate** — see what's still in-flight that the gate would defer.

## When NOT to invoke

- **For deep history** — use `br list --all --limit 0` directly. /supervise's recently-closed gates section is a 7-day window, not an archive.
- **For live worker output** — `tail -f .claude/dispatch-logs/<ID>*.log`. /supervise shows the header only.
- **For br data manipulation** — read-only by design. Use direct `br` commands or `/dispatch` / `/close` / `/file-initiative` for mutations.

## Safety rules

- **Read-only.** The script invokes only `br list`, `br ready`, `br dep tree` (and never with `--actor` since no writes occur).
- **No `--actor` flag passed to br** — no writes, so no actor needed.
- **Graceful empty states** — every section prints a friendly empty marker (`(no open gates)` etc.) rather than failing.
- **Tolerant of missing dispatch-logs dir** — heliograph projects without any prior dispatches still get a clean report.

## Output format

Default is plain text with section headers (`## Open gates assigned to tai`, etc.) — readable in any terminal and friendly to copy into a chat message. `--json` emits a single document with shape:

```json
{
  "generated_at": "<ISO>",
  "user": "tai",
  "open_gates": [...],
  "recently_closed_gates": [...],
  "active_epics": [
    {"epic_id": "...", "title": "...", "counts": {...}, "live": [...]}
  ],
  "recent_dispatches": [...]
}
```

The JSON form is for downstream tooling (e.g. a future Hindsight reflection step that wants structured input).

## See also

- **/dispatch** — the action this skill observes. `dispatch.sh` writes the sidecars `/supervise` reads.
- **/close** — the cleanup counterpart. /supervise shows what's live; /close retires what's done.
- **/file-initiative** — the planning materializer (drafting is built-in plan mode). Open gates `/supervise` surfaces are usually `/file-initiative`-produced.
- **br vocabulary:** `designs/heliograph-v1/br-vocabulary.md` — statuses, types, label conventions used in every query.
- **Gate tasks:** `designs/heliograph-v1/gate-tasks.md` — gate lifecycle and the supervise inbox query design.

## Out of scope (future iterations)

- **--gc mode** — surface and offer to remove stale worktrees attached to closed tasks. Sketched in `designs/heliograph-v1/worktree-convention.md` §Future; not implemented in v1.
- **Hindsight bank summary per identity** — show recent memory entries / disposition cues per active identity. Defers to a `/hindsight` skill.
- **PR / CI state** — pull request status, CI checks, merge readiness. Defers to integrator workflow (potentially a future `/integrate` skill).
- **Push notifications / cron polling** — the PM checks /supervise on demand; no background polling. A `/loop /supervise` user-driven setup is possible but not built in.
- **Stalled worker detection** — heuristics for "this dispatch is stuck" (no log activity in N minutes). Future iteration; for now the PM eyeballs dispatch headers + tails logs.
