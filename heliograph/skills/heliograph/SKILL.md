---
name: heliograph
description: 'Bootstrap or refresh the heliograph cross-repo workflow in a project directory. Sets up `.beads/` (br), the project-local `.claude/` state (CLAUDE.md, AGENTS.md, roles/, settings.local.json, overrides/), probes for the Hindsight memory plugin, and runs the birth ceremony for the first PM identity. Trigger phrases: "/heliograph", "set up heliograph in <project>", "bootstrap the workflow", "init the supervisor workflow", "migrate this project to heliograph", "refresh heliograph".'
---

# Heliograph — workflow bootstrap (plugin install, v0.1)

This skill installs or refreshes the heliograph workflow in a target project directory. The workflow is identity-and-memory based: named identities hold capability-profile roles, accumulate per-(identity, project) memory in Hindsight banks, and operate under a 3-phase epic structure (design / build / deploy) with first-class gate tasks owned by the human.

**You are already inside the installed plugin.** `/heliograph` ships *with* the heliograph plugin, so the plugin is present the moment this command is invokable. Its job is therefore **only to scaffold project-local state** — it never installs the plugin and never renders the plugin's own runtime (skills, scripts, hooks) into the project. The hybrid file boundary is locked (design D1 §8, D2 C1/C2):

- **Plugin owns runtime** (shipped, addressed via `${CLAUDE_PLUGIN_ROOT}`): skills + their co-located scripts, shared `lib/`, role-yaml defaults, top-level doc templates. Heliograph ships **no hooks and no MCP server** in v1 (design D3 §4/§5); Hindsight's own four hooks are the only hooks in play.
- **Project owns state** (written by this skill): `.beads/`, `CLAUDE.md`, `AGENTS.md`, `.claude/roles/` (verbatim copies), `.claude/agents/<id>/`, `.claude/settings.local.json`, `.claude/overrides/`, the `.gitignore` heliograph block.

This skill is **idempotent**: re-running on an already-configured project updates scaffolding and templates while preserving identities, the Hindsight banks, `settings.local.json` identity/permissions, customizations in `.claude/overrides/`, and the br workspace's issue content.

## Arguments

| Flag | Required | Default | Description |
|---|---|---|---|
| `--target=<dir>` | no | cwd | Project root to bootstrap |
| `--prefix=<str>` | yes (new) | from existing `.beads/` if present | br issue ID prefix (e.g. `pl`, `at`, `dp`) |
| `--project-name=<str>` | yes (new) | derive from `--target` basename if absent | Used in CLAUDE.md/AGENTS.md substitution |
| `--no-birth` | no | false | Skip the first-PM birth ceremony. Use for partial refresh of an existing project where the PM already exists |
| `--starter={smoke-test\|dev-workflow\|none}` | no | `smoke-test` | Which starter epic to file: `smoke-test` (throwaway loop-proof for a clean project), `dev-workflow` (a real "getting started" initiative skeleton), or `none` |
| `--dry-run` | no | false | Print plan, no writes |

If `--prefix` or `--project-name` are missing for a new install, **AskUserQuestion** before continuing.

The plugin self-references below use `${CLAUDE_PLUGIN_ROOT}` (the installed plugin root). Each script self-locates its siblings via `${BASH_SOURCE[0]}`; only the skill→first-script hop uses `${CLAUDE_PLUGIN_ROOT}` (design D3 §3).

## Procedure

### Phase 1 — Detect

Run `${CLAUDE_PLUGIN_ROOT}/skills/heliograph/detect.sh --target=<target>`. Parse JSON output for:
- `git_repo: true|false`
- `beads_state: none|br|bd|unknown`
- `existing_prefix: <str>|null`
- `claude_dir: present|absent`
- `heliograph_installed: true|false`

Additionally check:
- **Hindsight plugin present?** `claude plugin list | grep hindsight-memory` (best-effort; tolerate non-zero exit). Absence is a **warning, not a hard stop** — Hindsight is required for memory but not for the br/dispatch loop.
- **Hindsight server reachable?** best-effort GET against the Hindsight health endpoint (URL resolved per D3 §2.1; default `http://localhost:17006`).
- `.claude/agents/` contains any identity directories?

### Phase 2 — Plan

Build the action plan (project-local only). Categories:

1. **Git init** if not already a repo.
2. **Beads setup**:
   - `none` → `br init --prefix <prefix>`
   - `br` matching prefix → adopt
   - `br` different prefix → AskUserQuestion to rewrite (via `${CLAUDE_PLUGIN_ROOT}/skills/heliograph/rewrite_prefix.py`)
   - `bd` → AskUserQuestion to migrate (via `${CLAUDE_PLUGIN_ROOT}/lib/migrate_bd_to_br.sh`)
3. **Hindsight probe** (Phase 1). If the plugin is absent, print the install hint and continue:
   ```
   claude plugin marketplace add vectorize-io/hindsight
   claude plugin install hindsight-memory
   ```
   (This is interactive and cannot be driven from inside a session.)
4. **Hindsight config**: write `~/.hindsight/claude-code.json` if absent/mismatched:
   ```json
   { "dynamicBankId": true, "dynamicBankGranularity": ["agent", "project"] }
   ```
5. **Render top-level docs** from plugin templates with `{{project_name}}`/`{{prefix}}` substitution → project root, via `${CLAUDE_PLUGIN_ROOT}/skills/heliograph/render.sh`:
   - `CLAUDE.md` ← `${CLAUDE_PLUGIN_ROOT}/templates/CLAUDE.md`
   - `AGENTS.md` ← `${CLAUDE_PLUGIN_ROOT}/templates/AGENTS.md`
   Confirm-on-diff: if a target exists and differs, `render.sh` exits 3 and prints the diff — show it and require confirmation before overwriting.
