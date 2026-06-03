---
name: file-initiative
description: 'Materialize an approved initiative plan into br epics + gate tasks. Reads a plan file (drafted in built-in plan mode) and files the design epic + `gate:plan-to-design` (plan mode), or the build epic(s) + `gate:design-to-build` (roadmap mode), with mode auto-detected from br + disk state. Trigger phrases: "/file-initiative", "/file-initiative <plan-path>", "materialize the plan", "file the initiative", "file the design epic and gate", "file the build epics".'
---

# File-initiative — materialize an approved initiative plan

This skill is the PM's planning **materializer**. Drafting an initiative is done interactively in Claude Code's **built-in plan mode** (`/plan`); `/file-initiative` then turns the approved plan into the durable br artifacts (epics + paired gate tasks) and the on-disk exec summary. The two-step split (design D2 B.3) keeps heliograph from shadowing the built-in `/plan`, while preserving every downstream contract.

It bridges the two epic-as-interface transitions where the workflow's deliverable + forward-plan get bundled and handed to the user for approval. `/file-initiative` does **not** start work; it produces the **artifacts and the gate** that authorize work to begin.

**Authoritative specs:**
- `designs/heliograph-v1/epic-as-interface.md` — phases, gates, written-word surfaces.
- `designs/heliograph-v1/gate-tasks.md` — gate structure, lifecycle, br encoding.
- `designs/heliograph-v1/br-vocabulary.md` — types, statuses, labels, comment prefixes.

## Two-step model

| Step | Tool | Output |
|---|---|---|
| **Draft** | built-in **plan mode** (`/plan`) — interactive | a plan file at `~/.claude/plans/<name>.md` |
| **Materialize** | **`/file-initiative <plan-path>`** | exec summary on disk + epic(s) + paired gate task in br |

## Two modes (auto-detected)

| Mode | When | Outputs |
|---|---|---|
| **plan** (Phase 1 → 2) | No `designs/<slug>/<topic>.md` on disk yet. | `designs/<slug>/<topic>.md` (exec summary), design epic, `gate:plan-to-design` |
| **roadmap** (Phase 2 → 3) | Exec summary exists AND a design epic exists AND a `<topic>-tdd.md` is present. | One or more build epics, `gate:design-to-build` |

Mode is auto-detected from **br + disk state** (not from the plan file). Anything ambiguous → ask. `--mode plan|roadmap` overrides.

## Arguments

