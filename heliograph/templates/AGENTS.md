# {{project_name}} workflow conventions

Authoritative for every agent in this project — PM, architect, engineer, researcher, integrator, devops. Worker identities read this at session start (via their bank's directives + the dispatch envelope's references). See `CLAUDE.md` for the PM-side entry point.

## br as source of truth

All work tracked in `.beads/` via `br` (beads_rust). Issue prefix: `{{prefix}}`. Wire protocol: `.beads/issues.jsonl` (committed); `.beads/beads.db` is local cache.

**Single store of record.** The meta-repo `.beads/` store is the only br store across the workspace. Inner repos carry **no local `.beads/`** — `br` auto-discovers this store by walking up the directory tree, so commands work unchanged from inside any inner repo. The store may be **prefix-mixed**: `{{prefix}}-*` for orchestration (initiative epics, gates, PM tasks); inner-repo code work may keep its own prefix so existing IDs, branch names, and references stay valid. Never `br init` an inner repo — that re-creates a divergent store. Rationale: code repos stay focused and clean; all task management, research, and design notes live in the meta-repo.

```bash
br ready                                  # available, unblocked work
br show {{prefix}}-XXX                     # inspect
br update {{prefix}}-XXX --status in_progress     # claim
br comments add {{prefix}}-XXX --actor <name> --message "..."
br update {{prefix}}-XXX --status ready_for_merge --actor <name>   # engineer hand-off
br close {{prefix}}-XXX --actor <name> --reason "..."
br sync --flush-only                      # DB → JSONL
```

br never runs git itself. Commit `.beads/issues.jsonl` after mutations.

## Identity attribution

Each identity (e.g. `felix-raven`, `swift-otter`) appears differently across systems:

| System | Identifier | Mechanism |
|---|---|---|
| Hindsight memory | identity | bank `<name>::{{project_name}}` — identity from `HELIOGRAPH_AGENT_NAME` (exported to `HINDSIGHT_AGENT_NAME`), project from the runtime slug |
| Git author/committer | human user | normal git config; **no override** |
| Git annotation | identity | commit trailer `Agent: <name>` |
| br --actor | identity OR role | `--actor=<name>` for identity-level audit, `--actor=<role>` when role context matters more |
| br task assignee | identity | PM assigns at dispatch |
| br gate assignee | user | gates always assigned to the human user |

External git history reads as human-authored. Trace agent contributions with `git log --grep "Agent: <name>"`.

The identity propagates to dispatched workers via `claude -p --settings '{"env":{"HELIOGRAPH_AGENT_NAME":"<worker>","HINDSIGHT_AGENT_NAME":"<worker>"}}'` — the canonical var plus its derived export, kept equal.

## Initiative shape — 4 phases, 3 canonical gates

An **initiative** is a coherent user intent that spans multiple epics. Each phase is its own epic:

```
PHASE 1  PLANNING    (pre-epic)             → gate:plan-to-design
PHASE 2  DESIGN      (design epic)          → gate:design-to-build
PHASE 3  BUILD       (build epic(s))        → gate:build-to-deploy
PHASE 4  DEPLOY      (deploy epic(s))       (no closing gate; epic close)
```

Each gate bundles a deliverable + the proposed forward plan for the next phase. Approval authorizes both.

Initiative membership encoded by `initiative:<slug>` label on all related epics + tasks + gates. No br super-parent above epics; folder convention is `designs/<initiative-slug>/` and `notes/<initiative-slug>/`.

## Roles (MVP)

| Role | Phase | What they do |
|---|---|---|
| **pm** | all | Coordinates: chats with user, files epics + tasks + gates, dispatches workers, supervises, manages births. Edits meta-repo coordination artifacts (no inner-repo code). |
| **architect** | design | Authors complete technical designs (`<topic>-tdd.md`). |
| **engineer** | build | Implements task-scoped code in a single repo, in a worktree on a per-task branch. |
| **integrator** | build → deploy hand-off | Reviews + tests + merges task branches. Talks directly to engineers via br comments + status. Opens the epic → main PR. |
| **researcher** | experiment charter | Drafts an experiment series' charter (goals.yaml, protected scorer + tests, charter note) and stops at `gate:charter`. Never runs the experiment. |
| **devops** | deploy | Everything after "code is ready": PR merge, env updates, CI/CD, monitoring. |

