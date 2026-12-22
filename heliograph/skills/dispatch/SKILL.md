---
name: dispatch
description: 'Dispatch a worker identity to a br task as a background `claude -p` subprocess with per-worker Hindsight bank. Resolves identity + role + worktree + envelope from the task; validates 9 preconditions; composes the dispatch envelope; posts a PM-side audit comment; launches the worker detached. Trigger phrases: "/dispatch <task-id>", "dispatch this task", "send a worker to <task-id>", "/dispatch --dry-run <task-id>" (preview).'
---

# Dispatch — heliograph worker launch

This skill is the PM's primary action for putting work in motion. Given a single br task ID, it materializes everything a worker needs (identity, role, worktree, envelope, log path, audit comment) and launches the worker as a detached `claude -p` subprocess with its identity (`HELIOGRAPH_AGENT_NAME` plus the derived `HINDSIGHT_AGENT_NAME`) injected via `--settings`. The worker runs under its own Hindsight bank, independent of the PM's process.

Authoritative spec: `designs/heliograph-v1/dispatch-envelope.md`. Worker invocation model: `designs/heliograph-v1/worker-identity-wiring.md`. Worktree layout: `designs/heliograph-v1/worktree-convention.md`. br vocabulary: `designs/heliograph-v1/br-vocabulary.md`.

## Arguments

| Flag | Required | Default | Description |
|---|---|---|---|
| `<task-id>` | yes | — | br task ID, e.g. `pl-build-heliograph-v1-jdv.15` |
| `--dry-run` | no | off | Validate + print envelope; no audit comment, no launch |
| `--verify` | no | off | Force `ACTION=verify` (read-only audit invocation) |
| `--action <name>` | no | derived | Override `ACTION` (`start`\|`resume`\|`revise`\|`verify`) |
| `--pm <name>` | no | env-derived | PM identity for the audit comment (defaults to `$HELIOGRAPH_AGENT_NAME`, else first identity holding `pm` role) |

## Invocation

```bash
${CLAUDE_PLUGIN_ROOT}/skills/dispatch/dispatch.sh <task-id>
```

Run from the meta-repo root (the PM's cwd). On success the script forks the worker via `setsid ... &; disown` and returns the DISPATCH_ID on stdout. Errors go to stderr and exit non-zero.

The PM should call this via the Bash tool in the **foreground** (NOT `run_in_background=true`) — the script's own foreground work (validation + audit comment + launch) is synchronous and fast. The launched worker subprocess detaches from the PM's process group via `setsid` and runs independently.

## What it does (12 steps, per `dispatch-envelope.md` §Materialization)

1. Resolve task via `br show --json`.
2. Resolve identity (task assignee). Confirm identity files exist on disk.
3. Resolve role from the identity's `roles.yaml` (first one with a matching `.claude/roles/<role>.yaml`).
4. Resolve epic context (`br show <parent-epic>`).
5. Resolve initiative (from the epic's `initiative:<slug>` label).
6. Determine ACTION from task status + comment history:
   - `open` → `start`
   - `in_progress` with no prior `dispatch ...` audit comment → `start`
   - `in_progress` with prior dispatch comments → `revise`
   - `ready_for_merge` → `verify` (read-only audit)
   - `--verify` flag or `--action` flag overrides
7. Build/verify worktree at `<meta-repo>/.worktrees/<repo-slug>/<task-id>/`. For `ACTION=start`: create via `git worktree add -b agent-<name>/task-<task-id> ... <epic-branch>`. For other actions: confirm it exists; warn if missing.
8. Compose the dispatch envelope (YAML header + Markdown body + closing instruction).
9. Build `--allowedTools` list from `.claude/roles/<role>.yaml`'s `tools:` list.
10. Launch the worker:
    ```bash
    cd <meta-repo>
    setsid claude -p "$ENVELOPE" \
      --settings '{"env":{"HELIOGRAPH_AGENT_NAME":"<worker>","HINDSIGHT_AGENT_NAME":"<worker>"}}' \
      --allowedTools "<tools>" \
      --max-budget-usd "${HELIOGRAPH_WORKER_BUDGET_USD:-6}" \
      --output-format text \
      >.claude/dispatch-logs/<DISPATCH_ID>-<WORKER>-<TASK>.log 2>&1 &
    disown
    ```
11. Post PM-side audit comment on the task:
    ```
    dispatch <action> → <worker>:<role>. dispatch_id=<DISPATCH_ID>.
    ```
    The `--actor` on this comment is **always the PM identity name**, never the role name.
12. Return `DISPATCH_ID` on stdout. PM continues with its conversation.

**Per-worker spend cap.** The worker's `claude -p` always gets `--max-budget-usd`, taken from `$HELIOGRAPH_WORKER_BUDGET_USD` (default `6`). The campaign driver's build handler sets that variable from `usage.call_guard_usd` in `.heliograph/campaign.yaml`. This is the only bound on a *running* worker; the usage gate (`lib/campaign/USAGE.md`) only decides whether the next dispatch may start.

A sidecar metadata JSON is written alongside the log at `.claude/dispatch-logs/<DISPATCH_ID>-<WORKER>-<TASK>.meta.json` for machine lookup (used by future `/supervise`).

## Pre-dispatch validation (fail-fast — 9 checks)

| # | Check | Failure |
|---|---|---|
| a | Task exists (`br show` succeeds) | Error |
| b | Task has an assignee | Error: PM must assign first |
| c | Identity files exist on disk (`.claude/agents/<name>/identity.md`) | Error: run `/birth` first |
| d | Role granted to identity (in `.claude/agents/<name>/roles.yaml`) | Error |
| e | Hindsight bank exists (REST `GET /v1/default/banks/<bank_id>`) | Error: re-run `/birth <name>` |
| f | Role yaml exists at `.claude/roles/<role>.yaml` | Error |
| g | Epic branch exists in target repo | If `ACTION=start`: create from the epic's `base:` (campaign block), else `main`. Else: error |
| h | Worktree path collision with a different task | Error: clean up first |
| i | (For `ACTION=revise`) integrator comment present | Warn only — proceeds |

Errors surface to PM stderr; PM does not silently retry.

## DISPATCH_ID format

`YYYY-MM-DDTHHMMSSZ-<4hex>` — UTC timestamp + 4 hex chars from `/dev/urandom`. Used in log + sidecar filenames and as a trace key in the audit comment.

## Logs

All dispatch logs centralized under `<meta-repo>/.claude/dispatch-logs/`. The PM can tail or grep these via `/supervise` (and ad-hoc Bash).

## See also

- `/birth` — required before dispatching a never-before-used identity
- `/supervise` — read-only dashboard reading dispatch logs + br state
- `designs/heliograph-v1/dispatch-envelope.md` — authoritative spec
