---
name: close
description: 'Close a heliograph br epic or gate task with the appropriate validation + cleanup. Trigger phrases: "/close <epic-id>", "/close <gate-id>", "close this epic", "close the gate". Validates that all child tasks are closed (for epics) and offers stale-worktree cleanup.'
---

# Close — epic + gate closer with cleanup

This skill closes a heliograph br epic or gate task. The two paths share a final closing call but diverge on validation:

- **Epic close** — refuses unless every child task (status≠closed) is resolved. After closing, surfaces leftover worktrees attached to closed task children and offers to GC them.
- **Gate close** — closes a gate task. Used by PM for ad-hoc gates with informal approval, or by the user for canonical gates. Includes an `--reason "approved: ..."` or `--reason "revise: ..."` convention from `br-vocabulary.md`.

## When to invoke

- The user (or PM) wants to close an epic that's complete: "/close `<epic-id>`".
- A gate has been informally approved and needs to be closed for the audit trail: "/close `<gate-id>` --reason 'approved: ...'".
- The trigger is explicit — closing is never silent or automatic.

## When NOT to invoke

- A task (non-epic, non-gate) closure — engineer's task closure is the integrator's responsibility post-merge; the user closes their own task only in unusual cases.
- A non-heliograph project — the skill's defaults assume the heliograph workflow vocabulary.

## Path 1: close an epic

### Procedure

1. **Resolve target.** `br show <epic-id>` — confirm `type == epic`.
2. **Enumerate children.** Walk dependents via `br dep list <epic-id> --type parent-child` (or `br list --label initiative:<slug>` and filter for the epic's task tree).
3. **Validate completion.** Every child task must be in `closed`. Report any non-closed children and refuse to close unless `--force` is given.
   - Special case: any child gate that's still open is a stop. Gates inside epics typically mean "user needs to approve before this epic can close."
4. **Close.** `br update <epic-id> --status closed --actor <pm-identity>`. Optionally add a `--reason` for the closing comment (e.g., "all build tasks complete; pending gate:build-to-deploy").
5. **Surface follow-ups.** Run `git worktree list` and flag any worktrees under `.worktrees/<repo-slug>/<task_id>/` where `<task_id>` matches a task that's now closed.
6. **Offer worktree GC.** AskUserQuestion: "Remove N stale worktrees?". On approve, `git worktree remove --force` each. Also offer to delete merged task branches.
7. **Report.** Show epic id, status before/after, number of children verified, worktrees cleaned (if any).

## Path 2: close a gate

### Procedure

1. **Resolve target.** `br show <gate-id>` — confirm `type == gate`.
2. **Compose closing reason.** Use the `--reason "approved: ..."` or `--reason "revise: ..."` convention from `br-vocabulary.md`. If the user doesn't provide one, prompt for it via AskUserQuestion.
   - **Reminder:** per the revised gate-tasks flow, "revise" is NOT a close. If the user requests revisions, refuse to close and prompt them to use `br comments add` + reassign instead.
3. **Close.** `br update <gate-id> --status closed --actor <user-or-pm>`. Always include a closing comment with the reason if not embedded via `--reason`.
4. **Surface impact.** If the gate was a phase-boundary gate (e.g. `gate:design-to-build` or `gate:build-to-deploy`), report which downstream activity is now unblocked.
5. **Report.** Gate id, type slug, closing reason, downstream impact.

## Invocation

```bash
${CLAUDE_PLUGIN_ROOT}/skills/close/close.sh <id>
${CLAUDE_PLUGIN_ROOT}/skills/close/close.sh <id> --reason "approved: looks good"
${CLAUDE_PLUGIN_ROOT}/skills/close/close.sh <id> --force        # epic close, ignore open children
${CLAUDE_PLUGIN_ROOT}/skills/close/close.sh <id> --no-gc        # skip stale-worktree offer
```

## Safety rules

- **Refuse to close an epic with open children unless `--force`.** Force closes generate a br comment explaining the override.
- **Refuse to "close-as-revise" on gates.** The vocab is "close = approve" only; revise = comment + reassign.
- **GC is opt-in.** Don't unilaterally delete worktrees or branches — always AskUserQuestion or require an explicit `--gc` flag.
- **Audit comment on every close.** Even when the close itself is unambiguous, the comment is the record. Use `--actor` consistently (PM identity for PM closes; user for user closes).

## See also

- **Dispatch:** `/dispatch <task-id>` — pre-close-step for engineer tasks; the integrator closes after merge.
- **br vocabulary:** `designs/heliograph-v1/br-vocabulary.md` — statuses, types, label conventions.
- **Gate tasks:** `designs/heliograph-v1/gate-tasks.md` — full lifecycle including revise-via-comment.
- **Epic as interface:** `designs/heliograph-v1/epic-as-interface.md` — phase-boundary gate vocabulary.

## Out of scope

- **Batch close** — closing multiple epics or gates in one invocation. v1 keeps it one-at-a-time for safety.
- **Reopen** — `br update <id> --status open --reason "reopening"` is direct; no skill wrapper needed for v1.
- **Archive** — long-term archival of closed epics. Possibly a future cron concern. Closed epics stay queryable via `br list --status closed`.