6. **Merge `.gitignore` heliograph block**: ensure the block from `${CLAUDE_PLUGIN_ROOT}/templates/gitignore-block` is present between its `BEGIN heliograph`/`END heliograph` markers. If the markers exist, replace the content between them; otherwise append the block. Never touch lines outside the markers.
7. **Copy role-yaml defaults verbatim** → `.claude/roles/<role>.yaml`: copy every `${CLAUDE_PLUGIN_ROOT}/roles/*.yaml` (and `roles/_deferred/`) into the project. Role yamls carry no `{{substitution}}` (design D1 §5), so they are copied, not rendered. `dispatch.sh` reads these from the **project** `.claude/roles/` at dispatch time, so they must exist there. Existing project role files are overwritten only with confirm-on-diff; `.claude/overrides/roles/<role>.yaml` is the user's layer-4 customization and is never touched.
8. **Write/patch `.claude/settings.local.json`** (D3 §2 env contract): if absent, seed from `${CLAUDE_PLUGIN_ROOT}/templates/settings.json` (the `__PM_IDENTITY__` placeholders are filled by birth, step 10). If present, **only add missing keys** — never overwrite an existing `HELIOGRAPH_AGENT_NAME`/`HINDSIGHT_AGENT_NAME` or user-added permissions. The two identity keys are always written to the **same** value (canonical + derived export for Hindsight).
9. **Create `.claude/overrides/` skeleton**: empty `overrides/roles/` (and `overrides/` root) for the project's layer-4 customizations. Never overwrite existing override files.
10. **Birth first PM + onboard** unless `--no-birth` (A.3 below).
11. **File starter epic** if `--starter != none`:
    `${CLAUDE_PLUGIN_ROOT}/skills/file-initiative/file_starter.sh --target=<target> --starter=<starter> --prefix=<prefix> --project-name=<name>`.

**NOT done by this skill** (plugin-owned, shipped not rendered — design D2 A.2):
- Rendering `.claude/skills/` — the seven+one skills ship top-level in the plugin and surface as slash commands directly.
- Rendering `.claude/hooks/` — zero heliograph hooks in v1 (D3 §4); the `br --actor` injection is in-script logic, not a hook or a `bin/` wrapper.
- Rendering a `.claude/bin/br` wrapper — same reason.

### Phase 2.5 — First-PM birth + onboard (step 10 detail)

The first PM is born from a generic seed session with no prior identity, so heliograph itself drives the ceremony. `/birth` is identity-only; role-granting is a separate `/onboard`:

```
1. invoke /birth <pm-name>          # Skill tool; creates identity.md + Hindsight bank, no role
2. invoke /onboard <pm-name> pm     # Skill tool; appends pm role to roles.yaml
3. patch .claude/settings.local.json → env.HELIOGRAPH_AGENT_NAME = <pm-name>
                                       AND env.HINDSIGHT_AGENT_NAME = <pm-name>  (same value)
4. instruct: "restart (claude -r) to bind as <pm-name>"
```

**Session-restart caveat (must be surfaced in the report).** The identity env vars only take effect on the next session, so the just-born PM's memory bank is not active in the bootstrap session. `--no-birth` falls back to explicit hand-off: scaffold only, then print the `/birth <name>` + `/onboard <name> pm` commands.

### Phase 3 — Confirm

Print the plan. If `--dry-run`, stop. Otherwise AskUserQuestion: "Apply the plan? Approve / show step / cancel."

### Phase 4 — bd → br migration (only when `beads_state == bd`)

See `${CLAUDE_PLUGIN_ROOT}/lib/migrate_bd_to_br.sh`. Backup first, abort on count mismatch, never delete the backup on failure.

### Phase 5 — Execute

Run plan steps in order. After each: print `✓ <description>`. On failure: stop and report; do not continue.

### Phase 6 — Report

Show:
- `find .claude -maxdepth 3 -type f`
- `br ready`
- Hindsight server health (best-effort)
- The **session-restart caveat** if a birth happened
- Next steps: starter epic, first dispatch

## Idempotency + safety rules

1. Never destroy data without backup (`.beads/` always backed up before destructive ops).
2. Identity dirs, Hindsight banks, `.beads/` content, `.claude/overrides/` → never touched on re-run.
3. `settings.local.json` → only **add missing** keys; never overwrite an existing identity binding or user permissions.
4. `CLAUDE.md`/`AGENTS.md` and copied role yamls → re-render/re-copy from the current plugin version with **confirm-on-diff** (no three-way merge against user edits in v0.1; users who hand-edit reconcile manually).
5. Starter epic → skip if any epic already exists for the project.
6. Migration aborts on count mismatch; backup preserved.
7. Dry-run always available; idempotent (same args + same target = same result).

## Layers and render order

When a project-local file is produced, heliograph composes from layers in this order; later layers win:

1. Heliograph default (`${CLAUDE_PLUGIN_ROOT}/templates/<path>` for rendered docs, `${CLAUDE_PLUGIN_ROOT}/roles/<role>.yaml` for verbatim role copies)
2. Per-identity files (`.claude/agents/<name>/{identity.md,roles.yaml}`) — relevant only to identities, not to docs/roles
3. Per-project override (`.claude/overrides/<mirror-path>`)

## When to use vs other skills

- Use **`/heliograph`** to bootstrap a new project, or to refresh templates / pick up upstream heliograph changes in an existing one.
- Use **`/birth`** to add a new identity or grant a role to an existing identity. NOT for the first PM (that's heliograph's job) but for every birth after.
- Plan a new initiative with built-in **plan mode** (`/plan`) to draft it, then **`/file-initiative`** to materialize the approved plan into br epics + gate tasks. NOT for bootstrap.
