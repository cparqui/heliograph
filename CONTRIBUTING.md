# Contributing to heliograph

Heliograph is pre-1.0 and under active development. This document covers the
local development loop and the conventions the repo follows.

## Repo shape

This is a **single-plugin marketplace** repo:

- The repo root holds marketplace metadata (`.claude-plugin/marketplace.json`),
  docs, the `dev/` helper, and CI.
- `heliograph/` is **the plugin payload** — the only directory that ships and is
  cached as the installed plugin. At runtime its absolute path is
  `${CLAUDE_PLUGIN_ROOT}`.

Everything outside `heliograph/` is repo scaffolding the plugin consumer never
sees.

## Plugin internals conventions

- **Co-located scripts.** Each skill directory (`heliograph/skills/<name>/`) is
  self-contained: its `SKILL.md` plus the script(s) it invokes. A `SKILL.md`
  addresses its own script via `${CLAUDE_PLUGIN_ROOT}/skills/<name>/<script>`.
- **Shared helpers in `lib/`.** Only scripts used by more than one skill (or with
  no single owning skill) live in `heliograph/lib/`, addressed via
  `${CLAUDE_PLUGIN_ROOT}/lib/<script>`.
- **Scripts self-locate.** A running script finds its siblings relative to
  itself — `SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"` (Python:
  `Path(__file__).resolve().parent`). **Never** read `$CLAUDE_PLUGIN_ROOT` from a
  script's environment — when multiple plugins are installed it points at a
  *different* plugin. `${CLAUDE_PLUGIN_ROOT}` is reliable only via Claude Code's
  textual substitution inside component files (`SKILL.md`), not as a shell var.
- **Roles ship verbatim.** `heliograph/roles/*.yaml` are copied unchanged into a
  project at bootstrap; they carry no `{{substitution}}` tokens.
- **Templates are rendered.** Only files under `heliograph/templates/` are passed
  through `render.sh`'s `{{project_name}}` / `{{prefix}}` substitution at
  bootstrap.

## Local development loop

Install the plugin from this local clone (no GitHub round-trip):

```bash
./dev/install-local.sh
```

After editing plugin source, refresh the install:

```bash
./dev/install-local.sh --reinstall
```

Restart your Claude Code session for changes to take effect (the plugin is
loaded at session start).

To tear down:

```bash
./dev/install-local.sh --uninstall
```

## Validating manifests

```bash
claude plugin validate .                 # marketplace.json
claude plugin validate ./heliograph      # plugin.json
```

CI runs the same checks on every push (`.github/workflows/validate.yml`).

## Versioning

SemVer, `0.x` while the public surface (commands + dispatch envelope + role
schema + bootstrap contract) is still moving. `0.MINOR` for feature/behavior
changes, `0.MINOR.PATCH` for fixes. Promotion to `1.0.0` happens only when the
surface is declared stable.

## Commit style

Imperative mood, scope-prefixed (e.g. `skills: co-locate dispatch.sh`,
`manifest: bump to 0.1.1`).
