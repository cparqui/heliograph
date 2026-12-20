---
name: onboard
description: 'Grant a role to an existing identity in the heliograph workflow. Light ceremony — appends a row to the identity''s roles.yaml and posts an audit comment. Does NOT modify the Hindsight bank (role behaviors live in the role yaml and inject at dispatch time). Trigger phrases: "/onboard <name> <role>", "grant <name> the <role> role", "onboard <name> as <role>".'
---

# Onboard — grant a role to an identity

This skill grants a role to an existing identity. It's the second ceremony in the identity-vs-role split: `/birth` creates the identity, `/onboard` grants role(s). The identity gains the role by simple yaml grant — no bank surgery, no directive injection. Role behaviors live in `.claude/roles/<role>.yaml` and are pulled by `/dispatch` at envelope-build time.

**Authoritative spec:** `designs/heliograph-v1/birth-and-onboard.md`. Read that first if anything here is unclear.

## When to invoke

- A new identity has just been birthed and needs its first role grant before dispatch.
- An existing identity has accumulated enough practice that the PM (with user approval) decides they could take on an additional role (e.g. an engineer also taking on integrator duties).
- The user explicitly asks: "onboard `<name>` as `<role>`" / "grant `<name>` the `<role>` role".

## When NOT to invoke

- The role is already in the identity's `roles.yaml` — refuse.
- The capability gap calls for a fresh identity, not a role grant — use `/birth` first, then `/onboard` second.
- The role yaml doesn't exist yet — that's a meta-task: author the role yaml in `.claude/roles/<role>.yaml`, then onboard.

## What this ceremony produces

- One new row in `.claude/agents/<name>/roles.yaml`.
- A br comment on the triggering task (if any) noting the role grant.
- A commit recording the yaml change.

**What it does NOT produce:**
- Any change to the Hindsight bank (no directive injection, no mission rewrite).
- A rendered subagent file (workers are `claude -p` subprocesses).
- Any dispatch — onboarding readies the identity for dispatch but does not perform one.

## Procedure

### 1. Validate

a. Identity exists: `.claude/agents/<name>/identity.md` must be present.
b. Role exists: `.claude/roles/<role>.yaml` must be present.
c. Role not already held: read `.claude/agents/<name>/roles.yaml`; if the role appears under `roles:`, refuse with a clear message.

If any validation fails, report and stop.

### 2. Brief

Read `.claude/roles/<role>.yaml` and compose a brief for the user:

- **Identity name** and **role** being granted.
- **Role description** (from yaml `description:` field).
- **Directives summary** — list each `default_directives[].name` with a one-line gist of `content`.
- **Tools** the role uses (from yaml `tools:` list).
- **Default disposition** (from yaml `default_disposition:`; informational only — onboarding doesn't change the identity's disposition).
- **Triggering context** — which task / capability gap is prompting this (if applicable).

Important framing note for the brief: emphasize that the role's directives and tools live in the role yaml and inject at dispatch time. The identity's bank is not modified. If the role yaml changes later, all future dispatches pick up the new version automatically.

### 3. AskUserQuestion — single one-shot prompt

Present the brief. Options:

- Approve
- Cancel
- (Optional) Edit — almost never needed for onboarding, since there's nothing to draft; cancel + edit the role yaml is the path if the user wants role changes.

### 4. On approve, execute

a. Append to `.claude/agents/<name>/roles.yaml`:
   ```yaml
   roles:
     - name: <role>
       granted_at: <ISO8601 timestamp>
   ```
   If `roles:` was empty (`roles: []`), replace with the list form.

b. If a triggering task is in context, post a br comment:
   ```
   br comments add <task-id> --actor <pm-identity> \
     --message "Onboarded <name> as <role>. Identity is now dispatchable for <role> work."
   ```

c. Commit the yaml change:
   ```
   git add .claude/agents/<name>/roles.yaml
   git commit -m "onboard: <name> as <role>"
   ```

### 5. Report

Show the user:
- Identity + role granted + timestamp.
- The fact that no bank modifications happened (this is the design — role behaviors live in the role yaml).
- That the identity is now dispatchable for tasks requiring this role.
- (If applicable) suggested next dispatch.

## Safety rules

- **Refuse silently-overlapping grants.** If `<role>` is already in `roles.yaml`, do not append a duplicate row — refuse and report.
- **Do not touch the bank.** Even if the user requests it, redirect to identity-level changes via direct `${CLAUDE_PLUGIN_ROOT}/lib/hindsight_admin.py` calls or role-yaml edits.
- **One role per ceremony.** If the user wants multiple roles granted, run `/onboard` once per role.
- **Always pass through user approval.** Even though the ceremony is light, the user approves what the identity can be dispatched for.

## Role yaml as the contract

The role yaml at `.claude/roles/<role>.yaml` is the durable specification of what the role does:
- `description:` — what the role is for.
- `tools:` — which Claude Code tools `/dispatch` should pass via `--allowedTools`.
- `default_directives:` — behaviors injected via the dispatch envelope.
- `dispatch_reminders:` — line items in the envelope body.
- `default_disposition:` — informational; not currently used at dispatch (identity disposition wins).

If a role's contract is wrong, edit the yaml — all future dispatches across all identities holding that role pick up the change. There is no per-identity copy to maintain.

## Out of scope (deferred)

- **Role revocation** — removing a role from an identity. Implement when first needed (probably: set `revoked_at:` in the yaml row; `/dispatch` refuses to dispatch a revoked role).
- **Per-identity role customization** — e.g. an engineer with looser worktree-fence. Not v1.
- **Role-disposition modifiers** — disposition shifts when acting in a specific role. Not v1.
- **Multi-role single dispatch** — an identity acting in two roles in one task. v1 enforces one role per dispatch (see `/dispatch`).

## See also

- **Birth:** `/birth <name>` — the first ceremony, creates the identity itself.
- **Dispatch:** `/dispatch <task-id>` — uses identity + role yaml to launch a worker.
- **Design doc:** `designs/heliograph-v1/birth-and-onboard.md`.
- **Role yamls:** `.claude/roles/{pm,architect,engineer,researcher,integrator,devops}.yaml`.
