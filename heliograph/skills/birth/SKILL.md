---
name: birth
description: 'Birth a new identity (a persistent named being with a Hindsight bank) in the heliograph workflow. Identity-only ceremony — does NOT grant a role. Run when the PM needs a new named identity to absorb work; granting that identity a role is a separate `/onboard` step. Trigger phrases: "/birth", "/birth <name>", "birth a new identity", "we need a new identity for X".'
---

# Birth — identity creation ceremony

This skill creates a new **identity**: a persistent named being with a Hindsight bank, a `identity.md` file with backstory, and an empty `roles.yaml`. It does NOT grant any role. Granting a role to the identity is done separately via `/onboard <name> <role>`.

**Authoritative spec:** `designs/heliograph-v1/birth-and-onboard.md`. Read that first if anything here is unclear.

## When to invoke

- A capability gap exists and the PM wants a fresh identity to absorb the work (rather than stacking another role on an existing identity).
- The user explicitly asks: "birth a new identity" / "/birth".

## When NOT to invoke

- The capability gap is a *role* gap, not an *identity* gap, and an existing identity is a reasonable fit — use `/onboard <existing-name> <role>` instead.
- The work is one-off and doesn't justify a new persistent being — handle inline with PM judgment.

## What this ceremony produces

- `.claude/agents/<name>/identity.md` — Who I am / Backstory / Roles (empty) / How I work (general).
- `.claude/agents/<name>/roles.yaml` — `roles: []`.
- Hindsight bank `<name>::<project>` — seeded with identity-level mission + disposition. **No directives** are created at birth (unless the PM explicitly proposes IDENTITY-level directives, which is rare).
- A commit recording the new identity files.

**What it does NOT produce:**
- A role grant — that's `/onboard`.
- Role directives in the bank — those live in the role yaml and inject at dispatch time.
- A rendered subagent file — workers are `claude -p` subprocesses, not Agent-tool subagents.

## Procedure

### 1. Choose name

Run `${CLAUDE_PLUGIN_ROOT}/skills/birth/genname.py -n 5 --check-collision .claude/agents/` to get 5 candidate `{adj}-{noun}` names. Present them in the proposal and let the user pick (or override with a custom name).

### 2. Draft proposal

PM composes a single proposal containing:

- **Selected name** (with the other 4 as alternates)
- **identity.md** — drafted per the template below. PM imagines a backstory consistent with the project's tone and the kind of work the identity is being born to do. Backstory should feel like a character, not a job description.
- **Hindsight bank config:**
  - `bank_id`: `<name>::<project>` — `<name>` from `HELIOGRAPH_AGENT_NAME` (which heliograph exports to `HINDSIGHT_AGENT_NAME` for Hindsight); `<project>` is the project slug (the worktree-resolving git-common-dir basename — the same rule Hindsight derives, see D3 §1).
  - `reflect_mission`: "I am `<name>`. [Backstory in one paragraph, identity-shaped — NO role-tie.]"
  - `retain_mission`: "Focus on: [identity-shaped patterns — what THIS identity tends to notice, regardless of role]."
  - `observations_mission`: same as `retain_mission` by default.
  - `disposition`: baseline (skepticism / literalism / empathy 1–5). Suggested by PM judgment from the backstory; user can override.
- **Identity-level directives** (rare): only if the backstory implies something true regardless of role (e.g. "always asks 'why' before 'how'"). Most identities have NONE at birth.
- **Triggering context** — which task / capability gap is prompting this (if applicable).

#### identity.md template

```markdown
# <name>

## Who I am

[2–4 sentences of voice + values + working style. Identity-shaped, not role-shaped.]

## Backstory

[1 paragraph: where I came from, what I care about, what shaped me. Narrative
texture — feels like a character. Primes the Hindsight bank's mission.]

## Roles I hold

See `roles.yaml`. Role-specific behaviors are loaded by `/dispatch` from
`.claude/roles/<role>.yaml`, not from this file or my Hindsight bank.

## How I work (general)

- [3–5 bullets of role-agnostic working style — communication preferences,
  commit discipline, what I notice, etc.]
```

The Backstory section is the soul of this ceremony. Don't skip it. Don't make it dry. Don't reference roles ("an engineer who...") — describe a person.

### 3. AskUserQuestion — single one-shot prompt

Present the full proposal. Options:

