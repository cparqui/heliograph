# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/), and this project adheres to
[Semantic Versioning](https://semver.org/) (`0.x` while the workflow surface is
still moving).

## [Unreleased]

### Added
- Initial extraction of heliograph from in-tree `parhelion/.claude/skills/heliograph/`
  into a standalone Claude Code plugin marketplace repo.
- Single-plugin marketplace layout (`./heliograph` subdir) per design D1 §1.
- Co-located skill scripts (`skills/<name>/`) + shared `lib/` helpers; all
  plugin self-references use `${CLAUDE_PLUGIN_ROOT}`.
- `dev/install-local.sh` file:// dev-loop helper.
- Manifest-validation CI.

### Known gaps (tracked for follow-up build tasks)
- **Genericization (design D4) not yet applied.** The extracted scripts and
  skill prose still contain `parhelion`-specific values and the in-tree
  `META_REPO` discovery hack; the `project_slug`/`project_root`/URL-resolver
  shared helpers and the `HELIOGRAPH_AGENT_NAME` identity-variable rename are not
  yet implemented. The plugin bootstraps the project it was extracted from but is
  not yet a clean generic consumer.
- **`templates/` contents not yet authored.** The genericized `CLAUDE.md` /
  `AGENTS.md` / `settings.json` / `.gitignore` templates (design D4 §A) are
  pending; the directory is a reserved slot.

## [0.1.0] — unreleased

First tagged release (pending). See the Unreleased section above.
