# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/), and this project adheres to
[Semantic Versioning](https://semver.org/) (`0.x` while the workflow surface is
still moving).

## [Unreleased]

## [0.1.0] — 2026-06-03

First tagged release: public-source install from `cparqui/heliograph`
(`claude plugin marketplace add cparqui/heliograph` +
`claude plugin install heliograph@heliograph`). Surfaces all eight skills
(`/heliograph`, `/birth`, `/dispatch`, `/supervise`, `/close`, `/onboard`,
`/switch-identity`, `/plan`).

### Added
- Initial extraction of heliograph from in-tree `parhelion/.claude/skills/heliograph/`
  into a standalone Claude Code plugin marketplace repo.
- Single-plugin marketplace layout (`./heliograph` subdir) per design D1 §1.
- Co-located skill scripts (`skills/<name>/`) + shared `lib/` helpers; all
  plugin self-references use `${CLAUDE_PLUGIN_ROOT}`.
- `dev/install-local.sh` file:// dev-loop helper.
- Manifest-validation CI.
- **Genericization pass (design D4) applied.** The plugin is now project-agnostic:
  - Shared `lib/project.{sh,py}` helpers — `project_slug` (mirrors Hindsight's
    worktree-resolving `_resolve_project_name` exactly, so banks never orphan),
    `project_root` (worktree-safe; replaces `git rev-parse --show-toplevel`), and
    a single `hindsight_api_url` resolver (env → `~/.hindsight/claude-code.json`
    → `http://localhost:17006`). One slug authority for the whole plugin (D3 §1/§2.1/§3.3).
  - `dispatch.sh` no longer climbs `$SCRIPT_DIR/../../../..` for the meta-repo
    (broke under the plugin cache) — it derives it via `project_root` from cwd,
    keeping the `HELIOGRAPH_META_REPO` escape hatch. The bank slug is computed
    from the launch cwd (`META_REPO`), per D3 OQ4.
  - All hardcoded `::parhelion` / `"parhelion"` defaults replaced with the
    runtime slug; `localhost:17006` lives in exactly one resolver (sh+py twin).
  - **`HELIOGRAPH_AGENT_NAME` is the canonical identity var** (D3 §2). Scripts
    read it (with a one-release `HINDSIGHT_AGENT_NAME` fallback); `/dispatch`,
    `/switch-identity`, and bootstrap write **both** keys (canonical + derived
    `HINDSIGHT_AGENT_NAME`, same value) so Hindsight bank scoping is unchanged.
  - Skill prose (`birth`, `plan`, `switch-identity`, `dispatch`, `heliograph`)
    is project-agnostic; identity-tracking note convention is now
    `heliograph-identities` (was project-named).
- **`templates/CLAUDE.md` + `templates/AGENTS.md` authored** (design D4 §A) —
  reverse-genericized into `{{project_name}}` / `{{prefix}}` form, develop-in-place
  meta dropped, host-absolute memory-index path replaced with a generic pointer
  (§E). `settings.json` / `.gitignore` templates remain pending.
