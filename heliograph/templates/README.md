# templates/ — rendered-at-bootstrap files (reserved)

Files in this directory are the **only** plugin files passed through
`render.sh`'s `{{project_name}}` / `{{prefix}}` / `{{prefix_upper}}` / `{{now}}`
substitution when `/heliograph` bootstraps a project. Everything else in the
plugin (skills, scripts, roles) ships and runs **verbatim**.

## Pending contents (design D4 §A — not yet authored)

The genericized templates are authored in the D4 genericization build task, by
reverse-genericizing parhelion's already-rendered root docs:

- `CLAUDE.md` — `# {{project_name}} — heliograph workspace`, etc.
- `AGENTS.md` — `# {{project_name}} workflow conventions`, etc.
- `gitignore-block` — the heliograph `.gitignore` fragment merged at bootstrap.
- `settings.json` — hook/env scaffold (env block per design D3 §2).

This directory is a reserved slot so the plugin layout matches design D1 §1; the
files above land here when D4's genericization pass runs.