**Deferred:** `product` (the user is the voice for v1).

**Concurrency: 1 task per (identity, role).** A single identity may hold + act in multiple roles, but not two tasks of the same role simultaneously. Soft-enforced at `/dispatch`.

## Three design-doc classes per initiative

Within `designs/<initiative-slug>/`:

| File | Owner | Lifetime |
|---|---|---|
| `<topic>.md` — **executive summary** | PM (with user) | **Durable** — updates across the whole initiative life |
| `<topic>-tdd.md` — technical design | architect | Living during design epic; frozen-ish after sign-off |
| `<topic>-pdd.md` — product design *(when product role exists; deferred)* | product | Same as TDD |

The exec summary is the singular durable contract for the initiative. Every downstream epic references it. The `design` field on br tasks is **free-form and multi-link** — a build epic typically links both `<topic>.md` (exec summary) and `<topic>-tdd.md` (TDD).

**Leaf-task `design` field = the definition-of-done contract** the worker accepts.

## Task tree convention

- **Epics** are the human↔AI interface. Above the epic line = human-co-managed; below = machine-managed (with gate exception).
- **Tasks** form a tree under epics. PM may break tasks into subtasks for planning/grouping.
- **Leaf tasks** (where actual work happens) are scoped to a single repo. Multi-repo work = a dummy parent with per-repo children.
- All br tracking lives at the **meta-repo level**.

## Branch + worktree convention

| | |
|---|---|
| **Epic branch** | `epic/<epic_id>` (off `main`, one per repo per build epic). |
| **Task branch** | `agent-<name>/task-<task_id>` (off epic branch; engineer-owned). |
| **Worktree path** | `<meta-repo>/.worktrees/<repo-slug>/<task_id>/`. Centralized. |
| **Worktree existence** | Only for **dispatched code leaf tasks**. Design/planning tasks and PM inline meta-repo edits work on the main checkout. |
| **Lifecycle** | PM/`/dispatch` creates worktree + task branch at dispatch time; integrator removes worktree + deletes task branch after merging task → epic. |
| **Rebase policy** | Manual. Integrator may request rebase by transitioning task back to in_progress with a `revise: rebase` comment. |
| **Push policy** | Engineers do NOT push. Integrator pushes the epic branch when ready (or just before opening the PR). |

## Gate tasks

Gates are first-class br tasks: `type: gate`, `gate:<slug>` label, assignee = user.

- **Closure = approval.** Close with `--reason "approved: <note>"` (or just `approved:`). Bare close also counts as approval.
- **Revision = close with `revise:` reason.** PM refiles a fresh gate with the updated artifact (no reopen — each iteration is a new task for clean audit).
- **No `in_progress` status for gates.** Open → closed, binary.

### Canonical between-phase gates

| Gate | Bundles |
|---|---|
| `gate:plan-to-design` | Exec summary + proposed design epic |
| `gate:design-to-build` | TDD (+PDD when applicable) + proposed build epic(s) |
| `gate:build-to-deploy` | PR + proposed deploy epic(s) |

### Document-update + ad-hoc gates

- `gate:exec-summary-update`, `gate:tdd-update`, etc. for material post-sign-off changes.
- Ad-hoc mid-epic gates: any `gate:<slug>` PM judges useful (e.g. `gate:rollout-window`, `gate:test-strategy`).

## Task lifecycle by category

| Task category | Lifecycle | Closed by |
|---|---|---|
| **Dispatched code task** (engineer) | `open → in_progress → ready_for_merge → closed` | Integrator (after merge) |
| **Dispatched code task** (architect / devops, no integrator step) | `open → in_progress → closed` | The worker on completion. |
| **PM-doable coordination task** (meta-repo edits — yamls, docs, br state) | `open → in_progress → closed` | PM (directly, no integrator review). |
| **Gate task** | `open → closed` | User (or PM for ad-hoc gates with informal approval). |
| **Blocked task** | `... → blocked → in_progress → ...` (un-blocks when issue resolves) | Whoever is unblocking. |

