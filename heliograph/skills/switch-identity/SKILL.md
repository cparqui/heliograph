---
name: switch-identity
description: 'Switch the PM session''s bound identity by rewriting .claude/settings.local.json''s env.HELIOGRAPH_AGENT_NAME (and the derived env.HINDSIGHT_AGENT_NAME). Trigger phrases: "/switch-identity <name>", "switch to <name>", "become <name>". After the change, the user must restart the session (claude -r) for the new identity to take effect.'
---

# Switch identity — settings.local.json env switcher

This skill rewrites the project-local Claude Code settings so that the next session binds to a different identity. heliograph's canonical identity var is `HELIOGRAPH_AGENT_NAME`; it exports the same value to `HINDSIGHT_AGENT_NAME`, which the Hindsight memory plugin reads from `.claude/settings.local.json`'s `env` block at session start to scope the bank. This skill writes **both** keys atomically; changing them swaps which identity's bank the PM uses.

**The change does NOT take effect in the current session** — Claude Code reads settings at session start. After the switch, the user must restart (`claude -r` or fresh `claude`) for the new identity to bind.

## When to invoke

- The user wants to act as a different PM identity (e.g. they've birthed a second PM and want to switch between them).
- The user asks: "/switch-identity `<name>`" / "switch to `<name>`" / "become `<name>`".
- An interactive form: `/switch-identity` with no argument — present the list of identities that hold the `pm` role and let the user pick.

## When NOT to invoke

- The target identity doesn't exist (`.claude/agents/<name>/identity.md` missing) — refuse and tell the user to `/birth` first.
- The target identity exists but doesn't hold the `pm` role — refuse (or offer to `/onboard` them).
- The target is already the active identity — no-op + report.

## Procedure

### 1. Resolve target

- With argument: `<name>` is given.
- Without argument: list every identity under `.claude/agents/<n>/` whose `roles.yaml` includes `name: pm`. Present via AskUserQuestion. Cancel-on-empty.

### 2. Validate

- Confirm `.claude/agents/<name>/identity.md` exists.
- Confirm `.claude/agents/<name>/roles.yaml` includes `- name: pm`.
- Confirm Hindsight bank `<name>::<project>` exists (via `${CLAUDE_PLUGIN_ROOT}/lib/hindsight_admin.py list-banks` or REST `GET /v1/default/banks`).
- Read current `HELIOGRAPH_AGENT_NAME` (falling back to `HINDSIGHT_AGENT_NAME` for pre-rename settings files) from `.claude/settings.local.json`. If it already equals `<name>`, report no-op and stop.

### 3. Rewrite settings

Atomic-edit `.claude/settings.local.json`'s `env.HELIOGRAPH_AGENT_NAME` **and** `env.HINDSIGHT_AGENT_NAME` fields (both set to `<name>`, in one rewrite). Preserve all other settings (permissions, hooks, anything else under `env`).

Use the `${CLAUDE_PLUGIN_ROOT}/skills/switch-identity/switch_identity.sh` helper (this skill ships one). It uses `jq` to update the JSON in place via a temp file + rename, so the operation is crash-safe.

### 4. Report

Tell the user:

- Old identity → new identity
- Bank that will be used after restart
- **"Restart your Claude Code session for the change to take effect."** Surface this clearly — it's the easiest thing to forget.

## Invocation

```bash
${CLAUDE_PLUGIN_ROOT}/skills/switch-identity/switch_identity.sh <name>
```

Or `--list` to show eligible identities + their last-modified timestamps.

## Safety rules

- **One-line edit only.** Don't reformat or re-sort the JSON; preserve user comments and field order where possible.
- **Atomic write.** Write to a temp file, then `mv` over the original. A crash mid-write must not corrupt settings.
- **Refuse on missing role.** If the target identity doesn't hold `pm`, don't silently switch — it would break PM hooks that assume PM context.
- **Never modify `.claude/settings.json`.** Project-level settings (versioned, shared) stay untouched; only `.local.json` (user-local, gitignored) gets touched.

## See also

- **Birth:** `/birth <name>` — create a new identity.
- **Onboard:** `/onboard <name> pm` — grant the pm role to an existing identity if needed.
- **Memory:** the project's `heliograph-identities` auto-memory note tracks the current set.

## Out of scope

- **Per-shell ephemeral switching** (e.g. an env var for a one-off invocation). The settings.local.json approach is durable across restarts; transient switches are a future variant.
- **Multi-project switching** — switching identity in a different project's settings. Run the skill from that project's root.
