---
name: heliograph
description: 'Bootstrap or refresh the heliograph cross-repo workflow in a project directory. Sets up `.beads/` (br), the `.claude/` scaffolding (CLAUDE.md, AGENTS.md, roles/, skills/, hooks/, bin/), installs the Hindsight memory plugin, and runs the birth ceremony for the first PM identity. Trigger phrases: "/heliograph", "set up heliograph in <project>", "bootstrap the workflow", "init the supervisor workflow", "migrate this project to heliograph", "refresh heliograph".'
---

# Heliograph — workflow bootstrap (v1, design as of 2026-05-19)

This skill installs or refreshes the heliograph workflow in a target project directory. The workflow is identity-and-memory based: named identities hold capability-profile roles, accumulate per-(identity, project) memory in Hindsight banks, and operate under a 3-phase epic structure (design / build / deploy) with first-class gate tasks owned by the human.

This skill is **idempotent**: re-running on an already-configured project updates scaffolding and templates while preserving identities, the Hindsight banks, customizations in `.claude/overrides/`, and the br workspace's issue content.

## Arguments

| Flag | Required | Default | Description |
|---|---|---|---|
| `--target=<dir>` | no | cwd | Project root to bootstrap |
| `--prefix=<str>` | yes (new) | from existing `.beads/` if present | br issue ID prefix (e.g. `pl`, `at`, `dp`) |
| `--project-name=<str>` | yes (new) | derive from `--target` basename if absent | Used in CLAUDE.md, Hindsight bank IDs, dispatch context |
| `--no-birth` | no | false | Skip the first-PM birth ceremony. Use for partial refresh of existing project where PM already exists |
| `--starter={smoke-test\|build-heliograph\|none}` | no | `build-heliograph` | Which starter epic to file (smoke-test for clean projects, build-heliograph for the heliograph self-build starter, none to skip) |
| `--dry-run` | no | false | Print plan, no writes |

If `--prefix` or `--project-name` are missing for a new install, **AskUserQuestion** before continuing.

## Procedure

### Phase 1 — Detect

Run `${CLAUDE_PLUGIN_ROOT}/skills/heliograph/detect.sh --target=<target>`. Parse JSON output for:
- `git_repo: true|false`
- `beads_state: none|br|bd|unknown`
- `existing_prefix: <str>|null`
- `claude_dir: present|absent`
- `heliograph_installed: true|false`

Additionally check (not yet in detect.sh — add over time):
- Hindsight plugin installed? (`claude plugin list | grep hindsight-memory`)
- `.claude/agents/` contains any identity directories?
- `.claude/roles/` populated?

### Phase 2 — Plan

Build the action plan. Categories:

1. **Git init** if not already a repo.
2. **Beads setup**:
   - `none` → `br init --prefix <prefix>`
   - `br` matching prefix → adopt
   - `br` different prefix → AskUserQuestion to rewrite (via `rewrite_prefix.py`)
   - `bd` → AskUserQuestion to migrate (via `migrate_bd_to_br.sh`)
3. **Hindsight install** if not present: instruct the user to run
   `claude plugin marketplace add vectorize-io/hindsight && claude plugin install hindsight-memory`
   in their terminal (this is interactive; cannot be automated from within Claude Code).
4. **Hindsight config**: write `~/.hindsight/claude-code.json` with:
   ```json
   {
     "dynamicBankId": true,
     "dynamicBankGranularity": ["agent", "project"]
   }
   ```
   Skip if already present and matching.
5. **Render top-level files**:
   - `CLAUDE.md`, `AGENTS.md` (from templates with project-name substitution)
   - `.gitignore` (merge heliograph block if absent)
   - `.claude/settings.json` (with hook wiring; layer with overrides/)
6. **Render `.claude/roles/`**: write all 6 role yamls (pm, architect, product, engineer, reviewer, deployer). These ship with heliograph defaults; user can extend via `.claude/overrides/roles/`.
7. **Render `.claude/skills/`**: birth, plan-epic, dispatch, supervise, review, close-epic (each from heliograph templates).
8. **Render `.claude/hooks/`**: session-start, pre-dispatch, enforce-worktree, enforce-no-push, validate-completion.
9. **Render `.claude/bin/`**: `br` wrapper that injects `--actor` from `$HELIOGRAPH_AGENT_NAME`.
10. **Birth first PM identity** unless `--no-birth`:
    Invoke the `/birth` skill (via Skill tool) with role=pm.
    The first-PM birth has no existing PM to run it, so heliograph itself initiates the ceremony.
11. **File starter epic** if `--starter != none`:
    - `smoke-test`: 1 epic + 2 trivial tasks; one task per inner repo to verify the dispatch loop
    - `build-heliograph`: the heliograph self-build starter — the meta-epic for building out the v1 heliograph implementation

### Phase 3 — Confirm

Print the plan. If `--dry-run`, stop.

Otherwise AskUserQuestion: "Apply the plan? Approve / show step / cancel."

### Phase 4 — bd → br migration (only when `beads_state == bd`)

See `${CLAUDE_PLUGIN_ROOT}/lib/migrate_bd_to_br.sh`. Backup first, abort on count mismatch, never delete the backup on failure.

### Phase 5 — Execute

Run plan steps in order. After each: print `✓ <description>`. On failure: stop and report; do not continue.

### Phase 6 — Report

Show:
- `find .claude -maxdepth 3 -type f`
- `br ready`
- Hindsight server health (`hindsight-cli health` if available)
- Next steps: starter epic, first dispatch

## Safety rules

1. Never destroy data without backup (`.beads/` always backed up before destructive ops).
2. Confirm before overwriting user files (top-level CLAUDE.md, AGENTS.md, identity directories).
3. Migration aborts on count mismatch; backup preserved.
4. Dry-run always available.
5. Idempotent: same args + same target = same result.

## Layers and render order

When a file is rendered (e.g., a role yaml or a hook), heliograph composes from layers in this order; later layers win:

1. Heliograph default template (`${CLAUDE_PLUGIN_ROOT}/templates/<path>`)
2. Role yaml (only relevant for subagent files: `<id>-as-<role>.md` composes identity + role)
3. Per-identity files (`identity.md`, `roles.yaml`)
4. Per-project overrides (`.claude/overrides/<path>`)

For non-subagent files (CLAUDE.md, hooks, settings.json), only the default + overrides apply.

## When to use vs other skills

- Use **`/heliograph`** to bootstrap a new project, or to refresh templates / pick up upstream heliograph changes in an existing one.
- Use **`/birth`** to add a new identity or grant a role to an existing identity. NOT for the first PM (that's heliograph's job) but for every birth after.
- Use **`/plan`** to start work on a new feature/refactor/etc. NOT for bootstrap. (Previously named `/plan-epic`; renamed since all planning is in terms of epics.)