The PM-doable vs dispatched distinction is by what the task edits:
- **PM-doable:** only meta-repo coordination artifacts (CLAUDE.md, AGENTS.md, `designs/`, `notes/`, `.claude/`, br state).
- **Dispatched:** anything that touches inner-repo code, or needs worktree isolation, or benefits from integrator review.

When in doubt, the PM's directive `no-code-edits` is the test: if it forbids the edit, the task is dispatched.

## Dispatch protocol (PM → worker subprocess)

Workers run as separate `claude -p` subprocesses, not Agent-tool subagents. Per-worker env is injected via `--settings`:

```bash
claude -p "$ENVELOPE" \
  --settings '{"env":{"HELIOGRAPH_AGENT_NAME":"<worker>","HINDSIGHT_AGENT_NAME":"<worker>"}}' \
  --allowedTools "$TOOLS" \
  --output-format text \
  > .claude/dispatch-logs/<DISPATCH_ID>-<WORKER>-<TASK>.log 2>&1
```

The envelope is a 3-section prompt: YAML header (11 fields including `WORKER`, `ROLE`, `TASK_ID`, `EPIC_ID`, `INITIATIVE`, `REPO_SLUG`, `WORKTREE`, `TASK_BRANCH`, `EPIC_BRANCH`, `ACTION`, `DISPATCH_ID`), Markdown body (DoD contract, references, persistence + status conventions, role-specific reminders), closing instruction.

## Engineer ↔ integrator dialogue

After engineer transitions a task to `ready_for_merge`:

1. **Integrator reviews** diff + CI; does ad-hoc smoke testing on UI/behavior changes.
2. **If changes needed:** integrator posts a `revise:` comment, transitions task back to `in_progress`, re-dispatches engineer (via `/dispatch`, which detects `ACTION=revise`).
3. **If approved:** integrator merges task branch → epic branch, removes worktree, deletes task branch, closes the task.

The dialogue persists in br comments (`--actor=<identity-name>` — always the identity, never the role); no PM/user relay needed. PM sees the dialogue by reading the same comments.

## Worker rules (all roles, where applicable)

- **Operate inside your assigned WORKTREE** when one is provided. Engineers don't edit outside it.
- **Commit messages:** imperative-mood, scope-prefixed. Include `Agent: <your-name>` trailer for audit.
- **Do not push** unless your role explicitly says you may (integrator pushes epic branch; devops pushes merged main).
- **Do not file new br tasks** during your work. Surface follow-ups as br comments on your task; PM decides whether to file. Exception: a worker may file a `type: gate` task when blocked on a human decision, then set their own task `status=blocked`.
- **Status transitions:** see Task lifecycle by category above.

## Worker dispatch logs

All dispatch outputs land in `.claude/dispatch-logs/<DISPATCH_ID>-<WORKER>-<TASK>.log`. Centralized, timestamped, easy to find via `ls -t`. Not git-tracked (`.gitignore` excludes).

## Non-interactive shell

Always use explicit non-interactive flags. Shell builtins may be aliased to interactive mode.

```bash
cp -f source dest        rm -f file       rm -rf dir
mv -f source dest        apt-get -y       ssh -o BatchMode=yes
```

## Filename conventions

Lowercase for project-owned artifacts (`roles.yaml`, `identity.md`, `<topic>-tdd.md`). Uppercase reserved for external-tool conventions: `CLAUDE.md`, `AGENTS.md`, `README.md`, `LICENSE`. Document-type abbreviations stay uppercase in prose ("the TDD") — only filenames are lowercase.

## Pointers

- PM entry point + quick conventions: `CLAUDE.md`
- Roles: `.claude/roles/`
- Project memory index: Claude Code auto-manages a per-project memory directory under `~/.claude/projects/<this-project>/memory/` (see its `MEMORY.md`).
