# heliograph

**Identity-and-memory cross-repo agent workflow for Claude Code.**

Heliograph turns a Claude Code session into a project-manager-supervised workflow:
named identities hold capability-profile **roles**, accumulate per-(identity,
project) memory in [Hindsight](https://github.com/vectorize-io/hindsight) banks,
and operate under a 3-phase epic structure (**design → build → deploy**) with
first-class, human-owned **gate** tasks. Work is tracked in
[beads](https://github.com/) (`br`); background workers run as `claude -p`
subprocesses dispatched by the PM.

> **Status: pre-1.0 (`0.x`).** The workflow surface — slash commands, the
> dispatch envelope, and the role-yaml schema — is still moving. Pin to a commit
> if you need stability.

## What you get

Installing the plugin surfaces these slash commands:

| Command | What it does |
|---|---|
| `/heliograph` | Bootstrap or refresh the workflow in a project (`.beads/`, `.claude/` scaffolding, Hindsight install, first-PM birth). |
| `/birth` | Create a new named identity (with its own Hindsight bank). |
| `/onboard` | Grant a role to an existing identity. |
| `/dispatch` | Put a background worker on a leaf task. |
| `/supervise` | Read-only status dashboard (open gates, in-flight tasks). |
| `/close` | Close an epic or gate after its work is done. |
| `/switch-identity` | Switch the session's active identity. |
| `/plan` | Initiative planning — draft exec summaries, file design/build epics + gates. |

## Install

```bash
# 1. Add the marketplace
claude plugin marketplace add cparqui/heliograph

# 2. Install the plugin
claude plugin install heliograph@heliograph

# 3. In your project directory, bootstrap the workflow
#    (inside a Claude Code session)
/heliograph
```

Heliograph relies on the [Hindsight memory
plugin](https://github.com/vectorize-io/hindsight) for per-identity memory; the
`/heliograph` bootstrap will guide you through installing it if it isn't present.

## Layout

```
heliograph/                       (repo root — marketplace + meta)
├── .claude-plugin/marketplace.json
├── README.md  LICENSE  CHANGELOG.md  CONTRIBUTING.md
├── dev/install-local.sh          # file:// dev-loop helper
├── .github/workflows/            # manifest validation CI
└── heliograph/                   # ← THE PLUGIN  (== ${CLAUDE_PLUGIN_ROOT})
    ├── .claude-plugin/plugin.json
    ├── skills/<name>/            # each slash command + its co-located scripts
    ├── lib/                      # shared helpers (hindsight_admin.py, migrate_bd_to_br.sh)
    ├── roles/                    # role-yaml defaults (copied verbatim at bootstrap)
    └── templates/                # files rendered with {{substitution}} at bootstrap
```

Each skill directory is self-contained: its `SKILL.md` and the script(s) it
invokes live together and are addressed via `${CLAUDE_PLUGIN_ROOT}`. Only
genuinely shared helpers live in `lib/`.

## Local development

To iterate on the plugin without a GitHub round-trip, install it from a local
clone:

```bash
./dev/install-local.sh            # add this repo as a local marketplace + install
./dev/install-local.sh --reinstall  # pick up local edits
```

See [`CONTRIBUTING.md`](CONTRIBUTING.md) for the dev loop details.

## License

[MIT](LICENSE) © cparqui
