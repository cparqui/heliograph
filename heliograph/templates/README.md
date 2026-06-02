# templates/ — rendered-at-bootstrap files

Files in this directory are the **only** plugin files passed through
`render.sh`'s `{{project_name}}` / `{{prefix}}` / `{{prefix_upper}}` / `{{now}}`
substitution when `/heliograph` bootstraps a project. Everything else in the
plugin (skills, scripts, roles, lib) ships and runs **verbatim** — see design D1
§8 for the ship-mechanism split.

## Contents

- `CLAUDE.md` — PM-side entry point. `# {{project_name}} — heliograph workspace`, etc.
- `AGENTS.md` — workflow conventions. `# {{project_name}} workflow conventions`, etc.

Both are genericized so they carry no project-specific literal — only
`{{project_name}}` / `{{prefix}}` tokens the bootstrap substitutes. The identity
contract reads `HELIOGRAPH_AGENT_NAME` (canonical), exported to
`HINDSIGHT_AGENT_NAME` for Hindsight; the bank's project slug is derived at
runtime (see `lib/project.sh`), never baked into the doc.

## Pending (not yet authored — see design D4 §A / §F)

- `gitignore-block` — the heliograph `.gitignore` fragment merged at bootstrap.
- `settings.json` — hook/env scaffold (env block per design D3 §2).