| Flag | Required | Default | Description |
|---|---|---|---|
| `<plan-path>` | no | most-recently-modified `~/.claude/plans/*.md` | The approved plan file (built-in plan mode's output). Always **echo the resolved path** and require confirmation before any write. |
| `<initiative-slug>` | no | derived from the plan / conversation | Initiative slug (kebab-case, descriptive, stable — e.g. `alltold-onboarding`). If it can't be derived, ask. |
| `--mode plan\|roadmap` | no | auto-detect | Force a mode. |
| `--topic <name>` | no | `<slug>` | Override the `<topic>` in `designs/<slug>/<topic>.md`. Rarely used. |
| `--dry-run` | no | false | Print proposed artifacts; no br writes, no file commits. |

`/file-initiative` is PM/human-run; it may use `AskUserQuestion` for its single approval prompt. It dispatches no workers.

## When to invoke

- An initiative has been drafted in plan mode and the PM is ready to commit it (**plan** mode).
- A design epic's TDD has been signed off and the PM wants to roadmap the build (**roadmap** mode).
- The user says "/file-initiative", "materialize the plan", or "file the build epics for X."

## When NOT to invoke

- The user is still drafting — keep working in plan mode / accumulating `notes/<slug>/` until the plan is ready.
- You're filing a single mid-epic gate (e.g. `gate:test-strategy`) — that's a one-off `br create --type gate`, not this ceremony.
- You're authoring a `gate:build-to-deploy` — that's the integrator's responsibility after the PR opens.

## What this ceremony produces

### plan mode
- `designs/<slug>/<topic>.md` — the executive summary, sourced from the approved plan file.
- `notes/<slug>/_README.md` if `notes/<slug>/` exists but lacks one — pointer to the exec summary.
- A design epic (`pl-design-<slug>-<hash>`, `type=epic`, `phase:design`, `initiative:<slug>`).
- A gate (`pl-gate-plan-to-design-<hash>`, `type=gate`, `gate:plan-to-design`, `assignee=tai`).
- A commit recording the exec summary + any `_README.md`.

### roadmap mode
- One or more build epics (`pl-build-<slug>-<hash>`, `phase:build`, `initiative:<slug>`).
- A gate (`pl-gate-design-to-build-<hash>`, `type=gate`, `gate:design-to-build`, parented to the design epic).

### What it does NOT produce
- Leaf tasks (filed lazily once builds are ready to dispatch).
- The births themselves (named in the gate's `design` field; `/birth` runs AFTER the gate closes).
- Any push or PR.

## Procedure — plan mode

### 1. Resolve + read the plan file
- Resolve `<plan-path>` (arg, else the most-recently-modified `~/.claude/plans/*.md`). **Echo the resolved path.**
- Read it. It is the approved draft: scope, exec summary, proposed design epic, births named.
- Establish the initiative **slug** from the plan (or AskUserQuestion). Slugs MUST be lowercase ASCII alphanumeric + single hyphens, ≤48 chars, stable for the initiative's life.

### 2. Verify state
- If `designs/<slug>/<topic>.md` already exists: switch to roadmap mode (or warn + confirm).
- `br list --label initiative:<slug>` should return zero results in plan mode. If not, the slug is in use — ask whether to reuse or pick a different slug.

### 3. Compose the exec summary
From the plan file, compose `designs/<slug>/<topic>.md` (the singular durable contract). Use the exec-summary template below. The PM may refine; the plan file is the source.

#### Exec summary template

```markdown
# <slug> — exec summary

**Initiative slug:** `<slug>`
**Phase 1 status:** [in-progress | spike PASS / FAIL | refined]
**Authored by:** <pm-identity> (PM)
**Date:** <ISO date>

---

## One paragraph
[The whole initiative compressed into 3–5 sentences.]

## Why this initiative
[1–2 paragraphs: motivation; what's blocked today that this unblocks.]

## What we're building (high-level)
- **Component / change 1** — one-line summary.

Untouched: [list components/areas explicitly left alone]

## Locked-in decisions
- **D1.** [short title.] [one-line rationale.]

## Out of scope (this initiative)
- [Explicit negative list.]

## Phases and epics expected
| Phase | Status | Epic | Notes |
|---|---|---|---|
| 1 Planning | [status] | (pre-epic) | [notes] |
| 2 Design | next | `pl-design-<slug>-<hash>` | [expected TDD shape] |
| 3 Build | future | `pl-build-<slug>-<hash>` | [expected slice(s)] |
| 4 Deploy | future | `pl-deploy-<slug>-<hash>` | [expected rollout] |

## References
- Notes: `notes/<slug>/...`
```

### 4. Compose the design-epic proposal
- **Title:** `Design <slug> — <one-line goal>`. **Type:** `epic`. **Priority:** P1.
- **Labels:** `initiative:<slug>`, `phase:design`, plus topic labels.
- **Description:** 1 paragraph — what the epic delivers (TDD, optionally PDD) + architect/product assignments expected.
- **Design field:** what doc(s) this epic produces; link the exec summary; list expected TDD outline.
- **Slug for ID:** `--slug=design-<initiative-slug>`.

### 5. Compose the `gate:plan-to-design` proposal
Per gate-tasks.md §br encoding:
- **Title:** `Gate: plan-to-design — <slug>`. **Type:** `gate`. **Priority:** P1.
- **Labels:** `gate:plan-to-design`, `initiative:<slug>`. **Assignee:** the user (e.g. `tai`).
- **Parent:** none (gate 1 is top-level).
- **Design field:** bundles the artifacts under review + forward plan + births named.
- **Slug for ID:** `--slug=gate-plan-to-design-<slug>`.

### 6. Single one-shot approval — AskUserQuestion
Present the full proposal in one prompt: **Approve as drafted** *(recommended)* / **Edit exec summary** / **Edit epic / gate proposal** / **Cancel**. Show the exec-summary path, epic title/labels/description, and gate title/labels/design in one readable block.

### 7. On approve, execute in order

a. Write `designs/<slug>/<topic>.md` with the approved content (create the dir if absent).

b. If `notes/<slug>/` exists but has no `_README.md`, write one pointing at the exec summary.

c. Create the design epic:
   ```bash
   br create "Design <slug> — <goal>" \
     --type epic --priority 1 --slug design-<slug> \
     --labels initiative:<slug>,phase:design \
     --assignee <pm-identity> --actor <pm-identity> \
     --description "<one-paragraph description>"
   br update <epic-id> --design "<design-field content>" --actor <pm-identity>
   ```

d. Create the gate:
   ```bash
   br create "Gate: plan-to-design — <slug>" \
     --type gate --priority 1 --slug gate-plan-to-design-<slug> \
     --labels gate:plan-to-design,initiative:<slug> \
     --assignee tai --actor <pm-identity> \
     --description "<description per template>"
   br update <gate-id> --design "<design-field bundling artifacts + forward plan + births>" --actor <pm-identity>
   ```

e. Audit comment on the gate referencing the design epic ID:
   ```bash
   br comments add <gate-id> --actor <pm-identity> \
     --message "Bundle: exec summary at designs/<slug>/<topic>.md + design epic <epic-id>. On approval: design epic activates; PM dispatches architect (births as needed)."
   ```

f. Commit the meta-repo edits:
   ```bash
   git add designs/<slug>/ notes/<slug>/_README.md   # second path only if written
   git commit -m "plan: file <slug> initiative (exec summary + design epic + gate:plan-to-design)"
   ```

### 8. Report
Show: exec-summary path, design epic ID + title, gate ID + title + `br show <gate-id>`, and the next step (user closes the gate `--reason "approved: ..."` / `"revise: ..."`). Remind that births happen AFTER approval.

## Procedure — roadmap mode

### 1. Resolve plan file + verify state
- Resolve + echo `<plan-path>`; read it (it carries the build slicing + births).
- Verify `designs/<slug>/<topic>.md` exists; if missing, refuse and point at plan mode.
- Verify a TDD at `designs/<slug>/<topic>-tdd.md`; if missing, warn + confirm (document non-canonical TDD path in the gate).
- Find the design epic: `br list --label initiative:<slug> --type epic`, pick the `phase:design` one.

### 2. Re-read the artifacts
Exec summary (scope/decisions), TDD (build slices), closed mid-epic gates' closing comments, open design-epic comments.

### 3. Slice into build epics
- **One build epic per coherent deployable change.** Each needs: imperative title, `phase:build` + `initiative:<slug>` labels, design field (exec summary + relevant TDD sections + acceptance for the slice).
- **Repo scope:** single-repo slice → `repo:<name>` label on the epic; multi-repo slices stay unlabeled at the epic level and carry the label on leaf tasks.
- **Sequencing:** name explicit deps (`--deps blocks:<id>` / `--deps blocked_by:<id>`).

### 4. Identify births needed
Per build epic: engineer(s), integrator (if any leaf task is dispatched), devops (if Phase 4 is anticipated). Prefer reusing existing identities with memory affinity; list chosen identities in the gate's `design` field.

### 5. Compose the `gate:design-to-build` proposal
- **Title:** `Gate: design-to-build — <slug>`. **Type:** `gate`. **Priority:** P1.
- **Labels:** `gate:design-to-build`, `initiative:<slug>`. **Assignee:** `tai`.
- **Parent:** the design epic ID.
- **Design field:** bundle artifacts (TDD path, exec summary, any PDD) + forward plan (build epics with titles + slug-IDs-to-be + births).
- **Slug for ID:** `--slug=gate-design-to-build-<slug>`.

### 6. Single one-shot approval — AskUserQuestion
**Approve** / **Edit slicing** / **Edit births** / **Cancel**.

### 7. On approve, execute in order

a. For each build epic:
   ```bash
   br create "<title>" \
     --type epic --priority 1 --slug build-<slug>-<sub-slug> \
     --labels initiative:<slug>,phase:build[,repo:<name>] \
     --assignee <pm-identity> --actor <pm-identity> \
     --description "<one-paragraph>" \
     [--deps blocked_by:<prev-build-epic-id>]
   br update <epic-id> --design "<design-field>" --actor <pm-identity>
   ```

b. Create the gate (parented to the design epic):
   ```bash
   br create "Gate: design-to-build — <slug>" \
     --type gate --priority 1 --slug gate-design-to-build-<slug> \
     --labels gate:design-to-build,initiative:<slug> \
     --assignee tai --actor <pm-identity> \
     --parent <design-epic-id> --description "<description>"
   br update <gate-id> --design "<bundle: TDD + build epic IDs + births>" --actor <pm-identity>
   ```

c. Audit comment on the gate referencing every filed build epic.

d. Commit only if meta-repo files changed (usually none in roadmap mode — skip if `git status` is clean).

### 8. Report
Each build epic ID + title; gate ID + title + `br show <gate-id>`; next step (user closes gate; on approval PM closes the design epic and dispatches the first engineer task after births).

## Safety rules

- **Never file the design epic OR build epics without the paired gate.** The pairing is structural — sign-off authorizes the next phase.
- **Never overwrite an existing exec summary** without explicit approval (use a fresh `gate:exec-summary-update` for material post-sign-off changes).
- **Always pass through user approval** via AskUserQuestion before any br writes.
- **No births here.** Even if the gate's design field names "swift-otter as architect," the actual `/birth` happens AFTER gate approval. Naming ≠ creating.
- **No leaf tasks here.** Build epics get leaf tasks lazily during /supervise or via `br create` once work is ready.
- **Verify slug uniqueness** before writes (`br list --label initiative:<slug>` → zero in plan mode).
- **`--actor` is always the PM identity name** (e.g. `felix-raven`), never the role name.

## See also
- **built-in plan mode (`/plan`)** — drafts the initiative; its plan file is this skill's input.
- **/birth**, **/onboard** — create + role-grant the identities named in a gate's `design` field, AFTER gate approval.
- **/dispatch** — put a worker on a leaf task once epics are open and tasks are seeded.
- **/supervise** — read-only dashboard; surfaces open gates + in-flight work.
- **/close** — closes an epic after its work is done.