- Approve as drafted (recommended)
- Pick a different name from the alternates
- Edit (user provides changes to name, backstory, mission, disposition, etc.)
- Cancel

### 4. On approve, execute in order

All Hindsight calls go through `${CLAUDE_PLUGIN_ROOT}/lib/hindsight_admin.py` (REST wrapper; the plugin's MCP surface doesn't include bank-admin):

a. `mkdir -p .claude/agents/<name>`.
b. Write `.claude/agents/<name>/identity.md` (the approved content).
c. Write `.claude/agents/<name>/roles.yaml`:
   ```yaml
   roles: []
   ```
d. Create Hindsight bank:
   ```
   ${CLAUDE_PLUGIN_ROOT}/lib/hindsight_admin.py create-bank "<name>::<project>" \
     --name=<name> \
     --reflect-mission='<reflect_mission>' \
     --retain-mission='<retain_mission>' \
     --observations-mission='<observations_mission>'
   ```
e. Set disposition:
   ```
   ${CLAUDE_PLUGIN_ROOT}/lib/hindsight_admin.py set-config "<name>::<project>" \
     --skepticism=N --literalism=N --empathy=N
   ```
f. **(Optional)** For each IDENTITY-level directive approved (usually none):
   ```
   ${CLAUDE_PLUGIN_ROOT}/lib/hindsight_admin.py create-directive "<name>::<project>" \
     --name=<directive.name> --content='<directive.content>'
   ```
   Skip this step entirely for the common case.
g. If a triggering task is in context, post a br comment noting the birth:
   ```
   br comments add <task-id> --actor <pm-identity> \
     --message "Birthed identity <name>. Next step: /onboard <name> <role>."
   ```
h. Commit the new files (PM commits in the meta-repo; this is a coordination artifact, not inner-repo code):
   ```
   git add .claude/agents/<name>/
   git commit -m "birth: <name> (identity-only)"
   ```

### 5. Report

Show the user:
- Name + bank_id + paths
- The fact that the identity has NO roles yet — next step is `/onboard <name> <role>` if a role grant is needed before dispatch.
- Memory note: the project's `heliograph-identities` auto-memory note should be updated (PM follows up via auto-memory).

## Safety rules

- **Never overwrite an existing identity directory.** If a name collides, re-run `genname.py` for fresh candidates.
- **Always pass through user approval.** This is a deliberate ceremony, not a silent provisioning.
- **Verify Hindsight is reachable** before any filesystem state is written:
  ```
  ${CLAUDE_PLUGIN_ROOT}/lib/hindsight_admin.py ping
  ```
  If the server is down, abort with a clear error. Partial creation (files exist but no bank, or vice versa) is worse than none.
- **Never birth multiple identities in one ceremony.** One-at-a-time keeps the ceremony deliberate.
- **No role grant in this skill.** If the user asks "birth a new engineer", explain: this skill creates the identity; `/onboard <name> engineer` is the second step. (Or implement a `--then-onboard <role>` convenience flag in a future iteration — out of scope for v1.)

## First PM birth — special case

The very first PM identity is born from a generic seed session (no prior identity exists). After birth, update `.claude/settings.local.json`'s `env.HELIOGRAPH_AGENT_NAME` (and the derived `env.HINDSIGHT_AGENT_NAME`, same value) to the new PM name — `/switch-identity` writes both atomically — then **immediately** `/onboard <pm-name> pm` to grant the PM role. Future sessions in this project will bind to that identity.

## Out of scope (deferred)

- **`--then-onboard <role>`** convenience flag — combine birth + first onboard. Not v1.
- **Role revocation** — see `/onboard` for any role lifecycle once we design it.
- **Identity retirement** — ~30-day-unused identities go dormant. Implement when first needed.
- **Multi-project identities** — same identity in multiple projects (one bank per project). Possible in the bank-id model (`<name>::<project>`); ceremony for "add this identity to project X" is a future variant.

## See also

- **Onboard:** `/onboard <name> <role>` — the second ceremony, grants role to existing identity.
- **Dispatch:** `/dispatch <task-id>` — uses identity + role to launch a worker subprocess.
- **Design doc:** `designs/heliograph-v1/birth-and-onboard.md`.
- **Role yamls:** `.claude/roles/{pm,architect,engineer,researcher,integrator,devops}.yaml`.
